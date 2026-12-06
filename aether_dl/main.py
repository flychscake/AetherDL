"""Entrypoint for AetherDL desktop application."""

from __future__ import annotations

import os
import sys

def main(argv: list[str] | None = None) -> int:
    effective_argv = argv if argv is not None else sys.argv
    if sys.platform == "win32":
        from .app_window_win import WindowsAetherApplication

        app = WindowsAetherApplication()
        return app.run(effective_argv)

    # Proprietary NVIDIA drivers (common on GNOME/Ubuntu) can render WebKitGTK blank
    # with the DMABUF renderer; fall back to the safe path unless the user opted in.
    if os.path.exists("/proc/driver/nvidia") and "WEBKIT_DISABLE_DMABUF_RENDERER" not in os.environ:
        os.environ["WEBKIT_DISABLE_DMABUF_RENDERER"] = "1"

    from .app_window import AetherApplication

    app = AetherApplication()
    return app.run(effective_argv)


if __name__ == "__main__":
    raise SystemExit(main())
