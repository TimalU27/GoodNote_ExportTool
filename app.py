"""Goodnotes Export Tool - Tkinter GUI.

- Login button: manual Goodnotes Web login, session persisted
- Scan button: walk library, show hierarchical checklist
- Download path picker (default: ./Exports_GoodNotes)
- PDF export settings (file quality, PDF format, searchable handwriting),
  persisted in config.json
- Export Selected with live progress (current file x/y), pause / resume /
  stop (finishes current item, then stops)
- Fail-safe: if an export makes no progress for N seconds (default 120) the
  browser is closed, relaunched and the notebook retried, because Goodnotes
  sometimes leaves an export stuck forever
"""
import json
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from pathlib import Path

import goodnotes

APP_DIR = Path(__file__).resolve().parent
SESSION_DIR = str(APP_DIR / "gn_session_data")
METADATA_FILE = APP_DIR / "metadata.json"
CONFIG_FILE = APP_DIR / "config.json"
DEFAULT_DOWNLOADS = str(APP_DIR / "Exports_GoodNotes")

CHECKED, UNCHECKED, PARTIAL = "checked", "unchecked", "partial"
BOX = {CHECKED: "\u2611 ", UNCHECKED: "\u2610 ", PARTIAL: "\u25ea "}

QUALITY_KEYS_BY_LABEL = {v: k for k, v in goodnotes.FILE_QUALITY_LABELS.items()}
FORMAT_KEYS_BY_LABEL = {v: k for k, v in goodnotes.PDF_FORMAT_LABELS.items()}
QUALITY_DESCRIPTIONS = {
    "best": "Keeps images and handwriting as they are. Largest file size.",
    "medium": "Compresses images and handwriting slightly.",
    "lowest": "Heavy compression. Smallest file size.",
}
FORMAT_DESCRIPTIONS = {
    "flattened": "Compatible with most PDF viewers. Handwriting can be searched.",
    "editable": "Preserves outlines and hyperlinks; objects remain editable. "
                "Searchable handwriting is not available with Editable.",
}


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Goodnotes Export Tool")
        self.geometry("900x700")

        self.metadata: list[dict] = []
        self.node_info: dict[str, dict] = {}  # tree id -> {kind,path,title,state}
        self.id_counter = 0
        self.exported_count = 0  # progress within current export run

        self.msg_queue: queue.Queue = queue.Queue()
        self.pause_event = threading.Event()  # set = paused
        self.stop_event = threading.Event()   # set = stop requested
        self.busy = False  # login/scan/export running

        config = self._load_config()
        saved_options = self._load_export_options(config)
        self.download_var = tk.StringVar(value=self._load_download_path(config))
        self.quality_var = tk.StringVar(
            value=goodnotes.FILE_QUALITY_LABELS[saved_options["file_quality"]]
        )
        self.format_var = tk.StringVar(
            value=goodnotes.PDF_FORMAT_LABELS[saved_options["pdf_format"]]
        )
        self.searchable_var = tk.BooleanVar(
            value=saved_options["searchable_handwriting"]
        )
        self.stall_var = tk.IntVar(value=self._load_stall_timeout(config))
        self.option_help_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="Idle. Log in, then Scan.")
        self.progress_var = tk.StringVar(value="")

        self._build_widgets()
        self._sync_option_controls()
        self._load_metadata_from_disk()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(200, self._drain_queue)
        self.after(1500, self._maybe_auto_resume)
        self.update_idletasks()

    def _maybe_auto_resume(self):
        """If the app was relaunched while an export was running, resume it.

        The main GUI holds a lock on .export.lock for its whole lifetime. A
        second instance (for example the watchdog relaunching the GUI while
        the old one is still alive) sees the lock held and exits quietly
        without touching anything. The new instance resumes only when the
        previous GUI died while exporting (marker + no lock holder).
        """
        lock_path = APP_DIR / ".export.lock"
        self._lock_fh = None
        try:
            self._lock_fh = open(lock_path, "a+b")
            if os.name == "nt":
                import msvcrt
                self._lock_fh.seek(0)
                msvcrt.locking(self._lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            # Another GUI instance is already running: exit this one.
            if self._lock_fh is not None:
                self._lock_fh.close()
                self._lock_fh = None
            self.after(100, self.destroy)
            return

        marker = APP_DIR / ".export_in_progress.json"
        if not marker.exists() or self.busy:
            return
        try:
            info = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        if info.get("stopped_by_user"):
            # Deliberate shutdown while exporting: don't auto-resume.
            try:
                marker.unlink()
            except OSError:
                pass
            return
        pending = [m for m in self.metadata if not m.get("exported")]
        if not pending:
            self._clear_export_marker()
            return
        # If the interrupted run exported into a different folder than the
        # saved config, switch back to it so the resumed files land together.
        saved_root = info.get("download_root")
        try:
            if saved_root and Path(saved_root) != Path(self.download_var.get()):
                self.download_var.set(saved_root)
        except OSError:
            pass
        if isinstance(info.get("options"), dict):
            opts = self._load_export_options({"export_options": info["options"]})
            self.quality_var.set(goodnotes.FILE_QUALITY_LABELS[opts["file_quality"]])
            self.format_var.set(goodnotes.PDF_FORMAT_LABELS[opts["pdf_format"]])
            self.searchable_var.set(opts["searchable_handwriting"])
            self._sync_option_controls()
        # Restore the selection to "all pending" as the previous run had it.
        self._set_all(UNCHECKED)
        lookup = {(tuple(m["path"]), m["title"]): m for m in self.metadata}
        for nid, node in self.node_info.items():
            if node["kind"] == "notebook":
                m = lookup.get((tuple(node["path"]), node["title"]))
                if m and not m.get("exported"):
                    node["state"] = CHECKED
        self._refresh_all_labels()
        self.append_log(
            f"Resuming interrupted export: {len(pending)} pending notebooks."
        )
        self.status_var.set(f"Resuming export: {len(pending)} pending notebooks...")
        self._start_export(pending, saved_root, info.get("options"))

    # ---------------------------------------------------------- widgets
    def _build_widgets(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill=tk.X)

        ttk.Button(top, text="1. Login", command=self.on_login).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="2. Scan library", command=self.on_scan).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="Select all", command=lambda: self._set_all(CHECKED)).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="Deselect all", command=lambda: self._set_all(UNCHECKED)).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="Reset done flags", command=self.on_reset_done).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="Mark ticked pending", command=self.on_mark_pending).pack(side=tk.LEFT, padx=2)

        path_frame = ttk.Frame(self, padding=(8, 0))
        path_frame.pack(fill=tk.X)
        ttk.Label(path_frame, text="Download path:").pack(side=tk.LEFT)
        ttk.Entry(path_frame, textvariable=self.download_var, width=60).pack(
            side=tk.LEFT, padx=4, expand=True, fill=tk.X
        )
        ttk.Button(path_frame, text="Browse...", command=self.on_browse).pack(side=tk.LEFT)

        opts = ttk.LabelFrame(self, text="PDF export settings", padding=(8, 4))
        opts.pack(fill=tk.X, padx=8, pady=(6, 0))
        opt_row = ttk.Frame(opts)
        opt_row.pack(fill=tk.X)

        ttk.Label(opt_row, text="File quality:").pack(side=tk.LEFT)
        self.cmb_quality = ttk.Combobox(
            opt_row,
            textvariable=self.quality_var,
            values=list(QUALITY_KEYS_BY_LABEL),
            state="readonly",
            width=10,
        )
        self.cmb_quality.pack(side=tk.LEFT, padx=(4, 14))
        self.cmb_quality.bind("<<ComboboxSelected>>", self._on_export_setting_changed)

        ttk.Label(opt_row, text="PDF format:").pack(side=tk.LEFT)
        self.cmb_format = ttk.Combobox(
            opt_row,
            textvariable=self.format_var,
            values=list(FORMAT_KEYS_BY_LABEL),
            state="readonly",
            width=11,
        )
        self.cmb_format.pack(side=tk.LEFT, padx=(4, 14))
        self.cmb_format.bind("<<ComboboxSelected>>", self._on_export_setting_changed)

        self.chk_searchable = ttk.Checkbutton(
            opt_row,
            text="Searchable handwriting",
            variable=self.searchable_var,
            command=self._on_export_setting_changed,
        )
        self.chk_searchable.pack(side=tk.LEFT)

        ttk.Label(
            opts, textvariable=self.option_help_var, wraplength=850, justify=tk.LEFT
        ).pack(anchor=tk.W, pady=(3, 0))
        ttk.Label(
            opts,
            text="Page range: All pages  \u2022  File name: each notebook's title",
        ).pack(anchor=tk.W)

        guard_row = ttk.Frame(opts)
        guard_row.pack(fill=tk.X, pady=(3, 0))
        ttk.Label(
            guard_row,
            text="Fail-safe: if an export makes no progress for",
        ).pack(side=tk.LEFT)
        self.spn_stall = ttk.Spinbox(
            guard_row,
            from_=30,
            to=3600,
            increment=30,
            width=6,
            textvariable=self.stall_var,
            command=self._on_export_setting_changed,
        )
        self.spn_stall.pack(side=tk.LEFT, padx=4)
        self.spn_stall.bind("<FocusOut>", self._on_export_setting_changed)
        ttk.Label(
            guard_row,
            text="seconds, the browser is closed and relaunched, then that "
                 "notebook is retried.",
        ).pack(side=tk.LEFT)

        exp = ttk.Frame(self, padding=8)
        exp.pack(fill=tk.X)
        self.btn_export = ttk.Button(exp, text="3. Export selected", command=self.on_export)
        self.btn_export.pack(side=tk.LEFT, padx=2)
        self.btn_pause = ttk.Button(exp, text="Pause", command=self.on_pause, state=tk.DISABLED)
        self.btn_pause.pack(side=tk.LEFT, padx=2)
        self.btn_resume = ttk.Button(exp, text="Resume", command=self.on_resume, state=tk.DISABLED)
        self.btn_resume.pack(side=tk.LEFT, padx=2)
        self.btn_stop = ttk.Button(exp, text="Stop", command=self.on_stop, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=2)
        ttk.Label(exp, text=" (Stop finishes the current file, then stops.)").pack(side=tk.LEFT)

        mid = ttk.Frame(self, padding=(8, 0))
        mid.pack(fill=tk.BOTH, expand=True)
        ttk.Label(mid, text="Tick what to export (folders tick everything inside):").pack(anchor=tk.W)
        self.tree = ttk.Treeview(mid, columns=("exported",), show="tree headings")
        self.tree.heading("#0", text="Name")
        self.tree.heading("exported", text="Status")
        self.tree.column("exported", width=100, stretch=False)
        vsb = ttk.Scrollbar(mid, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.LEFT, fill=tk.Y)
        self.tree.bind("<ButtonRelease-1>", self._on_tree_click)
        self.tree.bind("<space>", self._on_tree_space)

        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.pack(fill=tk.X, padx=8, pady=(6, 0))
        ttk.Label(self, textvariable=self.progress_var, padding=(8, 0)).pack(anchor=tk.W)
        ttk.Label(self, textvariable=self.status_var, padding=(8, 0)).pack(anchor=tk.W)

        log_frame = ttk.Frame(self, padding=8)
        log_frame.pack(fill=tk.BOTH, expand=True)
        self.log = tk.Text(log_frame, height=10, state=tk.DISABLED, wrap=tk.WORD)
        self.log.pack(fill=tk.BOTH, expand=True)

    # ---------------------------------------------------------- config
    def _load_config(self) -> dict:
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                return cfg
        except (OSError, ValueError):
            pass
        return {}

    def _load_download_path(self, cfg: dict) -> str:
        p = cfg.get("download_path")
        return p if isinstance(p, str) and p.strip() else DEFAULT_DOWNLOADS

    def _load_stall_timeout(self, cfg: dict) -> int:
        return self._clamp_stall_timeout(
            cfg.get("stall_timeout_seconds", goodnotes.DEFAULT_STALL_TIMEOUT)
        )

    @staticmethod
    def _clamp_stall_timeout(value) -> int:
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            return int(goodnotes.DEFAULT_STALL_TIMEOUT)
        return min(max(seconds, 30), 3600)

    def _stall_timeout_from_ui(self) -> int:
        try:
            value = self.stall_var.get()
        except (tk.TclError, ValueError):
            value = goodnotes.DEFAULT_STALL_TIMEOUT
        return self._clamp_stall_timeout(value)

    def _load_export_options(self, cfg: dict) -> dict:
        saved = cfg.get("export_options")
        if not isinstance(saved, dict):
            saved = {}
        quality = saved.get("file_quality")
        if not isinstance(quality, str) or quality not in goodnotes.FILE_QUALITY_LABELS:
            quality = "best"
        pdf_format = saved.get("pdf_format")
        if (not isinstance(pdf_format, str)
                or pdf_format not in goodnotes.PDF_FORMAT_LABELS):
            pdf_format = "flattened"
        searchable = saved.get("searchable_handwriting")
        if not isinstance(searchable, bool):
            searchable = True
        return {
            "file_quality": quality,
            "pdf_format": pdf_format,
            "searchable_handwriting": searchable,
        }

    def _settings_from_ui(self) -> dict:
        format_key = FORMAT_KEYS_BY_LABEL.get(self.format_var.get(), "flattened")
        quality_key = QUALITY_KEYS_BY_LABEL.get(self.quality_var.get(), "best")
        return {
            "file_quality": quality_key,
            "pdf_format": format_key,
            "searchable_handwriting": bool(self.searchable_var.get()),
        }

    def _save_config(self):
        cfg = self._load_config()  # preserve unrelated keys if the user added any
        cfg["download_path"] = self.download_var.get()
        cfg["export_options"] = self._settings_from_ui()
        cfg["stall_timeout_seconds"] = self._stall_timeout_from_ui()
        try:
            CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        except OSError as e:
            self.append_log(f"Could not save config.json: {e}")

    def _on_export_setting_changed(self, _event=None):
        self._sync_option_controls()
        self._save_config()

    def _sync_option_controls(self):
        combo_state = tk.DISABLED if self.busy else "readonly"
        self.cmb_quality.configure(state=combo_state)
        self.cmb_format.configure(state=combo_state)

        quality_key = QUALITY_KEYS_BY_LABEL.get(self.quality_var.get(), "best")
        format_key = FORMAT_KEYS_BY_LABEL.get(self.format_var.get(), "flattened")
        # Goodnotes only shows Searchable handwriting for Flattened PDFs.
        searchable_state = (
            tk.NORMAL
            if format_key == "flattened" and not self.busy
            else tk.DISABLED
        )
        self.chk_searchable.configure(state=searchable_state)
        self.spn_stall.configure(
            state=tk.DISABLED if self.busy else tk.NORMAL
        )
        self.option_help_var.set(
            f"{QUALITY_DESCRIPTIONS[quality_key]}  {FORMAT_DESCRIPTIONS[format_key]}"
        )

    def _export_options_from_ui(self) -> goodnotes.ExportOptions:
        return goodnotes.ExportOptions(**self._settings_from_ui())

    # ---------------------------------------------------------- helpers
    def on_close(self):
        """Window X: ask the worker to stop and save before exiting."""
        if self.busy:
            self.stop_event.set()
            self.pause_event.clear()
            self._save_metadata()
            # The user closed the window on purpose: don't auto-resume on the
            # next launch, and drop the crash-recovery marker.
            marker = APP_DIR / ".export_in_progress.json"
            try:
                info = json.loads(marker.read_text(encoding="utf-8"))
                info["stopped_by_user"] = True
                marker.write_text(json.dumps(info), encoding="utf-8")
            except (OSError, ValueError):
                self._clear_export_marker()
        self._save_config()
        self._release_single_instance_lock()
        self.destroy()

    def _release_single_instance_lock(self):
        fh = getattr(self, "_lock_fh", None)
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass
        self._lock_fh = None

    def append_log(self, msg: str):
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, msg + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _drain_queue(self):
        try:
            while True:
                kind, *payload = self.msg_queue.get_nowait()
                if kind == "log":
                    self.append_log(payload[0])
                elif kind == "status":
                    self.status_var.set(payload[0])
                elif kind == "progress":
                    idx, total, title, where = payload
                    self.progress["maximum"] = total
                    self.progress["value"] = idx - 1
                    self.progress_var.set(f"Exporting [{idx}/{total}]: {title}  ({where})")
                elif kind == "item_done":
                    self.exported_count += 1
                    self.progress["value"] = self.exported_count
                    self._save_metadata()
                    self._refresh_status_column()
                elif kind == "rebuild_tree":
                    self._rebuild_tree()
                elif kind == "worker_done":
                    self._on_worker_done(payload[0])
        except queue.Empty:
            pass
        self.after(200, self._drain_queue)

    # ---------------------------------------------------------- metadata
    def _load_metadata_from_disk(self):
        if METADATA_FILE.exists():
            try:
                self.metadata = self._read_metadata_file()
                self._rebuild_tree()
                n = len(self.metadata)
                done = sum(1 for m in self.metadata if m.get("exported"))
                self.status_var.set(f"Loaded metadata.json: {done}/{n} exported. Scan to refresh.")
            except (OSError, ValueError) as e:
                self.append_log(f"Could not load metadata.json: {e}")

    @staticmethod
    def _read_metadata_file():
        # Retry briefly in case the previous GUI was killed mid-write.
        last_err = None
        for _ in range(5):
            try:
                return json.loads(METADATA_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                last_err = e
                time.sleep(0.3)
        raise last_err

    def _save_metadata(self):
        # Atomic write: the watchdog may kill/restart the app at any time, and
        # metadata.json must never be left truncated.
        tmp = METADATA_FILE.with_name(METADATA_FILE.name + ".tmp")
        try:
            tmp.write_text(json.dumps(self.metadata, indent=2), encoding="utf-8")
            os.replace(tmp, METADATA_FILE)
        except OSError as e:
            self.append_log(f"Could not save metadata.json: {e}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    # ---------------------------------------------------------- tree
    def _new_id(self) -> str:
        self.id_counter += 1
        return f"n{self.id_counter}"

    def _rebuild_tree(self):
        self.tree.delete(*self.tree.get_children())
        self.node_info.clear()
        folder_nodes: dict[str, str] = {}  # path key -> tree id

        def folder_node(path_parts: list[str]) -> str:
            key = "/".join(path_parts)
            if key in folder_nodes:
                return folder_nodes[key]
            parent = "" if not path_parts[:-1] else folder_node(path_parts[:-1])
            nid = self._new_id()
            self.tree.insert(parent, "end", nid, text=path_parts[-1], values=("",))
            self.node_info[nid] = {"kind": "folder", "path": list(path_parts),
                                   "title": path_parts[-1], "state": UNCHECKED}
            folder_nodes[key] = nid
            return nid

        for entry in self.metadata:
            path_parts = entry.get("path", [])
            parent = "" if not path_parts else folder_node(path_parts)
            nid = self._new_id()
            exported = "done" if entry.get("exported") else "pending"
            self.tree.insert(parent, "end", nid, text=entry.get("title", "?"),
                             values=(exported,))
            # default: pending items checked, done items unchecked
            self.node_info[nid] = {"kind": "notebook", "path": list(path_parts),
                                   "title": entry.get("title", "?"),
                                   "state": UNCHECKED if entry.get("exported") else CHECKED}
        self._refresh_all_labels()

    def _refresh_all_labels(self):
        # bottom-up: children first (longer paths first)
        folders = [nid for nid, i in self.node_info.items() if i["kind"] == "folder"]
        folders.sort(key=lambda nid: len(self.node_info[nid]["path"]), reverse=True)
        for nid in folders:
            self._update_folder_state(nid)
        for nid, info in self.node_info.items():
            self.tree.item(nid, text=BOX[info["state"]] + self._base_text(nid))

    def _base_text(self, nid: str) -> str:
        return self.node_info[nid]["title"]

    def _update_folder_state(self, nid: str):
        children = self.tree.get_children(nid)
        if not children:
            return
        states = {self.node_info[c]["state"] for c in children}
        if len(states) == 1:
            self.node_info[nid]["state"] = states.pop()
        else:
            self.node_info[nid]["state"] = PARTIAL

    def _set_subtree(self, nid: str, state: str):
        self.node_info[nid]["state"] = state
        for child in self.tree.get_children(nid):
            self._set_subtree(child, state)

    def _set_all(self, state: str):
        for child in self.tree.get_children(""):
            self._set_subtree(child, state)
        self._refresh_all_labels()

    def _toggle(self, nid: str):
        if not nid or nid not in self.node_info:
            return
        new_state = UNCHECKED if self.node_info[nid]["state"] == CHECKED else CHECKED
        self._set_subtree(nid, new_state)
        self._refresh_all_labels()

    def _on_tree_click(self, event):
        # Don't toggle when the expand/collapse arrow was clicked - that
        # would make folders impossible to open without (un)ticking them.
        if self.tree.identify("element", event.x, event.y) == "Treeitem.indicator":
            return
        self._toggle(self.tree.identify("item", event.x, event.y))

    def _on_tree_space(self, event):
        for nid in self.tree.selection():
            self._toggle(nid)
        return "break"

    def _refresh_status_column(self):
        lookup = {(tuple(m["path"]), m["title"]): m for m in self.metadata}
        for nid, info in self.node_info.items():
            if info["kind"] == "notebook":
                m = lookup.get((tuple(info["path"]), info["title"]))
                if m:
                    self.tree.set(nid, "exported", "done" if m.get("exported") else "pending")

    def _selected_notebooks(self) -> list[dict]:
        """Return metadata entries whose tree node is checked (notebooks only)."""
        wanted = set()
        for nid, info in self.node_info.items():
            if info["kind"] == "notebook" and info["state"] == CHECKED:
                wanted.add((tuple(info["path"]), info["title"]))
        return [m for m in self.metadata if (tuple(m["path"]), m["title"]) in wanted]

    # ---------------------------------------------------------- buttons
    def on_browse(self):
        chosen = filedialog.askdirectory(initialdir=self.download_var.get())
        if chosen:
            self.download_var.set(chosen)
            self._save_config()

    def on_mark_pending(self):
        """Clear the done flag for the ticked notebooks, allowing re-export."""
        if self.busy:
            messagebox.showinfo("Busy", "Wait for the current operation to finish.")
            return
        selected = self._selected_notebooks()
        if not selected:
            messagebox.showinfo(
                "Nothing ticked",
                "Tick the notebook(s) you want to mark pending, then press this button.",
            )
            return
        done = [m for m in selected if m.get("exported")]
        if not done:
            messagebox.showinfo(
                "Already pending", "All ticked notebooks are already pending."
            )
            return
        if not messagebox.askyesno(
            "Mark ticked pending",
            f"Clear the done flag for {len(done)} ticked notebook(s)?\n\n"
            "They remain ticked and can be exported again.",
        ):
            return
        for entry in done:
            entry["exported"] = False
        self._save_metadata()
        self._refresh_status_column()
        self.status_var.set(
            f"Marked {len(done)} notebook(s) pending. They are still ticked."
        )
        self.append_log(
            f"Marked {len(done)} ticked notebook(s) pending; ready to export again."
        )

    def on_reset_done(self):
        """Clear all exported flags so a fresh download can be selected."""
        if self.busy:
            messagebox.showinfo("Busy", "Wait for the current operation to finish.")
            return
        done = sum(1 for m in self.metadata if m.get("exported"))
        if not done:
            messagebox.showinfo("Nothing to reset", "No notebooks are marked done.")
            return
        if not messagebox.askyesno(
            "Reset done flags",
            f"Clear the done flag for all {len(self.metadata)} notebooks "
            f"({done} currently marked done)?\n\n"
            "Existing PDF files are not deleted. To keep the new downloads "
            "separate, change the download path first.",
        ):
            return
        for entry in self.metadata:
            entry["exported"] = False
        self._save_metadata()
        self._refresh_status_column()
        self.status_var.set("Done flags cleared. Click 'Select all', then Export selected.")
        self.append_log(
            f"Cleared done flags ({done} previously exported). "
            "Click 'Select all', then 'Export selected' for a fresh download."
        )

    def on_login(self):
        if self.busy:
            return
        self.busy = True
        self._sync_option_controls()
        self.status_var.set("Login: browser opening - log in manually...")
        threading.Thread(target=self._login_job, daemon=True).start()

    def _login_job(self):
        q = self.msg_queue
        try:
            goodnotes.login(SESSION_DIR, log=lambda m: q.put(("log", m)))
            q.put(("status", "Login successful. Now press Scan."))
        except Exception as e:
            q.put(("log", f"Login failed: {e}"))
            q.put(("status", "Login failed - see log."))
        finally:
            q.put(("worker_done", "login finished"))

    def on_scan(self):
        if self.busy:
            return
        self.busy = True
        self._sync_option_controls()
        self.stop_event.clear()
        self.status_var.set("Scanning library...")
        self.append_log("--- Scan started ---")
        threading.Thread(target=self._scan_job, daemon=True).start()

    def _scan_job(self):
        q = self.msg_queue
        try:
            results = goodnotes.scan_library(
                SESSION_DIR, log=lambda m: q.put(("log", m)), stop_event=self.stop_event
            )
            # merge exported flags from previous metadata
            old = {(tuple(m["path"]), m["title"]): m.get("exported", False) for m in self.metadata}
            for r in results:
                r["exported"] = old.get((tuple(r["path"]), r["title"]), False)
            self.metadata = results
            self._save_metadata()
            q.put(("log", f"Scan finished: {len(results)} notebooks found."))
            q.put(("status", f"Scan done: {len(results)} notebooks. Tick items, then Export."))
            q.put(("rebuild_tree",))  # via queue: Tk widgets must only be touched on the main thread
        except Exception as e:
            q.put(("log", f"Scan failed: {e}"))
            q.put(("status", "Scan failed - see log. Did the login expire?"))
        finally:
            q.put(("worker_done", "scan finished"))

    def on_export(self):
        if self.busy:
            return
        items = self._selected_notebooks()
        if not items:
            messagebox.showinfo("Nothing selected", "Tick at least one notebook first.")
            return
        pending = [m for m in items if not m.get("exported")]
        if len(pending) < len(items):
            skipped = len(items) - len(pending)
            if not pending:
                if not messagebox.askyesno(
                    "Already exported",
                    f"All {len(items)} selected are already exported. Re-export anyway?",
                ):
                    return
                pending = items
            elif not messagebox.askyesno(
                "Confirm",
                f"{len(pending)} pending + {skipped} already done selected.\n"
                "Export only the pending ones?",
            ):
                return
        # Snapshot UI values on the Tk thread; the worker must not read Tk vars.
        download_root = self.download_var.get()
        export_options = self._export_options_from_ui()
        self._start_export(pending, download_root, {
            "file_quality": export_options.file_quality,
            "pdf_format": export_options.pdf_format,
            "searchable_handwriting": export_options.searchable_handwriting,
        })

    def _start_export(self, pending, download_root=None, options_dict=None):
        if download_root is None:
            download_root = self.download_var.get()
        if options_dict is None:
            options_dict = self._settings_from_ui()
        export_options = goodnotes.ExportOptions(**options_dict)
        stall_timeout = self._stall_timeout_from_ui()
        self.busy = True
        self._sync_option_controls()
        self.pause_event.clear()
        self.stop_event.clear()
        self.exported_count = 0
        self._save_config()
        # Marker for crash recovery: present until the export ends cleanly.
        try:
            (APP_DIR / ".export_in_progress.json").write_text(
                json.dumps({
                    "download_root": download_root,
                    "options": options_dict,
                    "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                }), encoding="utf-8"
            )
        except OSError:
            pass
        self.progress["maximum"] = len(pending)
        self.progress["value"] = 0
        self.progress_var.set(f"Exporting [0/{len(pending)}]")
        self.btn_export.configure(state=tk.DISABLED)
        self.btn_pause.configure(state=tk.NORMAL)
        self.btn_stop.configure(state=tk.NORMAL)
        self.btn_resume.configure(state=tk.DISABLED)
        threading.Thread(
            target=self._export_job,
            args=(pending, download_root, export_options, stall_timeout),
            daemon=True,
        ).start()

    def _export_job(self, items, download_root, export_options, stall_timeout=None):
        q = self.msg_queue
        try:
            ok, fail = goodnotes.export_selection(
                SESSION_DIR,
                items,
                download_root,
                log=lambda m: q.put(("log", m)),
                progress=lambda i, t, title, where: q.put(("progress", i, t, title, where)),
                pause_event=self.pause_event,
                stop_event=self.stop_event,
                on_item_done=lambda _entry: q.put(("item_done",)),
                options=export_options,
                stall_timeout=stall_timeout,
                on_fatal=self._on_export_fatal,
            )
            # persist flags + refresh UI
            self._save_metadata()
            if self.stop_event.is_set():
                q.put(("status", f"Stopped after current file. OK: {ok}, failed: {fail}."))
            else:
                q.put(("status", f"Export finished. OK: {ok}, failed: {fail}."))
            q.put(("log", f"--- Export done: ok={ok} failed={fail} ---"))
        except Exception as e:
            q.put(("log", f"Export crashed: {e}"))
            q.put(("status", "Export crashed - see log. Re-run to resume."))
        finally:
            q.put(("worker_done", "export finished"))

    def _on_export_fatal(self):
        """Last resort when the browser is gone but Playwright is still blocked.

        Runs on the fail-safe thread. It saves progress, leaves the
        crash-recovery marker in place and exits, so the next launch (or
        watch_export.py) resumes the remaining notebooks instead of leaving a
        permanently frozen window behind.
        """
        self._save_metadata()
        try:
            with (APP_DIR / ".export_stalled.log").open("a", encoding="utf-8") as fh:
                fh.write(
                    f"{time.strftime('%Y-%m-%d %H:%M:%S')} export stalled: the "
                    "browser was closed but the automation stayed blocked. "
                    "Exiting so the export can be resumed.\n"
                )
        except OSError:
            pass
        os._exit(3)

    def on_pause(self):
        self.pause_event.set()
        self.status_var.set("Pausing after current step...")
        self.btn_pause.configure(state=tk.DISABLED)
        self.btn_resume.configure(state=tk.NORMAL)
        self.append_log("Paused (worker waits; current step finishes).")

    def on_resume(self):
        self.pause_event.clear()
        self.status_var.set("Resumed.")
        self.btn_pause.configure(state=tk.NORMAL)
        self.btn_resume.configure(state=tk.DISABLED)
        self.append_log("Resumed.")

    def on_stop(self):
        self.stop_event.set()
        self.pause_event.clear()  # don't stay stuck in pause
        self.status_var.set("Stopping after current file...")
        self.append_log("Stop requested - current file finishes, then it stops.")
        self.btn_stop.configure(state=tk.DISABLED)

    def _clear_export_marker(self):
        try:
            (APP_DIR / ".export_in_progress.json").unlink(missing_ok=True)
        except OSError:
            pass

    def _on_worker_done(self, msg):
        if msg == "export finished":
            self._clear_export_marker()
        self.busy = False
        self._sync_option_controls()
        self.btn_export.configure(state=tk.NORMAL)
        self.btn_pause.configure(state=tk.DISABLED)
        self.btn_resume.configure(state=tk.DISABLED)
        self.btn_stop.configure(state=tk.DISABLED)
        self._save_metadata()
        self._refresh_status_column()


if __name__ == "__main__":
    App().mainloop()
