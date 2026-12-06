"""Cross-platform helpers: data/cache/Downloads paths, tool discovery, subprocess flags, and file/URL opening."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any


def is_windows() -> bool:
    return sys.platform == "win32"


def data_home() -> Path:
    if is_windows():
        env = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        return Path(env) if env else (Path.home() / "AppData" / "Local")
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))


def cache_home() -> Path:
    if is_windows():
        return data_home() / "aether-dl" / "cache"
    return Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "aether-dl"


def subprocess_background_kwargs(*, detached: bool = True) -> dict[str, Any]:
    """Return platform-appropriate Popen kwargs to run helper tools without popping up console windows."""
    if is_windows():
        flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        if detached:
            flags |= int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
        return {"creationflags": flags}
    return {"start_new_session": True} if detached else {}


def _windows_known_downloads_dir() -> Path | None:
    """Resolve the real Windows Downloads folder (honouring relocated paths) via SHGetKnownFolderPath."""
    if not is_windows():
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        # FOLDERID_Downloads = {374DE290-123F-4565-9164-39C4925E467B}
        fid = GUID(
            0x374DE290,
            0x123F,
            0x4565,
            (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B),
        )
        p_path = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(  # type: ignore[attr-defined]
            ctypes.byref(fid), 0, None, ctypes.byref(p_path)
        )
        try:
            if hr == 0 and p_path.value:
                return Path(p_path.value)
        finally:
            if p_path.value is not None:
                ctypes.windll.ole32.CoTaskMemFree(p_path)  # type: ignore[attr-defined]
    except Exception:
        return None
    return None


def xdg_download_dir() -> Path:
    """The user's real Downloads folder (honours XDG user-dirs on Linux and Known Folders on Windows)."""
    if is_windows():
        win_dl = _windows_known_downloads_dir()
        if win_dl is not None:
            return win_dl
        return Path.home() / "Downloads"
    env = os.environ.get("XDG_DOWNLOAD_DIR")
    if env:
        return Path(env)
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "user-dirs.dirs"
    try:
        for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("XDG_DOWNLOAD_DIR="):
                raw = shlex.split(line.split("=", 1)[1])[0]
                path = raw.replace("$HOME", str(Path.home()))
                if path and Path(path) != Path.home():
                    return Path(path)
    except (OSError, ValueError, IndexError):
        pass
    return Path.home() / "Downloads"


def _win_program_dirs() -> list[Path]:
    dirs: list[Path] = []
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "ProgramW6432"):
        val = os.environ.get(var)
        if val:
            dirs.append(Path(val))
    return dirs


def find_tool(*names: str, extra_paths: tuple[Path, ...] = ()) -> str | None:
    """First available executable among alternatives (e.g. 7z/7zz/7za/7zr)."""
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    for cand in extra_paths:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def find_7z() -> str | None:
    extra: list[Path] = []
    if is_windows():
        for root in _win_program_dirs():
            extra.append(root / "7-Zip" / "7z.exe")
            extra.append(root / "7-Zip" / "7za.exe")
    return find_tool("7z", "7zz", "7za", "7zr", "7zip", extra_paths=tuple(extra))


def find_unrar() -> str | None:
    extra: list[Path] = []
    if is_windows():
        for root in _win_program_dirs():
            extra.append(root / "WinRAR" / "UnRAR.exe")
            extra.append(root / "WinRAR" / "Rar.exe")
    return find_tool("unrar", "unrar-free", "rar", extra_paths=tuple(extra))


def find_bsdtar() -> str | None:
    """Locate bsdtar (libarchive); on Windows 10/11, System32\\tar.exe is bsdtar."""
    found = shutil.which("bsdtar")
    if found:
        return found
    if is_windows():
        sys_tar = shutil.which("tar")
        if sys_tar:
            try:
                out = subprocess.run(
                    [sys_tar, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    **subprocess_background_kwargs(detached=False),
                )
                if "bsdtar" in (out.stdout or "").lower() or "libarchive" in (out.stdout or "").lower():
                    return sys_tar
            except Exception:
                pass
    return None


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def detect_js_runtimes() -> dict[str, dict[str, str]]:
    """Discover JS runtimes (deno/node/bun/quickjs) including the active venv bin/Scripts dir."""
    bin_dirs = [Path(sys.executable).parent, Path(sys.prefix) / "bin", Path(sys.prefix) / "Scripts"]
    runtimes: dict[str, dict[str, str]] = {}
    win = is_windows()
    for runtime_name, exe_name in (
        ("deno", "deno"),
        ("node", "node"),
        ("bun", "bun"),
        ("quickjs", "qjs"),
    ):
        cand_names = (f"{exe_name}.exe", exe_name) if win else (exe_name,)
        matched = False
        for bdir in bin_dirs:
            for cname in cand_names:
                cand = bdir / cname
                if cand.is_file() and (win or os.access(cand, os.X_OK)):
                    runtimes[runtime_name] = {"path": str(cand)}
                    matched = True
                    break
            if matched:
                break
        if matched:
            continue
        found = shutil.which(exe_name)
        if found:
            runtimes[runtime_name] = {"path": found}
    return runtimes


def open_path(path: str | Path) -> bool:
    """Open a file or folder with the user's default handler on Windows or Linux."""
    target = Path(path)
    if is_windows():
        try:
            os.startfile(str(target))  # type: ignore[attr-defined]
            return True
        except OSError:
            return False
    uri = target.resolve().as_uri()
    try:
        import gi

        from gi.repository import Gio

        if Gio.AppInfo.launch_default_for_uri(uri, None):
            return True
    except Exception:  # noqa: BLE001
        pass
    for cmd in (["xdg-open", str(target)], ["gio", "open", str(target)], ["gnome-open", str(target)], ["kde-open", str(target)]):
        if shutil.which(cmd[0]):
            try:
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return True
            except OSError:
                continue
    return False


def open_url(url: str) -> bool:
    """Open an http(s) URL in the user's default browser on Windows or Linux."""
    if is_windows():
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        except OSError:
            return bool(webbrowser.open(url))
    opener = shutil.which("xdg-open") or shutil.which("gio")
    if opener:
        cmd = [opener, "open", url] if Path(opener).name == "gio" else [opener, url]
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True
        except OSError:
            pass
    return bool(webbrowser.open(url))
