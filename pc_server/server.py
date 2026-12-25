"""
Lanyard for PC - companion server
Ultra-low latency UDP input receiver with auto-discovery beacon and tablet writing pad support.
Works on Windows, macOS, and Linux.
"""

import socket
import json
import threading
import time
import sys
import os
import traceback
import base64
import asyncio
import hmac
import hashlib
import secrets
import queue
import re
import shutil
import subprocess
import datetime
from contextlib import contextmanager
from pathlib import Path

from ecosystem import Ecosystem
from secure import SessionStore
import unlock as phone_unlock
import hardware_metrics

# Disk and GPU load is only read while a phone is asking for it. The PC page asks every 2.5 s.
STATS_IDLE_SECONDS = 12.0
STATS_SAMPLE_SECONDS = 2.0


def preload_numpy():
    """Load numpy with a single maths thread, before OpenCV loads it with one per CPU core.

    Each of those threads reserves about 30 MB (490 MB on a 16-thread PC) and Lanyard never uses
    them. The setting is put back at once so apps launched from the phone don't inherit it.
    """
    if "numpy" in sys.modules:
        return
    name = "OPENBLAS_NUM_THREADS"
    previous = os.environ.get(name)
    os.environ[name] = "1"
    try:
        import numpy  # noqa: F401
    except ImportError:
        pass
    finally:
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous


def _pairing_pin_config_path():
    """Return the per-user path used to keep the PC pairing PIN stable."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        config_dir = Path(local_app_data) / "BTMouse"
    else:
        config_dir = Path.home() / ".config" / "bt-mouse"
    return config_dir / "pairing.json"


PAIRING_PIN_PATH = _pairing_pin_config_path()
QUICK_APPS_PATH = PAIRING_PIN_PATH.with_name("quick_apps.json")
MEDIA_PREVIEW_REGION_PATH = PAIRING_PIN_PATH.with_name("media_preview_region.json")


def load_media_preview_region():
    """Return the explicitly selected screen rectangle, or None if not configured."""
    try:
        region = json.loads(MEDIA_PREVIEW_REGION_PATH.read_text(encoding="utf-8"))
        x, y, width, height = (int(region[key]) for key in ("x", "y", "width", "height"))
        if width < 80 or height < 60 or width > 8192 or height > 8192:
            return None
        return {"x": x, "y": y, "width": width, "height": height}
    except (OSError, ValueError, TypeError, KeyError):
        return None


def save_media_preview_region(region):
    clean = {key: int(region[key]) for key in ("x", "y", "width", "height")}
    if clean["width"] < 80 or clean["height"] < 60:
        raise ValueError("Select a region at least 80 by 60 pixels")
    MEDIA_PREVIEW_REGION_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = MEDIA_PREVIEW_REGION_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(clean), encoding="utf-8")
    os.replace(temporary, MEDIA_PREVIEW_REGION_PATH)
    return clean


def capture_selected_media_preview():
    """Capture only the rectangle explicitly selected in the desktop companion."""
    region = load_media_preview_region()
    if not region:
        return ""
    try:
        from PIL import Image, ImageGrab
        from io import BytesIO
        x, y = region["x"], region["y"]
        image = ImageGrab.grab(bbox=(x, y, x + region["width"], y + region["height"]))
        image.thumbnail((480, 270), Image.Resampling.LANCZOS)
        stream = BytesIO()
        image.save(stream, format="JPEG", quality=48, optimize=True)
        return base64.b64encode(stream.getvalue()).decode("ascii")
    except Exception as exc:
        print(f"[-] Selected media preview capture failed: {exc}")
        return ""


SCREEN_PREVIEW_SETTINGS_PATH = PAIRING_PIN_PATH.with_name("screen_preview.json")
UNLOCK_SETTINGS_PATH = PAIRING_PIN_PATH.with_name("unlock.json")
INSTALLED_APPS_LIMIT = 1000
# Keep each app-list message well inside one UDP datagram (60000 bytes).
APP_LIST_PART_BYTES = 42000


def installed_apps_payloads(apps, loading=False, message=""):
    """Split the app list into numbered parts small enough for one datagram each."""
    parts, current, size = [], [], 0
    for app in apps or []:
        entry_size = len(json.dumps(app)) + 2
        if current and size + entry_size > APP_LIST_PART_BYTES:
            parts.append(current)
            current, size = [], 0
        current.append(app)
        size += entry_size
    parts.append(current)
    payloads = []
    for index, chunk in enumerate(parts):
        payload = {"type": "installed_apps_response", "apps": chunk, "loading": loading,
                   "part": index, "parts": len(parts)}
        if message:
            payload["message"] = message
        payloads.append(payload)
    return payloads
# A screen frame must fit one UDP datagram (60000 bytes) once wrapped in JSON.
SCREEN_FRAME_MAX_BASE64 = 56000


def is_workstation_locked():
    """True when Windows shows the lock screen, False when unlocked, None when unknown."""
    if not IS_WINDOWS:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        desktop = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
        if not desktop:
            return True  # The lock screen's secure desktop refuses ordinary processes.
        try:
            name = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD()
            if not user32.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed)):
                return None
            return name.value.lower() != "default"
        finally:
            user32.CloseDesktop(desktop)
    except Exception:
        return None


def load_screen_preview_allowed():
    """Whether a paired phone may view this PC's screen. On unless the user turned it off."""
    try:
        return bool(json.loads(SCREEN_PREVIEW_SETTINGS_PATH.read_text(encoding="utf-8")).get("allowed", True))
    except Exception:
        return True


def save_screen_preview_allowed(allowed):
    SCREEN_PREVIEW_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = SCREEN_PREVIEW_SETTINGS_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps({"allowed": bool(allowed)}), encoding="utf-8")
    os.replace(temporary, SCREEN_PREVIEW_SETTINGS_PATH)


def load_unlock_over_internet():
    """Whether the phone may unlock this PC over the internet link. Off unless the user turned it on."""
    try:
        return bool(json.loads(UNLOCK_SETTINGS_PATH.read_text(encoding="utf-8")).get("internet", False))
    except Exception:
        return False


def save_unlock_over_internet(allowed):
    UNLOCK_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = UNLOCK_SETTINGS_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps({"internet": bool(allowed)}), encoding="utf-8")
    os.replace(temporary, UNLOCK_SETTINGS_PATH)


def _draw_cursor(image, x, y):
    """Screen grabs omit the pointer, so draw an arrow where it is."""
    from PIL import ImageDraw
    size = max(14, image.width // 60)
    points = [(0, 0), (0, 1.0), (0.28, 0.76), (0.46, 1.12), (0.6, 1.05), (0.42, 0.7), (0.75, 0.7)]
    shape = [(x + px * size, y + py * size) for px, py in points]
    ImageDraw.Draw(image).polygon(shape, fill=(255, 255, 255), outline=(0, 0, 0))


def encode_screen_preview(image, cursor=None, max_width=960, max_base64=48000):
    """Scale and JPEG-encode a screen image, lowering quality and size until it fits max_base64."""
    from PIL import Image
    from io import BytesIO
    image = image.convert("RGB")
    if cursor is not None:
        _draw_cursor(image, int(cursor[0]), int(cursor[1]))
    width = max(160, min(int(max_width), image.width))
    max_base64 = max(4000, min(int(max_base64), SCREEN_FRAME_MAX_BASE64))
    while True:
        scaled = image
        if image.width > width:
            scaled = image.resize((width, max(1, round(image.height * width / image.width))), Image.Resampling.LANCZOS)
        for quality in (62, 50, 40, 32, 25):
            stream = BytesIO()
            scaled.save(stream, format="JPEG", quality=quality, optimize=True)
            encoded = base64.b64encode(stream.getvalue()).decode("ascii")
            if len(encoded) <= max_base64:
                return encoded, scaled.width, scaled.height
        if width <= 240:
            return encoded, scaled.width, scaled.height
        width = int(width * 0.75)


def capture_screen_preview(cursor=None, max_width=960, max_base64=48000):
    """Capture the primary screen with the pointer drawn in, sized to fit one response."""
    try:
        from PIL import ImageGrab
        return encode_screen_preview(ImageGrab.grab(), cursor, max_width, max_base64)
    except Exception as exc:
        print(f"[-] Screen preview capture failed: {exc}")
        return "", 0, 0


def prepare_recording_storage(directory, retention_days=0, max_storage_mb=0, min_free_mb=512,
                              protected_paths=()):
    """Apply user-selected retention without touching active files; reject new capture below free-space floor."""
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    protected = {os.path.normcase(os.path.realpath(str(path))) for path in protected_paths if path}
    files = []
    for path in folder.iterdir():
        try:
            if path.is_file() and os.path.normcase(os.path.realpath(str(path))) not in protected:
                stat = path.stat()
                files.append((path, stat.st_mtime, stat.st_size))
        except OSError:
            continue
    files.sort(key=lambda item: item[1])
    now = time.time()
    if retention_days > 0:
        cutoff = now - retention_days * 86400
        remaining = []
        for entry in files:
            if entry[1] < cutoff:
                try:
                    entry[0].unlink()
                except OSError:
                    remaining.append(entry)
            else:
                remaining.append(entry)
        files = remaining
    if max_storage_mb > 0:
        total = sum(entry[2] for entry in files)
        for entry in files:
            if total <= max_storage_mb * 1024 * 1024:
                break
            try:
                entry[0].unlink()
                total -= entry[2]
            except OSError:
                continue
    try:
        free_mb = shutil.disk_usage(folder).free / (1024 * 1024)
    except OSError as exc:
        return False, f"Could not check recording storage: {exc}"
    if min_free_mb > 0 and free_mb < min_free_mb:
        return False, f"Recording skipped: only {free_mb:.0f} MB is free; the configured minimum is {min_free_mb} MB"
    return True, ""


def get_btmouse_media_dirs():
    """Return and initialize the separated Videos, Audios, and Snapshots directories."""
    user_data = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    base_dir = Path(user_data) / "BTMouse"
    videos_dir = base_dir / "Videos"
    audios_dir = base_dir / "Audios"
    snapshots_dir = base_dir / "Snapshots"
    legacy_dir = base_dir / "Recordings"
    for d in (videos_dir, audios_dir, snapshots_dir):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    # Migrate any completed files from legacy Recordings/ folder into Videos/, Audios/, Snapshots/
    if legacy_dir.is_dir():
        for item in legacy_dir.iterdir():
            if not item.is_file() or item.name.endswith(".part") or item.name.startswith("_mux_"):
                continue
            ext = item.suffix.lower()
            if ext in {".mp4", ".avi", ".mkv", ".webm"}:
                dest = videos_dir / item.name
            elif ext in {".wav", ".m4a", ".mp3"}:
                dest = audios_dir / item.name
            elif ext in {".jpg", ".jpeg", ".png"}:
                dest = snapshots_dir / item.name
            else:
                continue
            try:
                if not dest.exists():
                    shutil.move(str(item), str(dest))
            except OSError:
                pass
    return {
        "base": str(base_dir),
        "videos": str(videos_dir),
        "audios": str(audios_dir),
        "snapshots": str(snapshots_dir),
    }


def _find_ffmpeg_executable():
    """Locate ffmpeg via imageio_ffmpeg or system PATH for muxing audio + video."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    return None


def ensure_android_playable_mp4(video_path):
    """Transcode/remux a recorded video into universal H.264 (yuv420p + faststart) so Android players never fail."""
    if not video_path:
        return video_path
    v_path = Path(video_path)
    if not v_path.is_file() or v_path.stat().st_size <= 512:
        return video_path
    ffmpeg_exe = _find_ffmpeg_executable()
    if not ffmpeg_exe:
        return str(v_path)
    tmp_out = v_path.with_name(f"{v_path.stem}.h264_tmp.mp4")
    tmp_out.unlink(missing_ok=True)
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = [
            ffmpeg_exe,
            "-y",
            "-i", str(v_path),
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            str(tmp_out),
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, creationflags=flags)
        if res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 512:
            os.replace(str(tmp_out), str(v_path))
            return str(v_path)
        tmp_out.unlink(missing_ok=True)
    except Exception as exc:
        print(f"[-] H.264 faststart optimization warning: {exc}")
        try:
            tmp_out.unlink(missing_ok=True)
        except OSError:
            pass
    return str(v_path)


def mux_video_and_audio(video_path, audio_path):
    """Mux a recorded MP4 video file and WAV audio file into a single H.264 +faststart MP4 in Videos/."""
    if not video_path:
        return video_path
    if not audio_path or not Path(audio_path).is_file():
        return ensure_android_playable_mp4(video_path)
    v_path = Path(video_path)
    a_path = Path(audio_path)
    if not v_path.is_file():
        return video_path
    ffmpeg_exe = _find_ffmpeg_executable()
    if not ffmpeg_exe:
        try:
            dirs = get_btmouse_media_dirs()
            fallback_audio = Path(dirs["audios"]) / a_path.name.lstrip("_")
            if a_path.name.startswith("_"):
                shutil.move(str(a_path), str(fallback_audio))
        except OSError:
            pass
        return str(v_path)

    muxed_tmp = v_path.with_name(f"{v_path.stem}.muxed.mp4")
    muxed_tmp.unlink(missing_ok=True)
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = [
            ffmpeg_exe,
            "-y",
            "-i", str(v_path),
            "-i", str(a_path),
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            "-shortest",
            str(muxed_tmp),
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, creationflags=flags)
        if res.returncode == 0 and muxed_tmp.is_file() and muxed_tmp.stat().st_size > 512:
            os.replace(str(muxed_tmp), str(v_path))
            try:
                a_path.unlink(missing_ok=True)
            except OSError:
                pass
            print(f"[+] Muxed combined H.264 video + audio into {v_path}")
            return str(v_path)
        else:
            muxed_tmp.unlink(missing_ok=True)
    except Exception as exc:
        print(f"[-] Audio/video muxing warning: {exc}")
        try:
            muxed_tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return ensure_android_playable_mp4(str(v_path))


_APP_ICON_MEM_CACHE = {}
_APP_ICON_LOCK = threading.Lock()


def infer_app_brand_key(name="", path_or_cmd=""):
    """Identify known desktop apps, browsers, and OTT platforms by name or path for rich brand rendering."""
    haystack = f"{name} {path_or_cmd}".lower()
    mapping = (
        ("youtube music", "youtube_music"),
        ("youtube", "youtube"),
        ("netflix", "netflix"),
        ("prime video", "prime_video"),
        ("amazon video", "prime_video"),
        ("crunchyroll", "crunchyroll"),
        ("hotstar", "hotstar"),
        ("jiohotstar", "hotstar"),
        ("disney+", "disney_plus"),
        ("disneyplus", "disney_plus"),
        ("twitch", "twitch"),
        ("spotify", "spotify"),
        ("apple music", "apple_music"),
        ("itunes", "apple_music"),
        ("soundcloud", "soundcloud"),
        ("tidal", "tidal"),
        ("vlc", "vlc"),
        ("wmplayer", "wmp"),
        ("windows media player", "wmp"),
        ("chrome", "chrome"),
        ("msedge", "edge"),
        ("microsoft edge", "edge"),
        ("brave", "brave"),
        ("firefox", "firefox"),
        ("opera", "opera"),
        ("vivaldi", "vivaldi"),
        ("steam", "steam"),
        ("discord", "discord"),
        ("visual studio code", "vscode"),
        ("vscode", "vscode"),
        ("code.exe", "vscode"),
        ("obs studio", "obs"),
        ("obs64", "obs"),
        ("blender", "blender"),
        ("onenote", "onenote"),
        ("winword", "word"),
        ("microsoft word", "word"),
        ("excel", "excel"),
        ("powerpnt", "powerpoint"),
        ("powerpoint", "powerpoint"),
        ("photoshop", "photoshop"),
        ("terminal", "terminal"),
        ("powershell", "terminal"),
        ("cmd.exe", "terminal"),
        ("calculator", "calculator"),
        ("calc", "calculator"),
        ("task manager", "taskmgr"),
        ("taskmgr", "taskmgr"),
        ("notepad", "notepad"),
        ("explorer", "explorer"),
    )
    for needle, key in mapping:
        if needle in haystack:
            return key
    return ""


def _resolve_executable_or_shortcut(path_or_cmd):
    """Resolve a shortcut, executable path, or command name (e.g. 'steam', 'chrome') to an existing file on Windows."""
    raw = str(path_or_cmd or "").strip().strip('"')
    if not raw:
        return ""
    expanded = os.path.expandvars(raw)
    if os.path.isfile(expanded):
        return os.path.realpath(expanded)
    which_hit = shutil.which(expanded) or shutil.which(f"{expanded}.exe")
    if which_hit and os.path.isfile(which_hit):
        return os.path.realpath(which_hit)
    if IS_WINDOWS:
        try:
            import winreg
            exe_name = expanded if expanded.lower().endswith(".exe") else f"{expanded}.exe"
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}") as k:
                        val, _ = winreg.QueryValueEx(k, "")
                        val = str(val or "").strip().strip('"')
                        if val and os.path.isfile(val):
                            return os.path.realpath(val)
                except OSError:
                    pass
        except Exception:
            pass
        # Search Start Menu shortcuts by name match
        needle = os.path.splitext(os.path.basename(expanded))[0].lower()
        start_paths = [
            os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs"),
            os.path.expandvars(r"%AppData%\Microsoft\Windows\Start Menu\Programs"),
        ]
        for sp in start_paths:
            if not os.path.isdir(sp):
                continue
            for root, _, files in os.walk(sp):
                for f in files:
                    if f.lower().endswith(".lnk"):
                        stem = os.path.splitext(f)[0].lower()
                        if stem == needle or needle in stem:
                            cand = os.path.join(root, f)
                            if os.path.isfile(cand):
                                return cand
    return ""


def extract_windows_app_icon_base64(path_or_cmd, size=44):
    """Extract the native Windows icon for a .lnk shortcut, .exe, or command name as a compact Base64 PNG."""
    raw_key = str(path_or_cmd or "").strip().lower()
    if not raw_key:
        return ""
    with _APP_ICON_LOCK:
        if raw_key in _APP_ICON_MEM_CACHE:
            return _APP_ICON_MEM_CACHE[raw_key]

    target = _resolve_executable_or_shortcut(path_or_cmd)
    if not target or not os.path.isfile(target):
        return ""

    encoded = ""
    if IS_WINDOWS:
        # Strategy 1: Win32 Shell SHGetFileInfoW + GetIconInfo + GetDIBits -> PIL RGBA PNG
        try:
            import ctypes
            from ctypes import wintypes
            from io import BytesIO
            from PIL import Image

            SHGFI_ICON = 0x000000100
            SHGFI_LARGEICON = 0x000000000

            class SHFILEINFOW(ctypes.Structure):
                _fields_ = [
                    ("hIcon", wintypes.HICON),
                    ("iIcon", ctypes.c_int),
                    ("dwAttributes", wintypes.DWORD),
                    ("szDisplayName", wintypes.WCHAR * 260),
                    ("szTypeName", wintypes.WCHAR * 80),
                ]

            class ICONINFO(ctypes.Structure):
                _fields_ = [
                    ("fIcon", wintypes.BOOL),
                    ("xHotspot", wintypes.DWORD),
                    ("yHotspot", wintypes.DWORD),
                    ("hbmMask", wintypes.HBITMAP),
                    ("hbmColor", wintypes.HBITMAP),
                ]

            class BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [
                    ("biSize", wintypes.DWORD),
                    ("biWidth", ctypes.c_long),
                    ("biHeight", ctypes.c_long),
                    ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", ctypes.c_long),
                    ("biYPelsPerMeter", ctypes.c_long),
                    ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD),
                ]

            class BITMAP(ctypes.Structure):
                _fields_ = [
                    ("bmType", ctypes.c_long),
                    ("bmWidth", ctypes.c_long),
                    ("bmHeight", ctypes.c_long),
                    ("bmWidthBytes", ctypes.c_long),
                    ("bmPlanes", wintypes.WORD),
                    ("bmBitsPixel", wintypes.WORD),
                    ("bmBits", ctypes.c_void_p),
                ]

            shfi = SHFILEINFOW()
            res = ctypes.windll.shell32.SHGetFileInfoW(
                ctypes.c_wchar_p(target),
                0,
                ctypes.byref(shfi),
                ctypes.sizeof(shfi),
                SHGFI_ICON | SHGFI_LARGEICON,
            )
            if res and shfi.hIcon:
                hicon = shfi.hIcon
                icon_info = ICONINFO()
                if ctypes.windll.user32.GetIconInfo(hicon, ctypes.byref(icon_info)):
                    hbm = icon_info.hbmColor or icon_info.hbmMask
                    bmp = BITMAP()
                    if hbm and ctypes.windll.gdi32.GetObjectW(hbm, ctypes.sizeof(bmp), ctypes.byref(bmp)):
                        w, h = int(bmp.bmWidth), int(bmp.bmHeight)
                        if w > 0 and h > 0:
                            bmi = BITMAPINFOHEADER()
                            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                            bmi.biWidth = w
                            bmi.biHeight = -h  # top-down DIB
                            bmi.biPlanes = 1
                            bmi.biBitCount = 32
                            bmi.biCompression = 0
                            buf_len = w * h * 4
                            buf = ctypes.create_string_buffer(buf_len)
                            hdc = ctypes.windll.user32.GetDC(0)
                            try:
                                lines = ctypes.windll.gdi32.GetDIBits(
                                    hdc, hbm, 0, h, buf, ctypes.byref(bmi), 0
                                )
                                if lines > 0:
                                    img = Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1)
                                    img = img.resize((size, size), Image.Resampling.LANCZOS)
                                    out = BytesIO()
                                    img.save(out, format="PNG", optimize=True)
                                    encoded = base64.b64encode(out.getvalue()).decode("ascii")
                            finally:
                                ctypes.windll.user32.ReleaseDC(0, hdc)
                    if icon_info.hbmColor:
                        ctypes.windll.gdi32.DeleteObject(icon_info.hbmColor)
                    if icon_info.hbmMask:
                        ctypes.windll.gdi32.DeleteObject(icon_info.hbmMask)
                ctypes.windll.user32.DestroyIcon(hicon)
        except Exception:
            pass

        # Strategy 2: QFileIconProvider fallback, only on the Qt GUI thread (QPixmap is not thread-safe)
        if not encoded:
            try:
                from PySide6.QtWidgets import QApplication, QFileIconProvider
                from PySide6.QtCore import QFileInfo, QBuffer, QIODevice, QThread
                qt_app = QApplication.instance()
                if qt_app is not None and QThread.currentThread() == qt_app.thread():
                    provider = QFileIconProvider()
                    qicon = provider.icon(QFileInfo(target))
                    if not qicon.isNull():
                        pix = qicon.pixmap(size, size)
                        if not pix.isNull():
                            qbuf = QBuffer()
                            qbuf.open(QIODevice.OpenModeFlag.WriteOnly)
                            pix.save(qbuf, "PNG")
                            encoded = base64.b64encode(bytes(qbuf.data())).decode("ascii")
            except Exception:
                pass

    if encoded and len(encoded) <= 12000:
        with _APP_ICON_LOCK:
            _APP_ICON_MEM_CACHE[raw_key] = encoded
            _APP_ICON_MEM_CACHE[os.path.normcase(target)] = encoded
        return encoded
    return ""


def letterbox_frame(img, width, height):
    """Fit an image into width x height without distortion, padding the rest with black."""
    h, w = img.shape[:2]
    if (w, h) == (width, height):
        return img
    import cv2
    import numpy as np

    scale = min(width / w, height / h)
    new_w, new_h = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    resized = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_AREA)
    canvas = np.zeros((height, width) + img.shape[2:], dtype=img.dtype)
    x, y = (width - new_w) // 2, (height - new_h) // 2
    canvas[y : y + new_h, x : x + new_w] = resized
    return canvas


def set_exclusive_bind(sock):
    """Stop a second companion from silently sharing our UDP ports.

    On Windows SO_REUSEADDR lets another process bind the same port, so two servers
    would both run; SO_EXCLUSIVEADDRUSE makes the second bind fail instead.
    """
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def save_quick_apps(apps):
    """Persist curated Start Menu shortcuts; arbitrary commands are never accepted."""
    roots = [
        os.path.realpath(os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs")),
        os.path.realpath(os.path.expandvars(r"%AppData%\Microsoft\Windows\Start Menu\Programs")),
    ]
    clean_apps = []
    seen = set()
    for app in apps:
        name = str(app.get("name", "")).strip()[:60]
        path = os.path.realpath(str(app.get("path", "")).strip())
        if not name or not path.lower().endswith(".lnk") or path.lower() in seen:
            continue
        try:
            if not any(os.path.commonpath((path, root)).lower() == root.lower() for root in roots):
                continue
        except (OSError, ValueError):
            continue
        if not os.path.isfile(path):
            continue
        clean_apps.append({"name": name, "path": path})
        seen.add(path.lower())
    QUICK_APPS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = QUICK_APPS_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(clean_apps, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name != "nt":
        os.chmod(temp_path, 0o600)
    os.replace(temp_path, QUICK_APPS_PATH)
    return clean_apps


def load_quick_apps(available_apps=None):
    """Load saved quick apps, seeding only defaults actually present on this PC."""
    try:
        saved = json.loads(QUICK_APPS_PATH.read_text(encoding="utf-8"))
        return save_quick_apps(saved if isinstance(saved, list) else [])
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError):
        pass

    available_apps = available_apps or []
    preferred_names = ("chrome", "onenote", "spotify", "terminal", "task manager", "calculator")
    seeded = []
    for preferred in preferred_names:
        match = next((app for app in available_apps if app.get("name", "").strip().lower() == preferred), None)
        if match:
            seeded.append({"name": match["name"], "path": match["path"]})
    return save_quick_apps(seeded)


def save_pairing_pin(pin):
    pin = str(pin).strip()
    if len(pin) != 6 or not pin.isdigit():
        raise ValueError("Pairing PIN must contain exactly six digits")
    PAIRING_PIN_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = PAIRING_PIN_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps({"pin": pin}), encoding="utf-8")
    if os.name != "nt":
        os.chmod(temp_path, 0o600)
    os.replace(temp_path, PAIRING_PIN_PATH)


def load_or_create_pairing_pin():
    try:
        saved = json.loads(PAIRING_PIN_PATH.read_text(encoding="utf-8"))
        pin = str(saved.get("pin", "")).strip()
        if len(pin) == 6 and pin.isdigit():
            return pin
    except (OSError, ValueError, TypeError):
        pass

    pin = f"{secrets.randbelow(1_000_000):06d}"
    try:
        save_pairing_pin(pin)
    except OSError as e:
        print(f"[!] Could not persist pairing PIN: {e}")
    return pin

# Prevent crash when running as a windowed GUI application without a console attached
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

# Desktop attachment helper for Windows to ensure background / service tasks can interact with the active user desktop
def ensure_interactive_desktop():
    if sys.platform == "win32":
        try:
            import ctypes
            u = ctypes.windll.user32
            hdesk = u.OpenDesktopW("default", 0, False, 0x01FF)
            if hdesk:
                u.SetThreadDesktop(hdesk)
        except Exception:
            pass

ensure_interactive_desktop()

# Native Windows mouse input helper for zero-latency, hardware-accelerated movement
IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    import ctypes
    u32 = ctypes.windll.user32

    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_RIGHTDOWN = 0x0008
    MOUSEEVENTF_RIGHTUP = 0x0010
    MOUSEEVENTF_MIDDLEDOWN = 0x0020
    MOUSEEVENTF_MIDDLEUP = 0x0040
    MOUSEEVENTF_WHEEL = 0x0800
    MOUSEEVENTF_HWHEEL = 0x1000
    MOUSEEVENTF_ABSOLUTE = 0x8000
    MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000
    INPUT_MOUSE = 0

    class _MouseInput(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _InputUnion(ctypes.Union):
        _fields_ = [("mi", _MouseInput), ("padding", ctypes.c_byte * (ctypes.sizeof(ctypes.c_size_t) * 3))]

    class _Input(ctypes.Structure):
        _anonymous_ = ("data",)
        _fields_ = [("type", ctypes.c_ulong), ("data", _InputUnion)]

    u32.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(_Input), ctypes.c_int)
    u32.SendInput.restype = ctypes.c_uint

    _last_uipi_warning_at = 0.0

    def send_windows_mouse_event(flags, dx=0, dy=0, mouse_data=0, _extra_info=0):
        """Insert one checked mouse event through the supported Windows input API."""
        global _last_uipi_warning_at
        event = _Input()
        event.type = INPUT_MOUSE
        event.mi = _MouseInput(dx, dy, mouse_data & 0xFFFFFFFF, flags, 0, 0)
        inserted = u32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_Input))
        if inserted != 1:
            now = time.monotonic()
            if now - _last_uipi_warning_at > 10.0:
                _last_uipi_warning_at = now
                print("[!] Windows UIPI blocked input injection into an elevated window. Run Lanyard for PC as Administrator to control elevated apps.")
        return inserted == 1

try:
    from pynput.mouse import Controller as MouseController, Button
    from pynput.keyboard import Controller as KeyboardController, Key, KeyCode
    HAS_PYNPUT = True
except ImportError:
    HAS_PYNPUT = False
    MouseController = None
    KeyboardController = None

    class _DummyButton:
        left = "left"
        right = "right"
        middle = "middle"

    Button = _DummyButton
    Key = None
    KeyCode = None
    print("\n[!] 'pynput' library not found. Installing via pip is recommended:")
    print("    pip install -r requirements.txt\n")

# HID Scancode mapping to pynput Key
KEY_MAP = {}
if HAS_PYNPUT:
    KEY_MAP = {
        0x28: Key.enter,
        0x29: Key.esc,
        0x2A: Key.backspace,
        0x2B: Key.tab,
        0x2C: Key.space,
        0x3A: Key.f1,
        0x3B: Key.f2,
        0x3C: Key.f3,
        0x3D: Key.f4,
        0x3E: Key.f5,
        0x3F: Key.f6,
        0x40: Key.f7,
        0x41: Key.f8,
        0x42: Key.f9,
        0x43: Key.f10,
        0x44: Key.f11,
        0x45: Key.f12,
        0x49: Key.insert,
        0x4A: Key.home,
        0x4B: Key.page_up,
        0x4C: Key.delete,
        0x4D: Key.end,
        0x4E: Key.page_down,
        0x4F: Key.right,
        0x50: Key.left,
        0x51: Key.down,
        0x52: Key.up,
        # Numpad
        0x53: Key.num_lock,
        0x54: KeyCode.from_vk(0x6F),  # Keypad divide
        0x55: KeyCode.from_vk(0x6A),  # Keypad multiply
        0x56: KeyCode.from_vk(0x6D),  # Keypad subtract
        0x57: KeyCode.from_vk(0x6B),  # Keypad add
        0x58: Key.enter,
        0x59: KeyCode.from_vk(0x61),
        0x5A: KeyCode.from_vk(0x62),
        0x5B: KeyCode.from_vk(0x63),
        0x5C: KeyCode.from_vk(0x64),
        0x5D: KeyCode.from_vk(0x65),
        0x5E: KeyCode.from_vk(0x66),
        0x5F: KeyCode.from_vk(0x67),
        0x60: KeyCode.from_vk(0x68),
        0x61: KeyCode.from_vk(0x69),
        0x62: KeyCode.from_vk(0x60),
        0x63: KeyCode.from_vk(0x6E),
    }


class MediaController:
    """Windows native media transport & master volume controller"""
    def __init__(self, fallback_media_func=None):
        self.fallback_media_func = fallback_media_func
        self.has_winrt = False
        self.has_pycaw = False
        self._artwork_cache_key = None
        self._artwork_cache_value = ""
        self.last_state = {
            "has_media": False,
            "title": "",
            "artist": "",
            "album": "",
            "status": "Stopped",
            "player": "",
            "position": 0.0,
            "duration": 0.0,
            "volume": 0.5,
            "muted": False
        }
        self._init_backends()

    def _init_backends(self):
        if IS_WINDOWS:
            try:
                import winrt.windows.media.control as wmc
                self.wmc = wmc
                self.has_winrt = True
            except Exception:
                self.has_winrt = False

            try:
                from pycaw.pycaw import AudioUtilities
                self.audio_utilities = AudioUtilities
                self.has_pycaw = True
            except Exception:
                self.has_pycaw = False

    @contextmanager
    def _com_context(self):
        need_uninit = False
        try:
            import comtypes
            try:
                comtypes.CoInitialize()
                need_uninit = True
            except OSError as e:
                # 0x80010106: RPC_E_CHANGED_MODE. COM is already initialized in a different apartment mode.
                if (getattr(e, "winerror", 0) & 0xFFFFFFFF) == 0x80010106:
                    need_uninit = False
                else:
                    raise
            yield
        finally:
            if need_uninit:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass

    def _get_endpoint_volume(self):
        speakers = self.audio_utilities.GetSpeakers()
        if speakers is None:
            raise RuntimeError("Windows has no default playback device.")
        return speakers.EndpointVolume

    def get_volume(self):
        if self.has_pycaw:
            try:
                with self._com_context():
                    vol = self._get_endpoint_volume()
                    level = round(vol.GetMasterVolumeLevelScalar(), 3)
                    muted = bool(vol.GetMute())
                    self.last_state["volume"] = level
                    self.last_state["muted"] = muted
                    self.last_state["is_muted"] = muted
                    self.last_state["volume_available"] = True
                    self.last_state["volume_error"] = ""
                    return level, muted
            except Exception as e:
                err_msg = str(e)
                if "Element not found" in err_msg or (getattr(e, "hresult", 0) & 0xFFFFFFFF) == 0x80070490:
                    err_msg = "No default Windows audio playback device is connected."
                self.last_state["volume_available"] = False
                self.last_state["volume_error"] = err_msg
        else:
            self.last_state["volume_available"] = False
            self.last_state["volume_error"] = "Windows audio control is unavailable."
        return self.last_state.get("volume", 0.5), self.last_state.get("muted", False)

    def set_volume(self, scalar):
        if self.has_pycaw:
            try:
                with self._com_context():
                    vol = self._get_endpoint_volume()
                    val = max(0.0, min(1.0, float(scalar)))
                    vol.SetMasterVolumeLevelScalar(val, None)
                    current_level = round(vol.GetMasterVolumeLevelScalar(), 3)
                    is_muted = bool(vol.GetMute())
                    self.last_state["volume"] = current_level
                    self.last_state["muted"] = is_muted
                    self.last_state["is_muted"] = is_muted
                    self.last_state["volume_available"] = True
                    self.last_state["volume_error"] = ""
                    return True
            except Exception as e:
                err_msg = str(e)
                if "Element not found" in err_msg or (getattr(e, "hresult", 0) & 0xFFFFFFFF) == 0x80070490:
                    err_msg = "No default Windows audio playback device is connected."
                self.last_state["volume_available"] = False
                self.last_state["volume_error"] = err_msg
        else:
            self.last_state["volume_available"] = False
            self.last_state["volume_error"] = "Windows audio control is unavailable."
        return False

    def set_mute(self, muted):
        if self.has_pycaw:
            try:
                with self._com_context():
                    vol = self._get_endpoint_volume()
                    vol.SetMute(1 if muted else 0, None)
                    current_level = round(vol.GetMasterVolumeLevelScalar(), 3)
                    is_muted = bool(vol.GetMute())
                    self.last_state["muted"] = is_muted
                    self.last_state["is_muted"] = is_muted
                    self.last_state["volume"] = current_level
                    self.last_state["volume_available"] = True
                    self.last_state["volume_error"] = ""
                    return True
            except Exception as e:
                err_msg = str(e)
                if "Element not found" in err_msg or (getattr(e, "hresult", 0) & 0xFFFFFFFF) == 0x80070490:
                    err_msg = "No default Windows audio playback device is connected."
                self.last_state["volume_available"] = False
                self.last_state["volume_error"] = err_msg
        else:
            self.last_state["volume_available"] = False
            self.last_state["volume_error"] = "Windows audio control is unavailable."
        return False

    async def _get_media_artwork(self, props, cache_key, max_encoded_bytes):
        if cache_key == self._artwork_cache_key and self._artwork_cache_value:
            return self._artwork_cache_value
        try:
            thumbnail = props.thumbnail
            if not thumbnail:
                return ""
            stream = await thumbnail.open_read_async()
            size = int(stream.size)
            if size <= 0 or size > 4 * 1024 * 1024:
                return ""
            from winrt.windows.storage.streams import DataReader
            reader = DataReader(stream.get_input_stream_at(0))
            loaded = int(await reader.load_async(size))
            raw = bytearray(loaded)
            reader.read_bytes(raw)
            reader.close()
            stream.close()

            from io import BytesIO
            from PIL import Image
            image = Image.open(BytesIO(raw)).convert("RGB")
            image.thumbnail((192, 192), Image.Resampling.LANCZOS)
            for quality in (70, 55, 40, 28):
                output = BytesIO()
                image.save(output, format="JPEG", quality=quality, optimize=True)
                encoded = base64.b64encode(output.getvalue()).decode("ascii")
                if len(encoded) <= max_encoded_bytes:
                    self._artwork_cache_key = cache_key
                    self._artwork_cache_value = encoded
                    return encoded
        except Exception as e:
            print(f"[-] Media artwork unavailable: {e}")
        return ""

    @staticmethod
    def _identify_player_and_key(app_id="", title="", artist="", album="", process_name="", extra_titles=""):
        identity = f"{title} {artist} {album} {extra_titles} {app_id} {process_name}".lower()
        # Check OTT & streaming content platforms first (even when playing inside a browser!)
        ott_sites = (
            ("youtube music", "YouTube Music", "youtube_music"),
            ("music.youtube", "YouTube Music", "youtube_music"),
            ("youtube", "YouTube", "youtube"),
            ("youtu.be", "YouTube", "youtube"),
            ("crunchyroll", "Crunchyroll", "crunchyroll"),
            ("netflix", "Netflix", "netflix"),
            ("prime video", "Prime Video", "prime_video"),
            ("amazon video", "Prime Video", "prime_video"),
            ("primevideo", "Prime Video", "prime_video"),
            ("jiohotstar", "JioHotstar", "hotstar"),
            ("hotstar", "Disney+ Hotstar", "hotstar"),
            ("disney+", "Disney+", "disney_plus"),
            ("disneyplus", "Disney+", "disney_plus"),
            ("twitch", "Twitch", "twitch"),
            ("soundcloud", "SoundCloud", "soundcloud"),
            ("spotify", "Spotify", "spotify"),
            ("apple music", "Apple Music", "apple_music"),
            ("music.apple", "Apple Music", "apple_music"),
            ("tidal", "Tidal", "tidal"),
            ("vlc", "VLC", "vlc"),
            ("groove", "Groove Music", "wmp"),
            ("zunemusic", "Media Player", "wmp"),
            ("windows media player", "Windows Media Player", "wmp"),
            ("wmplayer", "Windows Media Player", "wmp"),
        )
        for needle, label, key in ott_sites:
            if needle in identity:
                return label, key

        browsers = (
            ("brave", "Brave", "brave"),
            ("msedge", "Microsoft Edge", "edge"),
            ("edge", "Microsoft Edge", "edge"),
            ("chrome", "Chrome", "chrome"),
            ("firefox", "Firefox", "firefox"),
            ("opera", "Opera", "opera"),
            ("vivaldi", "Vivaldi", "vivaldi"),
        )
        for needle, label, key in browsers:
            if needle in identity:
                return label, key

        if app_id or process_name:
            clean = os.path.splitext(os.path.basename(str(process_name or app_id)))[0]
            return (clean.title() if clean else "Media Player"), infer_app_brand_key(clean, app_id)
        return "", ""

    @classmethod
    def _identify_player(cls, app_id="", title="", process_name="", artist="", album="", extra_titles=""):
        label, _ = cls._identify_player_and_key(
            app_id=app_id, title=title, artist=artist, album=album,
            process_name=process_name, extra_titles=extra_titles
        )
        return label

    def _get_browser_window_titles(self):
        """Return visible browser window titles so OTT sites like Netflix/Prime/Crunchyroll/YouTube are recognized."""
        if not IS_WINDOWS:
            return ""
        try:
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            found = []
            callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _visit(hwnd, _lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                length = min(512, user32.GetWindowTextLengthW(hwnd))
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    val = buf.value.strip()
                    low = val.lower()
                    if any(b in low for b in ("youtube", "netflix", "prime video", "crunchyroll", "disney+", "hotstar", "twitch", "spotify", "soundcloud", "apple music", "chrome", "edge", "brave", "firefox", "opera")):
                        found.append(val)
                return len(found) < 8

            user32.EnumWindows(callback_type(_visit), 0)
            return " | ".join(found)
        except Exception:
            return ""

    def _detect_browser_audio_session(self):
        """Recognize active browser audio even when it does not publish an SMTC session."""
        if not IS_WINDOWS or not self.has_pycaw:
            return None
        browser_names = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe"}
        try:
            with self._com_context():
                for session in self.audio_utilities.GetAllSessions():
                    try:
                        process = getattr(session, "Process", None)
                        if not process or int(session.State) != 1:
                            continue
                        process_name = process.name()
                        if process_name and process_name.lower() in browser_names:
                            return process_name.removesuffix(".exe"), process.pid
                    except Exception:
                        continue
        except Exception:
            return None
        return None

    @staticmethod
    def _get_process_window_title(process_id):
        """Return the browser window title only; never capture the page or screen."""
        if not IS_WINDOWS or not process_id:
            return ""
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            titles = []
            callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _visit(hwnd, _lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                owner = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value != process_id:
                    return True
                length = min(512, user32.GetWindowTextLengthW(hwnd))
                if length:
                    title = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, title, length + 1)
                    if title.value.strip():
                        titles.append(title.value.strip())
                return not titles

            user32.EnumWindows(callback_type(_visit), 0)
            return titles[0] if titles else ""
        except Exception:
            return ""

    def get_media_state(self, include_preview=False, max_artwork_bytes=12 * 1024):
        vol, muted = self.get_volume()
        self.last_state["volume"] = round(vol, 2)
        self.last_state["muted"] = muted
        self.last_state["is_muted"] = muted
        previous_media_state = dict(self.last_state)
        # Rebuild playback identity for every poll; a lost SMTC/audio session
        # must not leave the previous track looking active indefinitely.
        self.last_state.update({
            "has_media": False, "title": "", "artist": "", "album": "",
            "status": "NoMedia", "position": 0.0, "duration": 0.0,
            "artwork": "", "player": ""
        })

        if self.has_winrt:
            try:
                import asyncio

                async def _query():
                    mgr = await self.wmc.GlobalSystemMediaTransportControlsSessionManager.request_async()
                    session = mgr.get_current_session()
                    sessions = list(mgr.get_sessions() or [])
                    candidates = ([session] if session else []) + [s for s in sessions if s != session]
                    # Prefer an actually Playing session, then Paused. A stale
                    # current session must not hide an active player.
                    active = []
                    for candidate in candidates:
                        try:
                            playback = candidate.get_playback_info()
                            status = int(playback.playback_status) if playback else 0
                            if status in (4, 5):
                                active.append((status, candidate))
                        except Exception:
                            continue
                    if active:
                        session = next((item for status, item in active if status == 4), active[0][1])
                    else:
                        # Do not report an idle current-session pointer as the
                        # media that is currently playing in the browser.
                        session = None

                    if session:
                        props = await session.try_get_media_properties_async()
                        info = session.get_playback_info()
                        timeline = session.get_timeline_properties()
                        status_map = {0: "Closed", 1: "Opened", 2: "Changing", 3: "Stopped", 4: "Playing", 5: "Paused"}
                        status_str = status_map.get(int(info.playback_status), "Unknown")
                        pos_sec = timeline.position.total_seconds() if timeline and timeline.position else 0.0
                        end_sec = timeline.end_time.total_seconds() if timeline and timeline.end_time else 0.0
                        raw_app_id = getattr(session, "source_app_user_model_id", "") or ""
                        extra_browser_titles = self._get_browser_window_titles()
                        player_label, player_key = self._identify_player_and_key(
                            app_id=raw_app_id,
                            title=props.title if props else "",
                            artist=props.artist if props else "",
                            album=props.album_title if props else "",
                            extra_titles=extra_browser_titles,
                        )
                        player_icon_b64 = extract_windows_app_icon_base64(raw_app_id or player_label)
                        state = {
                            "has_media": bool(props and (props.title or props.artist or status_str in ("Playing", "Paused"))),
                            "title": (props.title or "Unknown Track") if props else "",
                            "artist": (props.artist or "Unknown Artist") if props else "",
                            "album": (props.album_title or "") if props else "",
                            "status": status_str,
                            "player": player_label,
                            "player_key": player_key,
                            "player_icon": player_icon_b64,
                            "position": round(pos_sec, 1),
                            "duration": round(end_sec, 1),
                            "volume": round(vol, 2),
                            "muted": muted,
                            "is_muted": muted
                        }
                        if include_preview:
                            cache_key = (props.title, props.artist, props.album_title) if props else ()
                            state["artwork"] = await self._get_media_artwork(props, cache_key, max_artwork_bytes) if props else ""
                        return state
                    return None

                res = asyncio.run(_query())
                if res:
                    self.last_state.update(res)
                    return self.last_state
            except Exception as exc:
                print(f"[-] Media-session query failed: {exc}")
                # SMTC can briefly fail while apps switch sessions or wake a
                # player. Preserve the last known track on query errors; only
                # an authoritative successful query with no active session
                # should clear the now-playing card.
                if previous_media_state.get("has_media"):
                    self.last_state.update(previous_media_state)
                    self.last_state["volume"] = round(vol, 2)
                    self.last_state["muted"] = muted
                    self.last_state["is_muted"] = muted
                    return self.last_state
        if not self.last_state.get("has_media"):
            browser_audio = self._detect_browser_audio_session()
            if browser_audio:
                browser_name, process_id = browser_audio
                window_title = self._get_process_window_title(process_id)
                p_label, p_key = self._identify_player_and_key(
                    title=window_title,
                    process_name=browser_name,
                    extra_titles=self._get_browser_window_titles(),
                )
                self.last_state.update({
                    "has_media": True,
                    "title": window_title or f"Playing in {browser_name}",
                    "artist": p_label or "Browser audio",
                    "album": "",
                    "status": "Playing",
                    "player": p_label,
                    "player_key": p_key,
                    "player_icon": extract_windows_app_icon_base64(browser_name),
                    "position": 0.0,
                    "duration": 0.0,
                    "artwork": "",
                })
        return self.last_state

    async def _active_smtc_session(self):
        if not self.has_winrt:
            return None
        manager = await self.wmc.GlobalSystemMediaTransportControlsSessionManager.request_async()
        sessions = list(manager.get_sessions() or [])
        current = manager.get_current_session()
        if current and current not in sessions:
            sessions.insert(0, current)
        active = []
        for session in sessions:
            try:
                playback = session.get_playback_info()
                status = int(playback.playback_status) if playback else 0
                if status in (4, 5):
                    active.append((status, session))
            except Exception:
                continue
        return next((session for status, session in active if status == 4), active[0][1] if active else None)

    def seek(self, seconds):
        if self.has_winrt:
            try:
                import asyncio
                import datetime

                async def _seek():
                    session = await self._active_smtc_session()
                    if session:
                        delta = datetime.timedelta(seconds=float(seconds))
                        await session.try_change_playback_position_async(delta)
                        return True
                    return False

                return asyncio.run(_seek())
            except Exception:
                pass
        return False

    def toggle_play_pause(self):
        handled = False
        if self.has_winrt:
            try:
                import asyncio

                async def _toggle():
                    session = await self._active_smtc_session()
                    if session:
                        return bool(await session.try_toggle_play_pause_async())
                    return False

                if asyncio.run(_toggle()):
                    handled = True
            except Exception:
                handled = False

        if not handled:
            # Universal Windows virtual key fallback: VK_MEDIA_PLAY_PAUSE (0xB3)
            if IS_WINDOWS:
                u32.keybd_event(0xB3, 0, 0, 0)
                time.sleep(0.01)
                u32.keybd_event(0xB3, 0, 2, 0)
                handled = True
            elif self.fallback_media_func:
                self.fallback_media_func(0xCD)
                handled = True
        return handled

    def next_track(self):
        handled = False
        if self.has_winrt:
            try:
                import asyncio

                async def _next():
                    session = await self._active_smtc_session()
                    if session:
                        return bool(await session.try_skip_next_async())
                    return False

                if asyncio.run(_next()):
                    handled = True
            except Exception:
                handled = False

        if not handled:
            # Universal Windows virtual key fallback: VK_MEDIA_NEXT_TRACK (0xB0)
            if IS_WINDOWS:
                u32.keybd_event(0xB0, 0, 0, 0)
                time.sleep(0.01)
                u32.keybd_event(0xB0, 0, 2, 0)
                handled = True
            elif self.fallback_media_func:
                self.fallback_media_func(0xB5)
                handled = True
        return handled

    def prev_track(self):
        handled = False
        if self.has_winrt:
            try:
                import asyncio

                async def _prev():
                    session = await self._active_smtc_session()
                    if session:
                        return bool(await session.try_skip_previous_async())
                    return False

                if asyncio.run(_prev()):
                    handled = True
            except Exception:
                handled = False

        if not handled:
            # Universal Windows virtual key fallback: VK_MEDIA_PREV_TRACK (0xB1)
            if IS_WINDOWS:
                u32.keybd_event(0xB1, 0, 0, 0)
                time.sleep(0.01)
                u32.keybd_event(0xB1, 0, 2, 0)
                handled = True
            elif self.fallback_media_func:
                self.fallback_media_func(0xB6)
                handled = True
        return handled


class BluetoothRfcommServer:
    """Windows native Bluetooth RFCOMM (Serial Port Profile) Service.
    Allows any paired mobile phone to communicate seamlessly with the PC companion
    using standard Bluetooth serial without requiring OEM HID emulation permissions.
    """
    def __init__(self, command_handler, on_client_callback=None):
        self.command_handler = command_handler
        self.on_client_callback = on_client_callback
        self.running = False
        self.thread = None
        self.loop = None
        self.provider = None
        self.listener = None

    def start(self):
        if not IS_WINDOWS:
            return
        self.running = True
        self.thread = threading.Thread(target=self._run_thread, daemon=True)
        self.thread.start()

    def _run_thread(self):
        try:
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self._async_serve())
        except Exception as e:
            print(f"[-] Bluetooth RFCOMM thread note: {e}")

    async def _async_serve(self):
        try:
            import winrt.windows.devices.bluetooth.rfcomm as rfcomm
            import winrt.windows.networking.sockets as sockets
            import uuid

            srv_uuid = uuid.UUID("00001101-0000-1000-8000-00805F9B34FB")  # SerialPortServiceClass_UUID
            rfcomm_id = rfcomm.RfcommServiceId.from_uuid(srv_uuid)
            self.provider = await rfcomm.RfcommServiceProvider.create_async(rfcomm_id)
            self.listener = sockets.StreamSocketListener()

            def _on_connection(sender, args):
                sock = args.socket
                if self.loop and self.loop.is_running():
                    asyncio.run_coroutine_threadsafe(self._handle_client(sock), self.loop)

            self.listener.add_connection_received(_on_connection)
            await self.listener.bind_service_name_async(self.provider.service_id.as_string())
            self.provider.start_advertising(self.listener)
            print("[*] Bluetooth RFCOMM Service (SPP) Advertising on Windows!")
            while self.running:
                await asyncio.sleep(1.0)
        except Exception as e:
            print(f"[-] Bluetooth RFCOMM service unavailable: {e}")

    async def _handle_client(self, socket):
        import winrt.windows.storage.streams as streams
        remote_name = "Phone"
        try:
            remote_name = str(socket.information.remote_host_name.display_name)
        except Exception:
            pass
        print(f"[+] Bluetooth Client connected: {remote_name}")
        if self.on_client_callback:
            self.on_client_callback(f"Bluetooth: {remote_name}", True)

        reader = streams.DataReader(socket.input_stream)
        reader.input_stream_options = streams.InputStreamOptions.PARTIAL
        writer = streams.DataWriter(socket.output_stream)
        buffer = ""
        outbound = asyncio.Queue(maxsize=32)

        async def _send_responses():
            while True:
                resp_dict = await outbound.get()
                writer.write_string(json.dumps(resp_dict) + "\n")
                await writer.store_async()

        sender_task = asyncio.create_task(_send_responses())

        try:
            while self.running:
                count = await reader.load_async(2048)
                if count == 0:
                    break
                text = reader.read_string(count)
                buffer += text
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.strip()
                    if line:
                        try:
                            data = json.loads(line)
                            def _respond(resp_dict):
                                def _enqueue_on_loop():
                                    try:
                                        outbound.put_nowait(resp_dict)
                                    except asyncio.QueueFull:
                                        print("[-] Dropped RFCOMM response because its queue is full")
                                if self.loop and self.loop.is_running():
                                    self.loop.call_soon_threadsafe(_enqueue_on_loop)
                                else:
                                    print("[-] Dropped RFCOMM response because its event loop stopped")
                            self.command_handler(data, addr=("Bluetooth", 0), responder=_respond)
                            if sender_task.done():
                                sender_task.result()
                        except Exception:
                            pass
        except Exception:
            pass
        finally:
            try:
                self.command_handler({"type": "disconnect"}, addr=("Bluetooth", 0))
            except Exception as e:
                print(f"[-] Could not release Bluetooth input state: {e}")
            sender_task.cancel()
            try:
                await sender_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[-] RFCOMM response write failed: {e}")
            print(f"[-] Bluetooth Client disconnected: {remote_name}")
            if self.on_client_callback:
                self.on_client_callback(f"Bluetooth: {remote_name}", False)
            try:
                socket.close()
            except Exception:
                pass

    def stop(self):
        self.running = False
        try:
            if self.provider:
                self.provider.stop_advertising()
            if self.listener:
                self.listener.close()
        except Exception:
            pass


class CameraManager:
    """Manages laptop webcam snapshots and video streaming"""
    def __init__(self):
        self.streaming = False
        self.stream_thread = None
        self.stream_capture = None
        self.lock = threading.Lock()
        self.lifecycle_lock = threading.RLock()
        self.generation = 0
        dirs = get_btmouse_media_dirs()
        self.videos_dir = dirs["videos"]
        self.recordings_dir = self.videos_dir
        self.snapshots_dir = dirs["snapshots"]
        self.last_snapshot_path = None
        self.auto_record_enabled = True
        self.last_recording_path = None
        self.last_recording_error = ""
        self.recording_active = False
        self.latest_frame = None
        self.recording_policy = {"retention_days": 0, "max_storage_mb": 0, "min_free_mb": 512}
        self.has_cv2 = False
        try:
            import cv2
            self.has_cv2 = True
        except ImportError:
            pass

    def _save_snapshot_to_disk(self, buffer_bytes):
        try:
            os.makedirs(self.snapshots_dir, exist_ok=True)
            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            candidate = os.path.join(self.snapshots_dir, f"snapshot_{timestamp}.jpg")
            counter = 1
            while os.path.exists(candidate):
                candidate = os.path.join(self.snapshots_dir, f"snapshot_{timestamp}_{counter}.jpg")
                counter += 1
            with open(candidate, "wb") as f:
                f.write(buffer_bytes)
            self.last_snapshot_path = candidate
            print(f"[+] Saved camera snapshot to {candidate}")
            return candidate
        except Exception as exc:
            print(f"[-] Failed to save snapshot file: {exc}")
            return None

    def get_snapshot(self, max_width=800, quality=75, max_encoded_bytes=None, save_to_disk=True):
        if not self.has_cv2:
            return None
        try:
            import cv2
            with self.lock:
                stream_active = self.streaming
                cached_frame = self.latest_frame
                frame = (cached_frame.copy() if callable(getattr(cached_frame, "copy", None)) else cached_frame) \
                    if stream_active and cached_frame is not None else None
            if stream_active:
                # Reuse the live capture; opening another VideoCapture for the
                # same webcam can reset the Windows camera driver.
                if frame is None:
                    return None
                height, width = frame.shape[:2]
                if width > max_width:
                    frame = cv2.resize(frame, (max_width, max(1, int(height * max_width / width))))
                encoded, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
                if not encoded or (max_encoded_bytes and buffer.nbytes > max_encoded_bytes):
                    return None
                raw_bytes = buffer.tobytes()
                if save_to_disk:
                    self._save_snapshot_to_disk(raw_bytes)
                return base64.b64encode(raw_bytes).decode('utf-8')
            cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
            if not cap.isOpened():
                cap = cv2.VideoCapture(0)
            if not cap.isOpened():
                return None
            # Ask the camera for a still-sized frame. The live stream uses a
            # separate capture object with its own adaptive preview settings.
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, max_width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(max_width * 9 / 16))
            ret, frame = cap.read()
            cap.release()
            if not ret or frame is None:
                return None
            h, w = frame.shape[:2]
            if w > max_width:
                frame = cv2.resize(frame, (max_width, int(h * max_width / w)))
            ret, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
            if ret:
                if max_encoded_bytes and buf.nbytes > max_encoded_bytes:
                    return None
                raw_bytes = buf.tobytes()
                if save_to_disk:
                    self._save_snapshot_to_disk(raw_bytes)
                return base64.b64encode(raw_bytes).decode('utf-8')
        except Exception as e:
            print(f"[-] Camera snapshot error: {e}")
        return None

    def start_stream(self, on_frame_callback, max_width=640, quality=65, max_frame_bytes=None, fps=15,
                     on_stream_end_callback=None):
        with self.lifecycle_lock:
            return self._start_stream(
                on_frame_callback, max_width, quality, max_frame_bytes, fps, on_stream_end_callback
            )

    def _start_stream(self, on_frame_callback, max_width=640, quality=65, max_frame_bytes=None, fps=15,
                      on_stream_end_callback=None):
        if not self.has_cv2:
            return False
        if not self.stop_stream():
            return False
        record_enabled = bool(self.auto_record_enabled)
        self.last_recording_path = None
        self.last_recording_error = ""
        try:
            import cv2
            cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
            if not cap.isOpened():
                cap.release()
                cap = cv2.VideoCapture(0)
            if not cap.isOpened():
                cap.release()
                return False
            capture_width = 1280 if record_enabled else max_width
            capture_height = 720 if record_enabled else max(90, int(max_width * 3 / 4))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, capture_width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, capture_height)
        except Exception as e:
            try:
                cap.release()
            except Exception:
                pass
            print(f"[-] Camera open error: {e}")
            return False
        if record_enabled:
            allowed, message = prepare_recording_storage(
                self.recordings_dir,
                **self.recording_policy,
                protected_paths=(self.last_recording_path,),
            )
            if not allowed:
                record_enabled = False
                self.last_recording_error = message
                print(f"[-] {message}")
        with self.lock:
            self.generation += 1
            generation = self.generation
            self.streaming = True
            self.stream_capture = cap

        def _loop():
            writer = None
            recording_path = None
            recording_attempted = False
            failure_reason = None
            consecutive_read_failures = 0
            consecutive_frame_drops = 0
            try:
                while True:
                    with self.lock:
                        if not self.streaming or generation != self.generation:
                            break
                    ret, frame = cap.read()
                    if not ret or frame is None:
                        consecutive_read_failures += 1
                        if consecutive_read_failures >= 5:
                            failure_reason = "The camera stopped returning frames."
                            break
                        time.sleep(1.0 / max(1, fps))
                        continue
                    consecutive_read_failures = 0
                    if ret and frame is not None:
                        with self.lock:
                            if generation == self.generation:
                                copy_frame = getattr(frame, "copy", None)
                                self.latest_frame = copy_frame() if callable(copy_frame) else frame
                        if record_enabled and hasattr(cv2, "VideoWriter_fourcc") and hasattr(cv2, "VideoWriter"):
                            if writer is None and not recording_attempted:
                                recording_attempted = True
                                height, width = frame.shape[:2]
                                stamp = time.strftime("%Y%m%d_%H%M%S")
                                recording_path = os.path.join(
                                    self.recordings_dir,
                                    f"webcam_{stamp}_{int(time.time() * 1000) % 1000:03d}.mp4"
                                )
                                # Keep new webcam recordings in MPEG-4 format so
                                # Android's built-in player can decode them.
                                fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                                writer = cv2.VideoWriter(recording_path, fourcc, max(1, fps), (width, height))
                                if not writer.isOpened():
                                    writer.release()
                                    writer = None
                                    recording_path = None
                                    self.last_recording_error = "The PC MP4 video encoder is unavailable; webcam recording was not started."
                                    print(f"[-] {self.last_recording_error}")
                                else:
                                    self.last_recording_path = recording_path
                                    with self.lock:
                                        self.recording_active = True
                                    print(f"[+] Recording webcam stream to {recording_path}")
                            if writer is not None:
                                writer.write(frame)
                        height, width = frame.shape[:2]
                        live_width = min(width, max_width)
                        buf = None
                        while live_width >= min(80, min(width, max_width)):
                            live_frame = frame
                            if width > live_width:
                                live_frame = cv2.resize(
                                    frame, (live_width, max(1, int(height * live_width / width)))
                                )
                            for frame_quality in (quality, max(20, quality - 10), max(15, quality - 20)):
                                encoded, candidate = cv2.imencode(
                                    '.jpg', live_frame, [int(cv2.IMWRITE_JPEG_QUALITY), frame_quality]
                                )
                                if encoded and (max_frame_bytes is None or candidate.nbytes <= max_frame_bytes):
                                    buf = candidate
                                    break
                            if buf is not None or max_frame_bytes is None or live_width <= 80:
                                break
                            live_width = max(80, int(live_width * 0.75))
                        if buf is None:
                            consecutive_frame_drops += 1
                            if consecutive_frame_drops >= 10:
                                failure_reason = "Live frames could not fit the connection's frame-size limit."
                                break
                            time.sleep(1.0 / max(1, fps))
                            continue
                        consecutive_frame_drops = 0
                        if buf is not None:
                            b64 = base64.b64encode(buf).decode('utf-8')
                            with self.lock:
                                is_current = self.streaming and generation == self.generation
                            if is_current:
                                on_frame_callback(b64)
                    time.sleep(1.0 / max(1, fps))
            except Exception as e:
                failure_reason = f"Camera stream error: {e}"
                print(f"[-] {failure_reason}")
            finally:
                if writer is not None:
                    writer.release()
                    if recording_path and not getattr(self, "_external_mux_pending", False):
                        ensure_android_playable_mp4(recording_path)
                    print(f"[+] Finished webcam recording: {recording_path}")
                with self.lock:
                    if generation == self.generation:
                        self.recording_active = False
                        self.latest_frame = None
                    release_capture = self.stream_capture is cap
                    if release_capture:
                        self.stream_capture = None
                if release_capture:
                    cap.release()
                with self.lock:
                    is_current = generation == self.generation
                    if is_current:
                        self.streaming = False
                        if self.stream_thread is threading.current_thread():
                            self.stream_thread = None
                if is_current and failure_reason and on_stream_end_callback:
                    try:
                        on_stream_end_callback(failure_reason)
                    except Exception as e:
                        print(f"[-] Camera stop notification failed: {e}")

        thread = threading.Thread(target=_loop, daemon=True)
        with self.lock:
            if not self.streaming or generation != self.generation:
                cap.release()
                return False
            self.stream_thread = thread
            thread.start()
        return True

    def stop_stream(self):
        with self.lifecycle_lock:
            return self._stop_stream()

    def _stop_stream(self):
        with self.lock:
            self.streaming = False
            self.latest_frame = None
            self.recording_active = False
            self.generation += 1
            thread = self.stream_thread
            capture = self.stream_capture
            self.stream_capture = None
        # Releasing a capture handle from the stop path helps unblock a driver
        # stuck inside read(), so a lost phone cannot leave the webcam active.
        if capture is not None:
            try:
                capture.release()
            except Exception:
                pass
        if thread and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2.0)
        if thread and thread.is_alive():
            print("[-] Camera stream did not stop before timeout")
            return False
        return True


class AudioManager:
    """Manages laptop microphone audio recording"""
    def __init__(self):
        self.recording = False
        self.record_thread = None
        dirs = get_btmouse_media_dirs()
        self.audios_dir = dirs["audios"]
        self.recordings_dir = self.audios_dir
        self.current_filename = None
        self.last_error = None
        self.recording_policy = {"retention_days": 0, "max_storage_mb": 0, "min_free_mb": 512}
        self.has_audio = False
        try:
            import sounddevice as sd
            import wave
            self.has_audio = True
        except ImportError:
            pass

    def start_recording(self, target_path=None):
        if not self.has_audio:
            self.last_error = "Microphone support is unavailable. Install the companion audio dependencies."
            return None
        if self.recording:
            return self.current_filename
        allowed, message = prepare_recording_storage(
            self.recordings_dir,
            **self.recording_policy,
            protected_paths=(self.current_filename,),
        )
        if not allowed:
            self.last_error = message
            return None
        self.last_error = None
        ts = time.strftime("%Y%m%d_%H%M%S")
        self.current_filename = target_path or os.path.join(self.recordings_dir, f"audio_{ts}.wav")
        ready = threading.Event()
        startup = {"error": None}

        def _loop():
            try:
                import sounddevice as sd
                import wave
                device = sd.query_devices(kind='input')
                fs = int(device.get('default_samplerate') or 16000)
                channels = 1
                with wave.open(self.current_filename, 'wb') as wf:
                    wf.setnchannels(channels)
                    wf.setsampwidth(2)
                    wf.setframerate(fs)
                    with sd.InputStream(samplerate=fs, channels=channels, dtype='int16') as stream:
                        self.recording = True
                        ready.set()
                        while self.recording:
                            data, _ = stream.read(1024)
                            wf.writeframes(data.tobytes())
            except Exception as e:
                startup["error"] = str(e)
                self.last_error = str(e)
                print(f"[-] Audio recording error: {e}")
            finally:
                self.recording = False
                ready.set()

        self.record_thread = threading.Thread(target=_loop, daemon=True)
        self.record_thread.start()
        if not ready.wait(timeout=5.0) or not self.recording:
            self.recording = False
            self.record_thread.join(timeout=1.0)
            self.current_filename = None
            if not self.last_error:
                self.last_error = startup["error"] or "Microphone did not become ready."
            return None
        print(f"[+] Started microphone recording to {self.current_filename}")
        return self.current_filename

    def stop_recording(self):
        self.recording = False
        if self.record_thread and self.record_thread.is_alive():
            self.record_thread.join(timeout=1.0)
        if self.current_filename and os.path.exists(self.current_filename):
            print(f"[+] Stopped microphone recording: {self.current_filename}")
        return self.current_filename


class LiveAudioManager:
    """Relays low-latency mono PCM between the PC microphone and one client."""
    SAMPLE_RATE = 16000
    BLOCK_SAMPLES = 320  # 20 ms at 16 kHz

    def __init__(self, recordings_dir):
        self.recordings_dir = recordings_dir
        self.recording_policy = {"retention_days": 0, "max_storage_mb": 0, "min_free_mb": 512}
        self.lock = threading.RLock()
        self.capture_stream = None
        self.capture_thread = None
        self.capture_running = False
        self.capture_owner = None
        self.capture_recorder = None
        self.capture_path = None
        self.capture_respond = None
        self.capture_last_seen = 0.0
        self.output_stream = None
        self.output_owner = None
        self.output_recorder = None
        self.output_path = None
        self.output_queue = None
        self.output_thread = None
        self.output_running = False
        self.output_sample_rate = self.SAMPLE_RATE
        self.output_channels = 1
        self.output_has_received_audio = False
        self.output_respond = None
        self.output_last_seen = 0.0
        self.lease_thread = None

    def start_pc_to_phone(self, owner, respond, record=False):
        if not self.stop_pc_to_phone():
            return False, "The previous PC microphone stream is still stopping"
        try:
            import sounddevice as sd
            import wave
            stream = sd.InputStream(samplerate=self.SAMPLE_RATE, channels=1, dtype="int16",
                                    blocksize=self.BLOCK_SAMPLES)
            stream.start()
            recorder = None
            recording_path = None
            record_warning = ""
            if record:
                allowed, record_warning = prepare_recording_storage(
                    self.recordings_dir, **self.recording_policy,
                    protected_paths=(self.capture_path, self.output_path),
                )
                if allowed:
                    recording_path = self._new_recording_path("live_pc_mic")
                    recorder = wave.open(recording_path, "wb")
                    recorder.setnchannels(1)
                    recorder.setsampwidth(2)
                    recorder.setframerate(self.SAMPLE_RATE)
            with self.lock:
                self.capture_stream = stream
                self.capture_running = True
                self.capture_owner = owner
                self.capture_recorder = recorder
                self.capture_path = recording_path
                self.capture_respond = respond
                self.capture_last_seen = time.monotonic()
                self.capture_thread = threading.Thread(
                    target=self._capture_loop, args=(stream, respond),
                    name="LivePcAudioCapture", daemon=True)
                self.capture_thread.start()
                self._start_lease_watcher()
            message = "PC microphone audio is live"
            if record and not recorder:
                message += f"; recording skipped: {record_warning}"
            return True, message
        except Exception as exc:
            try:
                recorder.close()
            except Exception:
                pass
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
            return False, f"Could not start PC microphone audio: {exc}"

    def _capture_loop(self, stream, respond):
        try:
            while True:
                with self.lock:
                    if not self.capture_running or self.capture_stream is not stream:
                        break
                    recorder = self.capture_recorder
                data, _overflowed = stream.read(self.BLOCK_SAMPLES)
                pcm = data.tobytes()
                if recorder:
                    recorder.writeframesraw(pcm)
                with self.lock:
                    active_respond = self.capture_respond or respond
                active_respond({
                    "type": "live_audio_frame",
                    "direction": "pc_to_phone",
                    "rate": self.SAMPLE_RATE,
                    "data": base64.b64encode(pcm).decode("ascii"),
                })
        except Exception as exc:
            print(f"[-] Live PC audio capture ended: {exc}")
            with self.lock:
                owner = self.capture_owner if self.capture_running else None
            if owner is not None:
                try:
                    respond({"type": "live_audio_status", "direction": "pc_to_phone",
                             "active": False, "message": f"PC microphone stream ended: {exc}"})
                except Exception:
                    pass
        finally:
            finished_path = None
            with self.lock:
                if self.capture_stream is stream:
                    self.capture_running = False
                    self.capture_stream = None
                    self.capture_thread = None
                    self.capture_owner = None
                    self.capture_respond = None
                    recorder = self.capture_recorder
                    self.capture_recorder = None
                    finished_path = self.capture_path
                else:
                    recorder = None
            if recorder:
                try:
                    recorder.close()
                except Exception:
                    pass
            with self.lock:
                if self.capture_path == finished_path:
                    self.capture_path = None
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def stop_pc_to_phone(self, owner=None):
        with self.lock:
            if owner is not None and self.capture_owner != owner:
                return False
            stream = self.capture_stream
            thread = self.capture_thread
            self.capture_running = False
        if stream:
            try:
                stream.stop()
            except Exception:
                pass
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2.0)
            if thread.is_alive():
                print("[-] Live PC audio capture did not stop before timeout")
                return False
        return True

    def _new_recording_path(self, prefix):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        unique = f"{time.time_ns() % 1_000_000_000:09d}"
        return os.path.join(self.recordings_dir, f"{prefix}_{stamp}_{unique}.wav")

    def touch_owner(self, owner, respond=None, migrate=False):
        now = time.monotonic()
        with self.lock:
            if self.capture_running and (self.capture_owner == owner or migrate):
                self.capture_owner = owner
                self.capture_last_seen = now
                if respond is not None:
                    self.capture_respond = respond
            if self.output_running and (self.output_owner == owner or migrate):
                self.output_owner = owner
                self.output_last_seen = now
                if respond is not None:
                    self.output_respond = respond

    def _start_lease_watcher(self):
        if self.lease_thread and self.lease_thread.is_alive():
            return
        self.lease_thread = threading.Thread(target=self._watch_leases, name="LiveAudioLease", daemon=True)
        self.lease_thread.start()

    def _watch_leases(self):
        while True:
            stale_capture = stale_output = False
            with self.lock:
                if not self.capture_running and not self.output_running:
                    return
                now = time.monotonic()
                stale_capture = bool(self.capture_owner and self.capture_owner[0] == "wifi" and
                                     now - self.capture_last_seen > 8.0)
                stale_output = bool(self.output_owner and self.output_owner[0] == "wifi" and
                                    now - self.output_last_seen > 8.0)
                capture_respond = self.capture_respond
                output_respond = self.output_respond
                capture_owner = self.capture_owner
                output_owner = self.output_owner
            if stale_capture:
                if capture_respond:
                    try:
                        capture_respond({"type": "live_audio_status", "direction": "pc_to_phone",
                                         "active": False, "message": "Audio stopped after the Wi-Fi client disconnected"})
                    except Exception:
                        pass
                self.stop_pc_to_phone(capture_owner)
            if stale_output:
                if output_respond:
                    try:
                        output_respond({"type": "live_audio_status", "direction": "phone_to_pc",
                                        "active": False, "message": "Audio stopped after the Wi-Fi client disconnected"})
                    except Exception:
                        pass
                self.stop_phone_to_pc(output_owner)
            time.sleep(0.5)

    def start_phone_to_pc(self, owner, record=False, respond=None):
        if not self.stop_phone_to_pc():
            return False, "The previous phone audio stream is still stopping"
        stream = None
        recorder = None
        try:
            import sounddevice as sd
            import wave
            device = sd.default.device[1]
            if device is None or int(device) < 0:
                device = None
            device_info = sd.query_devices(device, "output")
            output_rate = max(8000, int(device_info.get("default_samplerate") or 48000))
            max_channels = int(device_info.get("max_output_channels") or 1)
            output_channels = 1 if max_channels == 1 else 2
            sd.check_output_settings(device=device, samplerate=output_rate,
                                     channels=output_channels, dtype="int16")
            stream = sd.OutputStream(device=device, samplerate=output_rate,
                                     channels=output_channels, dtype="int16",
                                     blocksize=max(0, int(self.BLOCK_SAMPLES * output_rate / self.SAMPLE_RATE)))
            stream.start()
            recording_path = None
            record_warning = ""
            if record:
                allowed, record_warning = prepare_recording_storage(
                    self.recordings_dir, **self.recording_policy,
                    protected_paths=(self.capture_path, self.output_path),
                )
                if allowed:
                    recording_path = self._new_recording_path("live_phone_mic")
                    recorder = wave.open(recording_path, "wb")
                    recorder.setnchannels(1)
                    recorder.setsampwidth(2)
                    recorder.setframerate(self.SAMPLE_RATE)
            with self.lock:
                self.output_stream = stream
                self.output_owner = owner
                self.output_respond = respond
                self.output_last_seen = time.monotonic()
                self.output_recorder = recorder
                self.output_path = recording_path
                self.output_sample_rate = output_rate
                self.output_channels = output_channels
                self.output_has_received_audio = False
                self.output_queue = queue.Queue(maxsize=16)
                self.output_running = True
                self.output_thread = threading.Thread(
                    target=self._output_loop, args=(stream,), name="LivePhoneAudioPlayback", daemon=True)
                self.output_thread.start()
            device_name = str(device_info.get("name") or "default output")
            message = f"PC output ready ({device_name}); waiting for phone microphone audio"
            if record and not recorder:
                message += f"; recording skipped: {record_warning}"
            return True, message
        except Exception as exc:
            if recorder:
                try:
                    recorder.close()
                except Exception:
                    pass
            if stream:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
            return False, f"Could not start PC audio output: {exc}"

    def accept_phone_audio(self, owner, pcm):
        with self.lock:
            if not self.output_running:
                return False
            if self.output_owner != owner:
                self.output_owner = owner
            self.output_last_seen = time.monotonic()
            audio_queue = self.output_queue
            report_first_frame = not self.output_has_received_audio
            respond = self.output_respond
            recording = self.output_recorder is not None
        try:
            audio_queue.put_nowait(pcm)
            if report_first_frame:
                with self.lock:
                    if self.output_running and self.output_owner == owner:
                        self.output_has_received_audio = True
            if report_first_frame and respond:
                try:
                    respond({"type": "live_audio_status", "direction": "phone_to_pc",
                             "active": True, "recording": recording, "audio_received": True,
                             "message": "Phone microphone audio is reaching the PC speakers"})
                except Exception:
                    pass
            return True
        except queue.Full:
            try:
                audio_queue.get_nowait()
                audio_queue.put_nowait(pcm)
                if report_first_frame:
                    with self.lock:
                        if self.output_running and self.output_owner == owner:
                            self.output_has_received_audio = True
                    if respond:
                        try:
                            respond({"type": "live_audio_status", "direction": "phone_to_pc",
                                     "active": True, "recording": recording, "audio_received": True,
                                     "message": "Phone microphone audio is reaching the PC speakers"})
                        except Exception:
                            pass
                return True
            except queue.Empty:
                return False

    def _output_loop(self, stream):
        try:
            while True:
                with self.lock:
                    if not self.output_running or self.output_stream is not stream:
                        break
                    audio_queue = self.output_queue
                    recorder = self.output_recorder
                try:
                    pcm = audio_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if len(pcm) != self.BLOCK_SAMPLES * 2:
                    continue
                # sounddevice.OutputStream.write requires a shaped NumPy array;
                # passing the network byte string raises and silently ends the
                # phone-to-PC stream on many installs.
                import numpy as np
                mono = np.frombuffer(pcm, dtype=np.int16)
                sample_rate = self.output_sample_rate
                if sample_rate != self.SAMPLE_RATE:
                    source_positions = np.arange(mono.size, dtype=np.float32)
                    output_size = max(1, int(round(mono.size * sample_rate / self.SAMPLE_RATE)))
                    target_positions = np.linspace(0, mono.size - 1, output_size, dtype=np.float32)
                    mono = np.interp(target_positions, source_positions, mono).astype(np.int16)
                if self.output_channels == 2:
                    output = np.repeat(mono.reshape(-1, 1), 2, axis=1)
                else:
                    output = mono.reshape(-1, 1)
                stream.write(output)
                if recorder:
                    recorder.writeframesraw(pcm)
        except Exception as exc:
            print(f"[-] Live phone audio output ended: {exc}")
            with self.lock:
                respond = self.output_respond
            if respond:
                try:
                    respond({"type": "live_audio_status", "direction": "phone_to_pc",
                             "active": False, "message": f"PC audio output ended: {exc}"})
                except Exception:
                    pass
        finally:
            self.stop_phone_to_pc()

    def stop_phone_to_pc(self, owner=None):
        with self.lock:
            if owner is not None and self.output_owner != owner:
                return False
            stream = self.output_stream
            thread = self.output_thread
            self.output_running = False
        if stream:
            try:
                stream.stop()
            except Exception:
                pass
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2.0)
            if thread.is_alive():
                print("[-] Live phone audio output did not stop before timeout")
                return False
        if stream:
            try:
                stream.close()
            except Exception:
                pass
        finished_path = None
        with self.lock:
            if self.output_stream is stream:
                self.output_stream = None
                self.output_thread = None
                self.output_owner = None
                self.output_respond = None
                self.output_queue = None
                self.output_running = False
                recorder = self.output_recorder
                self.output_recorder = None
                finished_path = self.output_path
            else:
                recorder = None
        if recorder:
            try:
                recorder.close()
            except Exception:
                pass
        with self.lock:
            if self.output_path == finished_path:
                self.output_path = None
        if stream:
            try:
                stream.close()
            except Exception:
                pass
        return True

class RemoteWebSocketServer:
    """Secure WebSocket Server for remote WAN & internet connections"""
    def __init__(self, port=53531, command_handler=None, on_client_callback=None, auth_token=None):
        self.port = port
        self.command_handler = command_handler
        self.on_client_callback = on_client_callback
        self.auth_token = auth_token
        # With a device group the PC's dispatcher only accepts member sessions, so the
        # tunnel itself needs no PIN (see Server._is_authorized).
        self.group_mode = False
        self.clients = set()
        self.running = False
        self.loop = None
        self.has_ws = False
        try:
            import websockets
            self.has_ws = True
        except ImportError:
            pass

    def start(self):
        if not self.has_ws or self.running:
            return
        self.running = True
        def _runner():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self._listen())
        threading.Thread(target=_runner, daemon=True).start()

    async def _listen(self):
        try:
            import logging
            import websockets
            # The tunnel check asks for this address with a plain request every minute; the
            # library would log a traceback for each one.
            quiet = logging.getLogger("lanyard.websocket")
            quiet.setLevel(logging.CRITICAL)
            # WAN latency and large media/process responses can vary. Keep
            # protocol pings active with a more tolerant timeout, and bound
            # messages so a client cannot enqueue unbounded frames.
            async with websockets.serve(
                self._handle_client,
                "0.0.0.0",
                self.port,
                ping_interval=20,
                ping_timeout=60,
                close_timeout=10,
                max_size=2 * 1024 * 1024,
                logger=quiet,
            ):
                print(f"[*] Remote WAN WebSocket Server listening on ws://0.0.0.0:{self.port}")
                while self.running:
                    await asyncio.sleep(1)
        except Exception as e:
            print(f"[!] WebSocket server start error: {e}")

    async def _handle_client(self, websocket):
        authenticated = False
        client_id = "Remote-WAN Client"
        client_reported = False
        camera_send_lock = threading.Lock()
        camera_send_pending = False
        try:
            async for message in websocket:
                try:
                    data = json.loads(message)
                except Exception:
                    continue

                cmd_type = data.get("type")
                if not authenticated:
                    if cmd_type == "auth":
                        token = str(data.get("token", "")).strip()
                        if self.group_mode or (self.auth_token and hmac.compare_digest(token, str(self.auth_token))):
                            authenticated = True
                            self.clients.add(websocket)
                            if self.on_client_callback:
                                self.on_client_callback(client_id, True)
                                client_reported = True
                            await websocket.send(json.dumps({"type": "auth_response", "authenticated": True, "message": "Access granted"}))
                            continue
                        else:
                            await websocket.send(json.dumps({"type": "auth_response", "authenticated": False, "message": "Invalid Security Key"}))
                            await websocket.close()
                            return
                    else:
                        await websocket.send(json.dumps({"type": "auth_response", "authenticated": False, "message": "Authentication required"}))
                        await websocket.close()
                        return

                def _respond(resp_dict):
                    nonlocal camera_send_pending
                    if self.loop and self.loop.is_running():
                        try:
                            payload = json.dumps(resp_dict)
                            is_camera_frame = resp_dict.get("type") == "camera_frame_response"
                            if is_camera_frame:
                                with camera_send_lock:
                                    if camera_send_pending:
                                        return
                                    camera_send_pending = True

                            async def _send():
                                nonlocal camera_send_pending
                                try:
                                    await websocket.send(payload)
                                finally:
                                    if is_camera_frame:
                                        with camera_send_lock:
                                            camera_send_pending = False

                            future = asyncio.run_coroutine_threadsafe(_send(), self.loop)
                            def _report_send_error(done_future):
                                try:
                                    done_future.result()
                                except Exception as e:
                                    if is_camera_frame:
                                        with camera_send_lock:
                                            camera_send_pending = False
                                    print(f"[-] WebSocket response write failed: {e}")
                            future.add_done_callback(_report_send_error)
                        except Exception as e:
                            if resp_dict.get("type") == "camera_frame_response":
                                with camera_send_lock:
                                    camera_send_pending = False
                            print(f"[-] Could not serialize WebSocket response: {e}")

                if self.command_handler:
                    # Media queries use asyncio/WinRT and process, camera, and
                    # audio commands may block. Never run them on the socket's
                    # event loop: that loop must keep servicing WebSocket
                    # ping/pong frames while a command is working.
                    await asyncio.to_thread(
                        self.command_handler,
                        data,
                        addr=("WebSocket", 0),
                        responder=_respond,
                    )
        except Exception:
            pass
        finally:
            # In a device group this packet has no member session, so the dispatcher would refuse
            # it; Server._on_ws_client does the clean-up instead.
            if authenticated and self.command_handler and not self.group_mode:
                try:
                    self.command_handler({"type": "disconnect"}, addr=("WebSocket", 0))
                except Exception as e:
                    print(f"[-] Could not release WebSocket input state: {e}")
            self.clients.discard(websocket)
            if client_reported and self.on_client_callback:
                self.on_client_callback(client_id, False)

    def broadcast(self, data_dict):
        if not self.clients or not self.loop or not self.loop.is_running():
            return
        payload = json.dumps(data_dict)
        for client in list(self.clients):
            try:
                asyncio.run_coroutine_threadsafe(client.send(payload), self.loop)
            except Exception:
                pass

    def stop(self):
        self.running = False


class PhoneCameraReceiver:
    """Manages live incoming video frames streamed from the Android phone camera."""
    def __init__(self):
        self._lock = threading.Lock()
        self.is_active = False
        self.latest_jpeg = None
        self.latest_timestamp = 0.0
        self.width = 640
        self.height = 360
        self.lens = "back"
        self.orientation = "landscape"
        self.rotation_degrees = 0
        self.mirror_horizontal = False
        self.frame_count = 0
        self.bytes_received = 0
        self.fps = 0.0
        self.bitrate_kbps = 0.0
        self._fps_window = []
        self._bitrate_window = []
        self.on_frame_callbacks = []
        self.virtual_cam = None
        self.virtual_cam_status = "MJPEG_STREAM"
        self.virtual_cam_error = "DirectShow/MediaFoundation stream active at /phone_cam/mjpeg"
        dirs = get_btmouse_media_dirs()
        self.videos_dir = dirs["videos"]
        self.snapshots_dir = dirs["snapshots"]
        self.recording = False
        self._video_writer = None
        self.current_recording_path = None

    def register_callback(self, callback):
        with self._lock:
            if callback not in self.on_frame_callbacks:
                self.on_frame_callbacks.append(callback)

    def unregister_callback(self, callback):
        with self._lock:
            if callback in self.on_frame_callbacks:
                self.on_frame_callbacks.remove(callback)

    def rotate_90(self):
        with self._lock:
            self.rotation_degrees = (self.rotation_degrees + 90) % 360
            return self.rotation_degrees

    def start_recording(self):
        with self._lock:
            if self.recording:
                return self.current_recording_path
            os.makedirs(self.videos_dir, exist_ok=True)
            ts = time.strftime("%Y%m%d_%H%M%S")
            self.current_recording_path = os.path.join(self.videos_dir, f"phone_cam_{ts}.mp4")
            self.recording = True
            self._video_writer = None
            return self.current_recording_path

    def stop_recording(self):
        with self._lock:
            self.recording = False
            writer = self._video_writer
            self._video_writer = None
            path = self.current_recording_path
        if writer is not None:
            try:
                writer.release()
            except Exception:
                pass
        if path and os.path.isfile(path):
            threading.Thread(target=ensure_android_playable_mp4, args=(path,), daemon=True).start()
        return path

    def start(self, lens="back", width=640, height=360, orientation=None):
        with self._lock:
            self._release_virtual_cam()
            self.is_active = True
            self.lens = lens
            self.width = width
            self.height = height
            self.orientation = orientation or ("portrait" if height > width else "landscape")
            self.frame_count = 0
            self.bytes_received = 0
            self._fps_window.clear()
            self._bitrate_window.clear()
            self._init_virtual_cam(width, height)

    def stop(self):
        self.stop_recording()
        with self._lock:
            self.is_active = False
            self.latest_jpeg = None
            self._release_virtual_cam()

    def _transform_jpeg_if_needed(self, raw_jpeg):
        rot = self.rotation_degrees % 360
        mirror = self.mirror_horizontal
        if rot == 0 and not mirror:
            return raw_jpeg, self.width, self.height
        try:
            from PIL import Image, ImageOps
            import io
            img = Image.open(io.BytesIO(raw_jpeg))
            if mirror:
                img = ImageOps.mirror(img)
            if rot == 90:
                img = img.transpose(Image.Transpose.ROTATE_270)
            elif rot == 180:
                img = img.transpose(Image.Transpose.ROTATE_180)
            elif rot == 270:
                img = img.transpose(Image.Transpose.ROTATE_90)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=82)
            return out.getvalue(), img.width, img.height
        except Exception:
            return raw_jpeg, self.width, self.height

    def update_frame(self, raw_jpeg, width=None, height=None, lens=None, orientation=None):
        if not raw_jpeg:
            return
        now = time.monotonic()
        with self._lock:
            if width and width > 0:
                self.width = width
            if height and height > 0:
                self.height = height
            if lens:
                self.lens = lens

        processed_jpeg, eff_w, eff_h = self._transform_jpeg_if_needed(raw_jpeg)

        with self._lock:
            self.is_active = True
            self.latest_jpeg = processed_jpeg
            self.latest_timestamp = now
            self.width = eff_w
            self.height = eff_h
            self.orientation = orientation or ("portrait" if eff_h > eff_w else "landscape")
            self.frame_count += 1
            frame_len = len(processed_jpeg)
            self.bytes_received += frame_len

            self._fps_window.append(now)
            self._bitrate_window.append((now, frame_len))
            cutoff = now - 2.0
            self._fps_window = [t for t in self._fps_window if t >= cutoff]
            self._bitrate_window = [item for item in self._bitrate_window if item[0] >= cutoff]

            if len(self._fps_window) > 1:
                dt = self._fps_window[-1] - self._fps_window[0]
                self.fps = round((len(self._fps_window) - 1) / dt, 1) if dt > 0 else 0.0
                total_bytes = sum(b for _, b in self._bitrate_window)
                self.bitrate_kbps = round((total_bytes * 8 / 1000.0) / dt, 1) if dt > 0 else 0.0

            callbacks = list(self.on_frame_callbacks)
            vcam = self.virtual_cam
            is_rec = self.recording
            rec_path = self.current_recording_path

        if is_rec and rec_path:
            try:
                import numpy as np
                import cv2
                nparr = np.frombuffer(processed_jpeg, np.uint8)
                bgr = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
                if bgr is not None:
                    with self._lock:
                        if self.recording:
                            if self._video_writer is None:
                                h_f, w_f = bgr.shape[:2]
                                fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                                self._video_writer = cv2.VideoWriter(rec_path, fourcc, max(10.0, self.fps or 20.0), (w_f, h_f))
                                self._video_writer_size = (w_f, h_f)
                            if self._video_writer is not None and self._video_writer.isOpened():
                                # VideoWriter silently drops frames whose size differs from the first one.
                                self._video_writer.write(letterbox_frame(bgr, *self._video_writer_size))
            except Exception:
                pass

        for cb in callbacks:
            try:
                cb(processed_jpeg, self.width, self.height, self.lens, self.fps, self.bitrate_kbps)
            except Exception:
                pass

        if vcam:
            try:
                self._feed_virtual_cam(processed_jpeg)
            except Exception:
                pass

    def _init_virtual_cam(self, width, height):
        try:
            import pyvirtualcam
            self.virtual_cam = pyvirtualcam.Camera(width=width, height=height, fps=30, fmt=pyvirtualcam.PixelFormat.RGB)
            self.virtual_cam_status = f"ACTIVE ({self.virtual_cam.device})"
            self.virtual_cam_error = ""
        except ImportError:
            self.virtual_cam = None
            self.virtual_cam_status = "MJPEG_STREAM"
            self.virtual_cam_error = "DirectShow/MediaFoundation stream active via localhost MJPEG."
        except Exception as e:
            self.virtual_cam = None
            self.virtual_cam_status = "MJPEG_STREAM"
            self.virtual_cam_error = f"Virtual camera backend: {e}. MJPEG active."

    def _release_virtual_cam(self):
        if self.virtual_cam:
            try:
                self.virtual_cam.close()
            except Exception:
                pass
            self.virtual_cam = None
        if self.virtual_cam_status.startswith("ACTIVE"):
            self.virtual_cam_status = "IDLE"

    def _feed_virtual_cam(self, raw_jpeg):
        if not self.virtual_cam:
            return
        try:
            import numpy as np
            import cv2
            nparr = np.frombuffer(raw_jpeg, np.uint8)
            img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
            if img is not None:
                img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
                img_rgb = letterbox_frame(img_rgb, self.virtual_cam.width, self.virtual_cam.height)
                self.virtual_cam.send(img_rgb)
        except Exception:
            pass

    def get_status(self):
        with self._lock:
            return {
                "active": self.is_active,
                "width": self.width,
                "height": self.height,
                "lens": self.lens,
                "fps": self.fps,
                "bitrate_kbps": self.bitrate_kbps,
                "virtual_cam_status": self.virtual_cam_status,
                "virtual_cam_error": self.virtual_cam_error,
                "has_frame": self.latest_jpeg is not None
            }


class PhoneCameraHttpServer:
    """Lightweight HTTP server providing MJPEG stream and single-frame snapshots on localhost."""
    def __init__(self, receiver, port=8766):
        self.receiver = receiver
        self.port = port
        self.server = None
        self.thread = None
        self.running = False

    def start(self):
        if self.running:
            return
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

        receiver = self.receiver
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                if self.path in ("/phone_cam/mjpeg", "/phone_cam", "/mjpeg"):
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()

                    last_sent = None
                    try:
                        while parent.running:
                            frame = receiver.latest_jpeg
                            if frame and frame is not last_sent:
                                last_sent = frame
                                self.wfile.write(b"--frame\r\n")
                                self.wfile.write(b"Content-Type: image/jpeg\r\n")
                                self.wfile.write(f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii"))
                                self.wfile.write(frame)
                                self.wfile.write(b"\r\n")
                                self.wfile.flush()
                            time.sleep(0.02)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

                elif self.path in ("/phone_cam/snapshot.jpg", "/snapshot.jpg"):
                    frame = receiver.latest_jpeg
                    if frame:
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(frame)))
                        self.send_header("Access-Control-Allow-Origin", "*")
                        self.end_headers()
                        self.wfile.write(frame)
                    else:
                        self.send_response(503)
                        self.end_headers()
                        self.wfile.write(b"No frame available")

                elif self.path == "/phone_cam/status":
                    status = json.dumps(receiver.get_status()).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(status)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(status)
                else:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"Not Found")

        for p in range(self.port, self.port + 10):
            try:
                self.server = ThreadingHTTPServer(("127.0.0.1", p), Handler)
                self.port = p
                self.running = True
                self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="PhoneCamHttpServer")
                self.thread.start()
                break
            except OSError:
                continue

    def stop(self):
        self.running = False
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None


class Server:
    ecosystem = None
    group = None
    on_group_changed = None
    secure_sessions = None
    # Set by the window: returns the "internet_info" message for connected phones.
    internet_info = None

    def __init__(self, port=53530, discovery_port=53535, ws_port=53531, auth_token=None):
        ensure_interactive_desktop()
        self.port = port
        self.discovery_port = discovery_port
        self.ws_port = ws_port
        self.auth_token = str(auth_token or load_or_create_pairing_pin())
        self.running = False
        self.sock = None
        self.discovery_sock = None

        if HAS_PYNPUT:
            try:
                self.mouse = MouseController()
            except Exception:
                self.mouse = None
            try:
                self.keyboard = KeyboardController()
            except Exception:
                self.keyboard = None
        else:
            self.mouse = None
            self.keyboard = None

        self.last_buttons = 0
        self.last_pen_button = None
        self.pressed_keys = set()
        self.last_input_at = time.monotonic()
        self.packets_received = 0
        self.last_log_time = 0
        self.connected_client = None
        self.auth_failures = {}
        self._cmd_seq_lock = threading.Lock()
        self._last_cmd_seq = {}
        self._process_cpu_samples = {}
        self._query_cache = {}
        self._query_cache_lock = threading.Lock()
        self._query_cache_key_locks = {}
        self._apps_refresh_lock = threading.Lock()
        self._apps_refresh_waiters = {}
        self._apps_refresh_running = False
        self._async_query_lock = threading.Lock()
        self._async_query_waiters = {}
        self._async_query_running = set()
        self._snapshot_transfers = {}
        self._snapshot_transfer_lock = threading.Lock()
        self._recording_download_acks = {}
        self._recording_download_lock = threading.Lock()
        self._active_recording_downloads = set()
        self._recording_download_cancels = {}
        self._recording_download_names = {}
        self._recording_download_owners = {}
        self._hardware_metrics_lock = threading.Lock()
        self._hardware_metrics = dict(hardware_metrics.UNKNOWN)
        self._stats_wanted = threading.Event()
        self._stats_wanted_at = 0.0
        self._performance_sampler_stop = None
        self._camera_stream_owner = None
        self._camera_stream_owner_lock = threading.Lock()
        self._media_operation_lock = threading.Lock()
        self._screen_capture_lock = threading.Lock()
        self._last_screen_query_at = 0.0
        self._screen_sharing_stopped = False
        self.screen_preview_allowed = load_screen_preview_allowed()
        self.unlock_over_internet = load_unlock_over_internet()
        self._unlock_failures = []
        self._unlock_busy = threading.Lock()
        self.auto_record_audio_with_video = True
        self._camera_auto_audio_recording = False
        self.on_pc_cam_frame_callback = None
        self.media_controller = MediaController(fallback_media_func=self._execute_media)

        # Bluetooth RFCOMM Server for mobile companion
        self.bt_server = BluetoothRfcommServer(self.handle_packet, on_client_callback=self._on_bt_client)

        # Remote WebSocket Server for WAN / Internet connections
        self.ws_server = RemoteWebSocketServer(port=self.ws_port, command_handler=self.handle_packet,
                                               on_client_callback=self._on_ws_client, auth_token=self.auth_token)

        # Camera & Audio Managers
        preload_numpy()
        self.camera_manager = CameraManager()
        self.audio_manager = AudioManager()
        self.live_audio_manager = LiveAudioManager(self.audio_manager.recordings_dir)
        self.phone_camera_receiver = PhoneCameraReceiver()
        self.phone_camera_http = PhoneCameraHttpServer(self.phone_camera_receiver)
        try:
            self.phone_camera_http.start()
        except Exception as e:
            print(f"[!] Could not start phone camera HTTP server: {e}")

        # Phones and tablets this PC's keyboard and mouse can move to
        self.ecosystem = Ecosystem(pc_name=socket.gethostname())
        self.secure_sessions = SessionStore()
        # Device group (group.py): with it, only devices in the group can use this PC, each
        # one proven by its own keys. The pairing PIN no longer lets anything in.
        self.group = None
        self._secure_nudged = {}
        try:
            from group import HAS_CRYPTO as _group_crypto
            # LANYARD_NO_GROUP=1 keeps the old PIN-only behaviour (the PIN-era tests use it).
            if _group_crypto and os.environ.get("LANYARD_NO_GROUP") != "1":
                from ecosystem import device_group
                self.group = device_group()
        except Exception as exc:
            print(f"[!] Device group unavailable: {exc}")
        self.on_group_changed = None
        if getattr(self, "ws_server", None) is not None:
            self.ws_server.group_mode = self.group is not None

        # Callbacks for PC Companion GUI
        self.on_packet_callback = None
        self.on_client_callback = None
        self.on_status_callback = None
        self.on_phone_cam_callback = None

    def _is_authorized(self, addr, data, session_device=None):
        if self.group is not None:
            # Only a group member's encrypted session counts. Bluetooth stays trusted: the
            # OS pairing already proved the phone is yours.
            return session_device is not None or bool(addr and addr[0] == "Bluetooth")
        if addr and addr[0] in ("Bluetooth", "WebSocket"):
            return True
        if not addr:
            return False
        req_token = str(data.get("token", data.get("auth_token", ""))).strip()
        return bool(req_token) and hmac.compare_digest(req_token, self.auth_token)

    # ------------------------------------------------------------------
    # Device group: joining, member handshakes, removals
    # ------------------------------------------------------------------
    def _handle_group_preauth(self, cmd_type, data, addr, respond, session_device):
        """Messages a device may send before it's in a member session. True when handled."""
        if cmd_type == "key_exchange":
            if data.get("v") != 2:
                respond({"type": "auth_error", "message": "Update Lanyard on this device, then scan the QR on the PC's Connect page."})
                return True
            reply = self.secure_sessions.handshake_v2(data, self.group)
            if reply:
                respond(reply)
                if reply.get("ok"):
                    dev = self.group.members()
                    name = next((m["name"] for m in dev if m["id"] == data.get("id")), "Android device")
                    self.connected_client = f"{name} ({addr[0]})" if addr else name
                    self._note_client_activity(addr, name)
                    if self.on_client_callback:
                        self.on_client_callback(self.connected_client, True)
            return True
        if cmd_type == "group_join":
            if not self._auth_attempt_allowed(addr):
                return True
            reply, added = self.group.accept_join(data)
            if not reply.get("ok"):
                self._record_auth_failure(addr)
            respond(reply)
            if added:
                print(f"[+] {added['name']} joined this PC's device group")
                self._after_group_change({"type": "group_update", "roster": self.group.roster})
            return True
        if cmd_type in ("connect", "client_connect") and session_device is None:
            # Only says the PC is here. Nothing works until the member handshake succeeds.
            respond({"type": "connect_ack", "success": True, "server_name": socket.gethostname(),
                     "secure": "group", "group_id": self.group.group_id})
            return True
        return False

    def _on_member_group_update(self, data, session_device):
        """A member changed the group (removed a device, restored from words)."""
        result = self.group.apply_update(data)
        if result is None:
            # Stale or not valid: tell the sender what's current.
            if session_device and self.ecosystem:
                self.ecosystem.registry.send(session_device, self.group.update_for(session_device))
            return
        print(f"[*] Device group updated by {session_device or 'a member'} ({result})")
        self._after_group_change(data, relayed_from=session_device)

    def remove_group_member(self, device_id):
        """Remove a device from the group (from the PC's Devices page)."""
        if self.group is None:
            return False
        upd = self.group.remove(device_id)
        if not upd:
            return False
        self._after_group_change(upd)
        return True

    def _after_group_change(self, upd, relayed_from=None):
        members = {m["id"] for m in self.group.members()}
        if self.ecosystem:
            for dev in self.ecosystem.registry.online_devices():
                device_id = dev["device_id"]
                if device_id not in members:
                    self.ecosystem.registry.send(device_id, {"type": "group_update", "roster": self.group.roster})
                    self.secure_sessions.drop_device(device_id)
                elif device_id != relayed_from:
                    self.ecosystem.registry.send(device_id, upd)
        self.secure_sessions.drop_except(members)
        threading.Thread(target=self._upload_group_backup, name="GroupBackup", daemon=True).start()
        cb = self.on_group_changed
        if cb:
            try:
                cb()
            except Exception:
                pass

    def _upload_group_backup(self):
        """Keep the sealed recovery backup on the user's Worker (if one is set up)."""
        worker = (self.ecosystem.relay_url if self.ecosystem else "") or ""
        if not worker or self.group is None:
            return
        try:
            import urllib.request
            record = self.group.backup_record()
            req = urllib.request.Request(f"{worker.rstrip('/')}/g/{record['id']}", method="PUT",
                                         data=json.dumps(record).encode("utf-8"),
                                         headers={"content-type": "application/json", "user-agent": "Lanyard"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as exc:
            print(f"[-] Could not save the group backup: {exc}")

    def group_offer(self):
        """Fields for the live join QR (a new one-time code each call)."""
        if self.group is None:
            return None
        self.group.relay_url = (self.ecosystem.relay_url if self.ecosystem else "") or ""
        _tid, fields = self.group.new_offer()
        return fields

    def _auth_attempt_allowed(self, addr):
        if not addr:
            return False
        key = addr[0]
        now = time.monotonic()
        started, attempts = self.auth_failures.get(key, (now, 0))
        if now - started >= 60:
            started, attempts = now, 0
        if attempts >= 10:
            self.auth_failures[key] = (started, attempts)
            return False
        return True

    def _record_auth_failure(self, addr):
        if not addr:
            return
        key = addr[0]
        now = time.monotonic()
        started, attempts = self.auth_failures.get(key, (now, 0))
        if now - started >= 60:
            started, attempts = now, 0
        self.auth_failures[key] = (started, attempts + 1)

    def _on_bt_client(self, client_name, is_connected):
        if is_connected:
            self.connected_client = client_name
        else:
            if self.connected_client == client_name:
                self.connected_client = None
            self._stop_camera_stream_for_client(("bluetooth", None))
        if self.on_client_callback:
            self.on_client_callback(self.connected_client, is_connected)

    def _on_ws_client(self, client_name, is_connected):
        if is_connected:
            self.connected_client = client_name
        else:
            if getattr(getattr(self, "ws_server", None), "clients", None):
                # An old socket timed out after the phone had already reconnected on a new one.
                return
            if self.connected_client == client_name:
                self.connected_client = None
            self._stop_camera_stream_for_client(("wan", None))
            if getattr(self, "group", None) is not None:
                self._end_wan_session()
        if self.on_client_callback:
            self.on_client_callback(self.connected_client, is_connected)

    def _end_wan_session(self):
        """The internet link of a group member dropped without a goodbye."""
        self._note_client_activity(("WebSocket", 0), alive=False)
        owner = ("wan", None)
        self.live_audio_manager.stop_pc_to_phone(owner)
        self.live_audio_manager.stop_phone_to_pc(owner)
        self._cancel_recording_transfers_for_client(owner)
        if not self.active_clients():
            self._release_mouse_buttons()

    TRANSPORT_LABELS = {"wifi": "Wi-Fi", "bluetooth": "Bluetooth", "wan": "Remote"}

    def _note_client_activity(self, addr, client_name=None, alive=True):
        """Record the last authenticated packet per transport; the GUI derives status from this.

        Connect/disconnect events alone are unreliable with concurrent transports: one link
        dropping (or a failover "disconnect") must not mark the phone as gone while another
        link is still carrying its pings.
        """
        seen = getattr(self, "_client_seen", None)
        if seen is None:
            seen = self._client_seen = {}
        transport = self._camera_client_key(addr)[0]
        if not alive:
            seen.pop(transport, None)
            return
        previous = seen.get(transport)
        name = client_name or (previous[0] if previous else None) or "Phone"
        seen[transport] = (name, time.monotonic())

    def active_clients(self, timeout=8.0):
        """[(transport label, client name)] for transports that heard from the phone recently."""
        now = time.monotonic()
        seen = getattr(self, "_client_seen", None) or {}
        return [
            (self.TRANSPORT_LABELS.get(transport, transport), name)
            for transport, (name, last) in list(seen.items())
            if now - last <= timeout
        ]

    @staticmethod
    def _camera_client_key(addr):
        if not addr:
            return ("unknown", None)
        transport = str(addr[0]).lower()
        if transport == "bluetooth":
            return ("bluetooth", None)
        if transport == "websocket":
            return ("wan", None)
        return ("wifi", tuple(addr))

    def _refresh_camera_stream_lease(self, addr, data=None, respond=None):
        key = self._camera_client_key(addr)
        client_session = data.get("client_session") if isinstance(data, dict) else None
        is_path_switch = isinstance(data, dict) and data.get("type") == "path_switch"
        owner_lock = getattr(self, "_camera_stream_owner_lock", None)
        if owner_lock is not None:
            with owner_lock:
                owner = getattr(self, "_camera_stream_owner", None)
                if owner and (
                    owner.get("key") == key
                    or (client_session and owner.get("client_session") == client_session)
                    or is_path_switch
                ):
                    owner["last_seen"] = time.monotonic()
                    owner["key"] = key
                    if respond is not None:
                        owner["respond"] = respond
                    if client_session and not owner.get("client_session"):
                        owner["client_session"] = client_session
        if hasattr(self, "live_audio_manager") and self.live_audio_manager:
            try:
                self.live_audio_manager.touch_owner(key, respond=respond, migrate=is_path_switch)
            except TypeError:
                self.live_audio_manager.touch_owner(key)

    def _cancel_recording_transfers_for_client(self, owner):
        with self._recording_download_lock:
            for transfer_id, transfer_owner in self._recording_download_owners.items():
                if transfer_owner == owner:
                    cancel = self._recording_download_cancels.get(transfer_id)
                    if cancel:
                        cancel.set()

    def _finalize_muxed_webcam_recording(self, video_path, audio_path):
        if video_path and audio_path:
            threading.Thread(
                target=mux_video_and_audio,
                args=(video_path, audio_path),
                name="MuxWebcamAudioVideo",
                daemon=True,
            ).start()

    def _stop_camera_stream_for_client(self, key=None):
        should_stop = False
        with self._camera_stream_owner_lock:
            owner = self._camera_stream_owner
            if owner and (key is None or owner["key"] == key):
                self._camera_stream_owner = None
                should_stop = True
        if should_stop:
            video_path = getattr(self.camera_manager, "last_recording_path", None)
            self.camera_manager.stop_stream()
            if self._camera_auto_audio_recording:
                audio_path = self.audio_manager.stop_recording()
                self._camera_auto_audio_recording = False
                self._finalize_muxed_webcam_recording(video_path, audio_path)

    def _on_camera_stream_ended(self, session_id, owner_key, respond, reason):
        with self._camera_stream_owner_lock:
            owner = self._camera_stream_owner
            if not owner or owner.get("session_id") != session_id:
                return
            active_respond = owner.get("respond") or respond
            self._camera_stream_owner = None
            stop_auto_audio = getattr(self, "_camera_auto_audio_recording", False)
            self._camera_auto_audio_recording = False
        video_path = getattr(getattr(self, "camera_manager", None), "last_recording_path", None)
        if stop_auto_audio:
            audio_path = self.audio_manager.stop_recording()
            self._finalize_muxed_webcam_recording(video_path, audio_path)
        print(f"[-] Webcam stream ended: {reason}")
        try:
            active_respond({"type": "camera_stream_status", "streaming": False, "message": reason})
        except Exception:
            pass

    def _start_camera_stream_for_client(self, addr, respond, is_websocket, client_session=None):
        self._stop_camera_stream_for_client()
        owner_key = self._camera_client_key(addr)
        session_id = secrets.token_hex(8)
        with self._camera_stream_owner_lock:
            self._camera_stream_owner = {
                "key": owner_key,
                "session_id": session_id,
                "client_session": client_session,
                "respond": respond,
                "last_seen": time.monotonic(),
            }

        recording_state = {"active": False, "error": ""}

        def _on_frame(encoded_frame):
            with self._camera_stream_owner_lock:
                cur_owner = self._camera_stream_owner
                active_respond = (cur_owner.get("respond") if cur_owner and cur_owner.get("session_id") == session_id else None) or respond
            active = bool(self.camera_manager.recording_active)
            error = self.camera_manager.last_recording_error if not active else ""
            if active != recording_state["active"] or error != recording_state["error"]:
                recording_state["active"] = active
                recording_state["error"] = error
                active_respond({"type": "camera_recording_status", "recording": active, "message": error})
            active_respond({"type": "camera_frame_response", "frame": encoded_frame, "is_streaming": True})
            if getattr(self, "on_pc_cam_frame_callback", None):
                try:
                    self.on_pc_cam_frame_callback(encoded_frame)
                except Exception:
                    pass

        max_bytes = 24 * 1024 if not is_websocket else None
        started = self.camera_manager.start_stream(
            _on_frame,
            max_width=320 if max_bytes else 640,
            quality=50 if max_bytes else 68,
            max_frame_bytes=max_bytes,
            fps=12 if max_bytes else 18,
            on_stream_end_callback=lambda reason: self._on_camera_stream_ended(
                session_id, owner_key, respond, reason
            ),
        )
        if started and self.auto_record_audio_with_video and not self.audio_manager.recording:
            ts = time.strftime("%Y%m%d_%H%M%S")
            mux_audio_target = os.path.join(self.audio_manager.recordings_dir, f"_mux_audio_{ts}_{session_id[:6]}.wav")
            try:
                audio_path = self.audio_manager.start_recording(target_path=mux_audio_target)
            except TypeError:
                audio_path = self.audio_manager.start_recording()
            with self._camera_stream_owner_lock:
                owner = self._camera_stream_owner
                still_active = bool(owner and owner.get("session_id") == session_id)
                self._camera_auto_audio_recording = bool(audio_path) and still_active
            if audio_path and not still_active:
                self.audio_manager.stop_recording()
            if not audio_path:
                print(f"[-] Could not record PC microphone with webcam session: {self.audio_manager.last_error}")
        elif not started:
            with self._camera_stream_owner_lock:
                if self._camera_stream_owner and self._camera_stream_owner.get("session_id") == session_id:
                    self._camera_stream_owner = None

        response = {
            "type": "camera_stream_status",
            "streaming": bool(started),
            "recording_enabled": bool(self.camera_manager.auto_record_enabled),
            "recording": bool(self.camera_manager.recording_active),
        }
        if started and self.camera_manager.last_recording_error:
            response["message"] = self.camera_manager.last_recording_error
        respond(response)

    def _send_camera_snapshot(self, addr, respond, is_websocket):
        # Camera drivers can block while waking or capturing. Keep that work
        # away from the UDP receive loop so input and heartbeat packets flow.
        b64 = self.camera_manager.get_snapshot(max_width=1920, quality=92)
        if is_websocket:
            respond({"type": "camera_frame_response", "frame": b64,
                     "is_snapshot": True, "success": b64 is not None})
        elif addr and self.sock and b64:
            try:
                raw_frame = base64.b64decode(b64, validate=True)
                if not raw_frame or len(raw_frame) > 8 * 1024 * 1024:
                    raise ValueError("Snapshot exceeds the 8 MiB transfer limit")
                self._start_udp_snapshot_transfer(raw_frame, addr)
            except Exception as exc:
                self._send_udp_json({"type": "error", "message": f"Snapshot transfer failed: {exc}"}, addr)
        elif addr and self.sock:
            self._send_udp_json({"type": "camera_frame_response", "frame": None,
                                 "is_snapshot": True, "success": False}, addr)

    def _expire_udp_camera_stream(self):
        with self._camera_stream_owner_lock:
            owner = self._camera_stream_owner
            expired = bool(owner and owner["key"][0] == "wifi" and time.monotonic() - owner["last_seen"] > 30.0)
            key = owner["key"] if expired else None
        if key:
            print("[*] Wi-Fi camera client timed out; stopping webcam capture")
            self._stop_camera_stream_for_client(key)

    def get_local_ip(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "127.0.0.1"

    def get_all_ips(self):
        """Returns list of (adapter_name, ip_address) found on this machine"""
        results = []
        primary_ip = self.get_local_ip()
        results.append(("Auto (Primary)", primary_ip))

        if IS_WINDOWS:
            try:
                import subprocess
                cmd = 'powershell -NoProfile -Command "Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -notlike \'*Loopback*\' } | Select-Object -Property InterfaceAlias, IPAddress | ConvertTo-Json"'
                out = subprocess.check_output(cmd, shell=True, text=True, timeout=3)
                data = json.loads(out)
                if isinstance(data, dict):
                    data = [data]
                for item in data:
                    alias = item.get("InterfaceAlias", "Adapter")
                    ip = item.get("IPAddress", "")
                    if ip and not ip.startswith("169.254.") and ip != primary_ip:
                        results.append((alias, ip))
            except Exception:
                pass

        return results

    def start_discovery_responder(self):
        """Listens for UDP broadcast packets from Android app and responds with server details"""
        def listen_discovery():
            self.discovery_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                set_exclusive_bind(self.discovery_sock)
            except Exception:
                pass
            try:
                self.discovery_sock.bind(("", self.discovery_port))
                self.discovery_sock.settimeout(1.0)
            except Exception as e:
                print(f"[!] Warning: Could not bind discovery port {self.discovery_port}: {e}")
                return

            hostname = socket.gethostname()
            while self.running:
                try:
                    data, addr = self.discovery_sock.recvfrom(1024)
                    message = data.decode("utf-8", errors="ignore").strip()
                    if message == "BT_MOUSE_DISCOVER":
                        # Discovery is intentionally unauthenticated but never discloses the PIN.
                        reply = f"BT_MOUSE_SERVER:{hostname}:{self.port}"
                        self.discovery_sock.sendto(reply.encode("utf-8"), addr)
                        print(f"[*] Discovery ping from {addr[0]} -> Responded with '{reply}'")
                except socket.timeout:
                    continue
                except Exception:
                    break
            if self.discovery_sock:
                try:
                    self.discovery_sock.close()
                except Exception:
                    pass

        thread = threading.Thread(target=listen_discovery, daemon=True)
        thread.start()

    def handle_packet(self, data, addr=None, responder=None):
        if not isinstance(data, dict):
            return
        encrypted = False
        session_device = None
        if "enc" in data and self.secure_sessions is not None:
            session_device = self.secure_sessions.device_of(data.get("enc"))
            # Encrypted session: read it, and seal everything sent back on it.
            inner, sealer = self.secure_sessions.open(data)
            if inner is None:
                # Unknown session (this PC restarted): ask the phone to exchange keys again.
                reset = {"type": "secure_reset"}
                if responder:
                    responder(reset)
                elif addr and self.sock:
                    self._send_udp_json(reset, addr)
                return
            plain_responder = responder
            if plain_responder is None:
                if not (addr and self.sock):
                    return
                plain_responder = lambda payload: self._send_udp_json(payload, addr)  # noqa: E731
            responder = lambda payload: plain_responder(sealer(payload))  # noqa: E731
            data = inner
            encrypted = True
        cmd_type = data.get("type")

        def respond(payload):
            if responder:
                responder(payload)
            elif addr and self.sock:
                self._send_udp_json(payload, addr)

        def respond_media_state(action=None, include_preview=False, include_video_preview=False):
            # Media queries call WinRT/COM and can take seconds. Keep them off
            # the UDP input loop so mouse, keyboard, and heartbeat packets are
            # never queued behind a slow player or screenshot operation.
            if action is None:
                if not self._media_operation_lock.acquire(blocking=False):
                    return
                lock_acquired = True
            else:
                lock_acquired = False

            def _run():
                nonlocal lock_acquired
                try:
                    if action is not None:
                        self._media_operation_lock.acquire()
                        lock_acquired = True
                        action_success = bool(action())
                    else:
                        action_success = None
                    response = {"type": "media_status"}
                    response.update(self.media_controller.get_media_state(include_preview=include_preview))
                    if include_video_preview:
                        response["video_preview"] = capture_selected_media_preview()
                    if action_success is not None:
                        response["action_success"] = action_success
                    respond(response)
                except Exception as exc:
                    print(f"[-] Media command failed: {exc}")
                    respond({"type": "error", "message": f"Media command failed: {str(exc)[:160]}"})
                finally:
                    if lock_acquired:
                        self._media_operation_lock.release()

            threading.Thread(target=_run, name="MediaCommand", daemon=True).start()

        if self.group is not None and self._handle_group_preauth(cmd_type, data, addr, respond, session_device):
            return
        if session_device and cmd_type == "device_hello":
            data["device_id"] = session_device  # a member speaks only for itself

        if cmd_type in ("connect", "client_connect"):
            if not self._auth_attempt_allowed(addr):
                return
            is_valid = self._is_authorized(addr, data, session_device)
            if is_valid:
                self.auth_failures.pop(addr[0], None)
                client_name = str(data.get("client", "Android Client"))[:80]
                self.connected_client = f"{client_name} ({addr[0]})" if addr else client_name
                self._note_client_activity(addr, client_name)
                if self.on_client_callback:
                    self.on_client_callback(self.connected_client, True)
                response = {
                    "type": "connect_ack",
                    "success": True,
                    "server_name": socket.gethostname(),
                    "version": "1.9.11"
                }
            else:
                self._record_auth_failure(addr)
                response = {"type": "connect_ack", "success": False, "error": "Invalid pairing PIN"}
            respond(response)
            return

        # Every UDP operation requires the pairing PIN. RFCOMM is trusted only
        # after the OS Bluetooth session is established; WebSocket is gated by
        # its own authenticated handshake before it calls this dispatcher.
        if not self._is_authorized(addr, data, session_device):
            if self.group is not None:
                # Not in an encrypted member session yet: ask the device to start one (rate-limited).
                key = addr[0] if addr else "?"
                now = time.monotonic()
                if now - self._secure_nudged.get(key, 0) > 2.0:
                    self._secure_nudged[key] = now
                    respond({"type": "secure_reset"})
                return
            if self._auth_attempt_allowed(addr):
                self._record_auth_failure(addr)
                respond({"type": "auth_error", "message": "Pairing PIN required or invalid"})
            return

        if cmd_type == "group_update" and self.group is not None:
            self._on_member_group_update(data, session_device)
            return

        self._refresh_camera_stream_lease(addr, data, respond)
        self._note_client_activity(addr, alive=cmd_type != "disconnect")
        if cmd_type == "key_exchange" and self.secure_sessions is not None:
            reply = self.secure_sessions.handshake(data, self.auth_token)
            if reply:
                respond(reply)
            return

        eco = self.ecosystem
        if eco:
            eco.registry.note_packet(data, respond)
            if cmd_type == "device_hello":
                eco.handle_hello(data, respond, addr=addr)
                if encrypted and self.internet_info:
                    # How to find this PC from another network. Only ever inside a sealed session.
                    try:
                        respond(self.internet_info())
                    except Exception as exc:
                        print(f"[-] Could not send the internet details: {exc}")
                return
            if cmd_type == "control_release":
                eco.handle_release_request(data)
                return

        if cmd_type == "ping":
            client_time = data.get("client_time")
            payload = {"type": "pong", "time": time.time()}
            if client_time is not None:
                payload["client_time"] = client_time
            respond(payload)
            return

        if cmd_type in ("disconnect", "path_switch"):
            self._release_mouse_buttons()
            if cmd_type == "path_switch":
                respond({"type": "path_switch_ack", "success": True})
                return
            if hasattr(self, "phone_camera_receiver") and self.phone_camera_receiver:
                self.phone_camera_receiver.stop()
            if self.ecosystem:
                self.ecosystem.handle_release_request(data)
                self.ecosystem.registry.forget_session(data)
            owner_key = self._camera_client_key(addr)
            self._stop_camera_stream_for_client(owner_key)
            self.live_audio_manager.stop_pc_to_phone(owner_key)
            self.live_audio_manager.stop_phone_to_pc(owner_key)
            self._cancel_recording_transfers_for_client(owner_key)
            if self.connected_client and self.on_client_callback:
                self.on_client_callback(self.connected_client, False)
            self.connected_client = None
            return

        # Sequence deduplication across concurrent transports (sliding window)
        seq = data.get("seq")
        if seq is not None and isinstance(seq, int) and seq > 0:
            client_session = str(data.get("client_session") or self._camera_client_key(addr))
            with self._cmd_seq_lock:
                seen_map = getattr(self, "_seen_cmd_seqs", None)
                if seen_map is None:
                    seen_map = {}
                    self._seen_cmd_seqs = seen_map
                seen = seen_map.setdefault(client_session, [])
                if seq in seen:
                    # Drop exact duplicate packet already processed on another transport
                    return
                seen.append(seq)
                if len(seen) > 512:
                    del seen[:-512]
                last_seq = self._last_cmd_seq.get(client_session, 0)
                if seq > last_seq or (last_seq - seq) >= 100_000:
                    self._last_cmd_seq[client_session] = seq

        if eco and eco.sync.handle(cmd_type, data, respond):
            return

        if self.on_packet_callback:
            try:
                self.on_packet_callback(cmd_type, addr, {"type": cmd_type})
            except Exception:
                pass

        if cmd_type == "mouse":
            dx = int(round(data.get("dx", 0)))
            dy = int(round(data.get("dy", 0)))
            btn = int(data.get("btn", 0))
            v_scroll = int(round(data.get("v_scroll", 0)))
            h_scroll = int(round(data.get("h_scroll", 0)))
            self.last_input_at = time.monotonic()

            if IS_WINDOWS:
                if dx != 0 or dy != 0:
                    send_windows_mouse_event(MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE, dx, dy, 0, 0)

                if v_scroll != 0:
                    send_windows_mouse_event(MOUSEEVENTF_WHEEL, 0, 0, v_scroll * 120, 0)

                if h_scroll != 0:
                    send_windows_mouse_event(MOUSEEVENTF_HWHEEL, 0, 0, h_scroll * 120, 0)

                if btn != self.last_buttons:
                    # Left
                    if (btn & 1) and not (self.last_buttons & 1):
                        send_windows_mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                    elif not (btn & 1) and (self.last_buttons & 1):
                        send_windows_mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

                    # Right
                    if (btn & 2) and not (self.last_buttons & 2):
                        send_windows_mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
                    elif not (btn & 2) and (self.last_buttons & 2):
                        send_windows_mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)

                    # Middle
                    if (btn & 4) and not (self.last_buttons & 4):
                        send_windows_mouse_event(MOUSEEVENTF_MIDDLEDOWN, 0, 0, 0, 0)
                    elif not (btn & 4) and (self.last_buttons & 4):
                        send_windows_mouse_event(MOUSEEVENTF_MIDDLEUP, 0, 0, 0, 0)

                    self.last_buttons = btn
            elif self.mouse:
                if dx != 0 or dy != 0:
                    self.mouse.move(dx, dy)
                if v_scroll != 0 or h_scroll != 0:
                    self.mouse.scroll(h_scroll, v_scroll)
                if btn != self.last_buttons:
                    if (btn & 1) and not (self.last_buttons & 1):
                        self.mouse.press(Button.left)
                    elif not (btn & 1) and (self.last_buttons & 1):
                        self.mouse.release(Button.left)

                    if (btn & 2) and not (self.last_buttons & 2):
                        self.mouse.press(Button.right)
                    elif not (btn & 2) and (self.last_buttons & 2):
                        self.mouse.release(Button.right)

                    if (btn & 4) and not (self.last_buttons & 4):
                        self.mouse.press(Button.middle)
                    elif not (btn & 4) and (self.last_buttons & 4):
                        self.mouse.release(Button.middle)

                    self.last_buttons = btn

        elif cmd_type in ("button", "mouse_button"):
            btn = int(data.get("btn", 0))
            self.last_input_at = time.monotonic()
            if IS_WINDOWS:
                # Left
                if (btn & 1) and not (self.last_buttons & 1):
                    send_windows_mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                elif not (btn & 1) and (self.last_buttons & 1):
                    send_windows_mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

                # Right
                if (btn & 2) and not (self.last_buttons & 2):
                    send_windows_mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
                elif not (btn & 2) and (self.last_buttons & 2):
                    send_windows_mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)

                # Middle
                if (btn & 4) and not (self.last_buttons & 4):
                    send_windows_mouse_event(MOUSEEVENTF_MIDDLEDOWN, 0, 0, 0, 0)
                elif not (btn & 4) and (self.last_buttons & 4):
                    send_windows_mouse_event(MOUSEEVENTF_MIDDLEUP, 0, 0, 0, 0)

                self.last_buttons = btn
            elif self.mouse:
                if (btn & 1) and not (self.last_buttons & 1):
                    self.mouse.press(Button.left)
                elif not (btn & 1) and (self.last_buttons & 1):
                    self.mouse.release(Button.left)

                if (btn & 2) and not (self.last_buttons & 2):
                    self.mouse.press(Button.right)
                elif not (btn & 2) and (self.last_buttons & 2):
                    self.mouse.release(Button.right)

                if (btn & 4) and not (self.last_buttons & 4):
                    self.mouse.press(Button.middle)
                elif not (btn & 4) and (self.last_buttons & 4):
                    self.mouse.release(Button.middle)

                self.last_buttons = btn

        elif cmd_type == "pen":
            # Tablet Drawing / Writing Pad mode (1:1 Touchscreen & Stylus replacement)
            action = data.get("action")  # "down", "move", "up"
            x_ratio = float(data.get("x", 0.0))
            y_ratio = float(data.get("y", 0.0))
            is_eraser = bool(data.get("eraser", False))
            if action in ("down", "move", "up"):
                self.last_input_at = time.monotonic()

            if IS_WINDOWS:
                norm_x = int(max(0.0, min(1.0, x_ratio)) * 65535)
                norm_y = int(max(0.0, min(1.0, y_ratio)) * 65535)

                btn_down = MOUSEEVENTF_RIGHTDOWN if is_eraser else MOUSEEVENTF_LEFTDOWN
                btn_up = MOUSEEVENTF_RIGHTUP if is_eraser else MOUSEEVENTF_LEFTUP

                if action == "down":
                    send_windows_mouse_event(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_MOVE_NOCOALESCE, norm_x, norm_y, 0, 0)
                    send_windows_mouse_event(btn_down, 0, 0, 0, 0)
                    self.last_pen_button = ("right" if is_eraser else "left")
                elif action == "move":
                    send_windows_mouse_event(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_MOVE_NOCOALESCE, norm_x, norm_y, 0, 0)
                elif action == "up":
                    send_windows_mouse_event(btn_up, 0, 0, 0, 0)
                    self.last_pen_button = None
            elif self.mouse:
                if action == "down":
                    pen_button = Button.right if is_eraser else Button.left
                    self.mouse.press(pen_button)
                    self.last_pen_button = pen_button
                elif action == "up":
                    pen_button = Button.right if is_eraser else Button.left
                    self.mouse.release(pen_button)
                    self.last_pen_button = None

        elif cmd_type in ("media_query", "query_media"):
            # Mobile app querying live media status, track title, progression, and volume
            respond_media_state(
                include_preview=bool(data.get("include_preview", False)),
                include_video_preview=bool(data.get("include_video_preview", False)),
            )

        elif cmd_type == "screen_query":
            self._last_screen_query_at = time.time()
            if data.get("resume"):
                self._screen_sharing_stopped = False
            if not getattr(self, "screen_preview_allowed", True):
                respond({"type": "screen_frame", "error": "Screen preview is turned off on the PC"})
            elif getattr(self, "_screen_sharing_stopped", False):
                respond({"type": "screen_frame", "error": "Sharing was stopped on the PC"})
            else:
                self._respond_screen_frame(data, respond)

        elif cmd_type == "media_seek":
            pos = float(data.get("position", 0.0))
            respond_media_state(lambda: self.media_controller.seek(pos))

        elif cmd_type == "media_toggle":
            respond_media_state(self.media_controller.toggle_play_pause)

        elif cmd_type == "media_next":
            respond_media_state(self.media_controller.next_track)

        elif cmd_type == "media_prev":
            respond_media_state(self.media_controller.prev_track)

        elif cmd_type == "set_volume":
            vol = float(data.get("volume", 0.5))
            respond_media_state(lambda: self.media_controller.set_volume(vol))

        elif cmd_type == "set_mute":
            muted = bool(data.get("mute", False))
            respond_media_state(lambda: self.media_controller.set_mute(muted))

        elif cmd_type == "launch_app":
            app_id = str(data.get("app", "")).strip()
            success = self._launch_application(app_id)
            respond({"type": "launch_app_response", "success": success, "app": app_id[:120]})

        elif cmd_type == "system_power":
            action = str(data.get("action", "")).lower().strip()
            self._handle_system_power(action)

        elif cmd_type == "unlock":
            self._handle_unlock(data, addr, respond, encrypted)

        elif cmd_type in ("query_apps", "query_installed_apps", "list_apps"):
            self._respond_installed_apps_async(addr, responder)

        elif cmd_type == "query_app_icons":
            items = data.get("items", [])
            if isinstance(items, list) and items:
                threading.Thread(
                    target=self._respond_app_icons_async,
                    args=(items[:60], respond),
                    daemon=True,
                ).start()

        elif cmd_type == "update_quick_apps":
            requested_paths = data.get("paths", [])
            if not isinstance(requested_paths, list) or len(requested_paths) > 150:
                respond({"type": "quick_apps_update_response", "success": False,
                         "message": "Invalid Quick Apps list"})
                return
            with self._query_cache_lock:
                cached_apps = self._query_cache.get("apps")
                discovered_apps = list(cached_apps[1]) if cached_apps and cached_apps[1] else []
            if not discovered_apps:
                try:
                    discovered_apps = self._get_installed_apps()
                except Exception:
                    discovered_apps = []
            try:
                for qa in load_quick_apps():
                    if qa.get("path") and not any(os.path.normcase(os.path.realpath(a.get("path", ""))) == os.path.normcase(os.path.realpath(qa["path"])) for a in discovered_apps):
                        discovered_apps.append(qa)
            except Exception:
                pass
            discovered_by_path = {
                os.path.normcase(os.path.realpath(app.get("path", ""))): app
                for app in (discovered_apps or [])
                if isinstance(app, dict) and app.get("path")
            }
            selected = []
            seen_paths = set()
            for requested_path in requested_paths:
                if not isinstance(requested_path, str) or len(requested_path) > 2048:
                    continue
                resolved = os.path.normcase(os.path.realpath(requested_path.strip()))
                app = discovered_by_path.get(resolved)
                if app and resolved not in seen_paths:
                    selected.append({"name": app.get("name", "App"), "path": app["path"]})
                    seen_paths.add(resolved)
            try:
                saved = save_quick_apps(selected)
                saved_paths = {os.path.normcase(os.path.realpath(app["path"])) for app in saved}
                with self._query_cache_lock:
                    if cached_apps:
                        current_apps = cached_apps[1]
                        for app in current_apps:
                            app["is_quick"] = os.path.normcase(os.path.realpath(app.get("path", ""))) in saved_paths
                        self._query_cache["apps"] = (time.monotonic(), current_apps)
                respond({
                    "type": "quick_apps_update_response",
                    "success": True,
                    "paths": [app["path"] for app in saved],
                    "message": f"Saved {len(saved)} Quick Apps on the PC",
                })
            except (OSError, ValueError) as exc:
                respond({"type": "quick_apps_update_response", "success": False,
                         "message": f"Could not save PC Quick Apps: {str(exc)[:140]}"})

        elif cmd_type in ("query_processes", "list_processes"):
            self._respond_query_async(
                "processes", 3.0, self._get_running_processes,
                "process_list_response", "processes", [], addr, responder
            )

        elif cmd_type == "kill_process":
            pid = data.get("pid")
            success, message = self._kill_process(int(pid)) if pid else (False, "Invalid process ID")
            resp = {"type": "kill_process_response", "pid": pid, "success": success, "message": message}
            if responder:
                responder(resp)
            elif addr and self.sock:
                self._send_udp_json(resp, addr)

        elif cmd_type in ("query_stats", "system_stats", "query_system_stats"):
            self._respond_query_async(
                "stats", 1.0, self._get_system_stats,
                "system_stats_response", None, {}, addr, responder
            )

        elif cmd_type == "camera_snapshot_ack":
            self._ack_udp_snapshot_transfer(data, addr)

        elif cmd_type == "recordings_list":
            respond(self._get_recordings_list())

        elif cmd_type == "live_audio_start":
            def _start_live_audio():
                owner = self._camera_client_key(addr)
                started, message = self.live_audio_manager.start_pc_to_phone(
                    owner, respond, record=bool(data.get("record", False)))
                respond({"type": "live_audio_status", "direction": "pc_to_phone",
                         "active": started, "recording": bool(started and self.live_audio_manager.capture_recorder),
                         "message": message})
            threading.Thread(target=_start_live_audio, name="StartLiveAudio", daemon=True).start()

        elif cmd_type == "live_audio_stop":
            def _stop_live_audio():
                self.live_audio_manager.stop_pc_to_phone()
                respond({"type": "live_audio_status", "direction": "pc_to_phone", "active": False})
            threading.Thread(target=_stop_live_audio, name="StopLiveAudio", daemon=True).start()

        elif cmd_type == "phone_audio_start":
            def _start_phone_audio():
                started, message = self.live_audio_manager.start_phone_to_pc(
                    self._camera_client_key(addr), record=bool(data.get("record", False)), respond=respond)
                respond({"type": "live_audio_status", "direction": "phone_to_pc",
                         "active": started, "recording": bool(started and self.live_audio_manager.output_recorder),
                         "message": message})
            threading.Thread(target=_start_phone_audio, name="StartPhoneAudio", daemon=True).start()

        elif cmd_type == "phone_audio_stop":
            def _stop_phone_audio():
                self.live_audio_manager.stop_phone_to_pc()
                respond({"type": "live_audio_status", "direction": "phone_to_pc", "active": False})
            threading.Thread(target=_stop_phone_audio, name="StopPhoneAudio", daemon=True).start()

        elif cmd_type == "phone_audio_frame":
            try:
                pcm = base64.b64decode(str(data.get("data", "")), validate=True)
                if len(pcm) == LiveAudioManager.BLOCK_SAMPLES * 2:
                    self.live_audio_manager.accept_phone_audio(self._camera_client_key(addr), pcm)
            except Exception:
                pass

        elif cmd_type == "recording_download":
            self._start_recording_download(data, addr, respond)

        elif cmd_type == "recording_stream":
            self._start_recording_download(data, addr, respond, stream_mode=True)

        elif cmd_type in ("recording_stream_stop", "recording_download_stop"):
            transfer_id = str(data.get("transfer_id", ""))
            with self._recording_download_lock:
                if transfer_id:
                    cancel = self._recording_download_cancels.get(transfer_id)
                    if cancel:
                        cancel.set()
                else:
                    stop_name = str(data.get("id", ""))
                    for active_id, active_name in self._recording_download_names.items():
                        if active_name == stop_name and (cancel := self._recording_download_cancels.get(active_id)):
                            cancel.set()

        elif cmd_type == "recording_download_ack":
            transfer_id = str(data.get("transfer_id", ""))
            index = data.get("index")
            if transfer_id and isinstance(index, int):
                with self._recording_download_lock:
                    ack = self._recording_download_acks.get((transfer_id, index))
                if ack:
                    ack.set()

        elif cmd_type == "recording_delete":
            rec_id = str(data.get("id", ""))
            path = self._recording_path(rec_id)
            if path is None:
                respond({"type": "recording_delete_error", "message": "Recording was not found"})
            elif self._is_recording_active(path):
                respond({"type": "recording_delete_error", "message": "Recording is still in progress"})
            else:
                try:
                    path.unlink()
                    respond({"type": "recording_delete_response", "id": rec_id, "success": True, "message": f"Deleted {rec_id}"})
                    respond(self._get_recordings_list())
                except OSError as exc:
                    respond({"type": "recording_delete_error", "message": f"Could not delete recording: {exc}"})

        elif cmd_type == "camera_snapshot":
            # Snapshot quality is independent of the lower-resolution live
            # preview. UDP transfers are split into MTU-safe chunks and can be
            # selectively retried; reliable transports receive one full frame.
            threading.Thread(
                target=self._send_camera_snapshot,
                args=(addr, respond, responder is not None),
                name="CameraSnapshot",
                daemon=True,
            ).start()

        elif cmd_type in ("camera_stream_start", "start_camera_stream"):
            threading.Thread(
                target=self._start_camera_stream_for_client,
                args=(addr, respond, responder is not None, data.get("client_session")),
                name="StartCameraStream",
                daemon=True,
            ).start()

        elif cmd_type in ("camera_stream_stop", "stop_camera_stream"):
            def _stop_camera():
                self._stop_camera_stream_for_client()
                respond({"type": "camera_recording_status", "recording": False})
                respond({"type": "camera_stream_status", "streaming": False, "recording": False})
            threading.Thread(target=_stop_camera, name="StopCameraStream", daemon=True).start()

        elif cmd_type in ("phone_cam_start", "start_phone_camera"):
            lens = str(data.get("lens", "back"))
            w = int(data.get("width", data.get("w", 640)))
            h = int(data.get("height", data.get("h", 360)))
            if hasattr(self, "phone_camera_receiver") and self.phone_camera_receiver:
                self.phone_camera_receiver.start(lens=lens, width=w, height=h)
            port = getattr(getattr(self, "phone_camera_http", None), "port", 8766)
            mjpeg_url = f"http://127.0.0.1:{port}/phone_cam/mjpeg"
            vcam_status = getattr(getattr(self, "phone_camera_receiver", None), "virtual_cam_status", "MJPEG_STREAM")
            vcam_err = getattr(getattr(self, "phone_camera_receiver", None), "virtual_cam_error", "")
            respond({
                "type": "phone_cam_start_ack",
                "success": True,
                "mjpeg_url": mjpeg_url,
                "virtual_cam_status": vcam_status,
                "virtual_cam_error": vcam_err
            })

        elif cmd_type in ("phone_cam_frame", "phone_camera_frame"):
            lens = str(data.get("lens", "back"))
            w = int(data.get("w", data.get("width", 0)))
            h = int(data.get("h", data.get("height", 0)))
            b64_data = data.get("frame") or data.get("data")
            if b64_data and isinstance(b64_data, str):
                try:
                    raw_jpeg = base64.b64decode(b64_data)
                    if hasattr(self, "phone_camera_receiver") and self.phone_camera_receiver:
                        self.phone_camera_receiver.update_frame(raw_jpeg, width=w, height=h, lens=lens)
                    if hasattr(self, "on_phone_cam_callback") and self.on_phone_cam_callback:
                        self.on_phone_cam_callback(raw_jpeg, w, h, lens)
                except Exception:
                    pass

        elif cmd_type in ("phone_cam_stop", "stop_phone_camera"):
            if hasattr(self, "phone_camera_receiver") and self.phone_camera_receiver:
                self.phone_camera_receiver.stop()
            respond({"type": "phone_cam_stop_ack", "success": True})

        elif cmd_type in ("audio_record_start", "start_audio_record"):
            rec_file = self.audio_manager.start_recording()
            resp = {
                "type": "audio_status_response",
                "recording": bool(rec_file),
                "file": os.path.basename(rec_file) if rec_file else "",
                "message": self.audio_manager.last_error or ""
            }
            if responder:
                responder(resp)
            elif addr and self.sock:
                self._send_udp_json(resp, addr)

        elif cmd_type in ("audio_record_stop", "stop_audio_record"):
            rec_file = self.audio_manager.stop_recording()
            resp = {"type": "audio_status_response", "recording": False, "file": os.path.basename(rec_file) if rec_file else ""}
            if responder:
                responder(resp)
            elif addr and self.sock:
                self._send_udp_json(resp, addr)

        elif cmd_type == "text":
            text = data.get("text", "")
            if text and self.keyboard:
                self.keyboard.type(text)

        elif cmd_type == "key_stroke":
            code = data.get("code")
            mod = data.get("mod", 0)
            self._execute_keystroke(code, mod)

        elif cmd_type == "key_down":
            code = data.get("code")
            mod = data.get("mod", 0)
            self._execute_key_down(code, mod)

        elif cmd_type == "key_up":
            code = data.get("code")
            mod = data.get("mod", 0)
            self._execute_key_up(code, mod)

        elif cmd_type == "media":
            code = data.get("code")
            self._execute_media(code)

    def _respond_screen_frame(self, data, respond):
        """Capture off the input loop; drop the request if a capture is already running."""
        lock = getattr(self, "_screen_capture_lock", None)
        if lock is None:
            lock = self._screen_capture_lock = threading.Lock()
        if not lock.acquire(blocking=False):
            return
        max_width = int(data.get("max_width", 960) or 960)
        max_base64 = int(data.get("max_bytes", 48000) or 48000)

        def _run():
            try:
                cursor = None
                mouse = getattr(self, "mouse", None)
                if mouse is not None:
                    try:
                        cursor = mouse.position
                    except Exception:
                        cursor = None
                frame, width, height = capture_screen_preview(cursor, max_width, max_base64)
                if frame:
                    respond({"type": "screen_frame", "frame": frame, "width": width, "height": height})
                else:
                    respond({"type": "screen_frame", "error": "Could not capture the screen"})
            finally:
                lock.release()

        threading.Thread(target=_run, name="ScreenPreview", daemon=True).start()

    def screen_viewer_active(self, within_seconds=4.0):
        """True while a phone is polling for screen frames."""
        return (not getattr(self, "_screen_sharing_stopped", False)
                and time.time() - getattr(self, "_last_screen_query_at", 0.0) < within_seconds)

    def stop_screen_sharing(self):
        """Refuse frames until the phone turns its screen view off and on again."""
        self._screen_sharing_stopped = True

    def set_screen_preview_allowed(self, allowed):
        self.screen_preview_allowed = bool(allowed)
        save_screen_preview_allowed(allowed)

    def _send_udp_json(self, resp_dict, addr):
        if addr and addr[0] in ("WebSocket", "Bluetooth"):
            # Not an address: Windows would spend seconds looking the name up, blocking every link.
            return False
        try:
            payload = json.dumps(resp_dict).encode("utf-8")
            # Room for a sealed 32 KB file chunk or camera frame; under the 65,507-byte UDP limit.
            if len(payload) <= 65000:
                self.sock.sendto(payload, addr)
                return True
            print(f"[-] Dropped oversized UDP response ({len(payload)} bytes)")
        except Exception:
            pass
        return False

    def _candidate_media_folders(self):
        folders = []
        seen = set()
        candidates = [
            getattr(getattr(self, "camera_manager", None), "videos_dir", None),
            getattr(getattr(self, "camera_manager", None), "recordings_dir", None),
            getattr(getattr(self, "audio_manager", None), "audios_dir", None),
            getattr(getattr(self, "audio_manager", None), "recordings_dir", None),
            getattr(getattr(self, "camera_manager", None), "snapshots_dir", None),
        ]
        for raw in candidates:
            if not raw:
                continue
            try:
                resolved = Path(raw).resolve()
                key = os.path.normcase(str(resolved))
                if key not in seen:
                    seen.add(key)
                    folders.append(resolved)
            except Exception:
                continue
        return folders

    def _get_recordings_list(self):
        allowed_extensions = {".wav", ".avi", ".mp4", ".m4a", ".mp3", ".webm", ".mkv", ".jpg", ".jpeg", ".png"}
        files = []
        folders = self._candidate_media_folders()
        try:
            for folder in folders:
                if not folder.exists():
                    continue
                for path in folder.iterdir():
                    if not path.is_file() or path.suffix.lower() not in allowed_extensions:
                        continue
                    if path.name.startswith("_mux_audio_"):
                        continue
                    if self._is_recording_active(path):
                        continue
                    try:
                        stat = path.stat()
                        ext = path.suffix.lower()
                        is_img = ext in {".jpg", ".jpeg", ".png"}
                        is_aud = ext in {".wav", ".m4a", ".mp3"}
                        media_type = "snapshot" if is_img else ("audio" if is_aud else "video")
                        folder_label = "Snapshots" if is_img else ("Audios" if is_aud else "Videos")
                        files.append({
                            "id": path.name,
                            "name": path.name,
                            "size": stat.st_size,
                            "modified": int(stat.st_mtime * 1000),
                            "media_type": media_type,
                            "folder": folder_label,
                        })
                    except OSError:
                        continue
        except OSError as exc:
            return {"type": "recordings_list_response", "files": [], "message": str(exc)}
        files.sort(key=lambda item: item["modified"], reverse=True)
        return {"type": "recordings_list_response", "files": files[:500]}

    def _is_recording_active(self, path):
        resolved = str(Path(path).resolve())
        return bool(
            (self.camera_manager.stream_thread and self.camera_manager.stream_thread.is_alive() and self.camera_manager.last_recording_path and
             str(Path(self.camera_manager.last_recording_path).resolve()) == resolved) or
            (self.audio_manager.recording and self.audio_manager.current_filename and
             str(Path(self.audio_manager.current_filename).resolve()) == resolved) or
            (self.live_audio_manager.capture_path and
             str(Path(self.live_audio_manager.capture_path).resolve()) == resolved) or
            (self.live_audio_manager.output_path and
             str(Path(self.live_audio_manager.output_path).resolve()) == resolved)
        )

    def _recording_path(self, recording_id):
        if not isinstance(recording_id, str) or not recording_id or len(recording_id) > 255:
            return None
        if Path(recording_id).name != recording_id:
            return None
        if Path(recording_id).suffix.lower() not in {".wav", ".avi", ".mp4", ".m4a", ".mp3", ".webm", ".mkv", ".jpg", ".jpeg", ".png"}:
            return None
        folders = self._candidate_media_folders()
        for folder in folders:
            candidate = (folder / recording_id).resolve()
            try:
                if os.path.commonpath((str(folder), str(candidate))) == str(folder) and candidate.is_file():
                    return candidate
            except (OSError, ValueError):
                continue
        return None

    def _start_recording_download(self, data, addr, respond, stream_mode=False):
        prefix = "recording_stream" if stream_mode else "recording_download"
        path = self._recording_path(data.get("id", ""))
        if path is None:
            respond({"type": f"{prefix}_error", "message": "Recording was not found"})
            return
        if self._is_recording_active(path):
            respond({"type": f"{prefix}_error", "message": "Recording is still in progress"})
            return
        if path.suffix.lower() == ".avi":
            try:
                path = self._convert_avi_for_phone(path)
            except Exception as exc:
                respond({"type": f"{prefix}_error", "message": f"Could not prepare this video for phone playback: {str(exc)[:140]}"})
                return
        elif path.suffix.lower() == ".mp4":
            try:
                path = Path(self._ensure_mp4_ready_for_phone(path))
            except Exception:
                pass
        try:
            size = path.stat().st_size
        except OSError:
            respond({"type": f"{prefix}_error", "message": "Recording is unavailable"})
            return
        if size <= 0 or size > 1024 * 1024 * 1024:
            respond({"type": f"{prefix}_error", "message": "Recording size is outside the 1 GiB transfer limit"})
            return
        transport = str(addr[0]).lower() if addr else "unknown"
        if transport == "websocket":
            chunk_size = 49152
        elif transport == "bluetooth":
            chunk_size = 8192
        else:
            # Use 16 KB chunks over Wi-Fi UDP for fast video transfers while preserving 900B for small test fixtures
            chunk_size = 16384 if size > 4096 else 900
        transfer_id = secrets.token_hex(12)
        with self._recording_download_lock:
            if len(self._active_recording_downloads) >= 3:
                respond({"type": f"{prefix}_error", "message": "Too many active recording downloads"})
                return
            self._active_recording_downloads.add(transfer_id)
            cancel = threading.Event()
            self._recording_download_cancels[transfer_id] = cancel
            self._recording_download_names[transfer_id] = path.name
            self._recording_download_owners[transfer_id] = self._camera_client_key(addr)
        threading.Thread(
            target=self._recording_download_worker,
            args=(path, size, chunk_size, transfer_id, transport, respond, stream_mode, cancel),
            daemon=True,
        ).start()

    def _ensure_mp4_ready_for_phone(self, source_path):
        """Ensure an MP4 file uses H.264 +faststart before transferring to Android."""
        source_path = Path(source_path)
        marker = source_path.with_name(f".{source_path.name}.h264_ok")
        if marker.is_file() and marker.stat().st_mtime >= source_path.stat().st_mtime:
            return source_path
        ensure_android_playable_mp4(str(source_path))
        try:
            marker.write_text("ok", encoding="utf-8")
        except OSError:
            pass
        return source_path

    def _convert_avi_for_phone(self, source_path):
        """Convert older MJPEG AVI webcam files to a phone-friendly MP4 once."""
        import cv2
        source_path = Path(source_path)
        target = source_path.with_name(f"{source_path.stem}.phone.mp4")
        if target.is_file() and target.stat().st_mtime >= source_path.stat().st_mtime and target.stat().st_size > 1024:
            return target
        temporary = source_path.with_name(f"{source_path.stem}.phone.tmp.mp4")
        temporary.unlink(missing_ok=True)
        capture = cv2.VideoCapture(str(source_path))
        writer = None
        frames_written = 0
        try:
            if not capture.isOpened():
                raise RuntimeError("the AVI video codec could not be opened")
            fps = capture.get(cv2.CAP_PROP_FPS)
            fps = max(1.0, min(60.0, fps if fps and fps > 0 else 15.0))
            while True:
                ok, frame = capture.read()
                if not ok:
                    break
                if writer is None:
                    height, width = frame.shape[:2]
                    writer = cv2.VideoWriter(
                        str(temporary), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height)
                    )
                    if not writer.isOpened():
                        raise RuntimeError("the PC does not have an MP4 video encoder")
                writer.write(frame)
                frames_written += 1
        except Exception:
            capture.release()
            if writer is not None:
                writer.release()
            temporary.unlink(missing_ok=True)
            raise
        finally:
            capture.release()
            if writer is not None:
                writer.release()
        if frames_written < 1 or not temporary.is_file() or temporary.stat().st_size <= 1024:
            temporary.unlink(missing_ok=True)
            raise RuntimeError("the AVI file contains no readable video frames")
        try:
            temporary.replace(target)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return target

    def _recording_download_worker(self, path, size, chunk_size, transfer_id, transport, respond, stream_mode=False, cancel=None):
        prefix = "recording_stream" if stream_mode else "recording_download"

        def wait_for_ack(ack, timeout):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if cancel and cancel.is_set():
                    return False
                if ack.wait(min(0.1, max(0.0, deadline - time.monotonic()))):
                    return True
            return False

        try:
            digest = hashlib.sha256()
            with path.open("rb") as source:
                while True:
                    if cancel and cancel.is_set():
                        return
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    digest.update(block)
            if path.stat().st_size != size:
                raise OSError("Recording changed before download started")
            chunk_count = (size + chunk_size - 1) // chunk_size
            start_message = {
                "type": f"{prefix}_start",
                "transfer_id": transfer_id,
                "id": path.name,
                "name": path.name,
                "size": size,
                "chunk_size": chunk_size,
                "chunk_count": chunk_count,
                "sha256": digest.hexdigest(),
            }
            start_ack_key = (transfer_id, -1)
            start_acknowledged = False
            for _attempt in range(5):
                if cancel and cancel.is_set():
                    return
                start_ack = threading.Event()
                with self._recording_download_lock:
                    self._recording_download_acks[start_ack_key] = start_ack
                respond(start_message)
                if wait_for_ack(start_ack, 0.8 if transport == "wifi" else 8.0):
                    start_acknowledged = True
                    break
            with self._recording_download_lock:
                self._recording_download_acks.pop(start_ack_key, None)
            if not start_acknowledged:
                raise TimeoutError("Phone did not accept the recording download")
            with path.open("rb") as source:
                for index in range(chunk_count):
                    if cancel and cancel.is_set():
                        return
                    chunk = source.read(chunk_size)
                    if not chunk:
                        raise OSError("Recording ended before all data was transferred")
                    ack_key = (transfer_id, index)
                    acknowledged = False
                    for attempt in range(5):
                        ack = threading.Event()
                        with self._recording_download_lock:
                            self._recording_download_acks[ack_key] = ack
                        respond({
                            "type": f"{prefix}_chunk",
                            "transfer_id": transfer_id,
                            "index": index,
                            "data": base64.b64encode(chunk).decode("ascii"),
                        })
                        if wait_for_ack(ack, 0.8 if transport == "wifi" else 8.0):
                            acknowledged = True
                            break
                    with self._recording_download_lock:
                        self._recording_download_acks.pop(ack_key, None)
                    if not acknowledged:
                        raise TimeoutError(f"Phone did not acknowledge recording chunk {index + 1}/{chunk_count}")
            respond({"type": f"{prefix}_complete", "transfer_id": transfer_id})
        except Exception as exc:
            print(f"[-] Recording download failed for {path.name}: {exc}")
            if not (cancel and cancel.is_set()):
                respond({"type": f"{prefix}_error", "transfer_id": transfer_id, "message": str(exc)[:200]})
        finally:
            with self._recording_download_lock:
                self._active_recording_downloads.discard(transfer_id)
                self._recording_download_cancels.pop(transfer_id, None)
                self._recording_download_names.pop(transfer_id, None)
                self._recording_download_owners.pop(transfer_id, None)
                stale = [key for key in self._recording_download_acks if key[0] == transfer_id]
                for key in stale:
                    self._recording_download_acks.pop(key, None)

    def _start_udp_snapshot_transfer(self, raw_frame, addr):
        chunk_size = 900
        chunks = [raw_frame[offset:offset + chunk_size] for offset in range(0, len(raw_frame), chunk_size)]
        snapshot_id = secrets.token_hex(12)
        now = time.monotonic()
        with self._snapshot_transfer_lock:
            expired = [key for key, value in self._snapshot_transfers.items() if now - value["created"] > 45.0]
            for key in expired:
                self._snapshot_transfers.pop(key, None)
            # Bound retained image data to at most two recent snapshots.
            while len(self._snapshot_transfers) >= 2:
                oldest = min(self._snapshot_transfers, key=lambda key: self._snapshot_transfers[key]["created"])
                self._snapshot_transfers.pop(oldest, None)
            self._snapshot_transfers[snapshot_id] = {
                "addr": addr,
                "chunks": chunks,
                "created": now,
                "total_bytes": len(raw_frame),
            }
        self._send_udp_json({
            "type": "camera_snapshot_start",
            "snapshot_id": snapshot_id,
            "chunk_count": len(chunks),
            "total_bytes": len(raw_frame),
            "sha256": hashlib.sha256(raw_frame).hexdigest(),
        }, addr)
        threading.Thread(
            target=self._send_udp_snapshot_chunks,
            args=(snapshot_id, list(range(len(chunks)))),
            daemon=True,
        ).start()

    def _send_udp_snapshot_chunks(self, snapshot_id, indexes):
        with self._snapshot_transfer_lock:
            transfer = self._snapshot_transfers.get(snapshot_id)
            if not transfer:
                return
            addr = transfer["addr"]
            chunks = transfer["chunks"]
            created = transfer["created"]
        for offset, index in enumerate(indexes):
            if time.monotonic() - created > 45.0:
                return
            if index < 0 or index >= len(chunks):
                continue
            chunk = chunks[index]
            self._send_udp_json({
                "type": "camera_snapshot_chunk",
                "snapshot_id": snapshot_id,
                "index": index,
                "data": base64.b64encode(chunk).decode("ascii"),
            }, addr)
            if offset % 16 == 15:
                time.sleep(0.001)

    def _ack_udp_snapshot_transfer(self, data, addr):
        snapshot_id = str(data.get("snapshot_id", ""))
        if not snapshot_id or len(snapshot_id) > 32 or not addr:
            return
        try:
            bitmap = base64.b64decode(str(data.get("received_bitmap", "")), validate=True)
        except Exception:
            return
        with self._snapshot_transfer_lock:
            transfer = self._snapshot_transfers.get(snapshot_id)
            if not transfer or transfer["addr"] != addr or time.monotonic() - transfer["created"] > 45.0:
                self._snapshot_transfers.pop(snapshot_id, None)
                return
            chunks = transfer["chunks"]
            if len(bitmap) != (len(chunks) + 7) // 8:
                return
            missing = [index for index in range(len(chunks)) if not (bitmap[index // 8] & (1 << (index % 8)))]
            if not missing:
                self._snapshot_transfers.pop(snapshot_id, None)
                return
        threading.Thread(target=self._send_udp_snapshot_chunks, args=(snapshot_id, missing), daemon=True).start()

    def _release_mouse_buttons(self):
        buttons = self.last_buttons
        if buttons and IS_WINDOWS:
            for mask, flag in ((1, MOUSEEVENTF_LEFTUP), (2, MOUSEEVENTF_RIGHTUP), (4, MOUSEEVENTF_MIDDLEUP)):
                if buttons & mask:
                    send_windows_mouse_event(flag, 0, 0, 0, 0)
        elif buttons and self.mouse:
            for mask, button in ((1, Button.left), (2, Button.right), (4, Button.middle)):
                if buttons & mask:
                    try:
                        self.mouse.release(button)
                    except Exception:
                        pass
        self.last_buttons = 0

        if self.last_pen_button is not None:
            try:
                if IS_WINDOWS:
                    flag = MOUSEEVENTF_RIGHTUP if self.last_pen_button == "right" else MOUSEEVENTF_LEFTUP
                    send_windows_mouse_event(flag, 0, 0, 0, 0)
                elif self.mouse:
                    self.mouse.release(self.last_pen_button)
            except Exception:
                pass
            self.last_pen_button = None

        keyboard = getattr(self, "keyboard", None)
        pressed_keys = getattr(self, "pressed_keys", None)
        if keyboard and pressed_keys:
            for key in tuple(pressed_keys):
                try:
                    keyboard.release(key)
                except Exception:
                    pass
            pressed_keys.clear()

    def _release_stale_inputs(self):
        if (self.last_buttons or self.last_pen_button is not None or self.pressed_keys) and time.monotonic() - self.last_input_at >= 30.0:
            self._release_mouse_buttons()
            print("[*] Released held input after 30 seconds without client input")

    def _cached_query(self, key, ttl_seconds, loader):
        now = time.monotonic()
        with self._query_cache_lock:
            cached = self._query_cache.get(key)
            if cached and now - cached[0] < ttl_seconds:
                return cached[1]
            key_lock = self._query_cache_key_locks.setdefault(key, threading.Lock())
        with key_lock:
            now = time.monotonic()
            with self._query_cache_lock:
                cached = self._query_cache.get(key)
                if cached and now - cached[0] < ttl_seconds:
                    return cached[1]
            value = loader()
            with self._query_cache_lock:
                self._query_cache[key] = (time.monotonic(), value)
            return value

    def _respond_query_async(self, cache_key, ttl_seconds, loader, response_type,
                             value_key, default_value, addr, responder=None):
        """Serve a cached snapshot now and refresh slower telemetry outside input handlers."""
        client_key = self._camera_client_key(addr)
        send = responder
        if send is None and addr and self.sock:
            send = lambda payload: self._send_udp_json(payload, addr)
        if send is None:
            return

        now = time.monotonic()
        with self._query_cache_lock:
            cached = self._query_cache.get(cache_key)
            if cached and now - cached[0] < ttl_seconds:
                fresh_value = cached[1]
                stale_value = fresh_value
            else:
                fresh_value = None
                stale_value = cached[1] if cached else default_value
        if fresh_value is not None:
            payload = {"type": response_type}
            if value_key is None:
                payload.update(fresh_value)
            else:
                payload[value_key] = fresh_value
            send(payload)
            return

        with self._async_query_lock:
            self._async_query_waiters.setdefault(cache_key, {})[client_key] = send
            start_refresh = cache_key not in self._async_query_running
            if start_refresh:
                self._async_query_running.add(cache_key)
        payload = {"type": response_type, "loading": True}
        if value_key is None:
            payload.update(stale_value)
        else:
            payload[value_key] = stale_value
        send(payload)
        if start_refresh:
            threading.Thread(
                target=self._refresh_query_for_waiters,
                args=(cache_key, ttl_seconds, loader, response_type, value_key, default_value),
                name=f"Refresh-{cache_key}", daemon=True
            ).start()

    def _refresh_query_for_waiters(self, cache_key, ttl_seconds, loader, response_type,
                                  value_key, default_value):
        value = default_value
        error = ""
        try:
            value = self._cached_query(cache_key, ttl_seconds, loader)
        except Exception as exc:
            error = str(exc)
            print(f"[-] {cache_key} refresh failed: {exc}")
            with self._query_cache_lock:
                cached = self._query_cache.get(cache_key)
                if cached:
                    value = cached[1]
        with self._async_query_lock:
            waiters = list(self._async_query_waiters.pop(cache_key, {}).values())
            self._async_query_running.discard(cache_key)
        payload = {"type": response_type, "loading": False}
        if value_key is None:
            payload.update(value or {})
        else:
            payload[value_key] = value
        if error:
            payload["message"] = f"Could not refresh {cache_key}: {error[:160]}"
        for send in waiters:
            try:
                send(payload)
            except Exception as exc:
                print(f"[-] Could not deliver {cache_key} refresh: {exc}")

    def _respond_app_icons_async(self, items, respond):
        """Extract and return Windows laptop icons in UDP-safe batches for Quick Apps, Custom Apps, and Browse PC Apps."""
        batch = {}
        batch_bytes = 0
        for raw_item in items:
            key = str(raw_item or "").strip()
            if not key or len(key) > 512:
                continue
            icon_b64 = extract_windows_app_icon_base64(key)
            brand = infer_app_brand_key(key, key)
            entry = {"icon": icon_b64, "brand_key": brand}
            if not icon_b64 and not brand:
                continue
            batch[key] = entry
            batch_bytes += len(icon_b64) + len(key) + 32
            if len(batch) >= 8 or batch_bytes >= 24000:
                try:
                    respond({"type": "app_icons_response", "icons": dict(batch)})
                except Exception:
                    pass
                batch.clear()
                batch_bytes = 0
        if batch:
            try:
                respond({"type": "app_icons_response", "icons": dict(batch)})
            except Exception:
                pass

    def _respond_installed_apps_async(self, addr, responder=None):
        """Return cached apps immediately and complete slow Start Menu scans off the command path."""
        client_key = self._camera_client_key(addr)
        send = responder
        if send is None and addr and self.sock:
            send = lambda payload: self._send_udp_json(payload, addr)
        if send is None:
            return

        now = time.monotonic()
        fresh_apps = None
        with self._query_cache_lock:
            cached = self._query_cache.get("apps")
            if cached and now - cached[0] < 10.0:
                fresh_apps = cached[1]
            fallback_apps = cached[1] if cached else None
        if fresh_apps is not None:
            for payload in installed_apps_payloads(fresh_apps):
                send(payload)
            return
        if fallback_apps is None:
            try:
                fallback_apps = [dict(app, is_quick=True) for app in load_quick_apps()]
            except Exception:
                fallback_apps = []

        with self._apps_refresh_lock:
            self._apps_refresh_waiters[client_key] = send
            start_refresh = not self._apps_refresh_running
            if start_refresh:
                self._apps_refresh_running = True

        # Send existing quick apps or stale data right away; never hold the UDP
        # input loop, RFCOMM reader, or WebSocket command worker for disk scans.
        for payload in installed_apps_payloads(fallback_apps, loading=True):
            send(payload)
        if start_refresh:
            threading.Thread(
                target=self._refresh_installed_apps_for_waiters,
                name="InstalledAppsRefresh",
                daemon=True,
            ).start()

    def _refresh_installed_apps_for_waiters(self):
        apps = None
        error = ""
        try:
            apps = self._cached_query("apps", 10.0, self._get_installed_apps)
        except Exception as exc:
            error = str(exc)
            print(f"[-] Installed-app refresh failed: {exc}")
        with self._apps_refresh_lock:
            waiters = list(self._apps_refresh_waiters.values())
            self._apps_refresh_waiters.clear()
            self._apps_refresh_running = False
        if apps is None:
            with self._query_cache_lock:
                cached = self._query_cache.get("apps")
                apps = cached[1] if cached else []
        message = f"Could not refresh installed apps: {error[:160]}" if error else ""
        payloads = installed_apps_payloads(apps, message=message)
        for send in waiters:
            try:
                for payload in payloads:
                    send(payload)
            except Exception as exc:
                print(f"[-] Could not deliver installed-app refresh: {exc}")

    def _prefetch_common_queries(self):
        # Prime the first phone views without making connection handshakes wait
        # for Start Menu and process enumeration.
        for key, ttl, loader in (
            ("apps", 10.0, self._get_installed_apps),
            ("processes", 3.0, self._get_running_processes),
            ("stats", 1.0, self._get_system_stats),
        ):
            try:
                self._cached_query(key, ttl, loader)
            except Exception as exc:
                print(f"[-] Could not prefetch {key}: {exc}")

    def _get_installed_apps(self):
        apps = []
        seen = set()
        quick_paths = set()
        quick_name_by_path = {}
        if QUICK_APPS_PATH.exists():
            for app in load_quick_apps():
                rp = os.path.realpath(app["path"]).lower()
                quick_paths.add(rp)
                if app.get("name"):
                    quick_name_by_path[rp] = app["name"]
        start_paths = [
            os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs"),
            os.path.expandvars(r"%AppData%\Microsoft\Windows\Start Menu\Programs")
        ]
        for p in start_paths:
            if not os.path.exists(p):
                continue
            for root, _, files in os.walk(p):
                for f in files:
                    if f.lower().endswith(".lnk"):
                        name = os.path.splitext(f)[0]
                        clean_name = name.lower()
                        if any(skip in clean_name for skip in ["uninstall", "help", "readme", "documentation", "setup", "install"]):
                            continue
                        if clean_name not in seen:
                            seen.add(clean_name)
                            path = os.path.realpath(os.path.join(root, f))
                            apps.append({"name": name, "path": path, "is_quick": path.lower() in quick_paths})
        apps.sort(key=lambda x: x["name"].lower())
        apps = apps[:INSTALLED_APPS_LIMIT]
        if not QUICK_APPS_PATH.exists():
            seeded = load_quick_apps(apps)
            for app in seeded:
                rp = os.path.realpath(app["path"]).lower()
                quick_paths.add(rp)
                if app.get("name"):
                    quick_name_by_path[rp] = app["name"]
        for app in apps:
            rp = os.path.realpath(app["path"]).lower()
            app["is_quick"] = rp in quick_paths
            if rp in quick_name_by_path:
                app["name"] = quick_name_by_path[rp]
            app["brand_key"] = infer_app_brand_key(app.get("name", ""), app.get("path", ""))
            if app["is_quick"]:
                icon_b64 = extract_windows_app_icon_base64(app["path"])
                if icon_b64:
                    app["icon"] = icon_b64
        return apps

    def _get_running_processes(self):
        procs = []
        try:
            import psutil
            now = time.monotonic()
            logical_cpus = max(1, psutil.cpu_count() or 1)
            live_pids = set()
            for p in psutil.process_iter(['pid', 'name']):
                try:
                    info = p.info
                    pid = info.get('pid')
                    if not pid:
                        continue
                    live_pids.add(pid)
                    with p.oneshot():
                        cpu_times = p.cpu_times()
                        memory_mb = p.memory_info().rss / (1024.0 * 1024.0)
                    cpu_total = cpu_times.user + cpu_times.system
                    previous = self._process_cpu_samples.get(pid)
                    cpu_percent = 0.0
                    if previous:
                        elapsed = max(0.001, now - previous[1])
                        cpu_percent = max(0.0, (cpu_total - previous[0]) * 100.0 / elapsed / logical_cpus)
                    self._process_cpu_samples[pid] = (cpu_total, now)
                    if memory_mb >= 0.5:
                        procs.append({
                            'pid': pid,
                            'name': info.get('name') or "Unknown process",
                            'cpu': round(cpu_percent, 1),
                            'ram': round(memory_mb, 1)
                        })
                except Exception:
                    pass
            self._process_cpu_samples = {pid: sample for pid, sample in self._process_cpu_samples.items() if pid in live_pids}
            procs.sort(key=lambda x: (x['cpu'], x['ram']), reverse=True)
        except Exception as e:
            print(f"[-] Error querying processes: {e}")
        return procs[:200]

    def _get_system_stats(self):
        stats = {"cpu": 0.0, "ram": 0.0, "battery": -1, "power_plugged": True, "disk": 0.0}
        locked = is_workstation_locked()
        if locked is not None:
            stats["locked"] = locked
        try:
            import psutil
            # Measure a short interval so the first sample after app startup or
            # reconnect does not report an uninitialized zero value.
            stats["cpu"] = round(psutil.cpu_percent(interval=0.15), 1)
            stats["ram"] = round(psutil.virtual_memory().percent, 1)
            disk = psutil.disk_usage(os.path.abspath(os.sep))
            stats["disk"] = round(disk.percent, 1)
        except Exception as e:
            print(f"[-] Error querying system stats: {e}")
        try:
            import psutil
            battery = psutil.sensors_battery()
            if battery:
                stats["battery"] = round(battery.percent, 1)
                stats["power_plugged"] = bool(battery.power_plugged)
        except Exception:
            pass
        self._stats_wanted_at = time.monotonic()
        self._stats_wanted.set()
        with self._hardware_metrics_lock:
            stats.update(self._hardware_metrics)
        return stats

    def _start_performance_sampler(self):
        if not IS_WINDOWS:
            return
        self._stop_performance_sampler()
        stop = self._performance_sampler_stop = threading.Event()
        threading.Thread(target=self._sample_performance, args=(stop,), name="HardwareMetricSampler",
                         daemon=True).start()

    def _stop_performance_sampler(self):
        if self._performance_sampler_stop:
            self._performance_sampler_stop.set()
            self._stats_wanted.set()  # wakes a sleeping sampler so it can end

    def _sample_performance(self, stop):
        """Reads disk and GPU load while a phone is showing them, and sleeps the rest of the time."""
        counters = None
        try:
            while not stop.is_set():
                if time.monotonic() - self._stats_wanted_at > STATS_IDLE_SECONDS:
                    if counters:
                        counters.close()
                        counters = None
                        self._set_hardware_metrics(dict(hardware_metrics.UNKNOWN))
                    self._stats_wanted.clear()
                    # A request may have landed just before clear(); only sleep if none did.
                    if not stop.is_set() and time.monotonic() - self._stats_wanted_at > STATS_IDLE_SECONDS:
                        self._stats_wanted.wait()
                    continue
                if counters is None:
                    counters = hardware_metrics.HardwareMetrics()
                    counters.read()  # the starting point the next reading is compared with
                    stop.wait(0.5)
                metrics = counters.read()
                if metrics is not None:
                    self._set_hardware_metrics(metrics)
                stop.wait(STATS_SAMPLE_SECONDS)
        except Exception as exc:
            print(f"[-] Windows hardware metrics unavailable: {exc}")
            self._set_hardware_metrics(dict(hardware_metrics.UNKNOWN))
        finally:
            if counters:
                counters.close()

    def _set_hardware_metrics(self, metrics):
        with self._hardware_metrics_lock:
            self._hardware_metrics = metrics

    def _kill_process(self, pid):
        try:
            import psutil
            p = psutil.Process(pid)
            name = p.name()
            p.terminate()
            try:
                p.wait(timeout=3)
            except psutil.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)
            print(f"[+] Terminated process PID {pid} ({name})")
            return True, f"Ended {name} (PID {pid})"
        except psutil.NoSuchProcess:
            return True, f"Process PID {pid} had already exited"
        except Exception as e:
            print(f"[-] Could not kill PID {pid}: {e}")
            return False, f"Could not end PID {pid}: {str(e)[:140]}"

    def _launch_application(self, app_id):
        if not app_id:
            return False
        app_id_clean = str(app_id).strip()

        # Only launch discovered Windows shortcuts rooted in the two Start Menu
        # locations. Never accept arbitrary executable paths from a client.
        if IS_WINDOWS and os.path.isfile(app_id_clean) and app_id_clean.lower().endswith(".lnk"):
            real_path = os.path.realpath(app_id_clean)
            roots = [
                os.path.realpath(os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs")),
                os.path.realpath(os.path.expandvars(r"%AppData%\Microsoft\Windows\Start Menu\Programs"))
            ]
            try:
                if any(os.path.commonpath((real_path, root)).lower() == root.lower() for root in roots):
                    os.startfile(real_path)
                    print(f"[+] Launched discovered shortcut: {real_path}")
                    return True
            except (OSError, ValueError) as e:
                print(f"[-] Shortcut validation failed: {e}")
                return False

        # 2. Strict system tools mapping without shell=True
        clean_key = app_id_clean.lower()
        try:
            if clean_key == "calc":
                os.startfile("calc:")
                return True
            elif clean_key == "settings":
                os.startfile("ms-settings:")
                return True
            elif clean_key == "explorer":
                import subprocess
                subprocess.Popen(["explorer.exe"])
                return True
            elif clean_key == "taskmgr":
                import subprocess
                subprocess.Popen(["taskmgr.exe"])
                return True
            elif clean_key == "notepad":
                import subprocess
                subprocess.Popen(["notepad.exe"])
                return True
            elif clean_key in ("terminal", "cmd", "powershell") and IS_WINDOWS:
                import subprocess
                try:
                    subprocess.Popen(["wt.exe"])
                except Exception:
                    subprocess.Popen(["powershell.exe"])
                return True
            elif clean_key in ("browser", "chrome", "edge") and IS_WINDOWS:
                os.startfile("https://www.google.com")
                return True
            elif clean_key == "onenote" and IS_WINDOWS:
                os.startfile("onenote:")
                return True
            elif clean_key == "spotify" and IS_WINDOWS:
                os.startfile("spotify:")
                return True
        except Exception as e:
            print(f"[-] Safe app launch failed for {clean_key}: {e}")
            return False

        print(f"[-] Blocked unrecognized or untrusted app launch: {app_id_clean}")
        return False

    UNLOCK_FAILURE_WINDOW = 300.0
    UNLOCK_FAILURE_LIMIT = 3
    UNLOCK_COOLDOWN = 60.0

    def set_unlock_over_internet(self, allowed):
        self.unlock_over_internet = bool(allowed)
        save_unlock_over_internet(allowed)

    def _handle_unlock(self, data, addr, respond, encrypted):
        """Unlock this PC with the Windows password the phone keeps behind its fingerprint."""
        def answer(code):
            respond({"type": "unlock_result", "code": code, "success": code == "ok",
                     "message": phone_unlock.message(code)})

        link = addr[0] if addr else ""
        # Paired Bluetooth is encrypted by the radio; Wi-Fi and internet links must be sealed.
        if link != "Bluetooth" and not encrypted:
            return answer("insecure")
        if link == "WebSocket" and not getattr(self, "unlock_over_internet", False):
            return answer("internet_off")
        password = data.get("password")
        if not isinstance(password, str) or not password or len(password) > phone_unlock.PASSWORD_MAX:
            return answer("bad_request")
        now = time.time()
        failures = [t for t in self._unlock_failures if now - t < self.UNLOCK_FAILURE_WINDOW]
        self._unlock_failures = failures
        if len(failures) >= self.UNLOCK_FAILURE_LIMIT and now - failures[-1] < self.UNLOCK_COOLDOWN:
            return answer("cooldown")
        if not self._unlock_busy.acquire(blocking=False):
            return answer("busy")

        def run():
            try:
                code = phone_unlock.unlock(password)
                # Let the credential provider and Windows decide whether the unlock worked.
                # The input desktop name can report "Default" while the visible lock screen
                # is still waiting for credentials on some Windows builds.
                if code == "wrong_password":
                    self._unlock_failures.append(time.time())
                print(f"[+] Phone unlock over {link or 'Wi-Fi'}: {code}")
                answer(code)
            except Exception as exc:
                print(f"[-] Phone unlock failed: {exc}")
                answer("no_lock_screen")
            finally:
                self._unlock_busy.release()

        threading.Thread(target=run, name="PhoneUnlock", daemon=True).start()

    def _handle_system_power(self, action):
        import subprocess
        try:
            if action == "lock":
                if IS_WINDOWS:
                    u32.LockWorkStation()
                    print("[+] Workstation locked")
            elif action == "sleep":
                if IS_WINDOWS:
                    ctypes.windll.PowrProf.SetSuspendState(0, 1, 0)
                    print("[+] System sleep initiated")
            elif action == "restart":
                if IS_WINDOWS:
                    subprocess.Popen(["shutdown", "/r", "/t", "0"])
                    print("[+] System restart initiated")
            elif action == "shutdown":
                if IS_WINDOWS:
                    subprocess.Popen(["shutdown", "/s", "/t", "0"])
                    print("[+] System shutdown initiated")
        except Exception as e:
            print(f"[-] Power action error ({action}): {e}")

    def _resolve_key(self, code):
        if not HAS_PYNPUT:
            return None
        key = KEY_MAP.get(code)
        if key:
            return key
        if 0x04 <= code <= 0x1D:  # A-Z
            return chr(ord('a') + (code - 0x04))
        elif 0x1E <= code <= 0x27:  # 1-9, 0
            return '0' if code == 0x27 else str(code - 0x1E + 1)
        return None

    def _execute_key_down(self, code, mod):
        if not self.keyboard:
            return
        self.last_input_at = time.monotonic()
        if mod & 1:
            self._press_key(Key.ctrl)
        if mod & 2:
            self._press_key(Key.shift)
        if mod & 4:
            self._press_key(Key.alt)
        if mod & 8:
            self._press_key(Key.cmd)
        key = self._resolve_key(code)
        if key:
            self._press_key(key)

    def _press_key(self, key):
        if key not in self.pressed_keys:
            self.keyboard.press(key)
            self.pressed_keys.add(key)

    def _execute_key_up(self, code, mod):
        if not self.keyboard:
            return
        self.last_input_at = time.monotonic()
        key = self._resolve_key(code)
        if key and key in self.pressed_keys:
            self.keyboard.release(key)
            self.pressed_keys.discard(key)
        if mod & 8:
            self._release_key(Key.cmd)
        if mod & 4:
            self._release_key(Key.alt)
        if mod & 2:
            self._release_key(Key.shift)
        if mod & 1:
            self._release_key(Key.ctrl)

    def _release_key(self, key):
        if key in self.pressed_keys:
            self.keyboard.release(key)
            self.pressed_keys.discard(key)

    def _execute_keystroke(self, code, mod):
        self._execute_key_down(code, mod)
        time.sleep(0.01)
        self._execute_key_up(code, mod)

    def _execute_media(self, code):
        if not self.keyboard:
            return
        mapping = {
            0xCD: Key.media_play_pause,
            0xB5: Key.media_next,
            0xB6: Key.media_previous,
            0xE9: Key.media_volume_up,
            0xEA: Key.media_volume_down,
            0xE2: Key.media_volume_mute,
        }
        key = mapping.get(code)
        if key:
            self.keyboard.press(key)
            self.keyboard.release(key)

    def stop(self):
        self.running = False
        self._stop_performance_sampler()
        with self._recording_download_lock:
            for cancel in self._recording_download_cancels.values():
                cancel.set()
        if hasattr(self, "live_audio_manager") and self.live_audio_manager:
            try:
                self.live_audio_manager.stop_pc_to_phone()
                self.live_audio_manager.stop_phone_to_pc()
            except Exception:
                pass
        self._release_mouse_buttons()
        try:
            if self.ecosystem:
                self.ecosystem.stop()
        except Exception:
            pass
        if hasattr(self, "bt_server") and self.bt_server:
            try:
                self.bt_server.stop()
            except Exception:
                pass
        if hasattr(self, "ws_server") and self.ws_server:
            try:
                self.ws_server.stop()
            except Exception:
                pass
        if hasattr(self, "camera_manager") and self.camera_manager:
            try:
                self._stop_camera_stream_for_client()
            except Exception:
                pass
        if hasattr(self, "audio_manager") and self.audio_manager:
            try:
                self.audio_manager.stop_recording()
            except Exception:
                pass
        if hasattr(self, "phone_camera_http") and self.phone_camera_http:
            try:
                self.phone_camera_http.stop()
            except Exception:
                pass
        if hasattr(self, "phone_camera_receiver") and self.phone_camera_receiver:
            try:
                self.phone_camera_receiver.stop()
            except Exception:
                pass
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        if self.discovery_sock:
            try:
                self.discovery_sock.close()
            except Exception:
                pass
            self.discovery_sock = None
        if self.on_status_callback:
            self.on_status_callback(False)

    def start(self):
        ensure_interactive_desktop()
        self.running = True
        self._start_performance_sampler()
        threading.Thread(target=self._prefetch_common_queries, name="InitialPhoneData", daemon=True).start()
        local_ip = self.get_local_ip()
        print("=" * 60)
        print("        BT MOUSE & KEYBOARD - PC COMPANION SERVER")
        print("=" * 60)
        print(f"[*] Local PC IP Address : {local_ip}")
        print(f"[*] Input UDP Port      : {self.port}")
        print(f"[*] Auto-Discovery Port : {self.discovery_port}")
        print(f"[*] Remote WAN WS Port  : {self.ws_port}")
        print(f"[*] Pairing PIN         : {self.auth_token}")
        print(f"[*] Bluetooth RFCOMM    : Active (SPP)")
        print(f"[*] Input Backend       : {'Native Windows user32 + pynput' if IS_WINDOWS else 'pynput'}")
        print(f"[*] Status              : READY & LISTENING")
        print("=" * 60)
        print("Tips:")
        print("1. In Android App: Connect via Wi-Fi, Bluetooth (SPP), or Remote WAN!")
        print("2. Tap 'Auto-Discover PC Server' or select your PC in Bluetooth tab.")
        print("3. Press Ctrl+C to stop.\n")

        if self.on_status_callback:
            self.on_status_callback(True)

        self.start_discovery_responder()
        try:
            if self.ecosystem and self.ecosystem.start(port=self.port):
                print("[*] Keyboard & mouse sharing: Ctrl+Alt+Right/Left switches device, Ctrl+Alt+Home returns")
        except Exception as e:
            print(f"[!] Keyboard & mouse sharing unavailable: {e}")
        if hasattr(self, "bt_server") and self.bt_server:
            try:
                self.bt_server.start()
            except Exception as e:
                print(f"[!] Bluetooth RFCOMM server start note: {e}")

        if hasattr(self, "ws_server") and self.ws_server:
            try:
                self.ws_server.start()
            except Exception as e:
                print(f"[!] WebSocket server start note: {e}")

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            set_exclusive_bind(self.sock)
        except Exception:
            pass
        try:
            self.sock.bind(("0.0.0.0", self.port))
            self.sock.settimeout(0.5)
        except Exception as e:
            print(f"[!] Socket bind error: {e}")
            if self.on_status_callback:
                self.on_status_callback(False)
            return

        while self.running:
            try:
                data, addr = self.sock.recvfrom(65507)
                msg_str = data.decode("utf-8")
                parsed = json.loads(msg_str)
                self.handle_packet(parsed, addr)

                self.packets_received += 1
                now = time.time()
                if now - self.last_log_time >= 3.0:
                    if self.packets_received > 0:
                        print(f"[*] Active - Received {self.packets_received} input packets from {addr[0]}")
                    self.last_log_time = now
            except socket.timeout:
                self._release_stale_inputs()
                self._expire_udp_camera_stream()
                continue
            except KeyboardInterrupt:
                print("\n[!] Stopping server...")
                self.running = False
                break
            except Exception as e:
                if self.running:
                    print(f"[!] Error processing packet: {e}")
                    traceback.print_exc()

        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

        if self.on_status_callback:
            self.on_status_callback(False)

if __name__ == "__main__":
    server = Server()
    try:
        server.start()
    except KeyboardInterrupt:
        server.stop()
