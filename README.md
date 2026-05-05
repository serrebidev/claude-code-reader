# Claude Code Reader

An accessible, screen-reader-friendly desktop wrapper around the
[Claude Code](https://claude.com/claude-code) CLI. Built with wxPython so the
UI uses native widgets on every platform — `NSTableView` on macOS (the same
list widget Finder uses), Win32 controls on Windows.

Tested with **VoiceOver** on macOS and the standard Win32 Accessibility APIs
(NVDA / JAWS) on Windows.

## Requirements

- The Claude Code CLI must already be installed and signed in. Install from
  [claude.com/claude-code](https://claude.com/claude-code) and run
  `claude /login` once before launching this app.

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
| Cmd / Ctrl + T | New session (pick directory) |
| Cmd / Ctrl + W | Close current session |
| Cmd / Ctrl + 1…9 | Jump to session N |
| Cmd / Ctrl + Shift + ] / [ | Next / previous session |
| Enter (in prompt) | Send |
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
