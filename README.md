# Goodnotes Export Tool

Bulk-export every notebook in your Goodnotes library to PDF, through Goodnotes
Web, with a small Windows desktop GUI. It walks your folder tree, lets you tick
what to export, and downloads each notebook as its own PDF. A built-in fail-safe
closes and relaunches the browser if Goodnotes gets stuck, so long unattended
exports keep going.

> Unofficial tool, not affiliated with Goodnotes. It drives Goodnotes Web like
> a human would (no private API), so a Goodnotes redesign can break its
> selectors. Use it for your own notebooks and respect Goodnotes' terms.

## Requirements

- Windows 10/11 (the browser fail-safe and watchdog use Windows process tools)
- Python 3.10 or newer
- A Goodnotes account that can sign in at <https://web.goodnotes.com>

## Install

```powershell
git clone <your-repo-url> goodnoteExport_tool
cd goodnoteExport_tool
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m playwright install chromium
```

The last command downloads the Chromium build Playwright drives (a few hundred
MB). You only need it once per machine. Nothing is installed globally.

## First export in 4 steps

```powershell
start.bat
```

(or `.venv\Scripts\python.exe app.py`)

1. **1. Login** – opens a Chromium window on Goodnotes Web. Sign in yourself
   (password, Google, Apple, ...). The session is stored in `gn_session_data/`
   and reused afterwards. Wait until the library grid is visible.
2. **2. Scan library** – walks every folder and fills the checklist. Goodnotes
   only keeps cards near the viewport in the page, so the scan scrolls each
   grid to pick up everything below the fold. A big library takes a while
   (tens of minutes); watch the log pane. Result is saved to `metadata.json`.
3. **Tick notebooks** – a folder ticks everything inside it. Pick a download
   folder and the PDF settings.
4. **3. Export selected** – exports each ticked notebook that is not done yet.
   Progress bar, current notebook and log are shown live; each finished
   notebook flips to `done` in the tree and is saved to `metadata.json`
   immediately, so a crash or restart only loses the notebook in flight.

PDFs are written as `<download path>\<folder>\...\<notebook title>.pdf`
(the folder structure of your library is mirrored). If a file already exists,
a ` (2)`, ` (3)`, ... suffix is added instead of overwriting it.

### Running unattended

Nothing else is required: if Goodnotes fails an export and the page stops
responding, the built-in fail-safe recycles the browser after 2 minutes and
retries that notebook (see below). For extra safety you can additionally run
the external watchdog in another terminal:

```powershell
.venv\Scripts\python.exe watch_export.py
```

## PDF export settings

Configured in the GUI and saved to `config.json`:

| Setting | Options | Default |
|---|---|---|
| File quality | Best, Medium, Lowest | Best |
| PDF format | Flattened, Editable | Flattened |
| Searchable handwriting | on / off (Flattened only; greyed out for Editable) | on |
| Fail-safe timeout | seconds without progress, 30–3600 | 120 |

Page range is always **All pages**, and each file is named after its notebook.
The script applies these settings in Goodnotes' **Export All Pages** dialog
before clicking **Export** and verifies the dialog shows what was requested.
Goodnotes remembers its last-used options, so matching values are left alone.

Changing settings does not clear any `exported` flags.

## What gets written where

| Path | Purpose | Safe to delete? |
|---|---|---|
| `Exports_GoodNotes/` | Default download folder (`config.json` can point elsewhere) | Your PDFs – keep them |
| `metadata.json` | The scan: `[{"path": [...], "title": "...", "exported": bool}, ...]` | Re-run Scan; flags are lost |
| `config.json` | Download path, PDF settings, fail-safe timeout | Recreated with defaults |
| `gn_session_data/` | Chromium profile with your Goodnotes login | Yes, then press Login again |
| `.pw_downloads/` | Temporary copy of the PDF being downloaded | Yes |
| `.export_in_progress.json` | Marker used to resume an interrupted export | Removed automatically when an export ends |
| `.export.lock` | Single-instance lock | Yes, while the app is closed |
| `.export_stalled.log` | Written only if the last-resort exit ever triggers | Yes |
| `Exports_GoodNotes/.watch_export.log`, `.watch_export_state.json` | External watchdog log/state | Yes |

All of these except the source files are in `.gitignore`.

## Reliability

### Built-in stall fail-safe (always on)

Goodnotes sometimes fails an export on its side and leaves the page stuck: no
download starts, the Export button never re-enables, the dialog freezes.
Playwright would then wait forever. The exporter detects this itself:

- **Progress** means the export loop moving to a new step (library loaded,
  folder opened, notebook opened, dialog opened/configured, confirm enabled,
  download started, download finished, PDF saved) **or** bytes growing in
  `.pw_downloads/`. A slow but working export is never interrupted.
- **No progress for 120 s** (adjustable in the GUI / `stall_timeout_seconds`):
  the watchdog thread force-kills that browser's processes, the blocked
  Playwright call aborts, a fresh browser is launched and the **same notebook**
  is retried (up to 2 retries). Then the export continues with the rest.
- **3 failed exports in a row** also relaunches the browser, to clear whatever
  state Goodnotes left behind.
- **Last resort**: if killing the browser still does not unblock Playwright,
  the app saves `metadata.json`, writes `.export_stalled.log` and exits. The
  next launch (or `watch_export.py`) resumes the pending notebooks from
  `.export_in_progress.json`.

Every PDF is checked for a `%PDF-` header before it is saved, and saved
atomically through a `.part` file, so a half-downloaded file never looks like a
finished export.

### External watchdog (`watch_export.py`, optional)

A second safety net for when the whole GUI is wedged, not just the browser:

```powershell
.venv\Scripts\python.exe watch_export.py [--stall 600] [--poll 20]
```

- Polls the download folder: progress = `exported` count in `metadata.json`
  changing, or any `.pdf` / `.part` file being written.
- After 10 minutes without progress it kills the GUI (`app.py` and its browser)
  and relaunches it; the app auto-resumes the pending notebooks with the same
  download folder and PDF settings.
- Logs to `Exports_GoodNotes/.watch_export.log` and the last state to
  `.watch_export_state.json`. Stop it with Ctrl+C.

### Pause, Stop, and closing the window

- **Pause / Resume** take effect between steps of the current notebook.
- **Stop** lets the current notebook finish, then stops the loop. Re-run
  Export later to continue.
- **Closing the window (X) while exporting** counts as deliberate: the app
  records `stopped_by_user` and will **not** auto-resume on the next launch.
  Use **Mark ticked pending** to re-export individual notebooks, or
  **Reset done flags** to clear all `exported` flags.
- Killing the process (Task Manager, crashed, watchdog) leaves the marker
  without `stopped_by_user`, so the next launch resumes automatically.
- Only one GUI runs at a time: a second launch exits immediately.

## Troubleshooting

| Symptom | What to do |
|---|---|
| Scan finds nothing / "login may have expired" | Press **1. Login** and sign in again. |
| Export fails with "Goodnotes did not open the Export All Pages dialog" | Goodnotes changed its UI, or the page was slow. Retry; if it persists, the selectors at the top of `goodnotes.py` (`data-testid` values) need updating. |
| A notebook is retried and fails every time | Open it manually in Goodnotes Web and check it loads; check the log pane. It is marked failed and the run continues with the next notebook. |
| Very large notebooks keep getting recycled by the fail-safe | Raise the fail-safe seconds in the GUI (or `stall_timeout_seconds` in `config.json`), e.g. to 300. |
| Scan misses notebooks in a folder | The grid must load before scrolling; re-run **2. Scan library** (it scrolls each folder to the end). |
| App closed mid-export, want it to resume | Launch `start.bat`; it resumes pending notebooks automatically unless you closed the window yourself. |
| Want to re-export specific notebooks | Tick them, press **Mark ticked pending**, then **Export selected**. |
| Want to re-export everything | **Reset done flags**, pick a fresh download folder, tick all, export. Existing PDFs are never deleted. |
| `start.bat` closes instantly | The virtual env is missing or broken; redo the Install steps. |

## Project layout

| File | Role |
|---|---|
| `app.py` | Tkinter GUI, config/metadata persistence, single-instance lock, crash-recovery auto-resume |
| `goodnotes.py` | Playwright automation: login, scan (virtualized grid scrolling), export dialog, PDF save, stall fail-safe |
| `watch_export.py` | Optional external watchdog (restarts a wedged GUI) |
| `start.bat` | Launches the GUI using `.venv` |

## Privacy and security

- `gn_session_data/` is a logged-in Chromium profile: anyone with it can access
  your Goodnotes account. It is gitignored. Delete it when you stop using the
  tool, or press **1. Login** again when it expires.
- `metadata.json` and `config.json` contain your notebook titles, folder names
  and local paths. They are gitignored too.
- Nothing is sent anywhere except to Goodnotes Web in your own browser.

## Notes

- Exports wait for UI readiness rather than sleeping fixed amounts. Timeouts
  (library 60 s, folder 15 s, editor 30 s, Share menu 5 s) are ceilings, so a
  healthy export proceeds immediately.
- Consecutive notebooks in the same folder reuse the opened folder view via
  history back, skipping the library reload and folder walk.
- Goodnotes Web can be slow in bursts (folder grids sometimes take 30–40 s to
  load), which is why the fail-safe measures *no progress*, not elapsed time.
- If a future Goodnotes update renames its `data-testid` attributes, exports
  fail with a clear error in the log instead of silently using wrong settings.
