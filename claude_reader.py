"""Claude Code Reader — accessible wxPython wrapper around the Claude Code CLI.

Uses wxPython so the UI is built from native widgets per platform — on macOS
the responses list is a real NSTableView (the same widget Finder uses), which
VoiceOver reads cleanly with no interaction quirks. On Windows the same code
uses Win32 widgets that NVDA / JAWS handle natively.

v2 segments each assistant turn into navigable *rows* (a header, one row per
paragraph / heading / list / quote, and one pristine row per fenced code block)
via the keystone parser in ``markdown_rows``. The flat list of rows sits above
the prompt box; arrowing Up from the prompt enters the newest row and Down off
the newest row returns to the prompt.

Multi-session: the main window hosts a notebook with one tab per conversation.
Each tab owns its own conversation (session_id, prompt, rows) and its subprocess
runs with that directory as cwd, mirroring how a user would open multiple
terminal sessions in different project folders.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

import wx

from markdown_rows import Row, parse_response, reassemble

# Optional macOS-only path for posting NSAccessibility announcements so
# VoiceOver speaks a label when focus enters fields it would otherwise
# silently land on (notably the multi-line prompt TextCtrl, whose name set
# via wx.SetName lands on the outer NSScrollView rather than the focused
# NSTextView).
if platform.system() == "Darwin":
    try:
        from AppKit import (  # type: ignore
            NSApp,
            NSAccessibilityPostNotificationWithUserInfo,
            NSAccessibilityAnnouncementRequestedNotification,
            NSAccessibilityAnnouncementKey,
            NSAccessibilityPriorityKey,
            NSAccessibilityPriorityHigh,
        )
        _MAC_ANNOUNCE = True
    except ImportError:
        _MAC_ANNOUNCE = False
else:
    _MAC_ANNOUNCE = False


def announce(text: str) -> None:
    """Speak `text` via the screen reader without stealing focus.

    macOS uses the NSAccessibility announcement API. On other platforms this is
    a no-op; callers also mirror the message to the status bar so NVDA / JAWS
    users have a fallback they can point their review cursor at.
    """
    if not _MAC_ANNOUNCE:
        return
    app = NSApp()
    if app is None:
        return
    window = app.keyWindow() or app.mainWindow()
    if window is None:
        return
    info = {
        NSAccessibilityAnnouncementKey: text,
        NSAccessibilityPriorityKey: NSAccessibilityPriorityHigh,
    }
    NSAccessibilityPostNotificationWithUserInfo(
        window,
        NSAccessibilityAnnouncementRequestedNotification,
        info,
    )


CLAUDE_BIN = "claude"


# Common install locations to check when `claude` isn't on PATH.
# macOS GUI apps launched from Finder/Dock inherit a minimal PATH
# (/usr/bin:/bin:/usr/sbin:/sbin) and miss Homebrew, nvm, the official
# ~/.claude/local installer, etc. Windows GUI apps usually inherit the
# user PATH, but installs to non-default npm prefixes can still miss it.
def _fallback_claude_paths() -> tuple[Path, ...]:
    home = Path.home()
    if platform.system() == "Windows":
        appdata = os.environ.get("APPDATA", str(home / "AppData" / "Roaming"))
        local_appdata = os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local"))
        candidates: list[Path] = []
        for name in ("claude.cmd", "claude.exe", "claude.ps1"):
            candidates.extend([
                Path(appdata) / "npm" / name,
                home / ".claude" / "local" / name,
                home / ".volta" / "bin" / name,
                Path(local_appdata) / "Programs" / "claude" / name,
            ])
        return tuple(candidates)
    return (
        home / ".claude" / "local" / "claude",
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
        home / ".npm-global" / "bin" / "claude",
        home / ".volta" / "bin" / "claude",
    )


def _find_claude() -> Optional[str]:
    """Locate the `claude` binary even when launched from a GUI app.

    Order: PATH, well-known install locations, then (POSIX only) the user's
    login shell so any custom PATH from .zprofile / .bash_profile is honored.
    """
    binary = shutil.which(CLAUDE_BIN)
    if binary:
        return binary

    for candidate in _fallback_claude_paths():
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    # Login-shell fallback only makes sense on POSIX systems with a real shell.
    if platform.system() == "Windows":
        return None
    shell = os.environ.get("SHELL")
    if shell and os.path.isfile(shell):
        try:
            result = subprocess.run(
                [shell, "-l", "-c", "command -v claude"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode == 0 and result.stdout.strip():
            path = result.stdout.strip().splitlines()[-1]
            if path and os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return None


AUTH_ERROR_MARKERS = (
    "not logged in",
    "not authenticated",
    "please log in",
    "please login",
    "run /login",
    "run `claude /login`",
    "invalid api key",
    "unauthorized",
    "401",
    "no credentials",
    "missing credentials",
    "authentication required",
    "auth required",
    "oauth token",
)
AUTH_HINT = "Not signed in — run `claude /login` in a terminal, then try again."


def _check_auth_quick(binary: str) -> bool:
    """Returns True if authenticated (or timed out = probably working), False on auth error."""
    try:
        result = subprocess.run(
            [binary, "-p", "x", "--output-format", "stream-json"],
            capture_output=True, text=True, timeout=12,
            stdin=subprocess.DEVNULL,
        )
        combined = (result.stdout + result.stderr).lower()
        return not any(m in combined for m in AUTH_ERROR_MARKERS)
    except subprocess.TimeoutExpired:
        return True
    except OSError:
        return False


# Permission modes accepted by `claude --permission-mode`. Each entry is
# (cli_value, display_label, spoken_description). The descriptions are read
# aloud verbatim on every mode change — never change mode silently.
PERMISSION_MODES = [
    (
        "default",
        "Default",
        "Default mode. Claude asks before editing files and running shell "
        "commands. Reading files is always allowed.",
    ),
    (
        "acceptEdits",
        "Accept edits",
        "Accept edits mode. Claude edits files and runs safe filesystem "
        "commands without asking, but still asks before other shell commands.",
    ),
    (
        "plan",
        "Plan",
        "Plan mode. Claude reads and explores to write a plan, but does not "
        "edit your code until you approve.",
    ),
    (
        "auto",
        "Auto",
        "Auto mode. Claude executes actions without prompts, using a safety "
        "classifier that blocks dangerous commands.",
    ),
    (
        "dontAsk",
        "Don't ask",
        "Don't ask mode. Claude only runs commands you pre-approved in "
        "settings, and auto-denies everything else without asking.",
    ),
    (
        "bypassPermissions",
        "Bypass permissions",
        "Bypass permissions mode. Claude runs every command without permission "
        "checks. Use only in an isolated environment.",
    ),
]
# The quick-cycle chord steps through the everyday subset; the rest stay
# reachable via the dropdown.
# File extension to suggest when saving a code row, keyed by its display name.
_LANG_EXT = {
    "Python": ".py", "JavaScript": ".js", "TypeScript": ".ts", "Shell": ".sh",
    "Bash": ".sh", "Zsh": ".sh", "JSON": ".json", "YAML": ".yaml", "HTML": ".html",
    "CSS": ".css", "SQL": ".sql", "C": ".c", "C++": ".cpp", "C#": ".cs", "Go": ".go",
    "Rust": ".rs", "Java": ".java", "Ruby": ".rb", "PHP": ".php", "Swift": ".swift",
    "Kotlin": ".kt", "Markdown": ".md", "XML": ".xml", "TOML": ".toml",
    "Diff": ".diff", "Plain text": ".txt",
}

# Slash commands the user can pick from the slash-command picker.
# Each entry is (command_text, short_description).  Commands marked [native]
# are handled inside the app; the rest are forwarded to the Claude CLI.
SLASH_COMMANDS: list[tuple[str, str]] = [
    ("/btw [message]", "Open a side-chat tab in this directory [native]"),
    ("/clear", "Clear conversation history and start a fresh session [native]"),
    ("/exit", "Close this session tab [native]"),
    ("/compact", "Compact conversation to reduce context length"),
    ("/compact [instructions]", "Compact with custom summary instructions"),
    ("/cost", "Show token usage and cost for this session"),
    ("/init", "Create or update CLAUDE.md in the current directory"),
    ("/login", "Switch Claude account or re-authenticate"),
    ("/logout", "Sign out of Claude"),
    ("/memory", "Open memory files in the editor"),
    ("/model", "Show or switch the AI model for this session"),
    ("/model [model-id]", "Switch to a specific model (e.g. claude-opus-4-8)"),
    ("/pr_comments", "View pull request comments"),
    ("/release-notes", "Show Claude Code release notes"),
    ("/review", "Review a file or directory"),
    ("/status", "Show account and subscription status"),
]

_CYCLE_VALUES = ["default", "acceptEdits", "plan"]
_MODE_LABELS = [label for _v, label, _d in PERMISSION_MODES]
_MODE_VALUES = [value for value, _l, _d in PERMISSION_MODES]
_MODE_DESCRIPTIONS = {value: desc for value, _l, desc in PERMISSION_MODES}


def _looks_like_auth_error(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in AUTH_ERROR_MARKERS)


def _short_label(path: str) -> str:
    """Tab label: directory basename, or full path if at the filesystem root."""
    name = Path(path).name
    return name or path


def _config_dir() -> Path:
    if platform.system() == "Windows":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "claude-reader"
    return Path.home() / ".config" / "claude-reader"


def _config_path() -> Path:
    return _config_dir() / "config.json"


def _load_config() -> dict:
    try:
        with open(_config_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_config(cfg: dict) -> None:
    try:
        _config_dir().mkdir(parents=True, exist_ok=True)
        with open(_config_path(), "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
    except OSError:
        pass


def _list_projects(base: str) -> List[tuple[str, str]]:
    """Immediate, non-hidden subfolders of `base` as (name, full_path), sorted."""
    try:
        entries = sorted(os.listdir(base), key=str.lower)
    except OSError:
        return []
    projects: List[tuple[str, str]] = []
    for name in entries:
        if name.startswith("."):
            continue
        full = os.path.join(base, name)
        if os.path.isdir(full):
            projects.append((name, full))
    return projects


def _resource_dir() -> str:
    """Directory holding bundled resources (EarCons, etc.).

    PyInstaller unpacks data files to ``sys._MEIPASS`` at runtime; from source
    it's just the script's own directory.
    """
    base = getattr(sys, "_MEIPASS", None)
    return base if base else os.path.dirname(os.path.abspath(__file__))


class Earcons:
    """Non-speech audio cues.

    Three cues: a one-shot when a prompt is sent, a looping cue while a request
    is in flight, and a one-shot when the response arrives. Uses only the
    platform's built-in player so there's no third-party audio dependency:
    ``winsound`` on Windows (native async + loop), ``afplay`` on macOS (looped
    by re-spawning in a daemon thread). Missing files are silently ignored.
    """

    def __init__(self, folder: str):
        self._folder = folder
        self._system = platform.system()
        self.send = self._resolve("send")
        self.received = self._resolve("received", "Recieved")
        self.in_progress = self._resolve("in-progress", "in_progress")
        self._loop_stop = threading.Event()
        self._loop_thread: Optional[threading.Thread] = None
        self._loop_proc: Optional[subprocess.Popen] = None

    def _resolve(self, *basenames: str) -> Optional[str]:
        for name in basenames:
            for ext in (".wav", ".ogg", ".aiff", ".aif", ".mp3"):
                path = os.path.join(self._folder, name + ext)
                if os.path.isfile(path):
                    return path
        return None

    def _unix_player(self) -> Optional[list]:
        if self._system == "Darwin":
            return ["afplay"]
        for player in ("paplay", "aplay", "ffplay"):
            found = shutil.which(player)
            if found:
                return [found] + (["-nodisp", "-autoexit"] if player == "ffplay" else [])
        return None

    def _play_once(self, path: Optional[str]) -> None:
        if not path:
            return
        try:
            if self._system == "Windows":
                import winsound

                winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            else:
                player = self._unix_player()
                if player:
                    subprocess.Popen(
                        player + [path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
        except Exception:
            pass

    def play_send(self) -> None:
        self._play_once(self.send)

    def play_received(self) -> None:
        self.stop_progress()
        self._play_once(self.received)

    def start_progress(self) -> None:
        self.stop_progress()
        if not self.in_progress:
            return
        if self._system == "Windows":
            try:
                import winsound

                winsound.PlaySound(
                    self.in_progress,
                    winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP,
                )
            except Exception:
                pass
            return
        self._loop_stop.clear()
        self._loop_thread = threading.Thread(target=self._loop_unix, daemon=True)
        self._loop_thread.start()

    def _loop_unix(self) -> None:
        player = self._unix_player()
        if not player:
            return
        while not self._loop_stop.is_set():
            try:
                self._loop_proc = subprocess.Popen(
                    player + [self.in_progress],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._loop_proc.wait()
            except Exception:
                break

    def stop_progress(self) -> None:
        if self._system == "Windows":
            try:
                import winsound

                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
            return
        self._loop_stop.set()
        proc = self._loop_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        self._loop_proc = None


def _copy_to_clipboard(text: str) -> bool:
    if wx.TheClipboard.Open():
        try:
            wx.TheClipboard.SetData(wx.TextDataObject(text))
            return True
        finally:
            wx.TheClipboard.Close()
    return False


@dataclass
class Turn:
    prompt: str
    response: str = ""


class ClaudeWorker(threading.Thread):
    """Runs the Claude Code CLI subprocess and delivers results via callbacks.

    All callbacks are invoked from this worker thread; the caller is
    responsible for marshalling them back to the GUI thread (wx.CallAfter).
    """

    def __init__(
        self,
        prompt: str,
        session_id: Optional[str],
        cwd: str,
        permission_mode: str,
        on_session: Callable[[str], None],
        on_started: Callable[[], None],
        on_complete: Callable[[str], None],
        on_failed: Callable[[str], None],
        on_done: Callable[[], None],
    ):
        super().__init__(daemon=True)
        self._prompt = prompt
        self._session_id = session_id
        self._cwd = cwd
        self._permission_mode = permission_mode
        self._on_session = on_session
        self._on_started = on_started
        self._on_complete = on_complete
        self._on_failed = on_failed
        self._on_done = on_done
        self._proc: Optional[subprocess.Popen] = None
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def run(self) -> None:
        try:
            self._do_run()
        finally:
            self._on_done()

    def _do_run(self) -> None:
        binary = _find_claude()
        if binary is None:
            self._on_failed("Claude Code not installed. Install from claude.com/claude-code")
            return

        cmd = [binary, "-p", self._prompt, "--output-format", "stream-json", "--verbose"]
        if self._permission_mode:
            cmd.extend(["--permission-mode", self._permission_mode])
        if self._session_id:
            cmd.extend(["--resume", self._session_id])

        # Make sure the binary's directory is on PATH for the subprocess —
        # `claude` is typically a shim that needs to find `node` (often a
        # sibling in the same Homebrew/npm bin dir).
        env = os.environ.copy()
        bin_dir = os.path.dirname(binary)
        if bin_dir and bin_dir not in env.get("PATH", "").split(os.pathsep):
            env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")

        try:
            self._proc = subprocess.Popen(
                cmd,
                cwd=self._cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
        except OSError as exc:
            self._on_failed(f"Failed to launch Claude Code: {exc}")
            return

        text_parts: list[str] = []
        first_assistant_seen = False
        complete = False

        assert self._proc.stdout is not None
        for raw_line in self._proc.stdout:
            if self._cancelled:
                break
            line = raw_line.strip()
            if not line:
                continue

            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                print(f"[claude-reader] malformed JSON line: {line!r}", file=sys.stderr)
                continue

            etype = event.get("type")

            if etype == "system" and event.get("subtype") == "init":
                sid = event.get("session_id")
                if sid:
                    self._on_session(sid)

            elif etype == "assistant":
                if not first_assistant_seen:
                    first_assistant_seen = True
                    self._on_started()
                message = event.get("message") or {}
                for block in message.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text") or ""
                        if text:
                            text_parts.append(text)

            elif etype == "result":
                complete = True
                if event.get("is_error"):
                    detail = (event.get("result") or "").strip()
                    if _looks_like_auth_error(detail):
                        self._on_failed(AUTH_HINT)
                    else:
                        self._on_failed(detail or "Claude Code returned an error")
                    return

        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()

        if self._cancelled:
            return

        rc = self._proc.returncode
        if rc != 0:
            stderr_text = ""
            if self._proc.stderr is not None:
                try:
                    stderr_text = self._proc.stderr.read().strip()
                except Exception:
                    pass
            if _looks_like_auth_error(stderr_text):
                self._on_failed(AUTH_HINT)
                return
            detail = f": {stderr_text}" if stderr_text else ""
            self._on_failed(f"Claude Code exited with code {rc}{detail}")
            return

        if not complete and not text_parts:
            self._on_failed("No response received")
            return

        self._on_complete("".join(text_parts).strip())


class ReadView(wx.Dialog):
    """Modal read-only viewer for a single row's payload. Esc closes.

    Focus moves into the text area so the user can review line by line, spell
    words, and select / copy normally with Ctrl+A / Ctrl+C.
    """

    def __init__(self, parent: wx.Window, text: str, title: str):
        super().__init__(
            parent,
            title=title,
            size=(700, 500),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )

        viewer = wx.TextCtrl(
            self,
            value=text,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP | wx.TE_RICH2,
        )
        viewer.SetName(title)
        viewer.SetInsertionPoint(0)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(viewer, 1, wx.EXPAND | wx.ALL, 8)
        self.SetSizer(sizer)

        self.Bind(wx.EVT_CHAR_HOOK, self._on_key)
        viewer.SetFocus()

    def _on_key(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self.EndModal(wx.ID_CANCEL)
            return
        event.Skip()


class SessionPanel(wx.Panel):
    """One conversation tab — owns its session_id, rows, and worker.

    Layout, top to bottom: working-directory label, search box, the flat list of
    rows (oldest at top, newest at bottom), the multi-line prompt box, the Send
    button. Focus starts in the prompt; Up from the prompt enters the newest
    row; Down off the newest row returns to the prompt.

    `on_status(panel, text)` lets the frame show only the active tab's status.
    """

    def __init__(
        self,
        parent: wx.Window,
        cwd: str,
        on_status: Callable[["SessionPanel", str], None],
        earcons: "Earcons",
        on_side_chat: Callable[[str, str], None],
    ):
        super().__init__(parent)
        self.cwd = cwd
        self._on_status = on_status
        self._earcons = earcons
        self._on_side_chat = on_side_chat
        self.last_status = "Ready"

        self._turns: List[Turn] = []
        self._rows: List[Row] = []  # every row across every response, in order
        self._displayed: List[Row] = []  # rows currently shown (after search)
        self._search_term = ""
        self._response_count = 0
        self._session_id: Optional[str] = None
        self._worker: Optional[ClaudeWorker] = None
        self.mode = "default"
        self._attachments: List[str] = []

        cwd_label = wx.StaticText(self, label=f"Working directory: {cwd}")
        cwd_label.SetName("Working directory")

        responses_label = wx.StaticText(self, label="Responses:")
        self.responses = wx.ListBox(self, style=wx.LB_SINGLE | wx.LB_NEEDED_SB)
        self.responses.SetName("Responses")
        self.responses.Bind(wx.EVT_LISTBOX_DCLICK, self._on_list_activate)
        self.responses.Bind(wx.EVT_KEY_DOWN, self._on_list_key)
        self.responses.Bind(wx.EVT_CONTEXT_MENU, lambda _e: self._show_row_menu())

        prompt_label = wx.StaticText(self, label="Prompt:")
        self.prompt = wx.TextCtrl(self, style=wx.TE_MULTILINE | wx.TE_PROCESS_ENTER)
        self.prompt.SetName("Prompt")
        self.prompt.SetHint("Type your prompt. Enter to send, Shift+Enter for newline, Up to enter responses.")
        self.prompt.Bind(wx.EVT_KEY_DOWN, self._on_prompt_key)
        self.prompt.Bind(wx.EVT_SET_FOCUS, self._on_prompt_focus)
        self.prompt.Bind(wx.EVT_TEXT, self._on_prompt_text_changed)
        self._dictation_timer = None
        char_h = self.prompt.GetCharHeight()
        self.prompt.SetMinSize((-1, char_h * 5 + 8))

        # Bottom row: Send, Attach, then the Permission mode picker — one line.
        self.send_btn = wx.Button(self, label="Send")
        self.send_btn.SetName("Send")
        self.send_btn.Bind(wx.EVT_BUTTON, lambda _e: self._on_send())
        self.send_btn.Bind(wx.EVT_KEY_DOWN, self._on_send_key)

        self.attach_btn = wx.Button(self, label="Attach")
        self.attach_btn.SetName("Attach files")
        self.attach_btn.Bind(wx.EVT_BUTTON, lambda _e: self.attach_files())

        self.slash_btn = wx.Button(self, label="Slash…")
        self.slash_btn.SetName("Slash command picker")
        self.slash_btn.Bind(wx.EVT_BUTTON, lambda _e: self._pick_slash_command())

        mode_label = wx.StaticText(self, label="Permission mode:")
        self.mode_picker = wx.Choice(self, choices=_MODE_LABELS)
        self.mode_picker.SetName("Permission mode")
        self.mode_picker.SetSelection(_MODE_VALUES.index(self.mode))
        self.mode_picker.Bind(wx.EVT_CHOICE, self._on_mode_choice)
        self.mode_picker.Bind(wx.EVT_SET_FOCUS, self._on_mode_picker_focus)

        bottom_row = wx.BoxSizer(wx.HORIZONTAL)
        bottom_row.Add(self.send_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        bottom_row.Add(self.attach_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        bottom_row.Add(self.slash_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 16)
        bottom_row.Add(mode_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        bottom_row.Add(self.mode_picker, 0, wx.ALIGN_CENTER_VERTICAL)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(cwd_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        sizer.Add(responses_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        sizer.Add(self.responses, 1, wx.EXPAND | wx.ALL, 6)
        sizer.Add(prompt_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        sizer.Add(self.prompt, 0, wx.EXPAND | wx.ALL, 6)
        sizer.Add(bottom_row, 0, wx.ALL, 6)
        self.SetSizer(sizer)

    # ----- Focus helpers -----
    def focus_prompt(self) -> None:
        self.prompt.SetFocus()

    def _focus_row(self, index: int) -> None:
        count = self.responses.GetCount()
        if count == 0:
            return
        index = max(0, min(index, count - 1))
        self.responses.SetSelection(index)
        self.responses.SetFocus()

    # ----- Permission mode -----
    def _set_mode(self, value: str, speak: bool = True) -> None:
        if value not in _MODE_VALUES:
            return
        self.mode = value
        self.mode_picker.SetSelection(_MODE_VALUES.index(value))
        if speak:
            self._announce(_MODE_DESCRIPTIONS[value])

    def _on_mode_choice(self, event: wx.CommandEvent) -> None:
        self._set_mode(_MODE_VALUES[self.mode_picker.GetSelection()])

    def _on_mode_picker_focus(self, event: wx.FocusEvent) -> None:
        event.Skip()
        label = _MODE_LABELS[_MODE_VALUES.index(self.mode)]
        wx.CallAfter(announce, f"Permission mode: {label}")

    def cycle_mode(self) -> None:
        """Quick-cycle the everyday subset (default → accept edits → plan)."""
        if self.mode in _CYCLE_VALUES:
            nxt = _CYCLE_VALUES[(_CYCLE_VALUES.index(self.mode) + 1) % len(_CYCLE_VALUES)]
        else:
            nxt = _CYCLE_VALUES[0]
        self._set_mode(nxt)

    # ----- Attachments -----
    def attach_files(self) -> None:
        """Pick files to attach (Attach button / Cmd-Ctrl+Shift+A)."""
        with wx.FileDialog(
            self,
            "Attach files",
            defaultDir=self.cwd,
            style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            self._add_attachments(dlg.GetPaths())

    def _pick_slash_command(self) -> None:
        """Slash-command picker: choose a command to insert into the prompt."""
        labels = [f"{cmd}  —  {desc}" for cmd, desc in SLASH_COMMANDS]
        dlg = wx.SingleChoiceDialog(
            self,
            "Choose a slash command. It will be placed in the prompt ready to send.",
            "Slash Commands",
            labels,
        )
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            idx = dlg.GetSelection()
        finally:
            dlg.Destroy()
        if not (0 <= idx < len(SLASH_COMMANDS)):
            return
        cmd_text = SLASH_COMMANDS[idx][0]
        # Strip the placeholder hint (e.g. "[message]", "[model-id]") so the
        # inserted text is the raw command; user can append arguments if needed.
        cmd_text = cmd_text.split(" [")[0]
        self.prompt.SetValue(cmd_text)
        self.prompt.SetInsertionPointEnd()
        self.prompt.SetFocus()
        self._announce(f"Slash command: {cmd_text}. Edit if needed, then press Enter to send.")

    def _add_attachments(self, paths) -> None:
        added = 0
        for path in paths:
            ap = os.path.abspath(path)
            if ap not in self._attachments:
                self._attachments.append(ap)
                added += 1
        if not added:
            return
        names = ", ".join(os.path.basename(p) for p in self._attachments)
        count = len(self._attachments)
        self._announce(f"Attached {count} file{'' if count == 1 else 's'}: {names}. Send to upload.")

    def _try_paste_attachment(self) -> bool:
        """If the clipboard holds files or an image, attach them and report True.

        Files copied in Finder/Explorer arrive as filenames; a screenshot (or any
        copied image) arrives as a bitmap, which we save to a temp PNG and attach.
        Plain text returns False so the normal paste proceeds.
        """
        if not wx.TheClipboard.Open():
            return False
        try:
            if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_FILENAME)):
                file_data = wx.FileDataObject()
                if wx.TheClipboard.GetData(file_data):
                    files = [f for f in file_data.GetFilenames() if os.path.isfile(f)]
                    if files:
                        self._add_attachments(files)
                        return True
            if wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_BITMAP)):
                bmp_data = wx.BitmapDataObject()
                if wx.TheClipboard.GetData(bmp_data):
                    bmp = bmp_data.GetBitmap()
                    if bmp.IsOk():
                        path = self._save_clipboard_image(bmp)
                        if path:
                            self._add_attachments([path])
                            return True
        finally:
            wx.TheClipboard.Close()
        return False

    @staticmethod
    def _save_clipboard_image(bmp: wx.Bitmap) -> Optional[str]:
        fd, path = tempfile.mkstemp(prefix="claude-reader-paste-", suffix=".png")
        os.close(fd)
        if bmp.ConvertToImage().SaveFile(path, wx.BITMAP_TYPE_PNG):
            return path
        try:
            os.remove(path)
        except OSError:
            pass
        return None

    # ----- Status forwarding -----
    def _set_status(self, text: str) -> None:
        self.last_status = text
        self._on_status(self, text)

    def _announce(self, text: str) -> None:
        """Speak a confirmation and mirror it to the status bar as a fallback."""
        announce(text)
        self._set_status(text)

    # ----- Prompt focus / key handling -----
    def _on_prompt_focus(self, event: wx.FocusEvent) -> None:
        event.Skip()
        wx.CallAfter(announce, "Prompt, edit text")

    def _on_prompt_text_changed(self, event: wx.CommandEvent) -> None:
        event.Skip()
        if self._dictation_timer is not None:
            self._dictation_timer.Stop()
        self._dictation_timer = wx.CallLater(1500, self._read_prompt_text)

    def _read_prompt_text(self) -> None:
        self._dictation_timer = None
        text = self.prompt.GetValue().strip()
        if text:
            announce(text)

    def _on_prompt_key(self, event: wx.KeyEvent) -> None:
        key = event.GetKeyCode()
        if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if event.ShiftDown():
                event.Skip()  # default: insert newline
                return
            self._on_send()
            return
        if key == wx.WXK_UP:
            # Enter the newest row, but only when the caret is on the first line
            # so ordinary multi-line cursor movement still works.
            ip = self.prompt.GetInsertionPoint()
            on_first_line = "\n" not in self.prompt.GetRange(0, ip)
            if on_first_line and self.responses.GetCount() > 0:
                self._focus_row(self.responses.GetCount() - 1)
                return
        if key == ord("V") and (event.CmdDown() or event.ControlDown()) and not event.AltDown():
            # Paste of a file or image becomes an attachment; plain text pastes
            # normally.
            if self._try_paste_attachment():
                return
        event.Skip()

    def _on_send_key(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self._on_send()
            return
        event.Skip()

    # ----- Send flow -----
    def send_now(self) -> None:
        """Public entry point so the frame can fire a seeded side-chat prompt."""
        self._on_send()

    def _on_send(self) -> None:
        # "/btw [message]" opens a new side-chat tab in the same directory
        # instead of sending to this conversation.
        raw = self.prompt.GetValue().strip()
        low = raw.lower()
        if low == "/btw" or low.startswith("/btw "):
            self.prompt.SetValue("")
            self._on_side_chat(self.cwd, raw[4:].strip())
            return
        if low == "/clear":
            self.prompt.SetValue("")
            self._session_id = None
            self._turns = []
            self._rows = []
            self._displayed = []
            self._response_count = 0
            self._refresh_list()
            self._announce("Conversation cleared")
            return
        if low == "/exit":
            self.prompt.SetValue("")
            frame = wx.GetTopLevelParent(self)
            if hasattr(frame, "_close_current_session"):
                wx.CallAfter(frame._close_current_session)
            return

        if self._worker is not None and self._worker.is_alive():
            self._set_status("Error: A request is already in progress")
            return

        prompt = self.prompt.GetValue().strip()
        if not prompt and not self._attachments:
            self._set_status("Error: Prompt is empty")
            return

        send_text = self._build_send_text(prompt)
        self._turns.append(Turn(prompt=prompt))
        self.prompt.SetValue("")
        self._attachments = []

        self._set_status("Sending...")
        self.send_btn.Disable()
        # Earcons: a one-shot "send", then loop "in progress" until the
        # response arrives (or the request fails).
        self._earcons.play_send()
        self._earcons.start_progress()

        self._worker = ClaudeWorker(
            send_text,
            self._session_id,
            self.cwd,
            self.mode,
            on_session=lambda sid: wx.CallAfter(self._on_session_started, sid),
            on_started=lambda: wx.CallAfter(self._set_status, "Receiving response..."),
            on_complete=lambda txt: wx.CallAfter(self._on_response_complete, txt),
            on_failed=lambda msg: wx.CallAfter(self._on_failed, msg),
            on_done=lambda: wx.CallAfter(self._on_worker_finished),
        )
        self._worker.start()

    def _build_send_text(self, prompt: str) -> str:
        """Combine the typed prompt with any attached file paths so Claude
        Code reads them (it reads files, including images, by path)."""
        parts = [prompt] if prompt else []
        if self._attachments:
            listing = "\n".join(self._attachments)
            parts.append("Attached files (please read them):\n" + listing)
        return "\n\n".join(parts)

    def _on_session_started(self, session_id: str) -> None:
        if not self._session_id:
            self._session_id = session_id

    def _on_response_complete(self, text: str) -> None:
        # Stop the in-progress loop and play the "received" cue.
        self._earcons.play_received()
        if self._turns:
            self._turns[-1].response = text
        self._response_count += 1
        new_rows = parse_response(text, self._response_count)
        self._rows.extend(new_rows)
        self._refresh_list()
        # Announce the new response and leave a selection on its header so the
        # user can arrow straight into it from the prompt.
        self._set_status(f"Response {self._response_count} received, {len(new_rows) - 1} segments")

    def _on_failed(self, message: str) -> None:
        self._earcons.stop_progress()
        if self._turns and not self._turns[-1].response:
            self._turns.pop()
        self._set_status(f"Error: {message}")

    def _on_worker_finished(self) -> None:
        # Safety net: make sure the loop is never left running.
        self._earcons.stop_progress()
        if self.send_btn:
            self.send_btn.Enable()
        self._worker = None

    # ----- List + find -----
    def _refresh_list(self) -> None:
        term = self._search_term.lower()
        labels: List[str] = []
        self._displayed = []
        for row in self._rows:
            if term and term not in row.payload.lower() and term not in row.label.lower():
                continue
            labels.append(row.label)
            self._displayed.append(row)
        self.responses.Set(labels)

    def open_find(self) -> None:
        """Find-in-responses popup (File menu / Cmd-Ctrl+F). Blank clears it."""
        with wx.TextEntryDialog(
            self,
            "Search responses (leave blank to show all):",
            "Find in Responses",
            self._search_term,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            self._search_term = dlg.GetValue().strip()
        self._refresh_list()
        if self._search_term:
            self._set_status(
                f"Showing {len(self._displayed)} of {len(self._rows)} rows for '{self._search_term}'"
            )
            if self.responses.GetCount() > 0:
                self._focus_row(0)
        else:
            self._set_status("Search cleared")

    def _on_list_key(self, event: wx.KeyEvent) -> None:
        key = event.GetKeyCode()
        sel = self.responses.GetSelection()

        if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if sel != wx.NOT_FOUND:
                self._open_row(sel)
            return

        if key == wx.WXK_WINDOWS_MENU:
            self._show_row_menu()
            return

        if key == wx.WXK_DOWN:
            if event.CmdDown():
                if sel != wx.NOT_FOUND:
                    self._jump_to_next_response(sel)
                return
            # Down off the newest (last) row returns to the prompt box.
            if sel != wx.NOT_FOUND and sel == self.responses.GetCount() - 1:
                self.prompt.SetFocus()
                return
            event.Skip()
            return

        if key == wx.WXK_UP and event.CmdDown():
            if sel != wx.NOT_FOUND:
                self._jump_to_prev_response(sel)
            return

        # Plain 'c' copies the row; Shift+C copies the whole response. Modifier
        # combos (Cmd/Ctrl/Alt + C) fall through to the platform default.
        if key == ord("C") and not event.CmdDown() and not event.ControlDown() and not event.AltDown():
            if sel != wx.NOT_FOUND:
                if event.ShiftDown():
                    self._copy_response(sel)
                else:
                    self._copy_row(sel)
            return

        event.Skip()

    def _on_list_activate(self, event: wx.CommandEvent) -> None:
        self._open_row(event.GetSelection())

    # ----- Row actions -----
    def _open_row(self, sel: int) -> None:
        if not (0 <= sel < len(self._displayed)):
            return
        row = self._displayed[sel]
        title = row.label if row.kind != "header" else f"Response {row.response_number}"
        dlg = ReadView(self, row.payload, title)
        try:
            dlg.ShowModal()
        finally:
            dlg.Destroy()
        self._focus_row(sel)

    def _copy_row(self, sel: int) -> None:
        if not (0 <= sel < len(self._displayed)):
            return
        row = self._displayed[sel]
        if not _copy_to_clipboard(row.payload):
            self._set_status("Error: Could not access clipboard")
            return
        self._announce(self._copy_message(row))

    def _copy_response(self, sel: int) -> None:
        if not (0 <= sel < len(self._displayed)):
            return
        row = self._displayed[sel]
        text = reassemble(self._rows, row.response_number)
        if not _copy_to_clipboard(text):
            self._set_status("Error: Could not access clipboard")
            return
        self._announce(f"Copied whole response {row.response_number}")

    @staticmethod
    def _copy_message(row: Row) -> str:
        if row.kind == "code":
            n = row.payload.count("\n") + 1 if row.payload else 0
            unit = "line" if n == 1 else "lines"
            if row.language:
                return f"Copied {n} {unit} of {row.language}"
            return f"Copied {n} {unit} of code"
        if row.kind == "header":
            return f"Copied response {row.response_number}"
        names = {"heading": "heading", "list": "list", "quote": "quote"}
        return f"Copied {names.get(row.kind, 'paragraph')}"

    # ----- Per-row actions menu -----
    def _show_row_menu(self) -> None:
        """Arrowable actions for the focused row (Menu key / context gesture)."""
        sel = self.responses.GetSelection()
        if not (0 <= sel < len(self._displayed)):
            return
        row = self._displayed[sel]
        menu = wx.Menu()
        if row.kind == "code":
            item = menu.Append(wx.ID_ANY, "Save code to file…")
            self.Bind(wx.EVT_MENU, lambda _e, r=row: self._action_save_code(r), item)
        insert_item = menu.Append(wx.ID_ANY, "Insert into prompt")
        self.Bind(wx.EVT_MENU, lambda _e, r=row: self._action_insert(r), insert_item)
        copy_item = menu.Append(wx.ID_ANY, "Copy whole response")
        self.Bind(wx.EVT_MENU, lambda _e, r=row: self._action_copy_response(r), copy_item)
        self.responses.PopupMenu(menu)
        menu.Destroy()

    def _action_save_code(self, row: Row) -> None:
        ext = _LANG_EXT.get(row.language or "", ".txt")
        with wx.FileDialog(
            self,
            "Save code to file",
            defaultDir=self.cwd,
            defaultFile="snippet" + ext,
            wildcard="All files (*.*)|*.*",
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            path = dlg.GetPath()
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(row.payload)
        except OSError as exc:
            self._set_status(f"Error saving file: {exc}")
            return
        self._announce(f"Saved code to {os.path.basename(path)}")

    def _action_insert(self, row: Row) -> None:
        current = self.prompt.GetValue()
        sep = "\n" if current and not current.endswith("\n") else ""
        self.prompt.SetValue(current + sep + row.payload)
        self.prompt.SetInsertionPointEnd()
        self.prompt.SetFocus()
        self._announce("Inserted into prompt")

    def _action_copy_response(self, row: Row) -> None:
        text = reassemble(self._rows, row.response_number)
        if not _copy_to_clipboard(text):
            self._set_status("Error: Could not access clipboard")
            return
        self._announce(f"Copied whole response {row.response_number}")

    # ----- Response navigation -----
    def jump_to_latest_response(self) -> None:
        """Cycle through response headers on each Cmd+R press.

        First press goes to the latest response. Subsequent presses cycle
        backwards through older responses, wrapping from the first back to
        the latest. This lets the user step through every response with the
        same key without touching arrow keys.
        """
        headers = [i for i, r in enumerate(self._displayed) if r.kind == "header"]
        if not headers:
            return
        cur = self.responses.GetSelection()
        # Find which header slot we're currently on (if any)
        if cur in headers:
            pos = headers.index(cur)
            # Step backwards; wrap from first header back to last (latest)
            nxt = headers[(pos - 1) % len(headers)]
        else:
            # Not on a header — jump to latest first
            nxt = headers[-1]
        self._focus_row(nxt)
        announce(self._displayed[nxt].label)

    def _jump_to_prev_response(self, current_sel: int) -> None:
        for i in range(current_sel - 1, -1, -1):
            if self._displayed[i].kind == "header":
                self._focus_row(i)
                announce(self._displayed[i].label)
                return

    def _jump_to_next_response(self, current_sel: int) -> None:
        for i in range(current_sel + 1, len(self._displayed)):
            if self._displayed[i].kind == "header":
                self._focus_row(i)
                announce(self._displayed[i].label)
                return

    # ----- Cleanup hook -----
    def cancel_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            self._worker.cancel()
            self._worker.join(timeout=3)


class SetupWizard(wx.Dialog):
    """First-run wizard: verify CLI is installed, authenticate, pick projects folder."""

    _STEPS = ["Welcome", "Claude Code CLI", "Sign In", "Projects Folder", "All Done"]

    def __init__(self, parent: Optional[wx.Window], initial_projects_folder: Optional[str] = None):
        super().__init__(
            parent,
            title="Claude Code Reader — Setup",
            size=(580, 400),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.projects_folder: Optional[str] = initial_projects_folder
        self._step = 0
        self._claude_path: Optional[str] = None
        self._login_thread: Optional[threading.Thread] = None

        self._step_label = wx.StaticText(self, label="")
        f = self._step_label.GetFont()
        f.SetWeight(wx.FONTWEIGHT_BOLD)
        f.SetPointSize(f.GetPointSize() + 2)
        self._step_label.SetFont(f)

        self._book = wx.Simplebook(self)
        self._pages = [
            self._make_welcome(),
            self._make_cli(),
            self._make_signin(),
            self._make_projects(),
            self._make_done(),
        ]
        for page in self._pages:
            self._book.AddPage(page, "")

        self._back_btn = wx.Button(self, label="Back")
        self._next_btn = wx.Button(self, label="Next")
        self._cancel_btn = wx.Button(self, wx.ID_CANCEL, "Cancel")
        self._back_btn.Bind(wx.EVT_BUTTON, lambda _e: self._go(-1))
        self._next_btn.Bind(wx.EVT_BUTTON, lambda _e: self._go(+1))

        nav = wx.BoxSizer(wx.HORIZONTAL)
        nav.Add(self._cancel_btn, 0)
        nav.AddStretchSpacer()
        nav.Add(self._back_btn, 0, wx.RIGHT, 8)
        nav.Add(self._next_btn, 0)

        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(self._step_label, 0, wx.ALL, 14)
        root.Add(self._book, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 14)
        root.Add(wx.StaticLine(self), 0, wx.EXPAND | wx.TOP, 8)
        root.Add(nav, 0, wx.EXPAND | wx.ALL, 14)
        self.SetSizer(root)

        self.Bind(wx.EVT_CHAR_HOOK, self._on_key)
        self._show_step(0)

    # ---- page builders ----

    def _make_welcome(self) -> wx.Panel:
        p = wx.Panel(self._book)
        t = wx.StaticText(p, label=(
            "Welcome to Claude Code Reader.\n\n"
            "This wizard checks that the Claude Code CLI is installed and that "
            "you are signed in, then optionally points the app at your projects folder.\n\n"
            "The whole process takes about a minute."
        ))
        t.Wrap(520)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(t, 0, wx.ALL, 8)
        p.SetSizer(s)
        return p

    def _make_cli(self) -> wx.Panel:
        p = wx.Panel(self._book)
        self._cli_status = wx.StaticText(p, label="Checking for Claude Code…")
        self._cli_status.Wrap(520)
        self._cli_detail = wx.StaticText(p, label="")
        self._cli_detail.Wrap(520)
        self._cli_check_btn = wx.Button(p, label="Check Again")
        self._cli_check_btn.Bind(wx.EVT_BUTTON, lambda _e: self._check_cli())
        self._cli_check_btn.Hide()
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(self._cli_status, 0, wx.ALL, 8)
        s.Add(self._cli_detail, 0, wx.LEFT | wx.BOTTOM, 8)
        s.Add(self._cli_check_btn, 0, wx.LEFT, 8)
        p.SetSizer(s)
        return p

    def _make_signin(self) -> wx.Panel:
        p = wx.Panel(self._book)
        intro = wx.StaticText(p, label=(
            "Claude Code Reader needs you to be signed in to Claude.\n\n"
            "If you have already run 'claude /login' in your terminal and it worked, "
            "click Already Signed In to skip this step.\n\n"
            "Otherwise click Sign In — your browser will open to complete authentication."
        ))
        intro.Wrap(520)
        self._signin_status = wx.StaticText(p, label="")
        self._signin_status.Wrap(520)
        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        self._signin_btn = wx.Button(p, label="Sign In")
        self._signin_btn.Bind(wx.EVT_BUTTON, lambda _e: self._do_login())
        self._already_btn = wx.Button(p, label="Already Signed In")
        self._already_btn.Bind(wx.EVT_BUTTON, lambda _e: self._go(+1))
        btn_row.Add(self._signin_btn, 0, wx.RIGHT, 12)
        btn_row.Add(self._already_btn, 0)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(intro, 0, wx.ALL, 8)
        s.Add(self._signin_status, 0, wx.LEFT | wx.BOTTOM, 8)
        s.Add(btn_row, 0, wx.LEFT, 8)
        p.SetSizer(s)
        return p

    def _make_projects(self) -> wx.Panel:
        p = wx.Panel(self._book)
        intro = wx.StaticText(p, label=(
            "Optionally choose the folder that contains all your projects "
            "(for example your 'development' or 'repos' folder). "
            "The app will list its subfolders when you open a new session.\n\n"
            "You can skip this and set it later from the File menu."
        ))
        intro.Wrap(520)
        self._proj_label = wx.StaticText(p, label=self._proj_display())
        choose_btn = wx.Button(p, label="Choose Folder…")
        choose_btn.Bind(wx.EVT_BUTTON, lambda _e: self._pick_folder())
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(intro, 0, wx.ALL, 8)
        s.Add(self._proj_label, 0, wx.LEFT | wx.BOTTOM, 8)
        s.Add(choose_btn, 0, wx.LEFT, 8)
        p.SetSizer(s)
        return p

    def _make_done(self) -> wx.Panel:
        p = wx.Panel(self._book)
        t = wx.StaticText(p, label=(
            "All done! Claude Code Reader is ready.\n\n"
            "Type in the Prompt field and press Enter to send.\n"
            "Press Cmd+R to jump to the latest response.\n"
            "Press Cmd+/ to pick a slash command.\n"
            "Press Cmd+Shift+M to cycle permission modes.\n\n"
            "Click Finish to open the app."
        ))
        t.Wrap(520)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(t, 0, wx.ALL, 8)
        p.SetSizer(s)
        return p

    # ---- navigation ----

    def _show_step(self, step: int) -> None:
        self._step = step
        self._book.SetSelection(step)
        n = len(self._STEPS)
        self._step_label.SetLabel(f"Step {step + 1} of {n}: {self._STEPS[step]}")
        self._back_btn.Enable(step > 0)
        if step == n - 1:
            self._next_btn.SetLabel("Finish")
        else:
            self._next_btn.SetLabel("Next")
        self._next_btn.Enable(True)
        if step == 1:
            wx.CallAfter(self._check_cli)
        self.Layout()
        announce(f"Step {step + 1} of {n}: {self._STEPS[step]}")

    def _go(self, direction: int) -> None:
        target = self._step + direction
        if target < 0:
            return
        if target >= len(self._STEPS):
            self.EndModal(wx.ID_OK)
            return
        self._show_step(target)

    def _on_key(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self.EndModal(wx.ID_CANCEL)
            return
        event.Skip()

    # ---- CLI step ----

    def _check_cli(self) -> None:
        self._claude_path = _find_claude()
        if self._claude_path:
            self._cli_status.SetLabel("Claude Code found:")
            self._cli_detail.SetLabel(self._claude_path)
            self._cli_check_btn.Hide()
            self._next_btn.Enable(True)
        else:
            self._cli_status.SetLabel(
                "Claude Code CLI was not found on this computer."
            )
            self._cli_detail.SetLabel(
                "Install it from claude.ai/claude-code (takes about a minute in your "
                "terminal), then click Check Again."
            )
            self._cli_detail.Wrap(520)
            self._cli_check_btn.Show()
            self._next_btn.Enable(False)
        self._pages[1].Layout()
        self.Layout()
        announce(self._cli_status.GetLabel())

    # ---- Sign-in step ----

    def _do_login(self) -> None:
        if not self._claude_path:
            self._claude_path = _find_claude()
        if not self._claude_path:
            self._signin_status.SetLabel(
                "Claude Code CLI not found. Please complete the previous step first."
            )
            announce(self._signin_status.GetLabel())
            return
        self._signin_btn.Disable()
        self._already_btn.Disable()
        self._next_btn.Disable()
        self._signin_status.SetLabel(
            "Waiting for sign-in… Complete authentication in your browser, then return here."
        )
        self._pages[2].Layout()
        self.Layout()
        announce(self._signin_status.GetLabel())
        self._login_thread = threading.Thread(target=self._run_login, daemon=True)
        self._login_thread.start()

    def _run_login(self) -> None:
        binary = self._claude_path
        rc = -1
        try:
            proc = subprocess.Popen(
                [binary, "/login"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
            )
            _out, _ = proc.communicate(timeout=300)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            rc = -1
        except Exception:
            rc = -2
        wx.CallAfter(self._on_login_done, rc)

    def _on_login_done(self, rc: int) -> None:
        self._signin_btn.Enable()
        self._already_btn.Enable()
        self._next_btn.Enable()
        if rc == 0:
            self._signin_status.SetLabel("Signed in successfully.")
            wx.CallAfter(self._go, +1)
        else:
            self._signin_status.SetLabel(
                "Sign-in did not complete (or timed out). "
                "Try again, or click Already Signed In if you are authenticated."
            )
        self._pages[2].Layout()
        self.Layout()
        announce(self._signin_status.GetLabel())

    # ---- Projects step ----

    def _proj_display(self) -> str:
        return f"Selected: {self.projects_folder}" if self.projects_folder else "None selected yet (optional)."

    def _pick_folder(self) -> None:
        with wx.DirDialog(
            self,
            "Choose your Projects folder",
            defaultPath=self.projects_folder or os.path.expanduser("~"),
            style=wx.DD_DEFAULT_STYLE,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            self.projects_folder = dlg.GetPath()
        self._proj_label.SetLabel(self._proj_display())
        self._pages[3].Layout()
        announce(f"Projects folder: {self.projects_folder}")


class MainFrame(wx.Frame):
    def __init__(self, initial_cwd: str):
        super().__init__(None, title="Claude Code Reader", size=(900, 760))

        # Shared audio cues (send / in-progress loop / received).
        self.earcons = Earcons(os.path.join(_resource_dir(), "EarCons"))

        # Remembered "Projects folder" — the parent folder that holds the
        # user's project directories. New Session lists its subfolders.
        cfg = _load_config()
        pf = cfg.get("projects_folder")
        self._projects_folder: Optional[str] = pf if pf and os.path.isdir(pf) else None

        # ----- Menu bar (gives us standard Cmd+T / Cmd+W on Mac) -----
        menubar = wx.MenuBar()
        file_menu = wx.Menu()
        new_item = file_menu.Append(
            wx.ID_NEW, "&New Session…\tCtrl+T", "Pick a project from your Projects folder"
        )
        other_item = file_menu.Append(
            wx.ID_ANY, "Open Other &Folder…\tCtrl+Shift+T", "Open a session in any folder you browse to"
        )
        set_pf_item = file_menu.Append(
            wx.ID_ANY, "Set &Projects Folder…", "Choose the folder that contains your projects"
        )
        file_menu.AppendSeparator()
        find_item = file_menu.Append(
            wx.ID_FIND, "&Find in Responses…\tCtrl+F", "Search the responses in this session"
        )
        file_menu.AppendSeparator()
        close_item = file_menu.Append(wx.ID_CLOSE, "&Close Session\tCtrl+W", "Close the current session tab")
        file_menu.AppendSeparator()
        quit_item = file_menu.Append(wx.ID_EXIT, "&Quit\tCtrl+Q")
        menubar.Append(file_menu, "&File")
        self.SetMenuBar(menubar)
        self.Bind(wx.EVT_MENU, lambda _e: self._new_session_from_project(), new_item)
        self.Bind(wx.EVT_MENU, lambda _e: self._open_other_folder(), other_item)
        self.Bind(wx.EVT_MENU, lambda _e: self._set_projects_folder(), set_pf_item)
        self.Bind(wx.EVT_MENU, lambda _e: self._find_active(), find_item)
        self.Bind(wx.EVT_MENU, lambda _e: self._close_current_session(), close_item)
        self.Bind(wx.EVT_MENU, lambda _e: self.Close(), quit_item)

        # ----- Top-level layout: session picker + notebook -----
        root = wx.Panel(self)
        root_sizer = wx.BoxSizer(wx.VERTICAL)

        picker_row = wx.BoxSizer(wx.HORIZONTAL)
        session_label = wx.StaticText(root, label="Session:")
        self.session_picker = wx.Choice(root, choices=[])
        self.session_picker.SetName("Session")
        self.session_picker.Bind(wx.EVT_CHOICE, self._on_picker_change)
        self.session_picker.Bind(wx.EVT_SET_FOCUS, self._on_picker_focus)
        picker_row.Add(session_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        picker_row.Add(self.session_picker, 1, wx.ALIGN_CENTER_VERTICAL)

        # Simplebook = a notebook with no visible tab strip; the dropdown is
        # the user-facing way to switch sessions.
        self.notebook = wx.Simplebook(root)
        self.notebook.SetName("Sessions")
        self.notebook.Bind(wx.EVT_BOOKCTRL_PAGE_CHANGED, self._on_tab_changed)

        root_sizer.Add(picker_row, 0, wx.EXPAND | wx.ALL, 8)
        root_sizer.Add(self.notebook, 1, wx.EXPAND | wx.ALL, 4)
        root.SetSizer(root_sizer)

        self.statusbar = self.CreateStatusBar()
        self._set_status_text("Ready")

        # Shortcuts. Cmd+L / Cmd+F focus the active tab's prompt / search.
        # Cmd+Shift+] and Cmd+Shift+[ move between tabs (Mac-standard).
        # Cmd+1..9 jump directly to tab N.
        id_focus_prompt = wx.NewIdRef()
        id_next_tab = wx.NewIdRef()
        id_prev_tab = wx.NewIdRef()
        id_cycle_mode = wx.NewIdRef()
        id_attach = wx.NewIdRef()
        id_jump_response = wx.NewIdRef()
        id_slash = wx.NewIdRef()
        self.Bind(wx.EVT_MENU, lambda _e: self._focus_active("prompt"), id=id_focus_prompt)
        self.Bind(wx.EVT_MENU, lambda _e: self._cycle_tab(+1), id=id_next_tab)
        self.Bind(wx.EVT_MENU, lambda _e: self._cycle_tab(-1), id=id_prev_tab)
        self.Bind(wx.EVT_MENU, lambda _e: self._cycle_mode_active(), id=id_cycle_mode)
        self.Bind(wx.EVT_MENU, lambda _e: self._attach_active(), id=id_attach)
        self.Bind(wx.EVT_MENU, lambda _e: self._jump_to_latest_response(), id=id_jump_response)
        self.Bind(wx.EVT_MENU, lambda _e: self._slash_active(), id=id_slash)

        accel_entries = [
            wx.AcceleratorEntry(wx.ACCEL_CMD, ord("L"), id_focus_prompt),
            wx.AcceleratorEntry(wx.ACCEL_CMD | wx.ACCEL_SHIFT, ord("]"), id_next_tab),
            wx.AcceleratorEntry(wx.ACCEL_CMD | wx.ACCEL_SHIFT, ord("["), id_prev_tab),
            wx.AcceleratorEntry(wx.ACCEL_CMD | wx.ACCEL_SHIFT, ord("M"), id_cycle_mode),
            wx.AcceleratorEntry(wx.ACCEL_CMD | wx.ACCEL_SHIFT, ord("A"), id_attach),
            wx.AcceleratorEntry(wx.ACCEL_CMD, ord("R"), id_jump_response),
            wx.AcceleratorEntry(wx.ACCEL_CMD, ord("/"), id_slash),
        ]
        self._tab_jump_ids: list[wx.WindowIDRef] = []
        for n in range(1, 10):
            tid = wx.NewIdRef()
            self._tab_jump_ids.append(tid)
            self.Bind(wx.EVT_MENU, lambda _e, idx=n - 1: self._jump_to_tab(idx), id=tid)
            accel_entries.append(wx.AcceleratorEntry(wx.ACCEL_CMD, ord(str(n)), tid))

        self.SetAcceleratorTable(wx.AcceleratorTable(accel_entries))

        self._add_session(initial_cwd)

        self.Bind(wx.EVT_CLOSE, self._on_close)

    # ----- Tab management -----
    def _add_session(self, cwd: str, initial_prompt: str = "") -> "SessionPanel":
        panel = SessionPanel(
            self.notebook,
            cwd,
            on_status=self._panel_status_changed,
            earcons=self.earcons,
            on_side_chat=self._open_side_chat,
        )
        self.notebook.AddPage(panel, _short_label(cwd), select=True)
        self._refresh_picker()
        if initial_prompt:
            panel.prompt.SetValue(initial_prompt)
            # Defer so the page is shown before the request fires.
            wx.CallAfter(panel.send_now)
        else:
            # Defer initial focus so VoiceOver picks it up after the page is shown.
            wx.CallAfter(panel.focus_prompt)
        return panel

    def _open_side_chat(self, cwd: str, message: str) -> None:
        """Open a /btw side chat as a new tab in the same directory."""
        self._add_session(cwd, initial_prompt=message)
        wx.CallAfter(announce, f"Side chat opened in {_short_label(cwd)}")

    def _refresh_picker(self) -> None:
        labels: list[str] = []
        for i in range(self.notebook.GetPageCount()):
            labels.append(f"{i + 1}. {self.notebook.GetPageText(i)}")
        self.session_picker.Set(labels)
        sel = self.notebook.GetSelection()
        if sel != wx.NOT_FOUND:
            self.session_picker.SetSelection(sel)

    def _on_picker_change(self, event: wx.CommandEvent) -> None:
        sel = self.session_picker.GetSelection()
        if sel != wx.NOT_FOUND and sel != self.notebook.GetSelection():
            self.notebook.SetSelection(sel)

    def _on_picker_focus(self, event: wx.FocusEvent) -> None:
        event.Skip()
        wx.CallAfter(announce, "Session picker, pop up button")

    def _cycle_tab(self, direction: int) -> None:
        count = self.notebook.GetPageCount()
        if count <= 1:
            return
        cur = self.notebook.GetSelection()
        nxt = (cur + direction) % count
        self.notebook.SetSelection(nxt)

    def _jump_to_tab(self, idx: int) -> None:
        if 0 <= idx < self.notebook.GetPageCount():
            self.notebook.SetSelection(idx)

    def _open_other_folder(self) -> None:
        """One-off: open a session in any folder the user browses to."""
        with wx.DirDialog(
            self,
            "Choose a folder for the new session",
            defaultPath=self._projects_folder or os.path.expanduser("~"),
            style=wx.DD_DEFAULT_STYLE,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            cwd = dlg.GetPath()
        self._add_session(cwd)
        wx.CallAfter(announce, f"New session: {_short_label(cwd)}")

    def _set_projects_folder(self) -> Optional[str]:
        """Choose and remember the parent folder that holds the projects."""
        with wx.DirDialog(
            self,
            "Choose your Projects folder (the folder that contains your project directories)",
            defaultPath=self._projects_folder or os.path.expanduser("~"),
            style=wx.DD_DEFAULT_STYLE,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return None
            path = dlg.GetPath()
        self._projects_folder = path
        cfg = _load_config()
        cfg["projects_folder"] = path
        _save_config(cfg)
        wx.CallAfter(announce, f"Projects folder set to {_short_label(path)}")
        return path

    def _new_session_from_project(self) -> None:
        """Pick a project from the remembered Projects folder and open it."""
        base = self._projects_folder
        if not base or not os.path.isdir(base):
            with wx.MessageDialog(
                self,
                "First choose your Projects folder — the folder that CONTAINS all your "
                "project folders (for example your 'development' folder). After that "
                "you'll pick a project from a list.\n\n"
                "You can change it later from File menu, Set Projects Folder.",
                "Set your Projects folder",
                style=wx.OK | wx.CANCEL | wx.ICON_INFORMATION,
            ) as info:
                if info.ShowModal() != wx.ID_OK:
                    return
            base = self._set_projects_folder()
            if not base:
                return
        # If the chosen folder holds no projects, the user probably picked a
        # single project instead of the parent — let them choose again.
        projects = _list_projects(base)
        while not projects:
            with wx.MessageDialog(
                self,
                f"No project folders were found inside:\n{base}\n\n"
                "That usually means you picked a single project instead of the folder "
                "that contains your projects. Choose a different Projects folder?",
                "No projects found",
                style=wx.YES_NO | wx.ICON_WARNING,
            ) as warn:
                if warn.ShowModal() != wx.ID_YES:
                    return
            base = self._set_projects_folder()
            if not base:
                return
            projects = _list_projects(base)
        names = [name for name, _ in projects]
        dlg = wx.SingleChoiceDialog(self, f"Choose a project in {base}", "New Session", names)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            idx = dlg.GetSelection()
        finally:
            dlg.Destroy()
        if 0 <= idx < len(projects):
            self._add_session(projects[idx][1])
            wx.CallAfter(announce, f"New session: {names[idx]}")

    def _close_current_session(self) -> None:
        if self.notebook.GetPageCount() <= 1:
            self._set_status_text("Cannot close the last session")
            return
        sel = self.notebook.GetSelection()
        if sel == wx.NOT_FOUND:
            return
        page = self.notebook.GetPage(sel)
        if isinstance(page, SessionPanel):
            page.cancel_worker()
        self.notebook.DeletePage(sel)
        self._refresh_picker()

    def _on_tab_changed(self, event: wx.BookCtrlEvent) -> None:
        event.Skip()
        # Keep the picker selection mirroring the notebook.
        sel = self.notebook.GetSelection()
        if sel != wx.NOT_FOUND and self.session_picker.GetSelection() != sel:
            self.session_picker.SetSelection(sel)
        page = self.notebook.GetCurrentPage()
        if isinstance(page, SessionPanel):
            self._set_status_text(page.last_status)
            wx.CallAfter(announce, f"Session: {_short_label(page.cwd)}")
            wx.CallAfter(page.focus_prompt)

    # ----- Status routing -----
    def _set_status_text(self, text: str) -> None:
        self.statusbar.SetStatusText(text)

    def _panel_status_changed(self, panel: SessionPanel, text: str) -> None:
        # Only show the status bar message for the currently visible tab.
        if self.notebook.GetCurrentPage() is panel:
            self._set_status_text(text)

    # ----- Focus delegation -----
    def _focus_active(self, which: str) -> None:
        page = self.notebook.GetCurrentPage()
        if not isinstance(page, SessionPanel):
            return
        if which == "prompt":
            page.focus_prompt()

    def _cycle_mode_active(self) -> None:
        page = self.notebook.GetCurrentPage()
        if isinstance(page, SessionPanel):
            page.cycle_mode()

    def _find_active(self) -> None:
        page = self.notebook.GetCurrentPage()
        if isinstance(page, SessionPanel):
            page.open_find()

    def _attach_active(self) -> None:
        page = self.notebook.GetCurrentPage()
        if isinstance(page, SessionPanel):
            page.attach_files()

    def _jump_to_latest_response(self) -> None:
        page = self.notebook.GetCurrentPage()
        if isinstance(page, SessionPanel):
            page.jump_to_latest_response()

    def _slash_active(self) -> None:
        page = self.notebook.GetCurrentPage()
        if isinstance(page, SessionPanel):
            page._pick_slash_command()

    # ----- Cleanup -----
    def _on_close(self, event: wx.CloseEvent) -> None:
        for i in range(self.notebook.GetPageCount()):
            page = self.notebook.GetPage(i)
            if isinstance(page, SessionPanel):
                page.cancel_worker()
        event.Skip()


def _bring_to_front() -> None:
    """Force the window to the foreground on macOS.

    When launched from a plain `python` invocation (rather than a .app bundle),
    macOS may treat the process as a background accessory and never activate its
    window. Claiming the regular activation policy and activating brings it to
    the front. No-op when AppKit isn't available.
    """
    if not _MAC_ANNOUNCE:
        return
    try:
        from AppKit import (  # type: ignore
            NSApplication,
            NSApplicationActivationPolicyRegular,
        )
        nsapp = NSApplication.sharedApplication()
        nsapp.setActivationPolicy_(NSApplicationActivationPolicyRegular)
        nsapp.activateIgnoringOtherApps_(True)
    except Exception:
        pass


def main() -> int:
    app = wx.App(False)

    cfg = _load_config()
    if not cfg.get("setup_complete") or _find_claude() is None:
        wizard = SetupWizard(None, cfg.get("projects_folder"))
        result = wizard.ShowModal()
        if result == wx.ID_OK:
            if wizard.projects_folder:
                cfg["projects_folder"] = wizard.projects_folder
            cfg["setup_complete"] = True
            _save_config(cfg)
        wizard.Destroy()
        # Even if cancelled, open the app — user may know what they're doing.

    frame = MainFrame(initial_cwd=os.getcwd())
    frame.Show()
    frame.Raise()
    _bring_to_front()
    app.MainLoop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
