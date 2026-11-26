"""
Minimal entry point for launching the SubtitlePlayer app.
#Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
#Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy Restricted
# keep this for later information: to download subtitles uses mirror on github of:
# https://kitsunekko.net/dirlist.php?dir=subtitles/japanese/One_Piece/&sort=date&order=asc
"""

import ctypes
import sys
import os
from pathlib import Path

# Desktop shortcuts and VS Code must share the same config, database and assets.
if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent.parent)

if "--subtitleplayer-alignment-worker" in sys.argv:
    from model.alignment_worker import run
    run()
    sys.exit(0)


def _enable_windows_dpi_awareness() -> None:
    """Keep Tk window and pointer coordinates in the same per-monitor pixel space."""
    if not sys.platform.startswith("win"):
        return

    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        set_context = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if set_context is not None:
            set_context.argtypes = [wintypes.HANDLE]
            set_context.restype = wintypes.BOOL
            if set_context(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
                return
    except Exception:
        pass

    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        set_awareness = shcore.SetProcessDpiAwareness
        set_awareness.argtypes = [ctypes.c_int]
        set_awareness.restype = ctypes.c_long
        if set_awareness(2) == 0:  # PROCESS_PER_MONITOR_DPI_AWARE
            return
    except Exception:
        pass

    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_windows_dpi_awareness()


if __name__ == "__main__":
    from pathlib import Path
    from model.single_instance import SingleInstance
    instance = SingleInstance(Path(__file__).resolve().parent.parent / "logs/subtitleplayer.instance")
    if instance.acquire():
        try:
            from app import SubtitlePlayerApp
            app = SubtitlePlayerApp()
            app.run()
        finally:
            instance.close()
    else:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        try:
            messagebox.showinfo("SubtitlePlayer is already running",
                                "SubtitlePlayer is already open. Use its existing controls, or close it before restarting.", parent=root)
        finally:
            root.destroy()
