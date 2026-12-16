import pathlib
import subprocess

from talon import Module, app

mod = Module()
SCRIPT = pathlib.Path.home() / ".local" / "bin" / "clip-queue"


@mod.action_class
class Actions:
    def clip_queue(step: str):
        """Copies the next, previous or current image from the clip-queue list"""
        result = subprocess.run([str(SCRIPT), step], capture_output=True, text=True)
        app.notify("Clipboard", (result.stdout or result.stderr).strip())
