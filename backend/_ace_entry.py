"""Nuitka entry point — serves ACE Studio (backend API + built React frontend) from a single
standalone executable, so recipients need NOTHING installed (no Python, no Node).

Uses the app OBJECT (not the "app.main:app" import string) so there is no dynamic import for
Nuitka to miss, and no reload machinery. The built frontend lives in ./frontend/dist next to
the .exe; writable state (the SQLite db, caches, logs) is created in ./data next to the .exe.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import webbrowser
from pathlib import Path


def _open_browser(host: str, port: int) -> None:
    time.sleep(2.0)
    try:
        webbrowser.open(f"http://{host}:{port}/")
    except Exception:
        pass


def _set_window_title() -> None:
    """Give the process and its console the ACE identity used by the Windows taskbar."""
    try:
        if os.name == "nt":
            import ctypes
            shell32=ctypes.windll.shell32; user32=ctypes.windll.user32; kernel32=ctypes.windll.kernel32
            shell32.SetCurrentProcessExplicitAppUserModelID("ACEStudio.Desktop")
            kernel32.SetConsoleTitleW("ACE Studio")
            root=Path(getattr(sys,"_MEIPASS",Path(__file__).resolve().parents[1]))
            icon_path=root/"build"/"ace-studio.ico"
            if icon_path.exists():
                IMAGE_ICON,LR_LOADFROMFILE,WM_SETICON=1,0x10,0x80
                hwnd=kernel32.GetConsoleWindow()
                big=user32.LoadImageW(None,str(icon_path),IMAGE_ICON,32,32,LR_LOADFROMFILE)
                small=user32.LoadImageW(None,str(icon_path),IMAGE_ICON,16,16,LR_LOADFROMFILE)
                if hwnd and big: user32.SendMessageW(hwnd,WM_SETICON,1,big)
                if hwnd and small: user32.SendMessageW(hwnd,WM_SETICON,0,small)
    except Exception:
        pass


def main() -> None:
    _set_window_title()
    from app.main import app  # noqa: E402  — pulls in the whole backend + vendored engine
    import uvicorn

    host = os.environ.get("ACE_HOST", "127.0.0.1")
    port = int(os.environ.get("ACE_PORT", "8766"))
    print(f"\n  ACE Studio -> http://{host}:{port}/   (close this window to stop)\n")
    threading.Thread(target=_open_browser, args=(host, port), daemon=True).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
