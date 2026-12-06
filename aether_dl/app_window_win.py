"""Windows WebView2 (pywebview) native desktop window, clipboard monitor, and notifications."""

from __future__ import annotations

import ctypes
import hashlib
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape as _xml_escape

from . import APP_ID, APP_NAME
from .bridge import Bridge
from .database import Database
from .downloader import DownloadManager
from .link_analyzer import extract_urls
from .platform_utils import data_home, is_windows, subprocess_background_kwargs
from .web_capture import CaptureSessionManager

# Win32 constants
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
_WM_NCLBUTTONDOWN = 0x00A1
_HTCAPTION = 2
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWCP_ROUND = 2


def _escape_toast_xml(text: str) -> str:
    """Escape text safely for Windows toast notification XML payloads."""
    cleaned = "".join(ch for ch in str(text or "") if ord(ch) >= 0x20 or ch in "\t\n\r")
    return _xml_escape(cleaned, {'"': "&quot;", "'": "&apos;"})


def _set_windows_app_user_model_id(app_id: str = APP_ID) -> None:
    """Register AppUserModelID so Windows taskbar pinning and toast notifications use AetherDL."""
    if not is_windows():
        return
    try:
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _win32_user32() -> Any | None:
    if not is_windows():
        return None
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_int
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = ctypes.c_int
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = ctypes.c_int
        user32.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]
        user32.IsClipboardFormatAvailable.restype = ctypes.c_int
        user32.GetClipboardData.argtypes = [ctypes.c_uint]
        user32.GetClipboardData.restype = ctypes.c_void_p
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.GetClipboardSequenceNumber.argtypes = []
        user32.GetClipboardSequenceNumber.restype = ctypes.c_uint32
        user32.ReleaseCapture.argtypes = []
        user32.ReleaseCapture.restype = ctypes.c_int
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.IsZoomed.argtypes = [ctypes.c_void_p]
        user32.IsZoomed.restype = ctypes.c_int
        return user32
    except Exception:
        return None


def _win32_kernel32() -> Any | None:
    if not is_windows():
        return None
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.restype = ctypes.c_void_p
        return kernel32
    except Exception:
        return None


def _win_clipboard_sequence() -> int:
    user32 = _win32_user32()
    if user32 is None:
        return 0
    try:
        return int(user32.GetClipboardSequenceNumber())
    except Exception:
        return 0


def _win_clipboard_get_text() -> str | None:
    """Read UTF-16 text from the Windows clipboard using 64-bit-safe ctypes."""
    user32 = _win32_user32()
    kernel32 = _win32_kernel32()
    if user32 is None or kernel32 is None:
        return None
    if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
        return None
    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)
    if not opened:
        return None
    try:
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def _win_clipboard_set_text(text: str) -> bool:
    """Write UTF-16 text to the Windows clipboard using 64-bit-safe ctypes."""
    user32 = _win32_user32()
    kernel32 = _win32_kernel32()
    if user32 is None or kernel32 is None:
        return False
    encoded = (str(text) + "\x00").encode("utf-16-le")
    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)
    if not opened:
        return False
    hmem = None
    try:
        if not user32.EmptyClipboard():
            return False
        hmem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(_CF_UNICODETEXT, hmem):
            return False
        # Ownership of hmem transfers to the OS once SetClipboardData succeeds.
        hmem = None
        return True
    except Exception:
        return False
    finally:
        if hmem:
            try:
                kernel32.GlobalFree(hmem)
            except Exception:
                pass
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def _apply_win11_dwm_style(hwnd: int, dark: bool) -> None:
    """Enable Windows 11 rounded corners and dark/light DWM chrome hints when available."""
    if not is_windows() or not hwnd:
        return
    try:
        dwmapi = ctypes.windll.dwmapi  # type: ignore[attr-defined]
        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        corner = ctypes.c_int(_DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            _DWMWA_WINDOW_CORNER_PREFERENCE,
            ctypes.byref(corner),
            ctypes.sizeof(corner),
        )
        dark_val = ctypes.c_int(1 if dark else 0)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            _DWMWA_USE_IMMERSIVE_DARK_MODE,
            ctypes.byref(dark_val),
            ctypes.sizeof(dark_val),
        )
    except Exception:
        pass


def _find_own_top_window_hwnd(title: str) -> int:
    """Locate the native HWND of our process's main window."""
    if not is_windows():
        return 0
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        target_pid = os.getpid()
        found = 0

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t)

        def _cb(hwnd: int, _lparam: int) -> int:
            nonlocal found
            if not user32.IsWindowVisible(hwnd):
                return 1
            pid = ctypes.c_uint32(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value != target_pid:
                return 1
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if buf.value == title:
                    found = int(hwnd)
                    return 0
            if not found:
                found = int(hwnd)
            return 1

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return found
    except Exception:
        return 0


class _WinJsApi:
    """Minimal JS-exposed RPC receiver for pywebview (`window.pywebview.api.post_message`)."""

    def __init__(self, window: "WindowsAetherWindow") -> None:
        self._window = window

    def post_message(self, raw_json: str) -> bool:
        self._window.on_js_message(str(raw_json or ""))
        return True


class WindowsAetherWindow:
    """Frameless Edge WebView2 desktop window implementing the AetherWindow interface."""

    def __init__(
        self,
        webview_mod: Any,
        *,
        cli_args: list[str] | None = None,
        db: Database | None = None,
    ) -> None:
        self._webview = webview_mod
        self._cli_args = list(cli_args or [])
        self._drag_rect: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        self._is_maximized = False
        self._hwnd = 0

        self.db = db if db is not None else Database()
        self.settings = self.db.load_settings()
        self.downloader = DownloadManager(self.db, self.settings)
        self.bridge = Bridge(self, self.db, self.downloader, self.settings)
        self.capture_manager = CaptureSessionManager(self, self.bridge)

        self._loaded = False
        self._closed = False
        self._state_lock = threading.Lock()
        self._pending_js: list[str] = []

        self._last_clip_hash = ""
        self._last_clip_seq = _win_clipboard_sequence()
        self._clip_seeded = False
        self._stop_event = threading.Event()

        # Serialized UI command worker so bridge events & replies execute in strict order
        # without blocking background workers or WebView2 JS API invocations.
        self._ui_queue: queue.Queue[tuple[Callable[..., Any], tuple[Any, ...]] | None] = queue.Queue()
        self._ui_worker = threading.Thread(
            target=self._ui_dispatch_loop,
            name="aether-win-ui",
            daemon=True,
        )
        self._ui_worker.start()

        self._js_api = _WinJsApi(self)
        ui_index = Path(__file__).resolve().parent / "ui" / "index.html"
        self._wv_window = self._webview.create_window(
            APP_NAME,
            url=ui_index.as_uri(),
            js_api=self._js_api,
            width=1340,
            height=860,
            min_size=(960, 640),
            resizable=True,
            frameless=True,
            easy_drag=False,
            background_color=self._bg_hex(self.settings.theme),
        )
        self._attach_window_events()

        self._clip_thread = threading.Thread(
            target=self._clipboard_monitor_loop,
            name="aether-win-clip",
            daemon=True,
        )
        self._clip_thread.start()

    @staticmethod
    def _bg_hex(theme: str) -> str:
        return "#e8f0fe" if str(theme or "").strip().lower() == "light" else "#050812"

    def _attach_window_events(self) -> None:
        events = getattr(self._wv_window, "events", None)
        if events is None:
            return
        if hasattr(events, "loaded"):
            events.loaded += self._on_loaded
        if hasattr(events, "closing"):
            events.closing += self._on_closing
        if hasattr(events, "maximized"):
            events.maximized += self._on_maximized_event
        if hasattr(events, "restored"):
            events.restored += self._on_restored_event

    def _ui_dispatch_loop(self) -> None:
        while True:
            item = self._ui_queue.get()
            if item is None:
                return
            fn, args = item
            try:
                fn(*args)
            except Exception:
                pass

    def call_on_ui_thread(self, fn: Callable[..., Any], *args: Any) -> None:
        """Schedule a callable onto the serialized Windows UI command dispatcher."""
        if self._closed:
            return
        self._ui_queue.put((fn, args))

    def on_js_message(self, raw_json: str) -> None:
        if self._closed:
            return
        self.bridge.handle_message(raw_json)

    def _resolve_hwnd(self) -> int:
        if self._hwnd:
            return self._hwnd
        native = getattr(self._wv_window, "native", None)
        handle = getattr(native, "Handle", None) if native is not None else None
        if handle is not None:
            try:
                if hasattr(handle, "ToInt64"):
                    self._hwnd = int(handle.ToInt64())
                else:
                    self._hwnd = int(handle)
            except Exception:
                self._hwnd = 0
        if not self._hwnd:
            self._hwnd = _find_own_top_window_hwnd(APP_NAME)
        return self._hwnd

    def _on_loaded(self, *_args: object) -> None:
        hwnd = self._resolve_hwnd()
        if hwnd:
            _apply_win11_dwm_style(hwnd, dark=(self.settings.theme != "light"))
        with self._state_lock:
            self._loaded = True
            queued = list(self._pending_js)
            self._pending_js.clear()
        for script in queued:
            self._run_eval_js_now(script)
        if self._cli_args:
            args = list(self._cli_args)
            self._cli_args.clear()
            threading.Thread(
                target=self._ingest_cli_args,
                args=(args,),
                name="aether-cli-args",
                daemon=True,
            ).start()

    def _ingest_cli_args(self, args: list[str]) -> None:
        collected: list[str] = []
        url_prefixes = ("http://", "https://", "ftp://", "ftps://", "magnet:", "data:")
        for arg in args:
            raw = str(arg or "").strip()
            if not raw:
                continue
            if raw.lower().startswith(url_prefixes):
                collected.append(raw)
                continue
            p = Path(raw)
            try:
                if p.is_file():
                    size = p.stat().st_size
                    if p.suffix.lower() == ".torrent" and size < 10 * 1024 * 1024:
                        self.bridge.grab_torrent_bytes(p.read_bytes(), str(p))
                        continue
                    if size < 2 * 1024 * 1024:
                        collected.append(p.read_text(encoding="utf-8", errors="replace"))
                        continue
            except OSError:
                pass
            collected.append(raw)
        joined = "\n".join(collected)
        if joined.strip():
            self.bridge.grab_links_from_text(joined, source="cli")

    def _run_eval_js_now(self, script: str) -> None:
        if self._closed:
            return
        try:
            self._wv_window.evaluate_js(script)
        except Exception:
            pass

    def eval_js(self, script: str) -> bool:
        """Evaluate JavaScript inside WebView2, buffering calls until page load completes."""
        if self._closed:
            return False
        with self._state_lock:
            if not self._loaded:
                self._pending_js.append(script)
                return False
        self._run_eval_js_now(script)
        return False

    def set_theme_bg(self, theme: str) -> bool:
        hwnd = self._resolve_hwnd()
        if hwnd:
            _apply_win11_dwm_style(hwnd, dark=(str(theme or "").strip().lower() != "light"))
        return False

    def set_drag_region(self, x1: float, x2: float, y1: float, y2: float) -> bool:
        self._drag_rect = (float(x1), float(x2), float(y1), float(y2))
        return False

    def window_begin_drag(self) -> bool:
        """Initiate native Win32 caption drag (supports Windows Snap and drag-to-restore)."""
        user32 = _win32_user32()
        hwnd = self._resolve_hwnd()
        if user32 is not None and hwnd:
            try:
                user32.ReleaseCapture()
                user32.SendMessageW(ctypes.c_void_p(hwnd), _WM_NCLBUTTONDOWN, _HTCAPTION, 0)
            except Exception:
                pass
        return False

    def _emit_maximized_state(self, is_max: bool) -> None:
        self._is_maximized = bool(is_max)
        self.bridge.emit_event("window_state_changed", {"maximized": self._is_maximized})

    def _on_maximized_event(self, *_args: object) -> None:
        self._emit_maximized_state(True)

    def _on_restored_event(self, *_args: object) -> None:
        self._emit_maximized_state(False)

    def window_minimize(self) -> bool:
        try:
            self._wv_window.minimize()
        except Exception:
            pass
        return False

    def window_toggle_maximize(self) -> bool:
        user32 = _win32_user32()
        hwnd = self._resolve_hwnd()
        currently_max = self._is_maximized
        if user32 is not None and hwnd:
            try:
                currently_max = bool(user32.IsZoomed(ctypes.c_void_p(hwnd)))
            except Exception:
                pass
        try:
            if currently_max:
                self._wv_window.restore()
                self._emit_maximized_state(False)
            else:
                self._wv_window.maximize()
                self._emit_maximized_state(True)
        except Exception:
            pass
        return False

    def window_close(self) -> bool:
        try:
            self._wv_window.destroy()
        except Exception:
            self._shutdown()
        return False

    def _clipboard_monitor_loop(self) -> None:
        while not self._stop_event.wait(0.45):
            if self._closed or not self.bridge.settings.clipboard_monitor:
                continue
            seq = _win_clipboard_sequence()
            if not self._clip_seeded:
                text = _win_clipboard_get_text()
                self._last_clip_seq = seq
                self._clip_seeded = True
                if text and len(text) <= 512_000:
                    self._last_clip_hash = hashlib.sha256(
                        text.encode("utf-8", errors="ignore")
                    ).hexdigest()
                continue
            if seq == self._last_clip_seq:
                continue
            self._last_clip_seq = seq
            text = _win_clipboard_get_text()
            if not text or len(text) > 512_000:
                continue
            digest = hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()
            if digest == self._last_clip_hash:
                continue
            self._last_clip_hash = digest
            urls = extract_urls(text)
            if urls:
                self.bridge.grab_links_from_text("\n".join(urls), source="clipboard")

    def read_clipboard_text(self, callback: Callable[[str | None], None]) -> None:
        def _worker() -> None:
            try:
                callback(_win_clipboard_get_text())
            except Exception:
                callback(None)

        threading.Thread(target=_worker, name="aether-win-clip-read", daemon=True).start()

    def seed_clipboard_monitor(self) -> bool:
        """Seed clipboard state whenever monitoring is turned on mid-session."""
        self._last_clip_seq = _win_clipboard_sequence()
        text = _win_clipboard_get_text()
        if text and len(text) <= 512_000:
            self._last_clip_hash = hashlib.sha256(
                text.encode("utf-8", errors="ignore")
            ).hexdigest()
        self._clip_seeded = True
        return False

    def copy_to_clipboard(self, text: str) -> None:
        self._last_clip_hash = hashlib.sha256(
            str(text).encode("utf-8", errors="ignore")
        ).hexdigest()
        self._clip_seeded = True
        _win_clipboard_set_text(text)
        self._last_clip_seq = _win_clipboard_sequence()

    def _dialog_type(self, kind: str) -> Any:
        file_dialog_enum = getattr(self._webview, "FileDialog", None)
        if kind == "folder":
            if file_dialog_enum is not None and hasattr(file_dialog_enum, "FOLDER"):
                return file_dialog_enum.FOLDER
            return getattr(self._webview, "FOLDER_DIALOG", 20)
        if file_dialog_enum is not None and hasattr(file_dialog_enum, "OPEN"):
            return file_dialog_enum.OPEN
        return getattr(self._webview, "OPEN_DIALOG", 10)

    def _open_file_dialog_async(
        self,
        kind: str,
        callback: Callable[[str | None], None],
        *,
        directory: str = "",
        file_types: tuple[str, ...] = (),
    ) -> None:
        def _worker() -> None:
            selected: str | None = None
            try:
                kwargs: dict[str, Any] = {}
                if directory and Path(directory).exists():
                    kwargs["directory"] = directory
                if file_types and kind != "folder":
                    kwargs["file_types"] = file_types
                res = self._wv_window.create_file_dialog(self._dialog_type(kind), **kwargs)
                if isinstance(res, (list, tuple)) and res:
                    selected = str(res[0])
                elif isinstance(res, str) and res:
                    selected = res
            except Exception:
                selected = None
            callback(selected)

        threading.Thread(target=_worker, name="aether-win-dialog", daemon=True).start()

    def pick_folder(self, initial_dir: str, callback: Callable[[str | None], None]) -> None:
        self._open_file_dialog_async("folder", callback, directory=initial_dir)

    def pick_text_file(self, callback: Callable[[str | None, str | None], None]) -> None:
        def on_path(path: str | None) -> None:
            if not path:
                callback(None, None)
                return
            callback(f"__FILE_PATH__:{path}", Path(path).name)

        self._open_file_dialog_async(
            "open",
            on_path,
            file_types=(
                "Link & Torrent Files (*.txt;*.urls;*.list;*.torrent)",
                "All files (*.*)",
            ),
        )

    def pick_cookies_file(self, callback: Callable[[str | None], None]) -> None:
        self._open_file_dialog_async(
            "open",
            callback,
            file_types=("Cookies (*.txt;*.cookies)", "All files (*.*)"),
        )

    def send_notification(self, title: str, body: str) -> None:
        """Display a native Windows toast notification without blocking the caller."""
        if not is_windows():
            return

        def _notify_worker() -> None:
            try:
                from winotify import Notification  # type: ignore[import-not-found]

                toast = Notification(app_id=APP_NAME, title=title, msg=body)
                toast.show()
                return
            except Exception:
                pass

            xml_title = _escape_toast_xml(title)
            xml_body = _escape_toast_xml(body)
            ps_script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
                "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
                f"$xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">{xml_title}</text><text id=\"2\">{xml_body}</text></binding></visual></toast>'); "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
                f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{APP_ID}').Show($toast)"
            )
            try:
                subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-NonInteractive",
                        "-WindowStyle",
                        "Hidden",
                        "-Command",
                        ps_script,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    **subprocess_background_kwargs(detached=False),
                )
            except Exception:
                pass

        threading.Thread(target=_notify_worker, name="aether-win-notify", daemon=True).start()

    def open_capture_window(
        self,
        url: str,
        *,
        save_dir: str = "",
        grabbed_id: str = "",
        replace_download_id: str = "",
        hidden_first: bool = False,
        unwrap_mode: bool = False,
    ) -> None:
        self.capture_manager.open_url(
            url,
            save_dir=save_dir or self.settings.download_dir,
            grabbed_id=grabbed_id,
            replace_download_id=replace_download_id,
            hidden_first=hidden_first,
            unwrap_mode=unwrap_mode,
        )

    def clear_capture_session(self, callback: Callable[[], None] | None = None) -> None:
        self.capture_manager.clear_session_data(on_done=callback)

    def _on_closing(self, *_args: object) -> bool:
        self._shutdown()
        return True

    def _shutdown(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self._stop_event.set()
        try:
            self._ui_queue.put_nowait(None)
        except Exception:
            pass
        try:
            self.bridge.shutdown()
        except Exception:
            pass
        try:
            self.capture_manager.close_window(force=True)
        except Exception:
            pass
        try:
            self.downloader.shutdown()
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass

    def start(self) -> int:
        """Run the Edge WebView2 event loop until the window closes."""
        storage_dir = data_home() / "aether-dl" / "webview2"
        storage_dir.mkdir(parents=True, exist_ok=True)
        start_kwargs: dict[str, Any] = {
            "gui": "edgechromium",
            "private_mode": False,
        }
        try:
            import inspect

            sig = inspect.signature(self._webview.start)
            if "storage_path" in sig.parameters:
                start_kwargs["storage_path"] = str(storage_dir)
        except Exception:
            pass
        try:
            self._webview.start(**start_kwargs)
        finally:
            self._shutdown()
        return 0


class WindowsAetherApplication:
    """Windows desktop application wrapper launching Edge WebView2 via pywebview."""

    def run(self, argv: list[str] | None = None) -> int:
        _set_windows_app_user_model_id(APP_ID)
        try:
            import webview  # type: ignore[import-not-found]
        except ImportError:
            sys.stderr.write(
                "AetherDL on Windows requires 'pywebview' (Edge WebView2).\n"
                "Install dependencies with:  pip install -r requirements.txt\n"
                "Or run:                     powershell -ExecutionPolicy Bypass -File install-windows.ps1\n"
            )
            return 1

        args = list(argv[1:]) if argv and len(argv) > 1 else []
        window = WindowsAetherWindow(webview, cli_args=args)
        return window.start()
