"""VSCodium from the official Linux tarball reports its app name as lowercase
"codium", which vscode.py's "VSCodium"/"Codium" matchers miss. Adding it to the
vscode app makes every `app: vscode` command (Cursorless, file tree, custom
commands) work in VSCodium too."""

from talon import Module

mod = Module()

mod.apps.vscode = """
os: linux
and app.name: codium
"""
