#!/usr/bin/env python3
"""
Nyūnavādaḥ - Minimal Offline Windows Music Player
- Bottom playback panel (title/artist, slider with times, controls left-aligned)
- Auto-play next track and loop back to start (robust: event + polling fallback)
- Debounced instant search (300ms), on-demand art fetching, blurred-folder fallback
- Windows media keys: Play/Pause, Next, Previous (no volume via media keys)
- Single-file runnable script
"""

import os
import sys
import json
import hashlib
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

IS_WINDOWS = sys.platform.startswith("win")

# Qt
from PySide6.QtCore import Qt, QTimer, QSize, QStandardPaths, Signal, QObject
from PySide6.QtGui import QIcon, QPixmap, QAction
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QListWidget,
    QListWidgetItem, QFileDialog, QPushButton, QLineEdit, QLabel, QSlider,
    QMessageBox, QMenu, QStyle, QSystemTrayIcon, QAbstractItemView
)

# VLC for playback
try:
    import vlc
except Exception:
    vlc = None

# metadata & images
try:
    from mutagen import File as MutagenFile
    from mutagen.id3 import ID3, ID3NoHeaderError
except Exception:
    MutagenFile = None
    ID3 = None
    ID3NoHeaderError = Exception

try:
    from PIL import Image, ImageFilter, ImageDraw
except Exception:
    Image = None
    ImageFilter = None
    ImageDraw = None

# MusicBrainz + requests (optional)
try:
    import musicbrainzngs
    import requests
    musicbrainzngs.set_useragent("Nyūnavādaḥ", "1.0", "https://example.local")
    MB_AVAILABLE = True
except Exception:
    musicbrainzngs = None
    requests = None
    MB_AVAILABLE = False

# win10toast optional notifications (Windows)
TOAST_AVAILABLE = False
if IS_WINDOWS:
    try:
        from win10toast import ToastNotifier
        _toaster = ToastNotifier()
        TOAST_AVAILABLE = True
    except Exception:
        TOAST_AVAILABLE = False

# ---------------- Utilities ----------------
def format_time(seconds: float) -> str:
    if seconds is None or seconds < 0:
        return "0:00"
    t = int(round(seconds))
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02}:{s:02}"
    return f"{m}:{s:02}"

def app_data_dir() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.AppDataLocation)
    p = Path(base) if base else Path.home() / ".Nyunavadah"
    p.mkdir(parents=True, exist_ok=True)
    (p / "art_cache").mkdir(exist_ok=True)
    return p

APPDIR = app_data_dir()
CFG = APPDIR / "config.json"
ART_DIR = APPDIR / "art_cache"
FETCH_FAILS = APPDIR / "fetch_fails.json"

def default_config() -> dict:
    return {"folders": [], "volume": 80, "last_open_folder": ""}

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
        ch = child.resolve()
        ba = base.resolve()
        meth = getattr(ch, "is_relative_to", None)
        if callable(meth):
            return ch.is_relative_to(ba)
        try:
            ch.relative_to(ba); return True
        except Exception:
            return False
    except Exception:
        return str(child).startswith(str(base))

@dataclass
class Track:
    path: str
    title: str
    artist: str
    album: str
    duration: float
    art_path: Optional[str]

SUPPORTED_EXTS = {".mp3", ".flac", ".wav", ".ogg", ".m4a", ".wma", ".aac"}

# --------------- Metadata & Art ---------------
def extract_metadata(p: Path) -> Tuple[str, str, str, float]:
    title = p.stem
    artist = "Unknown Artist"
    album = "Unknown Album"
    duration = 0.0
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
    if ID3 is None:
        return None
    try:
        id3 = ID3(str(p))
        for key in id3.keys():
            if key.startswith("APIC"):
                apic = id3.get(key)
                if getattr(apic, "data", None):
                    return apic.data
    except ID3NoHeaderError:
        return None
    except Exception:
        return None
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

def ensure_thumb(art_bytes: bytes, key: str, size=(256,256)) -> Optional[str]:
    if Image is None:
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

def fetch_cover_from_musicbrainz_once(title: str, artist: str, album: str, timeout=5) -> Optional[bytes]:
    if not MB_AVAILABLE or requests is None:
        return None
    try:
        query_parts = []
        if album: query_parts.append(f'release:"{album}"')
        if artist: query_parts.append(f'artist:"{artist}"')
        query = " AND ".join(query_parts)
        if not query and title:
            query = f'recording:"{title}"'
        if query:
            try:
                res = musicbrainzngs.search_releases(query, limit=3)
                releases = res.get("release-list", []) or []
                for rel in releases:
                    mbid = rel.get("id")
                    if not mbid:
                        continue
                    caa_url = f"https://coverartarchive.org/release/{mbid}/front-250"
                    try:
                        r = requests.get(caa_url, timeout=timeout)
                        if r.status_code == 200 and r.content:
                            return r.content
                    except Exception:
                        continue
            except Exception:
                pass
        if title:
            try:
                r2 = musicbrainzngs.search_recordings(recording=title, limit=3)
                recs = r2.get("recording-list", []) or []
                for rec in recs:
                    rels = rec.get("release-list", []) or []
                    for rel in rels:
                        mbid = rel.get("id")
                        if not mbid:
                            continue
                        caa_url = f"https://coverartarchive.org/release/{mbid}/front-250"
                        try:
                            r = requests.get(caa_url, timeout=timeout)
                            if r.status_code == 200 and r.content:
                                return r.content
                        except Exception:
                            continue
            except Exception:
                pass
    except Exception:
        pass
    return None

def generate_blurred_folder_art(folder: Path, key: str, size=(512,512), blur_radius=12) -> Optional[str]:
    if Image is None:
        return None
    for name in ("cover.jpg", "folder.jpg", "front.jpg", "cover.png", "folder.png", "front.png"):
        cand = folder / name
        if cand.exists():
            try:
                b = cand.read_bytes()
                thumb = ensure_thumb(b, key, size=size)
                if thumb:
                    try:
                        im = Image.open(thumb)
                        im = im.filter(ImageFilter.GaussianBlur(radius=blur_radius))
                        im.save(thumb, format="JPEG", quality=80)
                        return str(thumb)
                    except Exception:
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
            t = i / (w - 1)
            r = int(c1[0] * (1 - t) + c2[0] * t)
            g = int(c1[1] * (1 - t) + c2[1] * t)
            b = int(c1[2] * (1 - t) + c2[2] * t)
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
    try:
        emb = try_embedded_art_bytes(track_path)
        if emb:
            thumb = ensure_thumb(emb, track_hash)
            if thumb:
                return thumb
    except Exception:
        pass
    try:
        fb = try_folder_art_bytes(track_path)
        if fb:
            thumb = ensure_thumb(fb, track_hash)
            if thumb:
                return thumb
    except Exception:
        pass
    if FAIL_CACHE.get(track_hash, {}).get("failed"):
        folder = track_path.parent
        key = "folder_blur_" + hashlib.sha1(str(folder).encode("utf-8")).hexdigest()
        fpri = ART_DIR / f"{key}.jpg"
        if fpri.exists():
            return str(fpri)
        return generate_blurred_folder_art(folder, key)
    try:
        title, artist, album, _ = extract_metadata(track_path)
        imgbytes = fetch_cover_from_musicbrainz_once(title, artist, album, timeout=5)
        if imgbytes:
            thumb = ensure_thumb(imgbytes, track_hash)
            if thumb:
                return thumb
    except Exception:
        pass
    FAIL_CACHE[track_hash] = {"failed": True, "timestamp": time.time()}
    save_fail_cache(FAIL_CACHE)
    folder = track_path.parent
    key = "folder_blur_" + hashlib.sha1(str(folder).encode("utf-8")).hexdigest()
    fpri = ART_DIR / f"{key}.jpg"
    if fpri.exists():
        return str(fpri)
    return generate_blurred_folder_art(folder, key)

# ---------------- Player ----------------
class Player(QObject):
    position_changed = Signal(float)
    state_changed = Signal(str)
    track_changed = Signal(object)

    def __init__(self):
        super().__init__()
        if vlc:
            try:
                self.instance = vlc.Instance("--no-video", "--quiet")
                self.vlc_player = self.instance.media_player_new()
            except Exception:
                self.instance = None; self.vlc_player = None
        else:
            self.instance = None; self.vlc_player = None
        self._volume = 80
        if self.vlc_player:
            try:
                self.vlc_player.audio_set_volume(self._volume)
            except Exception:
                pass
        self._current: Optional[Track] = None

        self._timer = QTimer()
        self._timer.setInterval(400)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

        self._on_ended_callback = None
        # attempt to attach event manager; if unsuccessful we'll still have poll fallback
        try:
            if self.vlc_player:
                ev = self.vlc_player.event_manager()
                ev.event_attach(vlc.EventType.MediaPlayerEndReached, self._on_end)
                # store for debug (not used directly)
                self._evmgr = ev
        except Exception:
            self._evmgr = None

    def set_on_ended(self, cb):
        self._on_ended_callback = cb

    def _on_end(self, evt=None):
        # called by VLC event manager thread — marshal to Qt main thread
        # debug:
        # print("[Nyūnavādaḥ] VLC event: MediaPlayerEndReached")
        if self._on_ended_callback:
            try:
                QTimer.singleShot(0, self._on_ended_callback)
            except Exception:
                try:
                    self._on_ended_callback()
                except Exception:
                    pass

    def set_volume(self, v: int):
        self._volume = max(0, min(100, int(v)))
        if self.vlc_player:
            try:
                self.vlc_player.audio_set_volume(self._volume)
            except Exception:
                pass

    def play_track(self, t: Track):
        if not self.vlc_player:
            QMessageBox.warning(None, "Playback Error", "python-vlc not available.")
            return
        try:
            media = self.instance.media_new(str(t.path))
            self.vlc_player.set_media(media)
            self.vlc_player.play()
            self._current = t
            self.state_changed.emit("playing")
            self.track_changed.emit(t)
        except Exception:
            QMessageBox.warning(None, "Playback Error", f"Could not play: {t.path}")

    def toggle_pause(self):
        if not self.vlc_player:
            return
        try:
            if self.vlc_player.is_playing():
                self.vlc_player.pause(); self.state_changed.emit("paused")
            else:
                self.vlc_player.play(); self.state_changed.emit("playing")
        except Exception:
            pass

    def stop(self):
        if not self.vlc_player:
            return
        try:
            self.vlc_player.stop(); self.state_changed.emit("stopped")
        except Exception:
            pass

    def seek_fraction(self, f: float):
        if not self.vlc_player:
            return
        try:
            length_ms = self.vlc_player.get_length()
            if length_ms and length_ms > 0:
                self.vlc_player.set_time(int(length_ms * f))
        except Exception:
            pass

    def _poll(self):
        # Poll position & detect "ended" as a fallback
        if not self.vlc_player:
            return
        try:
            ms = self.vlc_player.get_time()
            if ms is not None and ms >= 0:
                self.position_changed.emit(ms / 1000.0)
            length_ms = self.vlc_player.get_length()
            # update duration if needed
            if self._current and (not self._current.duration or self._current.duration < 1.0) and length_ms and length_ms > 1000:
                self._current.duration = length_ms / 1000.0
                self.track_changed.emit(self._current)
            # fallback: detect Ended state (sometimes event not fired)
            if self.vlc_player.get_state() == vlc.State.Ended:
                # debug:
                # print("[Nyūnavādaḥ] Detected vlc.State.Ended via poll")
                self._on_end()
        except Exception:
            pass

    def current(self) -> Optional[Track]:
        return self._current

# ------------- Windows Media Keys (Play/Pause, Next, Prev) -------------
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    WM_HOTKEY = 0x0312

    class WinMediaKeyListener:
        def __init__(self, callbacks: dict):
            self.callbacks = callbacks
            self.running = False
            self.thread = None
            self.registered_ids = []
            self.VK_PLAY_PAUSE = 0xB3
            self.VK_NEXT = 0xB0
            self.VK_PREV = 0xB1

        def start(self):
            if self.running:
                return
            self.running = True
            self.thread = threading.Thread(target=self._message_loop, daemon=True)
            self.thread.start()

        def stop(self):
            self.running = False
            for id_ in list(self.registered_ids):
                try:
                    user32.UnregisterHotKey(None, id_)
                except Exception:
                    pass

        def _register_hotkey(self, id_, vk):
            try:
                res = user32.RegisterHotKey(None, id_, 0, vk)
                if res:
                    self.registered_ids.append(id_)
                    return True
                return False
            except Exception:
                return False

        def _message_loop(self):
            self._register_hotkey(1, self.VK_PLAY_PAUSE)
            self._register_hotkey(2, self.VK_NEXT)
            self._register_hotkey(3, self.VK_PREV)
            msg = wintypes.MSG()
            while self.running:
                has_msg = user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1)
                if has_msg:
                    if msg.message == WM_HOTKEY:
                        id_ = int(msg.wParam)
                        cb = self.callbacks.get(id_)
                        if cb:
                            try:
                                QTimer.singleShot(0, cb)
                            except Exception:
                                try:
                                    cb()
                                except Exception:
                                    pass
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    time.sleep(0.02)
            for id_ in list(self.registered_ids):
                try:
                    user32.UnregisterHotKey(None, id_)
                except Exception:
                    pass
            self.registered_ids.clear()
else:
    WinMediaKeyListener = None

# ---------------- Main Window ----------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        # Use the requested app name Nyūnavādaḥ
        app_name = "Nyūnavādaḥ"
        self.setWindowTitle(app_name)
        self.setMinimumSize(980, 600)
        self.setWindowIcon(self.style().standardIcon(QStyle.SP_MediaPlay))
        QApplication.instance().setApplicationName(app_name)

        self.cfg = load_config()
        self.tracks: List[Track] = []
        self.filtered_indices: List[int] = []
        self.queue: List[int] = []
        self.current_index_in_queue: int = -1

        self.player = Player()
        # Set the callback to handle end-of-track
        self.player.set_on_ended(self._on_track_ended)

        # Top: search + add/remove folder
        self.search = QLineEdit(); self.search.setPlaceholderText("Search title / artist / album / filename…")
        self._last_query = ""
        self._filter_timer = QTimer(singleShot=True); self._filter_timer.setInterval(300)
        self._filter_timer.timeout.connect(self._apply_filter_debounced)
        self.search.textChanged.connect(self._on_search_text_changed)

        self.btn_add_folder = QPushButton("Add Folder"); self.btn_add_folder.clicked.connect(self._add_folder)
        self.btn_remove_folder = QPushButton("Remove Folder"); self.btn_remove_folder.clicked.connect(self._remove_folder)

        top_row = QHBoxLayout()
        top_row.addWidget(self.search, 2)
        top_row.addWidget(self.btn_add_folder)
        top_row.addWidget(self.btn_remove_folder)
        top_widget = QWidget(); top_widget.setLayout(top_row)

        # Middle: library list
        self.list = QListWidget()
        self.list.setIconSize(QSize(56, 56))
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.itemDoubleClicked.connect(self._play_selected_item)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._library_context_menu)

        # Bottom playback panel
        self.lbl_now = QLabel("—"); self.lbl_now.setStyleSheet("font-weight:600; font-size:15px;")
        self.lbl_time_current = QLabel("0:00"); self.lbl_time_total = QLabel("0:00")
        self.slider = QSlider(Qt.Horizontal); self.slider.setRange(0, 1000)
        self._user_seeking = False
        self.slider.sliderPressed.connect(self._on_slider_pressed)
        self.slider.sliderReleased.connect(self._on_slider_released)
        self.slider.sliderMoved.connect(self._on_slider_moved)

        time_row = QHBoxLayout()
        time_row.addWidget(self.lbl_time_current)
        time_row.addWidget(self.slider, 1)
        time_row.addWidget(self.lbl_time_total)

        # Controls left aligned
        self.btn_prev = QPushButton("⏮"); self.btn_prev.clicked.connect(self._queue_prev)
        self.btn_play = QPushButton("⏯"); self.btn_play.clicked.connect(self.player.toggle_pause)
        self.btn_next = QPushButton("⏭"); self.btn_next.clicked.connect(self._queue_next)
        self.btn_stop = QPushButton("⏹"); self.btn_stop.clicked.connect(self.player.stop)
        self.vol = QSlider(Qt.Horizontal); self.vol.setRange(0, 100)
        self.vol.setValue(int(self.cfg.get("volume", 80))); self.vol.valueChanged.connect(self._on_volume)

        controls_row = QHBoxLayout()
        controls_row.addWidget(self.btn_prev)
        controls_row.addWidget(self.btn_play)
        controls_row.addWidget(self.btn_next)
        controls_row.addWidget(self.btn_stop)
        controls_row.addSpacing(12)
        controls_row.addWidget(QLabel("Vol"))
        controls_row.addWidget(self.vol)
        controls_row.addStretch()

        bottom_v = QVBoxLayout()
        bottom_v.addWidget(self.lbl_now)
        bottom_v.addLayout(time_row)
        bottom_v.addLayout(controls_row)
        bottom_widget = QWidget(); bottom_widget.setLayout(bottom_v)
        bottom_widget.setMaximumHeight(180)

        # Main vertical layout
        root_v = QVBoxLayout()
        root_v.addWidget(top_widget)
        root_v.addWidget(self.list, 1)
        root_v.addWidget(bottom_widget)
        central = QWidget(); central.setLayout(root_v); self.setCentralWidget(central)

        self.statusBar().showMessage("Ready")
        self._apply_dark_theme()

        # Connect player signals
        self.player.position_changed.connect(self._on_position)
        self.player.state_changed.connect(self._on_state)
        self.player.track_changed.connect(self._on_track_changed)

        # Scan saved folders on startup
        self._scan_all_saved_folders()

        # Tray
        self._init_tray()

        # Windows media keys (play/pause, next, prev)
        self._media_listener = None
        if IS_WINDOWS and WinMediaKeyListener:
            callbacks = {1: self._media_play_pause, 2: self._media_next, 3: self._media_prev}
            self._media_listener = WinMediaKeyListener(callbacks)
            self._media_listener.start()

    # --------------- UI helpers ---------------
    def _apply_dark_theme(self):
        self.setStyleSheet("""
            QMainWindow { background: #0f1113; }
            QWidget { color: #EAECEF; font-size: 13px; }
            QLineEdit { background: #1b1e22; border: 1px solid #2b2f35; border-radius: 6px; padding: 6px; }
            QPushButton { background: #232629; border: 1px solid #2e3338; border-radius: 6px; padding: 6px 10px; }
            QListWidget { background: #0f1113; border: 1px solid #1e2226; border-radius: 6px; }
            QSlider::groove:horizontal { height: 6px; background: #2b2f35; border-radius: 3px; }
            QSlider::handle:horizontal { width: 14px; border-radius: 7px; background: #5B9BFF; margin: -5px 0; }
        """)

    # --------------- Search debounce ---------------
    def _on_search_text_changed(self, text: str):
        if text == self._last_query:
            return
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
        for i, t in enumerate(self.tracks):
            if q:
                hay = " ".join([t.title, t.artist, t.album, Path(t.path).name]).lower()
                if q not in hay:
                    continue
            self.filtered_indices.append(i)
            txt = f"{t.title} — {t.artist}  [{t.album}]"
            it = QListWidgetItem(txt)
            if t.art_path and Path(t.art_path).exists():
                it.setIcon(QIcon(t.art_path))
            else:
                it.setIcon(self.style().standardIcon(QStyle.SP_FileIcon))
            it.setData(Qt.UserRole, i)
            self.list.addItem(it)
        self.queue = list(self.filtered_indices) if self.filtered_indices else list(range(len(self.tracks)))

    # --------------- Folders & scanning ---------------
    def _add_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Select Music Folder", self.cfg.get("last_open_folder", ""))
        if not d:
            return
        p = Path(d)
        if not p.exists():
            QMessageBox.warning(self, "Folder Error", "Selected folder does not exist."); return
        dstr = str(p)
        if dstr not in self.cfg["folders"]:
            self.cfg["folders"].append(dstr); self.cfg["last_open_folder"] = dstr; save_config(self.cfg)
            self.statusBar().showMessage(f"Added folder: {dstr}")
            self._scan_folder(p); self._apply_filter()
        else:
            QMessageBox.information(self, "Already added", "This folder is already in your library.")

    def _remove_folder(self):
        if not self.cfg["folders"]:
            QMessageBox.information(self, "No folders", "No saved folders to remove."); return
        menu = QMenu(self)
        for f in list(self.cfg["folders"]):
            menu.addAction(QAction(f, self))
        act = menu.exec(self.cursor().pos())
        if act and act.text() in self.cfg["folders"]:
            folder = act.text(); self.cfg["folders"].remove(folder); save_config(self.cfg)
            base = Path(folder)
            self.tracks = [t for t in self.tracks if not is_relative_to(Path(t.path), base)]
            self._apply_filter(); self.statusBar().showMessage(f"Removed folder: {folder}")

    def _scan_all_saved_folders(self):
        if not self.cfg["folders"]:
            self.statusBar().showMessage("Tip: Add music folders to build the library."); return
        self.statusBar().showMessage("Scanning saved folders…")
        self.tracks.clear()
        for f in self.cfg["folders"]:
            try:
                self._scan_folder(Path(f))
            except Exception:
                pass
        self._apply_filter(); self.statusBar().showMessage(f"Loaded {len(self.tracks)} tracks")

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
                        self.tracks.append(Track(path=str(p.resolve()), title=title, artist=artist, album=album, duration=duration, art_path=None))
                        count += 1
                    except Exception:
                        pass
        if count:
            self.statusBar().showMessage(f"Added {count} from {folder}")

    # --------------- Playback & queue ---------------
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
            try:
                start = self.queue.index(track_idx)
                self.queue = self.queue[start:] + self.queue[:start]
            except Exception:
                pass
        self.current_index_in_queue = 0
        self._play_current_in_queue()

    def _play_current_in_queue(self):
        if not self.queue:
            return
        idx = self.queue[self.current_index_in_queue]
        t = self.tracks[idx]
        if not Path(t.path).exists():
            self.statusBar().showMessage("Missing file, skipping…")
            self._queue_next()
            return
        print(f"[Nyūnavādaḥ] Playing: {t.path}")
        self.player.play_track(t)
        self.lbl_now.setText(f"{t.title} — {t.artist}")
        for row in range(self.list.count()):
            it = self.list.item(row)
            if it.data(Qt.UserRole) == idx:
                self.list.setCurrentRow(row)
                break
        if not t.art_path:
            def worker():
                art = get_or_fetch_art_for_track(Path(t.path))
                if art:
                    def ui_upd():
                        try:
                            t.art_path = art
                            for row in range(self.list.count()):
                                it = self.list.item(row)
                                if it.data(Qt.UserRole) == idx:
                                    it.setIcon(QIcon(art)); break
                            # label already set; no big cover to show in this layout
                        except Exception:
                            pass
                    QTimer.singleShot(0, ui_upd)
            threading.Thread(target=worker, daemon=True).start()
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
        # Called when track ends (via event or poll fallback)
        print("[Nyūnavādaḥ] Track ended -> advancing to next (looping)")
        self._queue_next()

    # --------------- Slider handlers ---------------
    def _on_slider_pressed(self):
        self._user_seeking = True

    def _on_slider_released(self):
        frac = self.slider.value() / 1000.0
        self.player.seek_fraction(frac)
        QTimer.singleShot(200, lambda: setattr(self, "_user_seeking", False))

    def _on_slider_moved(self, pos_value: int):
        total = self._current_track_duration()
        secs = (pos_value / 1000.0) * total if total > 0 else 0.0
        self.lbl_time_current.setText(format_time(secs))

    def _current_track_duration(self) -> float:
        cur = self.player.current()
        if cur and (cur.duration or 0.0) > 0.0:
            return cur.duration
        try:
            if self.player.vlc_player:
                lm = self.player.vlc_player.get_length()
                if lm and lm > 0:
                    return lm / 1000.0
        except Exception:
            pass
        return 0.0

    # --------------- Player signal handlers ---------------
    def _on_position(self, secs: float):
        total = self._current_track_duration()
        if total <= 0:
            self.slider.setValue(0)
            self.lbl_time_current.setText("0:00")
            self.lbl_time_total.setText("0:00")
            return
        if not self._user_seeking:
            frac = max(0.0, min(1.0, secs / total))
            self.slider.setValue(int(frac * 1000))
            self.lbl_time_current.setText(format_time(secs))
        self.lbl_time_total.setText(format_time(total))

    def _on_state(self, st: str):
        self.btn_play.setText("⏸" if st == "playing" else "⏯")

    def _on_track_changed(self, t: Track):
        self.lbl_now.setText(f"{t.title} — {t.artist}")
        total = t.duration or 0.0
        if total <= 0 and self.player.vlc_player:
            try:
                lm = self.player.vlc_player.get_length()
                if lm and lm > 0:
                    total = lm / 1000.0; t.duration = total
            except Exception:
                pass
        self.lbl_time_total.setText(format_time(total))
        self.lbl_time_current.setText("0:00")
        self.slider.setValue(0)

    # --------------- Volume (UI only) ---------------
    def _on_volume(self, v: int):
        self.player.set_volume(v)
        self.cfg["volume"] = int(v); save_config(self.cfg)

    # --------------- Context menu: custom art ---------------
    def _library_context_menu(self, pos):
        menu = QMenu(self.list)
        act_set_art_tracks = QAction("Set Custom Art for Selected Track(s)…", self.list)
        act_set_art_tracks.triggered.connect(self._set_art_for_selected_tracks)
        menu.addAction(act_set_art_tracks)
        it = self.list.itemAt(pos)
        if it:
            idx = int(it.data(Qt.UserRole))
            base_folder = str(Path(self.tracks[idx].path).parent)
            act_set_art_folder = QAction("Set Custom Art for All in Folder…", self.list)
            act_set_art_folder.triggered.connect(lambda _, bf=base_folder: self._set_art_for_folder(bf))
            menu.addAction(act_set_art_folder)
        menu.exec(self.list.mapToGlobal(pos))

    def _choose_image(self) -> Optional[str]:
        path, _ = QFileDialog.getOpenFileName(self, "Choose image", "", "Images (*.png *.jpg *.jpeg)")
        return path or None

    def _set_art_for_selected_tracks(self):
        img = self._choose_image()
        if not img: return
        try:
            b = Path(img).read_bytes(); key = "bulk_" + hashlib.sha1(b).hexdigest(); thumb = ensure_thumb(b, key)
            if not thumb:
                QMessageBox.warning(self, "Art Error", "Failed to process image."); return
            sel = self.list.selectedItems(); count = 0
            for it in sel:
                idx = int(it.data(Qt.UserRole)); self.tracks[idx].art_path = thumb; count += 1
            self._apply_filter(); QMessageBox.information(self, "Custom Art", f"Applied custom art to {count} track(s).")
        except Exception as e:
            QMessageBox.critical(self, "Art Error", str(e))

    def _set_art_for_folder(self, folder: str):
        img = self._choose_image()
        if not img: return
        try:
            b = Path(img).read_bytes(); key = "folder_" + hashlib.sha1((folder + str(len(b))).encode("utf-8")).hexdigest(); thumb = ensure_thumb(b, key)
            if not thumb:
                QMessageBox.warning(self, "Art Error", "Failed to process image."); return
            base = Path(folder); count = 0
            for t in self.tracks:
                if is_relative_to(Path(t.path), base):
                    t.art_path = thumb; count += 1
            self._apply_filter(); QMessageBox.information(self, "Custom Art", f"Applied custom art to {count} track(s) in folder.")
        except Exception as e:
            QMessageBox.critical(self, "Art Error", str(e))

    # --------------- Notifications ---------------
    def _notify_now_playing(self):
        cur = self.player.current()
        if not cur: return
        title = cur.title or Path(cur.path).name
        artist = cur.artist or ""
        text = f"{title}\n{artist}" if artist else title
        try:
            if TOAST_AVAILABLE:
                _toaster.show_toast("Now playing", text, duration=2, threaded=True)
            elif getattr(self, "tray", None):
                self.tray.showMessage("Now playing", text, QSystemTrayIcon.Information, 3000)
        except Exception:
            pass

    # --------------- Media key callbacks ---------------
    def _media_play_pause(self): self.player.toggle_pause()
    def _media_next(self): self._queue_next()
    def _media_prev(self): self._queue_prev()

    # --------------- Tray ---------------
    def _init_tray(self):
        try:
            self.tray = QSystemTrayIcon(self.windowIcon(), self)
            menu = QMenu()
            act_show = QAction("Show", self); act_show.triggered.connect(self.showNormal); menu.addAction(act_show)
            act_play = QAction("Play/Pause", self); act_play.triggered.connect(self.player.toggle_pause); menu.addAction(act_play)
            act_next = QAction("Next", self); act_next.triggered.connect(self._queue_next); menu.addAction(act_next)
            act_prev = QAction("Previous", self); act_prev.triggered.connect(self._queue_prev); menu.addAction(act_prev)
            menu.addSeparator()
            act_quit = QAction("Quit", self); act_quit.triggered.connect(QApplication.instance().quit); menu.addAction(act_quit)
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(lambda r: self.showNormal() if r == QSystemTrayIcon.Trigger else None)
            self.tray.show()
        except Exception:
            self.tray = None

    # --------------- Close handling ---------------
    def closeEvent(self, e):
        try:
            if getattr(self, "_media_listener", None):
                self._media_listener.stop()
        except Exception:
            pass
        try:
            if getattr(self, "tray", None) and self.tray.isVisible():
                self.hide(); e.ignore(); return
        except Exception:
            pass
        e.accept()

# ---------------- Entry ----------------
def main():
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")
    app = QApplication(sys.argv)
    app.setApplicationName("Nyūnavādaḥ")
    w = MainWindow()
    w.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
