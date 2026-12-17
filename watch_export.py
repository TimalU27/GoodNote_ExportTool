"""Watchdog for a running Goodnotes Export Tool GUI export.

Every POLL seconds it checks whether the export is still making progress
(metadata.json exported count changing or a PDF / in-flight .part file being
written under the download folder). If nothing changes for STALL_SECONDS
(default 10 minutes) it closes the stuck GUI, relaunches it with start.bat
and the GUI resumes the pending notebooks where it left off.

Run (while the GUI export is already going):
    .venv\\Scripts\\python.exe watch_export.py

Stop it with Ctrl+C or by killing the watch_export.py process.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DEFAULT_DOWNLOAD = APP_DIR / "Exports_GoodNotes"
METADATA_FILE = APP_DIR / "metadata.json"
CONFIG_FILE = APP_DIR / "config.json"


def now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def exported_count() -> int | None:
    try:
        data = json.loads(METADATA_FILE.read_text(encoding="utf-8"))
        return sum(1 for m in data if m.get("exported"))
    except Exception:
        return None


def app_pids() -> list[int]:
    """PIDs of the running Goodnotes Export Tool GUI (`python app.py`)."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
             "Where-Object { $_.CommandLine -match 'app\\.py' } | "
             "Select-Object -ExpandProperty ProcessId"],
            capture_output=True, text=True, timeout=20,
        ).stdout
        return [int(x) for x in out.split() if x.strip().isdigit()]
    except Exception:
        return []


def kill_app() -> None:
    # Kill the venv launcher and its child python together.
    for pid in app_pids():
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=20)
        except Exception:
            pass


def start_app() -> None:
    exe = APP_DIR / ".venv" / "Scripts" / "python.exe"
    subprocess.Popen(
        [str(exe), str(APP_DIR / "app.py")],
        cwd=str(APP_DIR),
        creationflags=subprocess.CREATE_NEW_CONSOLE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stall", type=int, default=600,
                    help="seconds without progress before a restart (default 600)")
    ap.add_argument("--poll", type=int, default=20)
    args = ap.parse_args()

    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        dl_dir = Path(cfg.get("download_path") or DEFAULT_DOWNLOAD)
    except Exception:
        dl_dir = DEFAULT_DOWNLOAD
    log_file = dl_dir / ".watch_export.log"
    state_file = dl_dir / ".watch_export_state.json"

    def log(msg: str) -> None:
        line = f"{now()} {msg}"
        print(line, flush=True)
        try:
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass

    def marker() -> float:
        """Latest mtime of any PDF or in-flight .part file in the download dir."""
        mx = 0.0
        if not dl_dir.exists():
            return mx
        for dirpath, _dirs, files in os.walk(dl_dir):
            for f in files:
                if f.lower().endswith((".pdf", ".part")):
                    try:
                        mx = max(mx, os.stat(os.path.join(dirpath, f)).st_mtime)
                    except OSError:
                        pass
        return mx

    def save_state(extra: dict) -> None:
        try:
            state_file.write_text(json.dumps(extra, indent=2), encoding="utf-8")
        except Exception:
            pass

    last_marker = marker()
    last_count = exported_count()
    last_progress = time.time()
    restarts = 0
    log(f"watchdog started pid={os.getpid()} stall={args.stall}s poll={args.poll}s "
        f"download={dl_dir} exported={last_count}")

    while True:
        time.sleep(args.poll)
        cur_marker = marker()
        cur_count = exported_count()
        if cur_marker > last_marker or (cur_count is not None and cur_count != last_count):
            last_marker = max(last_marker, cur_marker)
            last_count = cur_count
            last_progress = time.time()
            save_state({"last_progress": now(), "exported": cur_count, "restarts": restarts})
            continue

        idle = time.time() - last_progress
        if idle >= args.stall:
            pids = app_pids()
            log(f"STALL: no export progress for {idle:.0f}s (exported={cur_count}, "
                f"app_pids={pids}) -> killing GUI and restarting")
            kill_app()
            time.sleep(3)
            start_app()
            restarts += 1
            last_progress = time.time()
            last_marker = marker()
            last_count = exported_count()
            save_state({"last_progress": now(), "exported": last_count,
                        "restarts": restarts, "last_restart": now()})
            log(f"restarted GUI (restart #{restarts}); export will resume pending items")
            # Give the new GUI time to boot and start the first export. If it
            # doesn't auto-resume (e.g. the app was closed on purpose), just
            # keep watching: it will idle for the full stall window again.
            time.sleep(30)
            last_progress = time.time()
            last_marker = marker()
            last_count = exported_count()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("watchdog stopped")
