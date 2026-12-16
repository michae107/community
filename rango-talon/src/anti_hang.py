"""Hard-deadline helpers for Rango's clipboard command transport.

This module deliberately has no Talon imports so its timeout behavior can be
regression-tested without starting Talon or a desktop application.

Why everything here goes through killable xclip processes on Linux:
an X11 clipboard read has to be answered by whichever process owns the
clipboard. If that owner is wedged (for example an `xclip -i` serving a large
PNG whose INCR transfer was abandoned by a requestor that died), every reader
blocks forever. Talon's native clipboard calls run on Talon's main thread with
no timeout, so one wedged owner froze Talon completely. A subprocess can be
killed when its deadline passes; Talon's main thread cannot.
"""

import base64
import json
import os
import select
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

DEFAULT_RESPONSE_TIMEOUT_SECONDS = 2.0
CLIPBOARD_READ_SLICE_SECONDS = 0.1
MAXIMUM_POLL_SLEEP_SECONDS = 0.05

# Budgets for the clipboard save/set/restore steps around a request. Each is a
# hard cap enforced by killing the helper process.
TARGETS_TIMEOUT_SECONDS = 0.3
SAVE_READ_TIMEOUT_SECONDS = 1.0
WRITE_TIMEOUT_SECONDS = 0.5
WRITE_CONFIRM_TIMEOUT_SECONDS = 0.5

XCLIP_BASE = ("xclip", "-selection", "clipboard")
XCLIP_READ_COMMAND = (*XCLIP_BASE, "-out")

TEXT_TARGETS = ("UTF8_STRING", "text/plain;charset=utf-8", "text/plain", "STRING")

# Every format is saved and put back (images, copied files...), not just text.
# The restore never uses `xclip -i`, which served megabytes over INCR and wedged
# (freezing Talon and Firefox) when a requestor died mid-transfer, and served an
# image only once. .helpers/clipboard_owner.py serves all the formats at once and
# never blocks on one requestor. It runs in the system Python (it needs
# python-xlib); the hidden folder keeps Talon from loading it as a module.
PROTOCOL_TARGETS = frozenset(
    ("TARGETS", "TIMESTAMP", "MULTIPLE", "SAVE_TARGETS", "DELETE", "INSERT_PROPERTY", "INSERT_SELECTION")
)
SAVE_TOTAL_TIMEOUT_SECONDS = 1.5
# xclip reads large data in INCR chunks and takes any property change on its window
# for the next chunk; KDE stamps _KDE_NET_WM_USER_CREATION_TIME on every new window,
# so now and then xclip ends a read with 0 bytes. An empty read is retried.
SAVE_EMPTY_READ_ATTEMPTS = 4
SAVE_MAXIMUM_BYTES = 64 * 1024 * 1024
OWNER_HELPER = Path(__file__).resolve().parent.parent / ".helpers" / "clipboard_owner.py"
OWNER_PYTHON = "/usr/bin/python3"
OWNER_START_TIMEOUT_SECONDS = 2.0


class ClipboardOwnerNotResponding(RuntimeError):
    """The current clipboard owner did not answer within its deadline."""


def _run_bounded(
    command: Sequence[str],
    timeout: float,
    *,
    input_bytes: bytes | None = None,
    capture: bool = True,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> subprocess.CompletedProcess | None:
    """Run a helper process; return None if it had to be killed."""
    if timeout <= 0:
        return None
    try:
        return runner(
            list(command),
            input=input_bytes,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=None if input_bytes is not None else subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            close_fds=True,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        return None


def read_process_text(
    deadline: float,
    command: Sequence[str] = XCLIP_READ_COMMAND,
    *,
    clock: Callable[[], float] = time.perf_counter,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str | None:
    """Read text through a process that can be killed if its owner wedges."""
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError("Rango clipboard deadline expired before the read.")

    result = _run_bounded(
        command,
        min(CLIPBOARD_READ_SLICE_SECONDS, remaining),
        runner=runner,
    )
    if result is None or result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace")


def read_targets(
    timeout: float = TARGETS_TIMEOUT_SECONDS,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[str] | None:
    """Return the clipboard's offered targets, [] if empty, None if wedged."""
    result = _run_bounded((*XCLIP_BASE, "-t", "TARGETS", "-out"), timeout, runner=runner)
    if result is None:
        return None
    if result.returncode != 0:
        # xclip exits non-zero when nothing owns the clipboard.
        return []
    return result.stdout.decode("utf-8", errors="replace").split()


def save_clipboard(
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, bytes] | None:
    """Snapshot every clipboard format as {target: data}, bounded in time.

    Returns None when there is nothing to save. Raises
    ClipboardOwnerNotResponding when the owner does not answer, so the caller
    can log it; the request can still proceed because taking ownership of the
    clipboard does not require the old owner's cooperation.
    """
    targets = read_targets(runner=runner)
    if targets is None:
        raise ClipboardOwnerNotResponding("Clipboard owner did not answer TARGETS.")

    deadline = clock() + SAVE_TOTAL_TIMEOUT_SECONDS
    saved: dict[str, bytes] = {}
    total = 0
    for target in dict.fromkeys(targets):
        if target in PROTOCOL_TARGETS:
            continue
        for _attempt in range(SAVE_EMPTY_READ_ATTEMPTS):
            remaining = min(SAVE_READ_TIMEOUT_SECONDS, deadline - clock())
            result = _run_bounded((*XCLIP_BASE, "-t", target, "-out"), remaining, runner=runner)
            if result is None:
                raise ClipboardOwnerNotResponding(f"Clipboard owner did not send {target}.")
            if result.returncode != 0 or result.stdout:
                break
        if result.returncode != 0 or not result.stdout:
            continue
        total += len(result.stdout)
        if total > SAVE_MAXIMUM_BYTES:
            break
        saved[target] = result.stdout
    return saved or None


def own_clipboard(
    formats: dict[str, bytes],
    *,
    helper: Path = OWNER_HELPER,
    python: str = OWNER_PYTHON,
    timeout: float = OWNER_START_TIMEOUT_SECONDS,
) -> bool:
    """Put every format on the clipboard through the owner helper, which then serves
    them in the background until something else copies. False if it didn't start in time."""
    payload = json.dumps(
        {"formats": {name: base64.b64encode(data).decode("ascii") for name, data in formats.items()}}
    )
    descriptor, request_path = tempfile.mkstemp(prefix="rango-clipboard-", suffix=".json")
    with os.fdopen(descriptor, "w", encoding="utf-8") as request_file:
        request_file.write(payload)
    try:
        helper_process = subprocess.Popen(
            [python, "-I", str(helper), request_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except OSError:
        os.unlink(request_path)
        return False

    # The helper prints "ok" once it owns the clipboard, then keeps running.
    ready, _, _ = select.select([helper_process.stdout], [], [], timeout)
    answer = helper_process.stdout.readline().strip() if ready else b""
    helper_process.stdout.close()
    if answer != b"ok":
        helper_process.kill()
        if os.path.exists(request_path):
            os.unlink(request_path)
        return False
    return True


def is_rango_message(text: str | None, request: str) -> bool:
    """Whether the clipboard text is Rango's own request or a Rango response."""
    if text is None:
        return False
    if text == request:
        return True
    try:
        message = json.loads(text)
    except (TypeError, ValueError):
        return False
    return isinstance(message, dict) and message.get("type") == "response"


def write_clipboard(
    data: bytes,
    target: str = "UTF8_STRING",
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> bool:
    """Take clipboard ownership with xclip, which then serves it in the background."""
    result = _run_bounded(
        (*XCLIP_BASE, "-t", target, "-in"),
        WRITE_TIMEOUT_SECONDS,
        input_bytes=data,
        capture=False,
        runner=runner,
    )
    return result is not None and result.returncode == 0


def write_clipboard_text_confirmed(
    text: str,
    sleep: Callable[[float], None],
    *,
    clock: Callable[[], float] = time.perf_counter,
    read_text: Callable[[float], str | None] = read_process_text,
) -> None:
    """Write text and wait until the clipboard really serves it.

    xclip forks before it claims the selection, so its parent can exit before
    the new content is visible. Pressing Rango's hotkey too early would make
    the extension read the previous clipboard instead of the request.
    """
    if not write_clipboard(text.encode("utf-8")):
        raise TimeoutError("Could not write the Rango request to the clipboard.")

    deadline = clock() + WRITE_CONFIRM_TIMEOUT_SECONDS
    while clock() < deadline:
        if read_text(deadline) == text:
            return
        sleep(0.005)
    raise TimeoutError("The Rango request never appeared on the clipboard.")


class CopiedDuringCommand:
    """Watches the clipboard while Rango waits for its response.

    Anything that is neither Rango's request nor a response was copied by the
    command itself (a page's Copy button the click pressed). The extension's
    response then lands on top of it, so it is snapshotted here, once, to be put
    back instead of the clipboard from before the command.
    """

    def __init__(self, request: str, save: Callable[[], dict[str, bytes] | None] = save_clipboard):
        self.request = request
        self.formats: dict[str, bytes] | None = None
        self._save = save

    def __call__(self, text: str | None) -> None:
        if self.formats is not None or is_rango_message(text, self.request):
            return
        try:
            snapshot = self._save()
        except ClipboardOwnerNotResponding:
            return
        if not snapshot:
            return
        # A read that failed for a moment while Rango's own message was still there.
        snapshot_text = next((snapshot[target] for target in TEXT_TARGETS if target in snapshot), None)
        if snapshot_text is not None and is_rango_message(snapshot_text.decode("utf-8", "replace"), self.request):
            return
        self.formats = snapshot


def wait_for_json_response(
    read_text: Callable[[float], str | None],
    sleep: Callable[[float], None],
    *,
    deadline: float,
    clock: Callable[[], float] = time.perf_counter,
    on_read: Callable[[str | None], None] | None = None,
) -> dict[str, Any]:
    """Poll until a Rango response arrives, enforcing the deadline on all paths.
    `on_read` sees every clipboard text read (None when there is no text)."""
    sleep_time = 0.0005
    initial_raw_text: str | None = None
    captured_initial_value = False

    while True:
        if clock() >= deadline:
            raise TimeoutError("Timed out waiting for Rango response.")

        raw_text = read_text(deadline)
        if on_read is not None:
            on_read(raw_text)
        if not captured_initial_value:
            initial_raw_text = raw_text
            captured_initial_value = True

        if raw_text is not None:
            try:
                message = json.loads(raw_text)
            except (TypeError, ValueError):
                if raw_text == initial_raw_text:
                    raise ValueError("The Rango request message was not valid JSON.")
            else:
                if isinstance(message, dict) and message.get("type") == "response":
                    return message

        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for Rango response.")

        sleep(min(sleep_time, remaining))
        sleep_time = min(sleep_time * 2, MAXIMUM_POLL_SLEEP_SECONDS)
