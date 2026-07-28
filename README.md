# Claude Code Reader

An accessible, screen-reader-friendly desktop wrapper around the
[Claude Code](https://claude.com/claude-code) CLI. Built with wxPython so the
UI uses native widgets on every platform — `NSTableView` on macOS (the same
list widget Finder uses), Win32 controls on Windows.

Tested with **VoiceOver** on macOS and the standard Win32 Accessibility APIs
(NVDA / JAWS) on Windows.

## Live narration

The responses list is a running transcript, in order:

- **Your message** — every prompt you send appears as a `You: …` row before the
  response it belongs to, so a conversation reads top to bottom.
- **Thinking** — when the CLI forwards extended-thinking blocks they appear as
  `Thinking: …` rows.
- **Tool steps** — `Reading foo.py`, `Running: pytest -q`, `Searching for *.py`,
  spoken as they happen so you know what Claude is doing mid-task.
- **Tool results** — the actual output, one row, full text on Enter.
- **Claude's running commentary** — `Claude: …` rows, the messages it writes
  while it works, followed by its answer segmented into prose and code rows.

Each of these is spoken as it arrives (only for the tab you are looking at).
Tool results speak just their one-line preview, since they can run long. On
Windows this goes through `accessible_output2`, which talks to NVDA or JAWS
directly; on macOS it uses the VoiceOver announcement API.

## Copying

On any row: press **C** to copy that one row, or **Shift + C** to copy the whole
response it belongs to. The Menu key (or a right-click) opens the row's actions,
which also offer:

- **Copy whole response** — everything the list holds for that response, start to
  finish: your message, thinking, tool steps, tool results and the answer, in the
  order they appear. Code comes back in a fenced block; the other rows keep the
  same `You:` / `Thinking:` / `Result:` cue they announce.
- **Copy whole conversation** — the same thing for every row in the list, first
  to last, with a `Response N` line between responses.

## Steering a run

You do not have to wait for a task to finish to correct it. While it is
working, type into the prompt box and press **Enter**, or **Tab** once to the
**Steer** button and press it. The message goes straight into the running task
and Claude changes course — no need to stop it and start over. The row is added
as `You, steering: …`.

The Steer button is greyed out when nothing is running, so tabbing past it is
harmless. When a run is in progress the Send button is greyed out instead, which
means one Tab from the prompt lands you on Steer.

## Choosing the model

Type **/model** in the prompt and press Enter. A dialog opens with two combo
boxes: **Model** and **Effort**. Both lists are read from your installed Claude
Code CLI — nothing is hard-coded, so a model added by a CLI update shows up
without updating this app.

- The dialog opens on the model and effort Claude Code says it is **using right
  now**, read from the CLI itself. The first entry in each box reads
  "(CLI default) — currently Opus 5", so you can see the real value rather than
  a placeholder. Leaving it there passes no flag at all, which keeps that model.
- If the tab already has an override, the boxes open on it and the dialog says
  so.
- The Model box is editable, so you can type a full model ID (for example
  `claude-opus-5`) instead of picking an alias.
- The Effort box lists the levels the CLI accepts (low, medium, high, xhigh,
  max).

Asking the CLI costs about two seconds, so each tab asks once in the background
when it opens and the answer is reused for 15 minutes. In practice /model opens
instantly; it refreshes in the background each time, so a model you switched to
in the terminal shows up on the next open.

To skip the dialog, type the choice directly: `/model opus` or
`/model opus high`. Either way the choice applies to the next message you send,
for that tab only.

## Permission mode

Each tab has a **Permission mode** dropdown (Cmd / Ctrl + Shift + M cycles the
everyday three). A new tab does not start at "Default" — it starts at:

1. the mode you last picked in this app, if you have ever picked one; otherwise
2. `permissions.defaultMode` from Claude Code's own settings, read in the same
   order the CLI uses — `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR`),
   then the session folder's `.claude/settings.json`, then its
   `.claude/settings.local.json`; otherwise
3. `default`.

Changing the mode saves it, so it applies to new tabs and to the next launch.
The saved choice lives in this app's own config file and never rewrites your
Claude Code settings.

## Options menu

Under **Options** in the menu bar:

- **Show live activity in the list** — the rows described above. On by default.
- **Speak activity aloud** — read each one out as it arrives. Off by default;
  turn it on here if you want the run narrated.
- **Responses as a read-only text field** — swap the responses list box for a
  read-only edit field holding the same rows, one per line. NVDA then treats it
  as text: browse it with review commands or say-all, select across several rows,
  and copy with Ctrl + C. Off by default. Row keys still work — Enter opens the
  row under the caret, C and Shift + C copy, the Menu key opens its actions, and
  Ctrl + Up / Down jumps between responses. Your place is kept when you switch.
- **Classic view (quiet until the answer)** — one action that turns both
  narration settings off, so nothing appears or is spoken until the whole
  response is ready and it lands as a single response block. This is how the app
  behaved before live narration was added.

All three settings are remembered between launches.

## Requirements

The Claude Code CLI. You do not have to install it yourself first — on the
first launch the setup wizard looks for it, and if it isn't there it offers to
install it for you. See below.

## First launch

The setup wizard runs the first time you open the app, and again any time the
CLI can't be found. Its second step checks for Claude Code and reports one of
three things:

- **Found, and reachable from a terminal.** Nothing to do; press Next.
- **Not installed.** An **Install Claude Code** button appears. Pressing it
  downloads and runs Anthropic's official native installer for your platform —
  a real binary, no Node.js and no administrator rights — and puts it on your
  PATH. Progress appears in an "Installer output" field that is spoken as it
  arrives and can be reviewed afterwards.
- **Found, but not on your PATH.** The app can still run it, but typing
  `claude` in a terminal would fail, so an **Add to PATH** button appears.

The installer is `install.ps1` on Windows and `install.sh` on macOS and Linux,
both from `claude.ai`. If the machine has no way to run it — no PowerShell, or
no `curl` — the step shows the one-line command to paste into a terminal
instead, then **Check Again**.

### About PATH

The check never trusts the app's own environment. A GUI app launched from the
Dock or Explorer inherits a different PATH from the one a terminal builds, so
the app asks the same source the terminal will:

- **Windows** — the persistent PATH in the registry (your user PATH plus the
  system PATH).
- **macOS and Linux** — your actual login shell, so whatever your `.zprofile`,
  `.zshrc` or fish config builds up is what gets checked.

Adding to PATH then writes in the matching place:

- **Windows** — one entry in your own user environment (`HKCU\Environment`),
  which **cmd**, **PowerShell 5.1**, **pwsh 7** and **Windows Terminal** all
  read at startup, so a single entry covers every shell. The system-wide PATH
  is left alone. `setx` is deliberately not used: it truncates PATH at 1024
  characters. Existing entries are preserved exactly, including ones written as
  `%USERPROFILE%\…`. Windows is told the environment changed, so a terminal you
  open afterwards picks it up.
- **macOS and Linux** — one `export PATH=…` line appended to your login shell's
  startup file, under a `# Added by Claude Code Reader` comment. Which file
  depends on your shell: `~/.zshrc` for zsh (the macOS default), `~/.bash_profile`
  for bash on macOS, `~/.bashrc` for bash on Linux, `~/.config/fish/config.fish`
  for fish, `~/.profile` otherwise. The path is written as `$HOME/…`, everything
  already in the file is left untouched, and running it twice will not add a
  second copy.

Either way, terminals that were *already* open keep their old environment —
reopen them.

### Signing in

After the CLI is in place the wizard's next step signs you in. If you have
already run `claude /login` in a terminal, choose **Already Signed In**.

## Running from source

```bash
python3 -m venv .venv
source .venv/bin/activate          # on Windows: .venv\Scripts\activate
pip install -r requirements.txt
python claude_reader.py
```

Python 3.10 or newer.

## Keyboard shortcuts

| Shortcut | Action |
|----------|--------|
| Cmd / Ctrl + L | Focus prompt |
| Cmd / Ctrl + F | Focus search |
| Cmd / Ctrl + T | New session (type or browse to a folder) |
| Cmd / Ctrl + W | Close current session |
| Cmd / Ctrl + 1…9 | Jump to session N |
| Cmd / Ctrl + Shift + ] / [ | Next / previous session |
| Enter (in prompt) | Send — or steer, if a run is already going |
| Shift + Enter (in prompt) | Newline |
| Enter (on response row) | Open response in viewer |
| Esc (in viewer) | Close viewer |

## Building installable apps

The `.github/workflows/build.yml` workflow builds a `.dmg` for macOS and a
`.exe` for Windows automatically. Two ways to trigger it:

1. **Push a tag** — `git tag v0.1.0 && git push origin v0.1.0`. The workflow
   builds both, attaches them to a GitHub Release, and they're available on
   the repo's Releases page.
2. **Run on demand** — go to the Actions tab on GitHub, pick *Build app*,
   click *Run workflow*. The artifacts are downloadable from the run page
   (no Release created).

### Building locally

If you'd rather build on your own machine, install PyInstaller and run:

**macOS:**
```bash
pip install pyinstaller
pyinstaller --windowed --name "Claude Code Reader" claude_reader.py
hdiutil create -volname "Claude Code Reader" \
  -srcfolder "dist/Claude Code Reader.app" -ov -format UDZO \
  "Claude Code Reader.dmg"
```

**Windows:**
```bat
pip install pyinstaller
pyinstaller --onefile --windowed --name "Claude Code Reader" claude_reader.py
```

The Windows `.exe` lands in `dist\Claude Code Reader.exe`.

## First-launch notes

Both binaries are unsigned, so:

- **macOS** — first launch will be blocked by Gatekeeper. Right-click the app
  in Finder, choose *Open*, then confirm. After that it opens normally.
- **Windows** — SmartScreen may warn about an unrecognised publisher. Click
  *More info* → *Run anyway*.
