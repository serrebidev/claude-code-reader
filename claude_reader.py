"""Claude Code Reader — accessible wxPython wrapper around the Claude Code CLI.

Uses wxPython so the UI is built from native widgets per platform — on macOS
the responses list is a real NSTableView (the same widget Finder uses), which
VoiceOver reads cleanly with no interaction quirks. On Windows the same code
uses Win32 widgets that NVDA / JAWS handle natively.

Multi-session: the main window hosts a wx.Notebook with one tab per project
directory. Each tab owns its own conversation (session_id, prompt, responses
list) and its subprocess runs with that directory as cwd, mirroring how a
user would open multiple terminal sessions in different project folders.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import wx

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
    """Speak `text` via the screen reader without stealing focus."""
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
PREVIEW_LEN = 140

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


def _looks_like_auth_error(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in AUTH_ERROR_MARKERS)


def _flatten(text: str) -> str:
    return " ".join(text.split())


def _preview(text: str, limit: int = PREVIEW_LEN) -> str:
    flat = _flatten(text)
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def _short_label(path: str) -> str:
    """Tab label: directory basename, or full path if at the filesystem root."""
    name = Path(path).name
    return name or path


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


class ResponseDialog(wx.Dialog):
    """Modal read-only viewer for a single response. Esc closes."""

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
        viewer.SetName("Response text")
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
    """One conversation tab — owns its session_id, turns, and worker.

    `on_status(text)` is called whenever this panel wants to update the
    frame-level status bar; the frame decides whether to actually display
    it (only the active tab's status is shown).
    """

    def __init__(
        self,
        parent: wx.Window,
        cwd: str,
        on_status: Callable[["SessionPanel", str], None],
    ):
        super().__init__(parent)
        self.cwd = cwd
        self._on_status = on_status
        self.last_status = "Ready"

        self._turns: list[Turn] = []
        self._session_id: Optional[str] = None
        self._worker: Optional[ClaudeWorker] = None
        # Maps the visible row index -> (response_number, full_text).
        self._displayed: list[tuple[int, str]] = []

        cwd_label = wx.StaticText(self, label=f"Working directory: {cwd}")
        cwd_label.SetName("Working directory")

        prompt_label = wx.StaticText(self, label="Prompt:")
        self.prompt = wx.TextCtrl(
            self,
            style=wx.TE_MULTILINE | wx.TE_PROCESS_ENTER,
        )
        self.prompt.SetName("Prompt")
        self.prompt.SetHint("Type your prompt here. Enter to send, Shift+Enter for newline.")
        self.prompt.Bind(wx.EVT_KEY_DOWN, self._on_prompt_key)
        self.prompt.Bind(wx.EVT_SET_FOCUS, self._on_prompt_focus)
        char_h = self.prompt.GetCharHeight()
        self.prompt.SetMinSize((-1, char_h * 5 + 8))

        self.send_btn = wx.Button(self, label="Send")
        self.send_btn.SetName("Send")
        self.send_btn.Bind(wx.EVT_BUTTON, lambda _e: self._on_send())
        self.send_btn.Bind(wx.EVT_KEY_DOWN, self._on_send_key)

        search_label = wx.StaticText(self, label="Search responses:")
        self.search = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        self.search.SetName("Search responses")
        self.search.SetHint("Search responses (Enter to apply)")
        self.search.Bind(wx.EVT_TEXT_ENTER, lambda _e: self._apply_filter())

        responses_label = wx.StaticText(self, label="Responses:")
        self.responses = wx.ListBox(self, style=wx.LB_SINGLE | wx.LB_NEEDED_SB)
        self.responses.SetName("Responses")
        self.responses.Bind(wx.EVT_LISTBOX_DCLICK, self._on_list_activate)
        self.responses.Bind(wx.EVT_KEY_DOWN, self._on_list_key)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(cwd_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        sizer.Add(prompt_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        sizer.Add(self.prompt, 0, wx.EXPAND | wx.ALL, 6)
        sizer.Add(self.send_btn, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        sizer.Add(search_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        sizer.Add(self.search, 0, wx.EXPAND | wx.ALL, 6)
        sizer.Add(responses_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        sizer.Add(self.responses, 1, wx.EXPAND | wx.ALL, 6)
        self.SetSizer(sizer)

    # ----- Focus helpers -----
    def focus_prompt(self) -> None:
        self.prompt.SetFocus()

    def focus_search(self) -> None:
        self.search.SetFocus()

    # ----- Status forwarding -----
    def _set_status(self, text: str) -> None:
        self.last_status = text
        self._on_status(self, text)

    # ----- Prompt focus / key handling -----
    def _on_prompt_focus(self, event: wx.FocusEvent) -> None:
        event.Skip()
        wx.CallAfter(announce, "Prompt, edit text")

    def _on_prompt_key(self, event: wx.KeyEvent) -> None:
        key = event.GetKeyCode()
        if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if event.ShiftDown():
                event.Skip()  # default: insert newline
                return
            self._on_send()
            return
        event.Skip()

    def _on_send_key(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self._on_send()
            return
        event.Skip()

    # ----- Send flow -----
    def _on_send(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            self._set_status("Error: A request is already in progress")
            return

        prompt = self.prompt.GetValue().strip()
        if not prompt:
            self._set_status("Error: Prompt is empty")
            return

        self._turns.append(Turn(prompt=prompt))
        self.prompt.SetValue("")

        self._set_status("Sending...")
        self.send_btn.Disable()

        self._worker = ClaudeWorker(
            prompt,
            self._session_id,
            self.cwd,
            on_session=lambda sid: wx.CallAfter(self._on_session_started, sid),
            on_started=lambda: wx.CallAfter(self._set_status, "Receiving response..."),
            on_complete=lambda txt: wx.CallAfter(self._on_response_complete, txt),
            on_failed=lambda msg: wx.CallAfter(self._on_failed, msg),
            on_done=lambda: wx.CallAfter(self._on_worker_finished),
        )
        self._worker.start()

    def _on_session_started(self, session_id: str) -> None:
        if not self._session_id:
            self._session_id = session_id

    def _on_response_complete(self, text: str) -> None:
        if self._turns:
            self._turns[-1].response = text
        self._refresh_list()
        self._set_status("Response received")

    def _on_failed(self, message: str) -> None:
        if self._turns and not self._turns[-1].response:
            self._turns.pop()
        self._set_status(f"Error: {message}")

    def _on_worker_finished(self) -> None:
        if self.send_btn:
            self.send_btn.Enable()
        self._worker = None

    # ----- List + filter -----
    def _refresh_list(self) -> None:
        term = self.search.GetValue().strip().lower()
        responses = [t.response for t in self._turns if t.response]
        total = len(responses)

        labels: list[str] = []
        self._displayed = []
        for index, text in enumerate(responses, start=1):
            if term and term not in text.lower():
                continue
            labels.append(f"Response {index}: {_preview(text)}")
            self._displayed.append((index, text))

        self.responses.Set(labels)

        if term:
            self._set_status(f"Showing {len(self._displayed)} of {total} responses")

    def _apply_filter(self) -> None:
        term = self.search.GetValue().strip()
        self._refresh_list()
        if not term:
            self._set_status("Ready")

    def _on_list_key(self, event: wx.KeyEvent) -> None:
        key = event.GetKeyCode()
        if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            sel = self.responses.GetSelection()
            if sel != wx.NOT_FOUND:
                self._open_response(sel)
                return
        event.Skip()

    def _on_list_activate(self, event: wx.CommandEvent) -> None:
        self._open_response(event.GetSelection())

    def _open_response(self, sel: int) -> None:
        if not (0 <= sel < len(self._displayed)):
            return
        index, text = self._displayed[sel]
        dlg = ResponseDialog(self, text, f"Response {index}")
        try:
            dlg.ShowModal()
        finally:
            dlg.Destroy()
        self.responses.SetFocus()
        self.responses.SetSelection(sel)

    # ----- Cleanup hook -----
    def cancel_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            self._worker.cancel()
            self._worker.join(timeout=3)


class MainFrame(wx.Frame):
    def __init__(self, initial_cwd: str):
        super().__init__(None, title="Claude Code Reader", size=(900, 720))

        # ----- Menu bar (gives us standard Cmd+T / Cmd+W on Mac) -----
        menubar = wx.MenuBar()
        file_menu = wx.Menu()
        new_item = file_menu.Append(wx.ID_NEW, "&New Session\tCtrl+T", "Open a new session in a chosen directory")
        close_item = file_menu.Append(wx.ID_CLOSE, "&Close Session\tCtrl+W", "Close the current session tab")
        file_menu.AppendSeparator()
        quit_item = file_menu.Append(wx.ID_EXIT, "&Quit\tCtrl+Q")
        menubar.Append(file_menu, "&File")
        self.SetMenuBar(menubar)
        self.Bind(wx.EVT_MENU, lambda _e: self._open_new_session(), new_item)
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
        id_focus_search = wx.NewIdRef()
        id_next_tab = wx.NewIdRef()
        id_prev_tab = wx.NewIdRef()
        self.Bind(wx.EVT_MENU, lambda _e: self._focus_active("prompt"), id=id_focus_prompt)
        self.Bind(wx.EVT_MENU, lambda _e: self._focus_active("search"), id=id_focus_search)
        self.Bind(wx.EVT_MENU, lambda _e: self._cycle_tab(+1), id=id_next_tab)
        self.Bind(wx.EVT_MENU, lambda _e: self._cycle_tab(-1), id=id_prev_tab)

        accel_entries = [
            wx.AcceleratorEntry(wx.ACCEL_CMD, ord("L"), id_focus_prompt),
            wx.AcceleratorEntry(wx.ACCEL_CMD, ord("F"), id_focus_search),
            wx.AcceleratorEntry(wx.ACCEL_CMD | wx.ACCEL_SHIFT, ord("]"), id_next_tab),
            wx.AcceleratorEntry(wx.ACCEL_CMD | wx.ACCEL_SHIFT, ord("["), id_prev_tab),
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
    def _add_session(self, cwd: str) -> None:
        panel = SessionPanel(self.notebook, cwd, on_status=self._panel_status_changed)
        self.notebook.AddPage(panel, _short_label(cwd), select=True)
        self._refresh_picker()
        # Defer initial focus so VoiceOver picks it up after the page is shown.
        wx.CallAfter(panel.focus_prompt)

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

    def _open_new_session(self) -> None:
        with wx.DirDialog(
            self,
            "Choose a project directory for the new session",
            defaultPath=os.path.expanduser("~"),
            style=wx.DD_DEFAULT_STYLE,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            cwd = dlg.GetPath()
            self._add_session(cwd)
            wx.CallAfter(announce, f"New session: {_short_label(cwd)}")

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
        elif which == "search":
            page.focus_search()

    # ----- Cleanup -----
    def _on_close(self, event: wx.CloseEvent) -> None:
        for i in range(self.notebook.GetPageCount()):
            page = self.notebook.GetPage(i)
            if isinstance(page, SessionPanel):
                page.cancel_worker()
        event.Skip()


def main() -> int:
    app = wx.App(False)
    frame = MainFrame(initial_cwd=os.getcwd())
    frame.Show()
    app.MainLoop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
