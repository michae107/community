import subprocess

from talon import Module, actions, app

mod = Module()


@mod.action_class
class Actions:
    def play_pause():
        """Plays or pauses media"""
        if app.platform == "windows":
            actions.key("play_pause")
        else:
            actions.key("play")

    def media_set_volume(volume: int):
        """Sets the default audio output volume to a percentage (0-100)"""
        volume = max(0, min(100, int(volume)))

        if app.platform != "linux":
            app.notify(f"Set volume is only set up for Linux")
            return

        subprocess.run(
            ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"],
            timeout=5,
        )
        subprocess.run(
            ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{volume}%"],
            timeout=5,
        )
