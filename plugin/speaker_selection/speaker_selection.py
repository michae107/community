import json
import subprocess

from talon import Context, Module, actions, app, imgui

mod = Module()
mod.tag(
    "speaker_selection_showing",
    desc="The speaker selection list is open, so a bare number picks an output",
)

ctx = Context()

speaker_list = []
default_sink = ""


def run_pactl(*args: str) -> str:
    result = subprocess.run(
        ["pactl", *args],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return result.stdout


def update_speaker_list():
    global speaker_list, default_sink

    default_sink = run_pactl("get-default-sink").strip()

    try:
        sinks = json.loads(run_pactl("-f", "json", "list", "sinks") or "[]")
    except json.JSONDecodeError:
        sinks = []

    speaker_list = [
        {
            "name": sink["name"],
            "description": sink.get("description") or sink["name"],
        }
        for sink in sinks
    ]
    speaker_list.sort(key=lambda sink: sink["description"].lower())


def show_gui():
    update_speaker_list()
    gui.show()
    ctx.tags = ["user.speaker_selection_showing"]


def hide_gui():
    gui.hide()
    ctx.tags = []


@imgui.open()
def gui(gui: imgui.GUI):
    gui.text("Select a Sound Output")
    gui.line()

    if not speaker_list:
        gui.text("No outputs found")

    for index, sink in enumerate(speaker_list, 1):
        marker = "  (current)" if sink["name"] == default_sink else ""
        if gui.button(f"{index}. {sink['description']}{marker}"):
            actions.user.speaker_select(index)

    gui.spacer()
    if gui.button("Speaker close"):
        actions.user.speaker_selection_hide()


@mod.action_class
class Actions:
    def speaker_selection_toggle():
        """Show or hide the list of sound outputs"""
        if gui.showing:
            hide_gui()
        else:
            show_gui()

    def speaker_selection_hide():
        """Hide the sound output list"""
        hide_gui()

    def speaker_select(index: int):
        """Switches the default sound output to the numbered entry and moves playing audio to it"""
        if not 1 <= index <= len(speaker_list):
            app.notify(f"No sound output number {index}")
            return

        sink = speaker_list[index - 1]
        run_pactl("set-default-sink", sink["name"])

        for line in run_pactl("list", "short", "sink-inputs").splitlines():
            stream_id = line.split("\t", 1)[0]
            if stream_id.isdigit():
                run_pactl("move-sink-input", stream_id, sink["name"])

        app.notify("Sound output", sink["description"])
        hide_gui()
