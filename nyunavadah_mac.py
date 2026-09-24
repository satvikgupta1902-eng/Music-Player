#!/usr/bin/env python3
"""
Nyūnavādaḥ — Full-Featured Offline Music Player (macOS)

Features:
  - Native PySide6 QtMultimedia playback with VLC fallback
  - Album art: view, set (embed into file), remove; blurred-folder fallback
  - Library sorting: name, artist, album, duration, folder
  - Custom playlists: create, rename, delete, reorder, import/export M3U8
  - macOS desktop widget (6×4): track info, controls, progress bar, mini visualizer
  - Standalone visualizer window: spectrum bars, waveform, circular ring (monochrome)
  - Mac keyboard shortcuts: Space, F7/F8/F9, ⌘+arrows, ⌘+F, ⌘+Shift+V, ⌘+Shift+W
  - Debounced instant search (300ms), on-demand art fetching
  - Single-file runnable script

Usage:
  pip3 install PySide6 mutagen Pillow pyobjc-framework-MediaPlayer
  python3 nyunavadah_mac.py
"""

import os
import sys
import re
import json
import math
import hashlib
import threading
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple, Dict

IS_MAC = sys.platform == "darwin"

# ═══════════════════════ Qt ═══════════════════════
from PySide6.QtCore import (
    Qt, QTimer, QSize, QStandardPaths, Signal, QObject, QUrl, QPointF, QRectF
)
from PySide6.QtGui import (
    QIcon, QPixmap, QAction, QKeySequence, QShortcut,
    QPainter, QPen, QBrush, QColor, QLinearGradient, QRadialGradient,
    QFont, QPainterPath, QImage
)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QListWidget,
    QListWidgetItem, QFileDialog, QPushButton, QLineEdit, QLabel, QSlider,
    QMessageBox, QMenu, QStyle, QSystemTrayIcon, QAbstractItemView,
    QComboBox, QDialog, QSplitter, QInputDialog, QSizePolicy, QDialogButtonBox
)

# ═══════════════════════ QtMultimedia ═══════════════════════
try:
    from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput, QMediaDevices
    QT_MULTIMEDIA = True
except Exception:
    QT_MULTIMEDIA = False

# ═══════════════════════ VLC fallback ═══════════════════════
try:
    import vlc
except Exception:
    vlc = None
# ═══════════════════════ mutagen (metadata + art embed) ═══════════════════════
try:
    from mutagen import File as MutagenFile
    from mutagen.id3 import ID3, ID3NoHeaderError, APIC
    MUTAGEN_OK = True
except Exception:
    MutagenFile = None
    ID3 = None
    ID3NoHeaderError = Exception
    APIC = None
    MUTAGEN_OK = False

# ═══════════════════════ Pillow ═══════════════════════
try:
    from PIL import Image, ImageFilter, ImageDraw
    PIL_OK = True
except Exception:
    Image = ImageFilter = ImageDraw = None
    PIL_OK = False

# ═══════════════════════ MusicBrainz (optional) ═══════════════════════
try:
    import musicbrainzngs, requests
    musicbrainzngs.set_useragent("Nyunavadah", "1.0", "https://example.local")
    MB_OK = True
except Exception:
    musicbrainzngs = requests = None
    MB_OK = False



# ╔══════════════════════════════════════════════════════════════════════╗
# ║                         UTILITIES                                  ║
# ╚══════════════════════════════════════════════════════════════════════╝

SUPPORTED_EXTS = {".mp3", ".flac", ".wav", ".ogg", ".m4a", ".aac", ".alac", ".aiff"}

def format_time(seconds: float) -> str:
    if seconds is None or seconds < 0:
        return "0:00"
    t = int(round(seconds))
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"

def app_data_dir() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.AppDataLocation)
    p = Path(base) if base else Path.home() / ".Nyunavadah"
    p.mkdir(parents=True, exist_ok=True)
    (p / "art_cache").mkdir(exist_ok=True)
    (p / "playlists").mkdir(exist_ok=True)
    return p

def _init_dirs():
    global APPDIR, CFG, ART_DIR, FETCH_FAILS, PLAYLIST_DIR
    APPDIR = app_data_dir()
    CFG = APPDIR / "config.json"
    ART_DIR = APPDIR / "art_cache"
    FETCH_FAILS = APPDIR / "fetch_fails.json"
    PLAYLIST_DIR = APPDIR / "playlists"

_init_dirs()

def default_config() -> dict:
    return {"folders": [], "volume": 80, "last_open_folder": "",
            "sort_key": "name", "sort_reverse": False}

def load_config() -> dict:
    if CFG.exists():
        try:
            with open(CFG, "r", encoding="utf-8") as f:
                d = json.load(f)
                if isinstance(d, dict):
                    base = default_config(); base.update(d); return base
        except Exception:
            pass
    c = default_config(); save_config(c); return c

def save_config(cfg: dict):
    try:
        with open(CFG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass

def load_fail_cache() -> dict:
    try:
        if FETCH_FAILS.exists():
            with open(FETCH_FAILS, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def save_fail_cache(d: dict):
    try:
        with open(FETCH_FAILS, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
    except Exception:
        pass

FAIL_CACHE = load_fail_cache()

def file_hash(p: Path) -> str:
    return hashlib.sha1(str(p).encode("utf-8")).hexdigest()

def is_relative_to(child: Path, base: Path) -> bool:
    try:
        return child.resolve().is_relative_to(base.resolve())
    except Exception:
        try:
            child.resolve().relative_to(base.resolve()); return True
        except Exception:
            return str(child).startswith(str(base))

def slug_from_name(name: str) -> str:
    s = re.sub(r'[^\w\s-]', '', name.lower().strip())
    return re.sub(r'[\s]+', '_', s) or 'playlist'


@dataclass
class Track:
    path: str
    title: str
    artist: str
    album: str
    duration: float
    art_path: Optional[str]


# ╔══════════════════════════════════════════════════════════════════════╗
# ║                    METADATA & ALBUM ART                            ║
# ╚══════════════════════════════════════════════════════════════════════╝

def extract_metadata(p: Path) -> Tuple[str, str, str, float]:
    title, artist, album, duration = p.stem, "Unknown Artist", "Unknown Album", 0.0
    if MutagenFile:
        try:
            mf = MutagenFile(str(p), easy=True)
            if mf:
                duration = float(getattr(mf.info, "length", 0.0) or 0.0)
                title = (mf.get("title", [title]) or [title])[0] or title
                artist = (mf.get("artist", [artist]) or [artist])[0] or artist
                album = (mf.get("album", [album]) or [album])[0] or album
        except Exception:
            pass
    return str(title), str(artist), str(album), duration

def try_embedded_art_bytes(p: Path) -> Optional[bytes]:
    if not MUTAGEN_OK:
        return None
    ext = p.suffix.lower()
    try:
        if ext == ".mp3":
            id3 = ID3(str(p))
            for key in id3.keys():
                if key.startswith("APIC"):
                    apic = id3.get(key)
                    if getattr(apic, "data", None):
                        return apic.data
        elif ext == ".flac":
            from mutagen.flac import FLAC
            audio = FLAC(str(p))
            if audio.pictures:
                return audio.pictures[0].data
        elif ext in (".m4a", ".aac", ".alac"):
            from mutagen.mp4 import MP4
            audio = MP4(str(p))
            covr = audio.tags.get("covr") if audio.tags else None
            if covr:
                return bytes(covr[0])
    except Exception:
        pass
    return None

def try_folder_art_bytes(p: Path) -> Optional[bytes]:
    for name in ("cover.jpg", "folder.jpg", "front.jpg", "cover.png", "folder.png", "front.png"):
        cand = p.parent / name
        if cand.exists():
            try:
                return cand.read_bytes()
            except Exception:
                pass
    return None

def ensure_thumb(art_bytes: bytes, key: str, size=(256, 256)) -> Optional[str]:
    if not PIL_OK:
        return None
    try:
        dest = ART_DIR / f"{key}.jpg"
        with open(dest, "wb") as f:
            f.write(art_bytes)
        img = Image.open(dest).convert("RGB")
        img.thumbnail(size)
        img.save(dest, format="JPEG", quality=85)
        return str(dest)
    except Exception:
        return None

def prepare_art_for_embed(image_bytes: bytes, max_size=(500, 500)) -> Optional[bytes]:
    """Resize image for embedding, return JPEG bytes."""
    if not PIL_OK:
        return image_bytes
    try:
        import io
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img.thumbnail(max_size)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return buf.getvalue()
    except Exception:
        return image_bytes

def embed_art_in_file(filepath: Path, image_bytes: bytes) -> bool:
    """Embed cover art into a music file."""
    if not MUTAGEN_OK:
        return False
    ext = filepath.suffix.lower()
    try:
        if ext == ".mp3":
            try:
                tags = ID3(str(filepath))
            except ID3NoHeaderError:
                tags = ID3()
            for key in list(tags.keys()):
                if key.startswith("APIC"):
                    del tags[key]
            tags.add(APIC(encoding=3, mime='image/jpeg', type=3, desc='Cover', data=image_bytes))
            tags.save(str(filepath))
            return True
        elif ext == ".flac":
            from mutagen.flac import FLAC, Picture
            audio = FLAC(str(filepath))
            pic = Picture()
            pic.type = 3; pic.mime = 'image/jpeg'; pic.desc = 'Cover'; pic.data = image_bytes
            audio.clear_pictures(); audio.add_picture(pic); audio.save()
            return True
        elif ext in (".m4a", ".aac", ".alac"):
            from mutagen.mp4 import MP4, MP4Cover
            audio = MP4(str(filepath))
            if audio.tags is None:
                audio.add_tags()
            audio.tags["covr"] = [MP4Cover(image_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
            audio.save()
            return True
    except Exception as e:
        print(f"[Nyunavadah] embed_art failed: {e}")
    return False

def remove_art_from_file(filepath: Path) -> bool:
    """Strip embedded art from a music file."""
    if not MUTAGEN_OK:
        return False
    ext = filepath.suffix.lower()
    try:
        if ext == ".mp3":
            tags = ID3(str(filepath))
            changed = False
            for key in list(tags.keys()):
                if key.startswith("APIC"):
                    del tags[key]; changed = True
            if changed:
                tags.save(str(filepath))
            return True
        elif ext == ".flac":
            from mutagen.flac import FLAC
            audio = FLAC(str(filepath)); audio.clear_pictures(); audio.save()
            return True
        elif ext in (".m4a", ".aac", ".alac"):
            from mutagen.mp4 import MP4
            audio = MP4(str(filepath))
            if audio.tags and "covr" in audio.tags:
                del audio.tags["covr"]; audio.save()
            return True
    except Exception:
        pass
    return False

def fetch_cover_from_musicbrainz_once(title, artist, album, timeout=5) -> Optional[bytes]:
    if not MB_OK or not requests:
        return None
    try:
        qp = []
        if album: qp.append(f'release:"{album}"')
        if artist: qp.append(f'artist:"{artist}"')
        query = " AND ".join(qp) or (f'recording:"{title}"' if title else "")
        if query:
            res = musicbrainzngs.search_releases(query, limit=3)
            for rel in (res.get("release-list") or []):
                mbid = rel.get("id")
                if not mbid: continue
                try:
                    r = requests.get(f"https://coverartarchive.org/release/{mbid}/front-250", timeout=timeout)
                    if r.status_code == 200 and r.content:
                        return r.content
                except Exception:
                    continue
    except Exception:
        pass
    return None

def generate_blurred_folder_art(folder: Path, key: str, size=(512, 512), blur_radius=12) -> Optional[str]:
    if not PIL_OK:
        return None
    for name in ("cover.jpg", "folder.jpg", "front.jpg", "cover.png", "folder.png", "front.png"):
        cand = folder / name
        if cand.exists():
            try:
                thumb = ensure_thumb(cand.read_bytes(), key, size=size)
                if thumb:
                    im = Image.open(thumb).filter(ImageFilter.GaussianBlur(radius=blur_radius))
                    im.save(thumb, format="JPEG", quality=80)
                    return thumb
            except Exception:
                break
    try:
        h = hashlib.sha1(str(folder).encode("utf-8")).hexdigest()
        c1 = (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        c2 = (int(h[6:8], 16), int(h[8:10], 16), int(h[10:12], 16))
        img = Image.new("RGB", size, color=c1)
        draw = ImageDraw.Draw(img)
        w, hh = size
        for i in range(w):
            t_val = i / max(w - 1, 1)
            r = int(c1[0] * (1 - t_val) + c2[0] * t_val)
            g = int(c1[1] * (1 - t_val) + c2[1] * t_val)
            b = int(c1[2] * (1 - t_val) + c2[2] * t_val)
            draw.line([(i, 0), (i, hh)], fill=(r, g, b))
        img = img.filter(ImageFilter.GaussianBlur(radius=blur_radius))
        dest = ART_DIR / f"{key}.jpg"
        img.save(dest, format="JPEG", quality=80)
        return str(dest)
    except Exception:
        return None

def get_or_fetch_art_for_track(track_path: Path) -> Optional[str]:
    track_hash = file_hash(track_path)
    cached = ART_DIR / f"{track_hash}.jpg"
    if cached.exists():
        return str(cached)
    emb = try_embedded_art_bytes(track_path)
    if emb:
        thumb = ensure_thumb(emb, track_hash)
        if thumb:
            return thumb
    fb = try_folder_art_bytes(track_path)
    if fb:
        thumb = ensure_thumb(fb, track_hash)
        if thumb:
            return thumb
    if FAIL_CACHE.get(track_hash, {}).get("failed"):
        return _folder_blur_fallback(track_path)
    try:
        title, artist, album, _ = extract_metadata(track_path)
        imgbytes = fetch_cover_from_musicbrainz_once(title, artist, album)
        if imgbytes:
            thumb = ensure_thumb(imgbytes, track_hash)
            if thumb:
                return thumb
    except Exception:
        pass
    FAIL_CACHE[track_hash] = {"failed": True, "timestamp": time.time()}
    save_fail_cache(FAIL_CACHE)
    return _folder_blur_fallback(track_path)

def _folder_blur_fallback(track_path: Path) -> Optional[str]:
    folder = track_path.parent
    key = "folder_blur_" + hashlib.sha1(str(folder).encode("utf-8")).hexdigest()
    fpri = ART_DIR / f"{key}.jpg"
    if fpri.exists():
        return str(fpri)
    return generate_blurred_folder_art(folder, key)


# ╔══════════════════════════════════════════════════════════════════════╗
# ║                      PLAYLIST MANAGER                              ║
# ╚══════════════════════════════════════════════════════════════════════╝

class PlaylistManager:
    def __init__(self, base_dir: Path):
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _unique_slug(self, name: str) -> str:
        slug = slug_from_name(name)
        if not (self.base_dir / f"{slug}.json").exists():
            return slug
        i = 1
        while (self.base_dir / f"{slug}_{i}.json").exists():
            i += 1
        return f"{slug}_{i}"

    def create(self, name: str) -> str:
        slug = self._unique_slug(name)
        data = {"name": name, "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "tracks": []}
        self._save(slug, data)
        return slug

    def list_all(self) -> List[Tuple[str, str]]:
        result = []
        for fp in sorted(self.base_dir.glob("*.json")):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                result.append((fp.stem, data.get("name", fp.stem)))
            except Exception:
                pass
        return result

    def get(self, slug: str) -> Optional[dict]:
        fp = self.base_dir / f"{slug}.json"
        if not fp.exists():
            return None
        try:
            with open(fp, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def _save(self, slug: str, data: dict):
        try:
            with open(self.base_dir / f"{slug}.json", "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    def delete(self, slug: str):
        fp = self.base_dir / f"{slug}.json"
        if fp.exists():
            fp.unlink()

    def rename(self, slug: str, new_name: str) -> str:
        data = self.get(slug)
        if not data:
            return slug
        data["name"] = new_name
        new_slug = self._unique_slug(new_name)
        self.delete(slug)
        self._save(new_slug, data)
        return new_slug

    def add_tracks(self, slug: str, paths: List[str]):
        data = self.get(slug)
        if not data:
            return
        for p in paths:
            if p not in data["tracks"]:
                data["tracks"].append(p)
        self._save(slug, data)

    def remove_track(self, slug: str, path: str):
        data = self.get(slug)
        if data and path in data["tracks"]:
            data["tracks"].remove(path)
            self._save(slug, data)

    def reorder(self, slug: str, old_idx: int, new_idx: int):
        data = self.get(slug)
        if not data:
            return
        tracks = data["tracks"]
        if 0 <= old_idx < len(tracks) and 0 <= new_idx < len(tracks):
            item = tracks.pop(old_idx)
            tracks.insert(new_idx, item)
            self._save(slug, data)

    def export_m3u8(self, slug: str, dest: str, tracks_info: Dict[str, dict] = None):
        data = self.get(slug)
        if not data:
            return
        with open(dest, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")
            for p in data["tracks"]:
                if tracks_info and p in tracks_info:
                    info = tracks_info[p]
                    dur = int(info.get("duration", 0))
                    label = f'{info.get("artist", "Unknown")} - {info.get("title", Path(p).stem)}'
                    f.write(f"#EXTINF:{dur},{label}\n")
                f.write(f"{p}\n")

    def import_m3u8(self, filepath: str, name: str = None) -> Optional[str]:
        if not name:
            name = Path(filepath).stem
        tracks = []
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    p = Path(line)
                    if p.exists():
                        tracks.append(str(p.resolve()))
        except Exception:
            return None
        slug = self.create(name)
        data = self.get(slug)
        if data:
            data["tracks"] = tracks
            self._save(slug, data)
        return slug


# ╔══════════════════════════════════════════════════════════════════════╗
# ║                      AUDIO ANALYZER (FFT)                          ║
# ╚══════════════════════════════════════════════════════════════════════╝

# ╔══════════════════════════════════════════════════════════════════════╗
# ║                           PLAYER                                   ║
# ╚══════════════════════════════════════════════════════════════════════╝

class Player(QObject):
    position_changed = Signal(float)
    state_changed = Signal(str)
    track_changed = Signal(object)

    def __init__(self):
        super().__init__()
        self._current: Optional[Track] = None
        self._volume = 100  # Default to 1.0 (100%) for uncompressed headroom
        self._on_ended_callback = None
        self.backend = None
        self.qt_player = None
        self.audio_output = None
        self.vlc_player = None
        self.instance = None

        if QT_MULTIMEDIA:
            # DO NOT wrap the entire Qt setup in a generic try-except
            self.qt_player = QMediaPlayer()
            self.audio_output = QAudioOutput()
            
            # Let QAudioOutput default natively to the system sink
            self.qt_player.setAudioOutput(self.audio_output)
            
            self.audio_output.setVolume(self._volume / 100.0)
            
            self.qt_player.positionChanged.connect(self._qt_pos)
            self.qt_player.playbackStateChanged.connect(self._qt_state)
            self.qt_player.mediaStatusChanged.connect(self._qt_media)
            self.backend = "qt"
            print(f"[AUDIO] Backend: QT | Device: {self.audio_output.device().description()}")

        # Only initialize VLC if QMediaPlayer completely failed to instantiate
        if not self.backend and vlc:
            try:
                self.instance = vlc.Instance("--no-video", "--quiet", "--no-audio-time-stretch", "--gain=1.0")
                self.vlc_player = self.instance.media_player_new()
                self.vlc_player.audio_set_volume(self._volume)
                ev = self.vlc_player.event_manager()
                ev.event_attach(vlc.EventType.MediaPlayerEndReached, self._vlc_end)
                self.backend = "vlc"
                print("[AUDIO] Backend: VLC fallback active")
            except Exception as e:
                print(f"[AUDIO] VLC fallback failed: {e}")

        self._timer = QTimer()
        self._timer.setInterval(400)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

    def set_on_ended(self, cb):
        self._on_ended_callback = cb

    def _trigger_end(self):
        if self._on_ended_callback:
            QTimer.singleShot(0, self._on_ended_callback)

    def _qt_pos(self, ms):
        self.position_changed.emit(ms / 1000.0)

    def _qt_state(self, state):
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self.state_changed.emit("playing")
        elif state == QMediaPlayer.PlaybackState.PausedState:
            self.state_changed.emit("paused")
        else:
            self.state_changed.emit("stopped")

    def _qt_media(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._trigger_end()

    def _vlc_end(self, evt=None):
        self._trigger_end()

    def set_volume(self, v: int):
        self._volume = max(0, min(100, int(v)))
        if self.backend == "qt" and self.audio_output:
            self.audio_output.setVolume(self._volume / 100.0)
        elif self.backend == "vlc" and self.vlc_player:
            try:
                self.vlc_player.audio_set_volume(self._volume)
            except Exception:
                pass

    def play_track(self, t: Track):
        if not self.backend:
            QMessageBox.warning(None, "Error", "No audio backend available.")
            return
        self._current = t
        try:
            if self.backend == "qt":
                # Reuse existing QMediaPlayer/QAudioOutput instance cleanly
                self.qt_player.setSource(QUrl.fromLocalFile(str(t.path)))
                self.qt_player.play()
            elif self.backend == "vlc":
                media = self.instance.media_new(str(t.path))
                self.vlc_player.set_media(media)
                self.vlc_player.play()
            self.state_changed.emit("playing")
            self.track_changed.emit(t)
        except Exception as e:
            QMessageBox.warning(None, "Playback Error", str(e))

    def toggle_pause(self):
        if self.backend == "qt" and self.qt_player:
            if self.qt_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self.qt_player.pause()
            else:
                self.qt_player.play()
        elif self.backend == "vlc" and self.vlc_player:
            try:
                if self.vlc_player.is_playing():
                    self.vlc_player.pause()
                    self.state_changed.emit("paused")
                else:
                    self.vlc_player.play()
                    self.state_changed.emit("playing")
            except Exception:
                pass

    def stop(self):
        if self.backend == "qt" and self.qt_player:
            self.qt_player.stop()
        elif self.backend == "vlc" and self.vlc_player:
            try:
                self.vlc_player.stop()
                self.state_changed.emit("stopped")
            except Exception:
                pass

    def is_playing(self) -> bool:
        if self.backend == "qt" and self.qt_player:
            return self.qt_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        if self.backend == "vlc" and self.vlc_player:
            try:
                return bool(self.vlc_player.is_playing())
            except Exception:
                pass
        return False

    def seek_fraction(self, f: float):
        if self.backend == "qt" and self.qt_player:
            d = self.qt_player.duration()
            if d > 0:
                self.qt_player.setPosition(int(d * f))
        elif self.backend == "vlc" and self.vlc_player:
            try:
                length = self.vlc_player.get_length()
                if length and length > 0:
                    self.vlc_player.set_time(int(length * f))
            except Exception:
                pass

    def get_position_seconds(self) -> float:
        if self.backend == "qt" and self.qt_player:
            return self.qt_player.position() / 1000.0
        if self.backend == "vlc" and self.vlc_player:
            try:
                ms = self.vlc_player.get_time()
                return ms / 1000.0 if ms and ms >= 0 else 0.0
            except Exception:
                pass
        return 0.0

    def _poll(self):
        if self.backend == "vlc" and self.vlc_player:
            try:
                ms = self.vlc_player.get_time()
                if ms is not None and ms >= 0:
                    self.position_changed.emit(ms / 1000.0)
                lm = self.vlc_player.get_length()
                if (self._current
                        and (not self._current.duration or self._current.duration < 1.0)
                        and lm and lm > 1000):
                    self._current.duration = lm / 1000.0
                    self.track_changed.emit(self._current)
                if self.vlc_player.get_state() == vlc.State.Ended:
                    self._trigger_end()
            except Exception:
                pass
        elif self.backend == "qt" and self.qt_player and self._current:
            d = self.qt_player.duration()
            if d > 0 and (not self._current.duration or self._current.duration < 1.0):
                self._current.duration = d / 1000.0
                self.track_changed.emit(self._current)

    def current(self) -> Optional[Track]:
        return self._current

class ArtPreviewDialog(QDialog):
    def __init__(self, image_path: str, track_title: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Cover Art — {track_title}")
        self.setMinimumSize(400, 400)
        layout = QVBoxLayout(self)
        lbl = QLabel()
        px = QPixmap(image_path)
        if not px.isNull():
            lbl.setPixmap(px.scaled(500, 500, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        else:
            lbl.setText("No art available")
        lbl.setAlignment(Qt.AlignCenter)
        layout.addWidget(lbl)
        btn = QDialogButtonBox(QDialogButtonBox.Close)
        btn.rejected.connect(self.close)
        layout.addWidget(btn)


# ╔══════════════════════════════════════════════════════════════════════╗
# ║                         MAIN WINDOW                                ║
# ╚══════════════════════════════════════════════════════════════════════╝

class MacMediaKeys(QObject):
    toggle = Signal()
    play = Signal()
    pause = Signal()
    next_track = Signal()
    prev_track = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.command_center = None
        self.targets = []
        if sys.platform != "darwin":
            return
        try:
            from MediaPlayer import (
                MPRemoteCommandCenter,
                MPRemoteCommandHandlerStatusSuccess,
            )
            self.command_center = MPRemoteCommandCenter.sharedCommandCenter()

            def make_handler(sig):
                def handler(event):
                    sig.emit()
                    return MPRemoteCommandHandlerStatusSuccess
                return handler

            cmds = [
                (self.command_center.togglePlayPauseCommand(), self.toggle),
                (self.command_center.playCommand(), self.play),
                (self.command_center.pauseCommand(), self.pause),
                (self.command_center.nextTrackCommand(), self.next_track),
                (self.command_center.previousTrackCommand(), self.prev_track),
            ]

            for cmd, sig in cmds:
                cmd.setEnabled_(True)
                target = cmd.addTargetWithHandler_(make_handler(sig))
                self.targets.append((cmd, target))

        except Exception as e:
            print(f"[MacMediaKeys] Native media keys disabled: {e}")
            self.command_center = None

    @staticmethod
    def set_now_playing(title: str, artist: str, playing: bool):
        if sys.platform != "darwin":
            return
        try:
            from MediaPlayer import (
                MPNowPlayingInfoCenter,
                MPMediaItemPropertyTitle,
                MPMediaItemPropertyArtist,
                MPNowPlayingPlaybackStatePlaying,
                MPNowPlayingPlaybackStatePaused,
            )
            center = MPNowPlayingInfoCenter.defaultCenter()
            center.setNowPlayingInfo_({
                MPMediaItemPropertyTitle: title or "Unknown Title",
                MPMediaItemPropertyArtist: artist or "Unknown Artist",
            })
            state = MPNowPlayingPlaybackStatePlaying if playing else MPNowPlayingPlaybackStatePaused
            center.setPlaybackState_(state)
        except Exception:
            pass

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        app_name = "Nyunavadah"
        self.setWindowTitle(app_name)
        self.setMinimumSize(1060, 660)
        self.setWindowIcon(self.style().standardIcon(QStyle.SP_MediaPlay))
        QApplication.instance().setApplicationName(app_name)

        self.cfg = load_config()
        self.tracks: List[Track] = []
        self.filtered_indices: List[int] = []
        self.queue: List[int] = []
        self.current_index_in_queue: int = -1
        self._active_playlist_slug: Optional[str] = None  # None = all tracks

        self.playlist_mgr = PlaylistManager(PLAYLIST_DIR)
        self.player = Player()
        self.player.set_on_ended(self._on_track_ended)

        # ─── Top bar: Search + Sort + Folder buttons ───
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search title / artist / album / filename...")
        self._last_query = ""
        self._filter_timer = QTimer(singleShot=True)
        self._filter_timer.setInterval(300)
        self._filter_timer.timeout.connect(self._apply_filter_debounced)
        self.search.textChanged.connect(self._on_search_changed)

        self.sort_combo = QComboBox()
        self.sort_combo.addItems(["Name", "Artist", "Album", "Duration", "Folder"])
        sort_key = self.cfg.get("sort_key", "name").capitalize()
        idx = self.sort_combo.findText(sort_key)
        if idx >= 0:
            self.sort_combo.setCurrentIndex(idx)
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)

        self._sort_reverse = self.cfg.get("sort_reverse", False)
        self.sort_btn = QPushButton("▼" if self._sort_reverse else "▲")
        self.sort_btn.setFixedWidth(32)
        self.sort_btn.setToolTip("Toggle sort direction")
        self.sort_btn.clicked.connect(self._toggle_sort_dir)

        self.btn_add = QPushButton("Add Folder")
        self.btn_add.clicked.connect(self._add_folder)
        self.btn_rm = QPushButton("Remove Folder")
        self.btn_rm.clicked.connect(self._remove_folder)

        top = QHBoxLayout()
        top.addWidget(self.search, 2)
        top.addWidget(QLabel("Sort:"))
        top.addWidget(self.sort_combo)
        top.addWidget(self.sort_btn)
        top.addWidget(self.btn_add)
        top.addWidget(self.btn_rm)
        top_w = QWidget()
        top_w.setLayout(top)

        # ─── Playlist Sidebar ───
        self.sidebar = QListWidget()
        self.sidebar.setFixedWidth(210)
        self.sidebar.setIconSize(QSize(20, 20))
        self.sidebar.currentRowChanged.connect(self._playlist_selected)
        self.sidebar.setContextMenuPolicy(Qt.CustomContextMenu)
        self.sidebar.customContextMenuRequested.connect(self._sidebar_context_menu)

        sidebar_layout = QVBoxLayout()
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(4)
        sidebar_layout.addWidget(self.sidebar, 1)

        btn_row_s = QHBoxLayout()
        self.btn_new_pl = QPushButton("+ New Playlist")
        self.btn_new_pl.clicked.connect(self._new_playlist)
        self.btn_import_pl = QPushButton("Import")
        self.btn_import_pl.clicked.connect(self._import_playlist)
        btn_row_s.addWidget(self.btn_new_pl)
        btn_row_s.addWidget(self.btn_import_pl)
        sidebar_layout.addLayout(btn_row_s)

        # Reorder buttons (visible when viewing a playlist)
        reorder_row = QHBoxLayout()
        self.btn_pl_up = QPushButton("▲ Up")
        self.btn_pl_up.clicked.connect(self._pl_move_up)
        self.btn_pl_down = QPushButton("▼ Down")
        self.btn_pl_down.clicked.connect(self._pl_move_down)
        self.btn_pl_remove = QPushButton("Remove")
        self.btn_pl_remove.clicked.connect(self._pl_remove_track)
        reorder_row.addWidget(self.btn_pl_up)
        reorder_row.addWidget(self.btn_pl_down)
        reorder_row.addWidget(self.btn_pl_remove)
        self.reorder_widget = QWidget()
        self.reorder_widget.setLayout(reorder_row)
        self.reorder_widget.setVisible(False)
        sidebar_layout.addWidget(self.reorder_widget)

        sidebar_container = QWidget()
        sidebar_container.setLayout(sidebar_layout)

        # ─── Track list ───
        self.list = QListWidget()
        self.list.setIconSize(QSize(48, 48))
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.itemDoubleClicked.connect(self._play_selected_item)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._library_context_menu)

        # Middle splitter
        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(sidebar_container)
        splitter.addWidget(self.list)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)

        # ─── Bottom: Art + Playback ───
        self.art_label = QLabel()
        self.art_label.setFixedSize(140, 140)
        self.art_label.setAlignment(Qt.AlignCenter)
        self.art_label.setStyleSheet(
            "background: #1a1b1e; border: 1px solid #2a2d33; border-radius: 8px;"
        )
        self.art_label.setCursor(Qt.PointingHandCursor)
        self.art_label.mousePressEvent = self._art_clicked
        self._set_art_pixmap(None)

        self.lbl_now = QLabel("—")
        self.lbl_now.setStyleSheet("font-weight: 600; font-size: 15px; color: #ffffff;")
        self.lbl_time_cur = QLabel("0:00")
        self.lbl_time_tot = QLabel("0:00")
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, 1000)
        self._user_seeking = False
        self.slider.sliderPressed.connect(lambda: setattr(self, "_user_seeking", True))
        self.slider.sliderReleased.connect(self._on_slider_release)
        self.slider.sliderMoved.connect(self._on_slider_moved)

        time_row = QHBoxLayout()
        time_row.addWidget(self.lbl_time_cur)
        time_row.addWidget(self.slider, 1)
        time_row.addWidget(self.lbl_time_tot)

        self.btn_prev = QPushButton("⏮")
        self.btn_prev.setToolTip("Previous [F7]")
        self.btn_prev.clicked.connect(self._queue_prev)
        self.btn_play = QPushButton("⏯")
        self.btn_play.setToolTip("Play/Pause [Space / F8]")
        self.btn_play.clicked.connect(self.player.toggle_pause)
        self.btn_next = QPushButton("⏭")
        self.btn_next.setToolTip("Next [F9]")
        self.btn_next.clicked.connect(self._queue_next)
        self.btn_stop = QPushButton("⏹")
        self.btn_stop.clicked.connect(self.player.stop)

        self.vol = QSlider(Qt.Horizontal)
        self.vol.setRange(0, 100)
        self.vol.setValue(int(self.cfg.get("volume", 100)))
        self.vol.valueChanged.connect(self._on_volume)

        ctrl_row = QHBoxLayout()
        ctrl_row.addWidget(self.btn_prev)
        ctrl_row.addWidget(self.btn_play)
        ctrl_row.addWidget(self.btn_next)
        ctrl_row.addWidget(self.btn_stop)
        ctrl_row.addSpacing(14)
        ctrl_row.addWidget(QLabel("Vol"))
        ctrl_row.addWidget(self.vol)
        ctrl_row.addStretch()

        playback_v = QVBoxLayout()
        playback_v.addWidget(self.lbl_now)
        playback_v.addLayout(time_row)
        playback_v.addLayout(ctrl_row)

        bottom_h = QHBoxLayout()
        bottom_h.addWidget(self.art_label)
        bottom_h.addLayout(playback_v, 1)
        bottom_w = QWidget()
        bottom_w.setLayout(bottom_h)
        bottom_w.setMaximumHeight(180)

        # ─── Root layout ───
        root = QVBoxLayout()
        root.addWidget(top_w)
        root.addWidget(splitter, 1)
        root.addWidget(bottom_w)
        central = QWidget()
        central.setLayout(root)
        self.setCentralWidget(central)

        self.statusBar().showMessage("Ready")
        self._apply_theme()

        # Connect player signals
        self.player.position_changed.connect(self._on_position)
        self.player.state_changed.connect(self._on_state)
        self.player.track_changed.connect(self._on_track_changed)

        # Keyboard shortcuts
        self._setup_shortcuts()

        # Visualizer & Desktop Widget (created lazily)

        # Scan & refresh
        self._scan_all_saved_folders()
        self._refresh_sidebar()

        # Tray
        self._init_tray()

    # ═══════════════ Theme ═══════════════
    def _apply_theme(self):
        self.setStyleSheet("""
            QMainWindow { background-color: #1e1e1e; }
            QWidget {
                color: #e0e0e0; font-size: 13px;
                font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text",
                             "Helvetica Neue", Arial, sans-serif;
            }
            QLineEdit {
                background: #2a2a2a; border: 1px solid #3c3c3c;
                border-radius: 5px; padding: 6px 10px; color: white;
            }
            QLineEdit:focus { border: 1px solid #0a84ff; }
            QComboBox {
                background: #2a2a2a; border: 1px solid #3c3c3c;
                border-radius: 5px; padding: 4px 8px;
            }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView {
                background: #2a2a2a; selection-background-color: #0a84ff;
                border: 1px solid #3c3c3c; border-radius: 5px;
            }
            QPushButton {
                background: #333333; border: 1px solid #444444;
                border-radius: 5px; padding: 6px 14px; font-weight: 500;
            }
            QPushButton:hover { background: #404040; border: 1px solid #555555; }
            QPushButton:pressed { background: #222222; }
            QListWidget {
                background: #191919; border: 1px solid #2a2a2a; border-radius: 5px;
                outline: none;
            }
            QListWidget::item {
                padding: 6px 8px; border-bottom: 1px solid #222222;
            }
            QListWidget::item:selected {
                background: #0a84ff; color: #ffffff; border-radius: 4px;
            }
            QListWidget::item:hover:!selected {
                background: #2a2a2a; border-radius: 4px;
            }
            QSlider::groove:horizontal {
                height: 4px; background: #3a3a3a; border-radius: 2px;
            }
            QSlider::sub-page:horizontal {
                background: #0a84ff; border-radius: 2px;
            }
            QSlider::handle:horizontal {
                width: 12px; height: 12px; border-radius: 6px;
                background: #ffffff; margin: -4px 0;
            }
            QSlider::handle:horizontal:hover {
                background: #e0e0e0;
            }
            QStatusBar { background: #1e1e1e; color: #999999; font-size: 11px; }
            QSplitter::handle { background: #2a2a2a; width: 1px; }
        """)

    # ═══════════════ Keyboard Shortcuts ═══════════════
    def _setup_shortcuts(self):
        # Spacebar guarded toggle
        QShortcut(QKeySequence(Qt.Key_Space), self).activated.connect(self._on_space)

        # macOS function row shortcuts
        QShortcut(QKeySequence(Qt.Key_F7), self).activated.connect(self._queue_prev)
        QShortcut(QKeySequence(Qt.Key_F8), self).activated.connect(self.player.toggle_pause)
        QShortcut(QKeySequence(Qt.Key_F9), self).activated.connect(self._queue_next)

        # Standard shortcuts
        QShortcut(QKeySequence("Ctrl+Left"), self).activated.connect(self._queue_prev)
        QShortcut(QKeySequence("Ctrl+Right"), self).activated.connect(self._queue_next)
        QShortcut(QKeySequence("Ctrl+Up"), self).activated.connect(lambda: self._adjust_vol(5))
        QShortcut(QKeySequence("Ctrl+Down"), self).activated.connect(lambda: self._adjust_vol(-5))
        QShortcut(QKeySequence.Find, self).activated.connect(
            lambda: (self.search.setFocus(), self.search.selectAll())
        )

        # Native macOS media keys via MPRemoteCommandCenter
        self.media_keys = MacMediaKeys(self)
        self.media_keys.toggle.connect(self.player.toggle_pause)
        self.media_keys.play.connect(self._on_media_play)
        self.media_keys.pause.connect(self._on_media_pause)
        self.media_keys.next_track.connect(self._queue_next)
        self.media_keys.prev_track.connect(self._queue_prev)

    def _on_media_play(self):
        if not self.player.is_playing():
            self.player.toggle_pause()

    def _on_media_pause(self):
        if self.player.is_playing():
            self.player.toggle_pause()

    def _on_space(self):
        if not self.search.hasFocus():
            self.player.toggle_pause()

    def _adjust_vol(self, d):
        self.vol.setValue(max(0, min(100, self.vol.value() + d)))

    # ═══════════════ Search & Filter ═══════════════
    def _on_search_changed(self, text):
        if text != self._last_query:
            if self._filter_timer.isActive():
                self._filter_timer.stop()
            self._filter_timer.start()

    def _apply_filter_debounced(self):
        q = self.search.text().strip().lower()
        if q == self._last_query:
            return
        self._last_query = q
        self._apply_filter()

    def _apply_filter(self):
        q = self._last_query
        self.list.clear()
        self.filtered_indices = []

        # Determine source indices
        if self._active_playlist_slug:
            data = self.playlist_mgr.get(self._active_playlist_slug)
            if data:
                pl_paths = data.get("tracks", [])
                source = []
                for p in pl_paths:
                    for i, t in enumerate(self.tracks):
                        if t.path == p:
                            source.append(i)
                            break
            else:
                source = list(range(len(self.tracks)))
        else:
            source = list(range(len(self.tracks)))

        # Apply search filter
        for i in source:
            t = self.tracks[i]
            if q:
                hay = " ".join([t.title, t.artist, t.album, Path(t.path).name]).lower()
                if q not in hay:
                    continue
            self.filtered_indices.append(i)

        # Apply sort (only when viewing all tracks, not playlist custom order)
        if not self._active_playlist_slug:
            self._sort_indices()

        # Populate list
        for i in self.filtered_indices:
            t = self.tracks[i]
            dur = format_time(t.duration) if t.duration else "?"
            txt = f"{t.title} — {t.artist}  [{t.album}]  ({dur})"
            it = QListWidgetItem(txt)
            if t.art_path and Path(t.art_path).exists():
                it.setIcon(QIcon(t.art_path))
            else:
                it.setIcon(self.style().standardIcon(QStyle.SP_FileIcon))
            it.setData(Qt.UserRole, i)
            self.list.addItem(it)

        self.queue = (
            list(self.filtered_indices) if self.filtered_indices
            else list(range(len(self.tracks)))
        )

    def _sort_indices(self):
        key_name = self.sort_combo.currentText().lower()
        rev = self._sort_reverse

        def sort_key(i):
            t = self.tracks[i]
            if key_name == "name":
                return t.title.lower()
            elif key_name == "artist":
                return t.artist.lower()
            elif key_name == "album":
                return t.album.lower()
            elif key_name == "duration":
                return t.duration or 0.0
            elif key_name == "folder":
                return (str(Path(t.path).parent).lower(), t.title.lower())
            return t.title.lower()

        self.filtered_indices.sort(key=sort_key, reverse=rev)

    def _on_sort_changed(self, _=None):
        self.cfg["sort_key"] = self.sort_combo.currentText().lower()
        save_config(self.cfg)
        self._apply_filter()

    def _toggle_sort_dir(self):
        self._sort_reverse = not self._sort_reverse
        self.sort_btn.setText("▼" if self._sort_reverse else "▲")
        self.cfg["sort_reverse"] = self._sort_reverse
        save_config(self.cfg)
        self._apply_filter()

    # ═══════════════ Folders ═══════════════
    def _add_folder(self):
        d = QFileDialog.getExistingDirectory(
            self, "Select Music Folder", self.cfg.get("last_open_folder", "")
        )
        if not d:
            return
        p = Path(d)
        if not p.exists():
            QMessageBox.warning(self, "Error", "Folder does not exist.")
            return
        dstr = str(p)
        if dstr not in self.cfg["folders"]:
            self.cfg["folders"].append(dstr)
            self.cfg["last_open_folder"] = dstr
            save_config(self.cfg)
            self._scan_folder(p)
            self._apply_filter()
            self.statusBar().showMessage(f"Added: {dstr}")
        else:
            QMessageBox.information(self, "Info", "Folder already in library.")

    def _remove_folder(self):
        if not self.cfg["folders"]:
            QMessageBox.information(self, "Info", "No folders to remove.")
            return
        menu = QMenu(self)
        for f in list(self.cfg["folders"]):
            menu.addAction(QAction(f, self))
        act = menu.exec(self.cursor().pos())
        if act and act.text() in self.cfg["folders"]:
            folder = act.text()
            self.cfg["folders"].remove(folder)
            save_config(self.cfg)
            base = Path(folder)
            self.tracks = [t for t in self.tracks if not is_relative_to(Path(t.path), base)]
            self._apply_filter()
            self.statusBar().showMessage(f"Removed: {folder}")

    def _scan_all_saved_folders(self):
        if not self.cfg["folders"]:
            self.statusBar().showMessage("Tip: Click 'Add Folder' to load your music library.")
            return
        self.statusBar().showMessage("Scanning...")
        self.tracks.clear()
        for f in self.cfg["folders"]:
            try:
                self._scan_folder(Path(f))
            except Exception:
                pass
        self._apply_filter()
        self.statusBar().showMessage(f"Loaded {len(self.tracks)} tracks")

    def _scan_folder(self, folder: Path):
        if not folder.exists():
            return
        count = 0
        for root, _, files in os.walk(folder):
            for name in files:
                if Path(name).suffix.lower() in SUPPORTED_EXTS:
                    p = Path(root) / name
                    try:
                        title, artist, album, duration = extract_metadata(p)
                        self.tracks.append(
                            Track(str(p.resolve()), title, artist, album, duration, None)
                        )
                        count += 1
                    except Exception:
                        pass
        if count:
            self.statusBar().showMessage(f"Added {count} from {folder}")

    # ═══════════════ Playlist Sidebar ═══════════════
    def _refresh_sidebar(self):
        self.sidebar.blockSignals(True)
        self.sidebar.clear()
        # All Tracks entry
        all_item = QListWidgetItem("📚  All Tracks")
        all_item.setData(Qt.UserRole, None)
        self.sidebar.addItem(all_item)
        # Saved playlists
        for slug, name in self.playlist_mgr.list_all():
            it = QListWidgetItem(f"🎵  {name}")
            it.setData(Qt.UserRole, slug)
            self.sidebar.addItem(it)
        self.sidebar.setCurrentRow(0)
        self.sidebar.blockSignals(False)

    def _playlist_selected(self, row):
        if row < 0:
            return
        it = self.sidebar.item(row)
        if not it:
            return
        slug = it.data(Qt.UserRole)
        self._active_playlist_slug = slug
        self.reorder_widget.setVisible(slug is not None)
        self._last_query = ""
        self.search.clear()
        self._apply_filter()

    def _new_playlist(self):
        name, ok = QInputDialog.getText(self, "New Playlist", "Playlist name:")
        if ok and name.strip():
            self.playlist_mgr.create(name.strip())
            self._refresh_sidebar()

    def _import_playlist(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Playlist", "", "Playlists (*.m3u *.m3u8)"
        )
        if path:
            slug = self.playlist_mgr.import_m3u8(path)
            if slug:
                self._refresh_sidebar()
                self.statusBar().showMessage(f"Imported: {Path(path).stem}")
            else:
                QMessageBox.warning(self, "Import Error", "Could not import playlist.")

    def _sidebar_context_menu(self, pos):
        it = self.sidebar.itemAt(pos)
        if not it:
            return
        slug = it.data(Qt.UserRole)
        if slug is None:
            return  # No context menu for "All Tracks"
        menu = QMenu(self)

        act_rename = QAction("Rename...", self)
        act_rename.triggered.connect(lambda: self._rename_playlist(slug))
        menu.addAction(act_rename)

        act_export = QAction("Export as M3U8...", self)
        act_export.triggered.connect(lambda: self._export_playlist(slug))
        menu.addAction(act_export)

        menu.addSeparator()
        act_del = QAction("Delete Playlist", self)
        act_del.triggered.connect(lambda: self._delete_playlist(slug))
        menu.addAction(act_del)

        menu.exec(self.sidebar.mapToGlobal(pos))

    def _rename_playlist(self, slug):
        data = self.playlist_mgr.get(slug)
        if not data:
            return
        name, ok = QInputDialog.getText(
            self, "Rename Playlist", "New name:", text=data.get("name", "")
        )
        if ok and name.strip():
            self.playlist_mgr.rename(slug, name.strip())
            self._refresh_sidebar()

    def _delete_playlist(self, slug):
        r = QMessageBox.question(
            self, "Delete Playlist", "Are you sure?",
            QMessageBox.Yes | QMessageBox.No
        )
        if r == QMessageBox.Yes:
            self.playlist_mgr.delete(slug)
            self._active_playlist_slug = None
            self._refresh_sidebar()
            self._apply_filter()

    def _export_playlist(self, slug):
        data = self.playlist_mgr.get(slug)
        if not data:
            return
        name = data.get("name", slug)
        dest, _ = QFileDialog.getSaveFileName(
            self, "Export Playlist", f"{name}.m3u8", "M3U8 (*.m3u8)"
        )
        if dest:
            info = {}
            for t in self.tracks:
                info[t.path] = {
                    "title": t.title, "artist": t.artist, "duration": t.duration
                }
            self.playlist_mgr.export_m3u8(slug, dest, info)
            self.statusBar().showMessage(f"Exported: {dest}")

    def _pl_move_up(self):
        if not self._active_playlist_slug:
            return
        row = self.list.currentRow()
        if row <= 0:
            return
        self.playlist_mgr.reorder(self._active_playlist_slug, row, row - 1)
        self._apply_filter()
        self.list.setCurrentRow(row - 1)

    def _pl_move_down(self):
        if not self._active_playlist_slug:
            return
        row = self.list.currentRow()
        if row < 0 or row >= self.list.count() - 1:
            return
        self.playlist_mgr.reorder(self._active_playlist_slug, row, row + 1)
        self._apply_filter()
        self.list.setCurrentRow(row + 1)

    def _pl_remove_track(self):
        if not self._active_playlist_slug:
            return
        sel = self.list.selectedItems()
        for it in sel:
            idx = int(it.data(Qt.UserRole))
            t = self.tracks[idx]
            self.playlist_mgr.remove_track(self._active_playlist_slug, t.path)
        self._apply_filter()

    # ═══════════════ Playback & Queue ═══════════════
    def _play_selected_item(self):
        it = self.list.currentItem()
        if not it:
            return
        track_idx = int(it.data(Qt.UserRole))
        if track_idx in self.filtered_indices:
            start = self.filtered_indices.index(track_idx)
            self.queue = self.filtered_indices[start:] + self.filtered_indices[:start]
        else:
            self.queue = list(range(len(self.tracks)))
        self.current_index_in_queue = 0
        self._play_current_in_queue()

    def _play_current_in_queue(self):
        if not self.queue:
            return
        idx = self.queue[self.current_index_in_queue]
        t = self.tracks[idx]
        if not Path(t.path).exists():
            self.statusBar().showMessage("Missing file, skipping...")
            self._queue_next()
            return

        self.player.play_track(t)
        self.lbl_now.setText(f"{t.title} — {t.artist}")

        # Highlight in list
        for row in range(self.list.count()):
            if self.list.item(row).data(Qt.UserRole) == idx:
                self.list.setCurrentRow(row)
                break

        # Fetch art in background if needed
        if not t.art_path:
            def worker():
                art = get_or_fetch_art_for_track(Path(t.path))
                if art:
                    def ui():
                        t.art_path = art
                        for row in range(self.list.count()):
                            it = self.list.item(row)
                            if it and it.data(Qt.UserRole) == idx:
                                it.setIcon(QIcon(art))
                                break
                        self._set_art_pixmap(art)
                    QTimer.singleShot(0, ui)
            threading.Thread(target=worker, daemon=True).start()
        else:
            self._set_art_pixmap(t.art_path)

        self._notify_now_playing()

    def _queue_next(self):
        if not self.queue:
            return
        self.current_index_in_queue = (self.current_index_in_queue + 1) % len(self.queue)
        self._play_current_in_queue()

    def _queue_prev(self):
        if not self.queue:
            return
        self.current_index_in_queue = (self.current_index_in_queue - 1) % len(self.queue)
        self._play_current_in_queue()

    def _on_track_ended(self):
        self._queue_next()

    # ═══════════════ Art display ═══════════════
    def _set_art_pixmap(self, path):
        if path and Path(path).exists():
            px = QPixmap(path)
            self.art_label.setPixmap(
                px.scaled(130, 130, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )
        else:
            self.art_label.setPixmap(QPixmap())
            self.art_label.setText("No Art")

    def _art_clicked(self, event):
        cur = self.player.current()
        if cur and cur.art_path and Path(cur.art_path).exists():
            dlg = ArtPreviewDialog(cur.art_path, cur.title, self)
            dlg.exec()

    # ═══════════════ Slider ═══════════════
    def _on_slider_release(self):
        frac = self.slider.value() / 1000.0
        self.player.seek_fraction(frac)
        QTimer.singleShot(200, lambda: setattr(self, "_user_seeking", False))

    def _on_slider_moved(self, v):
        total = self._dur()
        self.lbl_time_cur.setText(format_time((v / 1000.0) * total if total > 0 else 0))

    def _dur(self) -> float:
        cur = self.player.current()
        if cur and cur.duration and cur.duration > 0:
            return cur.duration
        if self.player.qt_player:
            d = self.player.qt_player.duration()
            if d > 0:
                return d / 1000.0
        return 0.0

    # ═══════════════ Player signals ═══════════════
    def _on_position(self, secs):
        total = self._dur()
        if total <= 0:
            self.slider.setValue(0)
            self.lbl_time_cur.setText("0:00")
            return
        if not self._user_seeking:
            self.slider.setValue(int(max(0.0, min(1.0, secs / total)) * 1000))
            self.lbl_time_cur.setText(format_time(secs))
        self.lbl_time_tot.setText(format_time(total))

    def _on_state(self, st):
        self.btn_play.setText("⏸" if st == "playing" else "⏯")
        cur = self.player.current()
        if cur:
            MacMediaKeys.set_now_playing(cur.title, cur.artist, st == "playing")
        else:
            MacMediaKeys.set_now_playing("", "", st == "playing")

    def _on_track_changed(self, t):
        self.lbl_now.setText(f"{t.title} — {t.artist}")
        self.lbl_time_tot.setText(format_time(t.duration or 0))
        self.lbl_time_cur.setText("0:00")
        self.slider.setValue(0)
        if t.art_path:
            self._set_art_pixmap(t.art_path)
        MacMediaKeys.set_now_playing(t.title, t.artist, self.player.is_playing())

    def _on_volume(self, v):
        self.player.set_volume(v)
        self.cfg["volume"] = v
        save_config(self.cfg)

    # ═══════════════ Context Menu (Library) ═══════════════
    def _library_context_menu(self, pos):
        menu = QMenu(self.list)
        it = self.list.itemAt(pos)

        if it:
            idx = int(it.data(Qt.UserRole))
            t = self.tracks[idx]

            # Art actions
            act_view = QAction("View Cover Art...", self)
            act_view.triggered.connect(lambda: self._view_art(idx))
            menu.addAction(act_view)

            act_set = QAction("Set Cover Art...", self)
            act_set.triggered.connect(lambda: self._set_art_for_track(idx))
            menu.addAction(act_set)

            act_rm_art = QAction("Remove Cover Art", self)
            act_rm_art.triggered.connect(lambda: self._remove_art(idx))
            menu.addAction(act_rm_art)

            menu.addSeparator()

            # Set art for selected tracks
            if len(self.list.selectedItems()) > 1:
                act_set_sel = QAction("Set Art for All Selected...", self)
                act_set_sel.triggered.connect(self._set_art_selected)
                menu.addAction(act_set_sel)

            # Set art for folder
            folder = str(Path(t.path).parent)
            act_set_folder = QAction("Set Art for All in Folder...", self)
            act_set_folder.triggered.connect(lambda _, bf=folder: self._set_art_folder(bf))
            menu.addAction(act_set_folder)

            menu.addSeparator()

        # Add to playlist submenu
        playlists = self.playlist_mgr.list_all()
        if playlists:
            sub = QMenu("Add to Playlist", self)
            for slug, name in playlists:
                act = QAction(name, self)
                act.triggered.connect(lambda _, s=slug: self._add_selected_to_playlist(s))
                sub.addAction(act)
            menu.addMenu(sub)

        menu.exec(self.list.mapToGlobal(pos))

    def _add_selected_to_playlist(self, slug):
        sel = self.list.selectedItems()
        paths = []
        for it in sel:
            idx = int(it.data(Qt.UserRole))
            paths.append(self.tracks[idx].path)
        if paths:
            self.playlist_mgr.add_tracks(slug, paths)
            self.statusBar().showMessage(f"Added {len(paths)} track(s) to playlist")

    # ═══════════════ Art Actions ═══════════════
    def _view_art(self, idx):
        t = self.tracks[idx]
        art = t.art_path
        if not art or not Path(art).exists():
            art = get_or_fetch_art_for_track(Path(t.path))
            if art:
                t.art_path = art
        if art and Path(art).exists():
            dlg = ArtPreviewDialog(art, t.title, self)
            dlg.exec()
        else:
            QMessageBox.information(self, "No Art", "No cover art available for this track.")

    def _set_art_for_track(self, idx):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose Cover Art", "", "Images (*.png *.jpg *.jpeg)"
        )
        if not path:
            return
        t = self.tracks[idx]
        try:
            raw = Path(path).read_bytes()
            art_bytes = prepare_art_for_embed(raw)

            # Embed into file
            ext = Path(t.path).suffix.lower()
            if ext in (".mp3", ".flac", ".m4a", ".aac", ".alac"):
                r = QMessageBox.question(
                    self, "Embed Art",
                    f"Embed this image into '{Path(t.path).name}'?\n\n"
                    "This modifies the music file.",
                    QMessageBox.Yes | QMessageBox.No
                )
                if r == QMessageBox.Yes:
                    if embed_art_in_file(Path(t.path), art_bytes):
                        self.statusBar().showMessage("Art embedded successfully")
                    else:
                        self.statusBar().showMessage("Failed to embed (cached only)")

            # Cache thumbnail
            key = file_hash(Path(t.path))
            thumb = ensure_thumb(art_bytes, key)
            if thumb:
                t.art_path = thumb
                self._set_art_pixmap(thumb)
                for row in range(self.list.count()):
                    it = self.list.item(row)
                    if it and it.data(Qt.UserRole) == idx:
                        it.setIcon(QIcon(thumb))
                        break
        except Exception as e:
            QMessageBox.critical(self, "Error", str(e))

    def _remove_art(self, idx):
        t = self.tracks[idx]
        r = QMessageBox.question(
            self, "Remove Art",
            f"Remove embedded art from '{Path(t.path).name}'?",
            QMessageBox.Yes | QMessageBox.No
        )
        if r != QMessageBox.Yes:
            return
        remove_art_from_file(Path(t.path))
        key = file_hash(Path(t.path))
        cached = ART_DIR / f"{key}.jpg"
        if cached.exists():
            try:
                cached.unlink()
            except Exception:
                pass
        t.art_path = None
        self._apply_filter()
        self._set_art_pixmap(None)
        self.statusBar().showMessage("Art removed")

    def _set_art_selected(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose Cover Art", "", "Images (*.png *.jpg *.jpeg)"
        )
        if not path:
            return
        raw = Path(path).read_bytes()
        art_bytes = prepare_art_for_embed(raw)
        bk = "bulk_" + hashlib.sha1(art_bytes).hexdigest()
        thumb = ensure_thumb(art_bytes, bk)
        if not thumb:
            QMessageBox.warning(self, "Error", "Failed to process image.")
            return
        count = 0
        for it in self.list.selectedItems():
            idx = int(it.data(Qt.UserRole))
            self.tracks[idx].art_path = thumb
            count += 1
        self._apply_filter()
        QMessageBox.information(self, "Done", f"Applied art to {count} track(s).")

    def _set_art_folder(self, folder):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose Cover Art", "", "Images (*.png *.jpg *.jpeg)"
        )
        if not path:
            return
        raw = Path(path).read_bytes()
        art_bytes = prepare_art_for_embed(raw)
        fk = "folder_" + hashlib.sha1(
            (folder + str(len(art_bytes))).encode("utf-8")
        ).hexdigest()
        thumb = ensure_thumb(art_bytes, fk)
        if not thumb:
            QMessageBox.warning(self, "Error", "Failed to process image.")
            return
        base = Path(folder)
        count = 0
        for t in self.tracks:
            if is_relative_to(Path(t.path), base):
                t.art_path = thumb
                count += 1
        self._apply_filter()
        QMessageBox.information(self, "Done", f"Applied art to {count} track(s) in folder.")

    # ═══════════════ Visualizer & Widget toggles ═══════════════

    def _notify_now_playing(self):
        cur = self.player.current()
        if not cur:
            return
        title = (cur.title or Path(cur.path).name).replace('"', '\\"')
        artist = (cur.artist or "").replace('"', '\\"')
        if IS_MAC:
            script = f'display notification "{artist}" with title "Now Playing" subtitle "{title}"'
            threading.Thread(
                target=lambda: subprocess.run(
                    ["osascript", "-e", script],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                ),
                daemon=True
            ).start()

    # ═══════════════ Tray ═══════════════
    def _init_tray(self):
        try:
            self.tray = QSystemTrayIcon(self.windowIcon(), self)
            menu = QMenu()
            menu.addAction(QAction("Show", self, triggered=self.showNormal))
            menu.addAction(QAction("Play/Pause", self, triggered=self.player.toggle_pause))
            menu.addAction(QAction("Next", self, triggered=self._queue_next))
            menu.addAction(QAction("Previous", self, triggered=self._queue_prev))
            menu.addSeparator()
            menu.addSeparator()
            menu.addAction(QAction("Quit", self, triggered=QApplication.instance().quit))
            self.tray.setContextMenu(menu)
            self.tray.show()
        except Exception:
            self.tray = None

    # ═══════════════ Close ═══════════════
    def closeEvent(self, e):
        if getattr(self, "tray", None) and self.tray.isVisible():
            self.hide()
            e.ignore()
            return
        e.accept()


# ╔══════════════════════════════════════════════════════════════════════╗
# ║                           ENTRY POINT                              ║
# ╚══════════════════════════════════════════════════════════════════════╝

def main():
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")
    app = QApplication(sys.argv)
    app.setApplicationName("Nyunavadah")
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
