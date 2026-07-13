import hashlib
import json
import os
import platform
import queue
import shutil
import sys
import threading
import time
import zipfile
import tkinter as tk
from dataclasses import asdict, dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from localization import t
from windows_paths import manifest_is_windows


APP_TITLE = "Codex Backup & Restore"
CONFIG_FILE = "codex_backup_restore_config_windows.json"
LEGACY_CONFIG_FILE = "codex_backup_restore_config.json"
MANIFEST_NAME = "manifest.json"
ZIP_MIN_DATE = (1980, 1, 1, 0, 0, 0)
ZIP_MAX_YEAR = 2107


@dataclass
class BackupItem:
    name: str
    path: str
    enabled: bool = True
    required: bool = False


class OperationCancelled(Exception):
    pass


def now_stamp():
    return time.strftime("%Y%m%d-%H%M%S")


def sha256_file(path: Path, chunk_size=4 * 1024 * 1024, progress=None):
    digest = hashlib.sha256()
    total = path.stat().st_size
    processed = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            processed += len(chunk)
            if progress:
                progress(processed, total)
    return digest.hexdigest()


def safe_zip_datetime(timestamp):
    try:
        value = time.localtime(timestamp)[:6]
    except (OSError, OverflowError, ValueError):
        return ZIP_MIN_DATE
    if value[0] < 1980:
        return ZIP_MIN_DATE
    if value[0] > ZIP_MAX_YEAR:
        return (ZIP_MAX_YEAR, 12, 31, 23, 59, 58)
    return value


def iter_tree(root: Path):
    for current_root, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in {"__pycache__"}]
        current = Path(current_root)
        yield current
        for filename in filenames:
            yield current / filename


def is_skippable_file_error(exc):
    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return True
    return getattr(exc, "winerror", None) in {2, 3, 5, 32, 33}


def zip_path(source: Path, archive_path: Path, log, progress, cancel_event):
    source = source.resolve()
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    if archive_path.exists():
        archive_path.unlink()

    if source.is_dir():
        parent = source.parent
        entries = list(iter_tree(source))
    else:
        parent = source.parent
        entries = [source]

    planned_entries = []
    skipped_files = []
    total_bytes = 0
    for entry in entries:
        try:
            stat = entry.stat()
            planned_entries.append((entry, stat))
            if entry.is_file():
                total_bytes += stat.st_size
        except OSError as exc:
            if not is_skippable_file_error(exc):
                raise RuntimeError(f"Cannot inspect backup source {entry}: {exc}") from exc
            skipped_files.append({"path": str(entry), "reason": str(exc)})
            log(t("[SKIP LOCKED] {path}: {reason}", path=entry, reason=exc))
    processed_bytes = 0
    file_count = 0
    last_report_at = 0.0
    last_report_bytes = 0

    def report_pack_progress(force=False):
        nonlocal last_report_at, last_report_bytes
        now = time.monotonic()
        if not force and processed_bytes - last_report_bytes < 8 * 1024 * 1024 and now - last_report_at < 0.5:
            return
        progress(
            processed_bytes,
            max(total_bytes, 1),
            t(
                "Packing {name}: {done}/{total}",
                name=source.name,
                done=format_bytes(processed_bytes),
                total=format_bytes(total_bytes),
            ),
        )
        last_report_at = now
        last_report_bytes = processed_bytes

    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
            for entry, initial_stat in planned_entries:
                if cancel_event.is_set():
                    raise OperationCancelled()
                try:
                    rel = entry.relative_to(parent).as_posix()
                    stat = entry.stat()
                    if entry.is_dir():
                        info = zipfile.ZipInfo(rel.rstrip("/") + "/")
                        info.date_time = safe_zip_datetime(stat.st_mtime)
                        info.compress_type = zipfile.ZIP_STORED
                        info.create_system = 3
                        info.external_attr = ((stat.st_mode & 0xFFFF) << 16) | 0x10
                        archive.writestr(info, b"")
                        continue

                    info = zipfile.ZipInfo(rel)
                    info.date_time = safe_zip_datetime(stat.st_mtime)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.create_system = 3
                    info.external_attr = (stat.st_mode & 0xFFFF) << 16
                    with entry.open("rb") as input_handle, archive.open(info, "w", force_zip64=True) as output_handle:
                        while True:
                            if cancel_event.is_set():
                                raise OperationCancelled()
                            chunk = input_handle.read(4 * 1024 * 1024)
                            if not chunk:
                                break
                            output_handle.write(chunk)
                            processed_bytes += len(chunk)
                            report_pack_progress()
                    file_count += 1
                except OSError as exc:
                    if not is_skippable_file_error(exc):
                        raise RuntimeError(f"Cannot back up {entry}: {exc}") from exc
                    skipped_files.append({"path": str(entry), "reason": str(exc)})
                    log(t("[SKIP LOCKED] {path}: {reason}", path=entry, reason=exc))
                    processed_bytes += initial_stat.st_size if entry.is_file() else 0
                    report_pack_progress(force=True)

            report_pack_progress(force=True)

        log(t("Verifying archive {name}...", name=archive_path.name))
        digest = sha256_file(
            archive_path,
            progress=lambda done, total: progress(
                done,
                max(total, 1),
                t(
                    "Verifying {name}: {done}/{total}",
                    name=archive_path.name,
                    done=format_bytes(done),
                    total=format_bytes(total),
                ),
            ),
        )
    except Exception:
        if archive_path.exists():
            try:
                archive_path.unlink()
            except OSError:
                pass
        raise
    log(f"[OK] Packed {source} -> {archive_path.name} ({file_count} files)")
    return {
        "source_path": str(source),
        "source_leaf": source.name,
        "archive": archive_path.name,
        "sha256": digest,
        "file_count": file_count,
        "source_bytes": total_bytes,
        "kind": "directory" if source.is_dir() else "file",
        "skipped_files": skipped_files,
    }


def format_bytes(value):
    value = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024


def extended_path(path):
    value = os.path.abspath(str(path))
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return value
    if value.startswith("\\\\"):
        return "\\\\?\\UNC\\" + value[2:]
    return "\\\\?\\" + value


def is_path_inside(child, parent):
    try:
        child_value = os.path.normcase(os.path.abspath(str(child)))
        parent_value = os.path.normcase(os.path.abspath(str(parent)))
        return os.path.commonpath([child_value, parent_value]) == parent_value
    except ValueError:
        return False


def remove_path(path):
    if not path.exists():
        return
    io_path = extended_path(path)
    if path.is_dir():
        shutil.rmtree(io_path)
    else:
        os.unlink(io_path)


def move_path(source, target):
    os.makedirs(extended_path(target.parent), exist_ok=True)
    shutil.move(extended_path(source), extended_path(target))


def extract_archive(archive_path: Path, target_parent: Path, log, progress, cancel_event):
    os.makedirs(extended_path(target_parent), exist_ok=True)
    with zipfile.ZipFile(archive_path, "r") as archive:
        members = archive.infolist()
        total = len(members)
        for index, member in enumerate(members, start=1):
            if cancel_event.is_set():
                raise OperationCancelled()
            archive.extract(member, extended_path(target_parent))
            if index % 200 == 0 or index == total:
                progress(index, total, t("Extracting {name}: {index}/{total}", name=archive_path.name, index=index, total=total))
    log(f"[OK] Extracted {archive_path.name} -> {target_parent}")


def backup_existing_path(path: Path, backup_run_root: Path, log, index=0):
    if not path.exists():
        return None
    leaf = sanitize_filename(path.name)[:48] or "data"
    path_hash = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:8]
    backup_path = backup_run_root / f"{index:02d}-{leaf}-{path_hash}"
    move_path(path, backup_path)
    log(f"[BACKUP] Existing {path} -> {backup_path}")
    return backup_path


def default_backup_items():
    home = Path.home()
    items = [BackupItem(t("Codex user data (.codex)"), str(home / ".codex"), True, True)]

    appdata = os.environ.get("APPDATA")
    localappdata = os.environ.get("LOCALAPPDATA")
    documents = Path(os.environ.get("USERPROFILE", str(home))) / "Documents"
    if appdata:
        items.append(BackupItem(t("Codex AppData Roaming"), str(Path(appdata) / "Codex"), True))
        items.append(BackupItem(t("OpenAI AppData Roaming"), str(Path(appdata) / "OpenAI"), True))
    if localappdata:
        items.append(BackupItem(t("Codex AppData Local"), str(Path(localappdata) / "Codex"), True))
        items.append(BackupItem(t("OpenAI AppData Local"), str(Path(localappdata) / "OpenAI"), True))
    items.append(BackupItem(t("Documents Codex projects"), str(documents / "Codex"), True))

    items.append(BackupItem(t("Git config"), str(home / ".gitconfig"), False))
    items.append(BackupItem(t("SSH keys/config"), str(home / ".ssh"), False))
    return items


class BackupRestoreApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(t(APP_TITLE))
        self.geometry("1120x740")
        self.minsize(980, 640)
        self.next_screen = None

        self.items = default_backup_items()
        self.queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker = None

        self.backup_root_var = tk.StringVar(value=str(Path.home() / "CodexFullBackups"))
        self.restore_dir_var = tk.StringVar(value="")
        self.restore_existing_backup_root_var = tk.StringVar(value=str(Path.home() / "CodexRestorePreBackups"))

        self.create_widgets()
        self.load_config()
        self.after(100, self.drain_queue)

    def create_widgets(self):
        notebook = ttk.Notebook(self)
        notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        self.backup_tab = ttk.Frame(notebook, padding=10)
        self.restore_tab = ttk.Frame(notebook, padding=10)
        notebook.add(self.backup_tab, text=t("Backup"))
        notebook.add(self.restore_tab, text=t("Restore"))

        self.create_backup_tab()
        self.create_restore_tab()
        self.create_bottom_panel()

    def create_backup_tab(self):
        top = ttk.Frame(self.backup_tab)
        top.pack(fill=tk.X)
        ttk.Label(top, text=t("Backup destination root")).pack(side=tk.LEFT)
        ttk.Entry(top, textvariable=self.backup_root_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        ttk.Button(top, text=t("Browse"), command=self.choose_backup_root).pack(side=tk.RIGHT)

        item_bar = ttk.Frame(self.backup_tab)
        item_bar.pack(fill=tk.X, pady=(10, 4))
        ttk.Label(item_bar, text=t("Items to include")).pack(side=tk.LEFT)
        ttk.Button(item_bar, text=t("Add Folder/File"), command=self.add_item_dialog).pack(side=tk.RIGHT, padx=4)
        ttk.Button(item_bar, text=t("Reset Defaults"), command=self.reset_default_items).pack(side=tk.RIGHT, padx=4)

        columns = ("enabled", "name", "path", "exists")
        self.tree = ttk.Treeview(self.backup_tab, columns=columns, show="headings", selectmode="browse")
        headings = {"enabled": t("enabled"), "name": t("name"), "path": t("path"), "exists": t("exists")}
        for col, width in [("enabled", 80), ("name", 220), ("path", 620), ("exists", 90)]:
            self.tree.heading(col, text=headings[col])
            self.tree.column(col, width=width, anchor=tk.W)
        self.tree.pack(fill=tk.BOTH, expand=True)
        self.tree.bind("<Double-1>", lambda _event: self.edit_selected_item())

        buttons = ttk.Frame(self.backup_tab)
        buttons.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(buttons, text=t("Edit"), command=self.edit_selected_item).pack(side=tk.LEFT, padx=4)
        ttk.Button(buttons, text=t("Toggle"), command=self.toggle_selected_item).pack(side=tk.LEFT, padx=4)
        ttk.Button(buttons, text=t("Remove"), command=self.remove_selected_item).pack(side=tk.LEFT, padx=4)
        ttk.Button(buttons, text=t("Save Config"), command=self.save_config).pack(side=tk.RIGHT, padx=4)
        ttk.Button(buttons, text=t("Start Full Backup"), command=self.start_backup).pack(side=tk.RIGHT, padx=4)

    def create_restore_tab(self):
        top = ttk.LabelFrame(self.restore_tab, text=t("Backup package"), padding=10)
        top.pack(fill=tk.X)
        ttk.Entry(top, textvariable=self.restore_dir_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(top, text=t("Browse"), command=self.choose_restore_dir).pack(side=tk.LEFT)
        ttk.Button(top, text=t("Inspect"), command=self.inspect_restore).pack(side=tk.LEFT, padx=4)

        backup = ttk.LabelFrame(self.restore_tab, text=t("Before restore"), padding=10)
        backup.pack(fill=tk.X, pady=(10, 8))
        ttk.Label(backup, text=t("Existing local data will be moved here before restore")).pack(side=tk.LEFT)
        ttk.Entry(backup, textvariable=self.restore_existing_backup_root_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        ttk.Button(backup, text=t("Browse"), command=self.choose_restore_backup_root).pack(side=tk.RIGHT)

        self.restore_tree = ttk.Treeview(self.restore_tab, columns=("name", "source", "archive", "files", "bytes"), show="headings")
        headings = {"name": t("name"), "source": t("source"), "archive": t("archive"), "files": t("files"), "bytes": t("bytes")}
        for col, width in [("name", 220), ("source", 430), ("archive", 260), ("files", 80), ("bytes", 120)]:
            self.restore_tree.heading(col, text=headings[col])
            self.restore_tree.column(col, width=width, anchor=tk.W)
        self.restore_tree.pack(fill=tk.BOTH, expand=True)

        actions = ttk.Frame(self.restore_tab)
        actions.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(actions, text=t("One-click Restore"), command=self.start_restore).pack(side=tk.RIGHT, padx=4)

    def create_bottom_panel(self):
        bottom = ttk.Frame(self, padding=(10, 0, 10, 10))
        bottom.pack(fill=tk.X)
        self.progress = ttk.Progressbar(bottom, mode="determinate")
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.status_var = tk.StringVar(value=t("Ready"))
        ttk.Label(bottom, textvariable=self.status_var, width=34).pack(side=tk.LEFT)
        self.cancel_button = ttk.Button(bottom, text=t("Cancel"), command=self.cancel_operation, state=tk.DISABLED)
        self.cancel_button.pack(side=tk.RIGHT)
        self.return_button = ttk.Button(bottom, text=t("Return to main menu"), command=self.return_to_main)
        self.return_button.pack(side=tk.RIGHT, padx=(0, 8))

        log_frame = ttk.LabelFrame(self, text=t("Log"), padding=10)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        self.log_text = tk.Text(log_frame, height=11, wrap=tk.WORD)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.configure(yscrollcommand=scrollbar.set)

        self.refresh_items()

    def refresh_items(self):
        self.tree.delete(*self.tree.get_children())
        for index, item in enumerate(self.items):
            exists = t("yes") if Path(item.path).exists() else t("no")
            self.tree.insert("", tk.END, iid=str(index), values=(t("yes") if item.enabled else t("no"), item.name, item.path, exists))

    def choose_backup_root(self):
        chosen = filedialog.askdirectory(title=t("Choose backup destination"))
        if chosen:
            self.backup_root_var.set(chosen)

    def choose_restore_dir(self):
        chosen = filedialog.askdirectory(title=t("Choose a Codex backup folder"))
        if chosen:
            self.restore_dir_var.set(chosen)
            self.inspect_restore()

    def choose_restore_backup_root(self):
        chosen = filedialog.askdirectory(title=t("Choose pre-restore backup folder"))
        if chosen:
            self.restore_existing_backup_root_var.set(chosen)

    def reset_default_items(self):
        self.items = default_backup_items()
        self.refresh_items()

    def add_item_dialog(self, index=None):
        item = self.items[index] if index is not None else BackupItem("", "", True)
        dialog = ItemDialog(self, item)
        self.wait_window(dialog)
        if dialog.result:
            if index is None:
                self.items.append(dialog.result)
            else:
                self.items[index] = dialog.result
            self.refresh_items()

    def edit_selected_item(self):
        selected = self.tree.selection()
        if selected:
            self.add_item_dialog(int(selected[0]))

    def toggle_selected_item(self):
        selected = self.tree.selection()
        if selected:
            index = int(selected[0])
            self.items[index].enabled = not self.items[index].enabled
            self.refresh_items()

    def remove_selected_item(self):
        selected = self.tree.selection()
        if selected:
            del self.items[int(selected[0])]
            self.refresh_items()

    def start_backup(self):
        if self.worker and self.worker.is_alive():
            return
        enabled = [item for item in self.items if item.enabled]
        if not enabled:
            messagebox.showerror(t(APP_TITLE), t("No backup items enabled."))
            return
        self.save_config(silent=True)
        self.start_worker(lambda: self.backup_worker(enabled))

    def backup_worker(self, items):
        backup_root = Path(self.backup_root_var.get()).expanduser()
        backup_dir = backup_root / f"codex-full-backup-{now_stamp()}"
        backup_dir.mkdir(parents=True, exist_ok=False)
        self.post_log(t("Backup folder: {path}", path=backup_dir))

        manifest_items = []
        skipped = []
        skipped_file_count = 0
        for index, item in enumerate(items, start=1):
            if self.cancel_event.is_set():
                raise OperationCancelled()
            source = Path(item.path).expanduser()
            if not source.exists():
                skipped.append({"name": item.name, "path": str(source), "reason": "missing"})
                self.post_log(f"[SKIP] Missing: {source}")
                continue
            archive_name = f"{index:02d}-{sanitize_filename(item.name)}.zip"
            archive_path = backup_dir / archive_name
            self.post_log(t("Packing item {index}/{total}: {name}", index=index, total=len(items), name=item.name))
            meta = zip_path(source, archive_path, self.post_log, self.post_progress, self.cancel_event)
            meta["name"] = item.name
            meta["enabled"] = item.enabled
            skipped_file_count += len(meta.get("skipped_files", []))
            manifest_items.append(meta)

        manifest = {
            "tool": APP_TITLE,
            "version": 2,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "host": platform.node(),
            "platform": platform.platform(),
            "source_system": platform.system(),
            "source_architecture": platform.machine(),
            "home": str(Path.home()),
            "items": manifest_items,
            "skipped": skipped,
            "skipped_file_count": skipped_file_count,
        }
        manifest_path = backup_dir / MANIFEST_NAME
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        self.post_log(f"Manifest written: {manifest_path}")
        if skipped_file_count:
            self.post_done(t("Backup completed with {count} skipped locked/transient files: {path}", count=skipped_file_count, path=backup_dir))
        else:
            self.post_done(t("Backup completed: {path}", path=backup_dir))

    def inspect_restore(self):
        self.restore_tree.delete(*self.restore_tree.get_children())
        restore_dir = Path(self.restore_dir_var.get())
        manifest_path = restore_dir / MANIFEST_NAME
        if not manifest_path.exists():
            messagebox.showerror(t(APP_TITLE), t("manifest.json not found in {path}", path=restore_dir))
            return
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            for index, item in enumerate(manifest.get("items", [])):
                self.restore_tree.insert("", tk.END, iid=str(index), values=(
                    item.get("name", ""),
                    item.get("source_path", ""),
                    item.get("archive", ""),
                    item.get("file_count", 0),
                    item.get("source_bytes", 0),
                ))
            self.post_log(f"Loaded backup manifest: {manifest_path}")
        except Exception as exc:
            messagebox.showerror(t(APP_TITLE), str(exc))

    def start_restore(self):
        if self.worker and self.worker.is_alive():
            return
        restore_dir = Path(self.restore_dir_var.get())
        if not (restore_dir / MANIFEST_NAME).exists():
            messagebox.showerror(t(APP_TITLE), t("Choose a valid backup folder first."))
            return
        confirmed = messagebox.askyesno(
            t(APP_TITLE),
            t("Close Codex before restoring. Existing local Codex data at matching paths will be moved to the pre-restore backup folder. Continue?"),
        )
        if not confirmed:
            return
        self.start_worker(lambda: self.restore_worker(restore_dir))

    def restore_worker(self, restore_dir: Path):
        manifest = json.loads((restore_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        if not manifest_is_windows(manifest):
            raise RuntimeError(t(
                "This tool only restores backup packages created on Windows.",
            ))
        items = manifest.get("items", [])
        pre_backup_root = Path(self.restore_existing_backup_root_var.get()).expanduser()
        pre_backup_root.mkdir(parents=True, exist_ok=True)
        backup_run_root = pre_backup_root / now_stamp()

        restore_plan = []
        running_tool = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve()
        for index, item in enumerate(items, start=1):
            original_path = Path(item["source_path"])
            target_parent = original_path.parent
            target_path = target_parent / item["source_leaf"]
            if is_path_inside(running_tool, target_path):
                raise RuntimeError(t(
                    "Restore target {target} contains the running tool {tool}. Copy the EXE outside that target folder and run restore again.",
                    target=target_path,
                    tool=running_tool,
                ))
            restore_plan.append({
                "index": index,
                "item": item,
                "archive_path": restore_dir / item["archive"],
                "target_parent": target_parent,
                "target_path": target_path,
                "backup_path": None,
                "original_existed": target_path.exists(),
                "protected": False,
                "extraction_started": False,
            })

        self.post_log(t("Verifying backup archives..."))
        for plan in restore_plan:
            if self.cancel_event.is_set():
                raise OperationCancelled()
            index = plan["index"]
            item = plan["item"]
            archive_path = plan["archive_path"]
            if not archive_path.exists():
                raise FileNotFoundError(f"Missing archive: {archive_path}")
            actual_hash = sha256_file(archive_path)
            if actual_hash != item["sha256"]:
                raise ValueError(f"SHA256 mismatch: {archive_path}")
            self.post_progress(index, len(items), t("Verified {index}/{total}", index=index, total=len(items)))

        self.post_log(t("Protecting existing data before restore..."))
        try:
            for plan in restore_plan:
                if self.cancel_event.is_set():
                    raise OperationCancelled()
                if plan["original_existed"]:
                    plan["backup_path"] = backup_existing_path(
                        plan["target_path"],
                        backup_run_root,
                        self.post_log,
                        plan["index"],
                    )
                    plan["protected"] = True

            self.post_log(t("Restoring archives..."))
            for plan in restore_plan:
                if self.cancel_event.is_set():
                    raise OperationCancelled()
                plan["extraction_started"] = True
                extract_archive(
                    plan["archive_path"],
                    plan["target_parent"],
                    self.post_log,
                    self.post_progress,
                    self.cancel_event,
                )
                self.post_progress(plan["index"], len(items), t("Restored {index}/{total}", index=plan["index"], total=len(items)))
        except Exception:
            self.post_log(t("Restore failed; rolling back existing data..."))
            rollback_errors = []
            for plan in reversed(restore_plan):
                try:
                    if plan["protected"]:
                        if plan["target_path"].exists():
                            remove_path(plan["target_path"])
                        backup_path = plan["backup_path"]
                        if backup_path and backup_path.exists():
                            move_path(backup_path, plan["target_path"])
                    elif not plan["original_existed"] and plan["extraction_started"] and plan["target_path"].exists():
                        remove_path(plan["target_path"])
                except Exception as rollback_exc:
                    rollback_errors.append(f"{plan['target_path']}: {rollback_exc}")
                    self.post_log(f"[ROLLBACK ERROR] {plan['target_path']}: {rollback_exc}")
            if rollback_errors:
                raise RuntimeError(t("Restore failed and rollback was incomplete. Check the log and pre-restore backup folder."))
            self.post_log(t("Rollback completed; existing data was restored."))
            raise

        self.post_done(t("Restore completed."))

    def start_worker(self, target):
        self.cancel_event.clear()
        self.cancel_button.configure(state=tk.NORMAL)
        self.return_button.configure(state=tk.DISABLED)
        self.status_var.set(t("Running"))
        self.worker = threading.Thread(target=self.worker_wrapper, args=(target,), daemon=True)
        self.worker.start()

    def worker_wrapper(self, target):
        try:
            target()
        except OperationCancelled:
            self.queue.put(("cancelled", None))
        except Exception as exc:
            self.queue.put(("error", str(exc)))

    def cancel_operation(self):
        self.cancel_event.set()
        self.status_var.set(t("Cancelling..."))

    def post_log(self, message):
        self.queue.put(("log", message))

    def post_progress(self, current, total, message):
        self.queue.put(("progress", current, total, message))

    def post_done(self, message):
        self.queue.put(("done", message))

    def drain_queue(self):
        try:
            while True:
                event = self.queue.get_nowait()
                kind = event[0]
                if kind == "log":
                    self.append_log(event[1])
                elif kind == "progress":
                    _, current, total, message = event
                    self.progress["maximum"] = max(total, 1)
                    self.progress["value"] = current
                    self.status_var.set(message)
                elif kind == "done":
                    message = event[1]
                    self.append_log(message)
                    self.finish_operation()
                    messagebox.showinfo(t(APP_TITLE), message)
                elif kind == "cancelled":
                    self.append_log(t("Operation cancelled."))
                    self.finish_operation()
                elif kind == "error":
                    message = event[1]
                    self.append_log(f"{t('ERROR')}: {message}")
                    self.finish_operation()
                    messagebox.showerror(t(APP_TITLE), message)
        except queue.Empty:
            pass
        self.after(100, self.drain_queue)

    def finish_operation(self):
        self.cancel_button.configure(state=tk.DISABLED)
        self.return_button.configure(state=tk.NORMAL)
        self.status_var.set(t("Ready"))
        self.refresh_items()

    def return_to_main(self):
        if self.worker and self.worker.is_alive():
            messagebox.showwarning(t(APP_TITLE), t("Wait for the current operation to finish before returning to the main menu."))
            return
        self.next_screen = "launcher"
        self.destroy()

    def append_log(self, message):
        self.log_text.insert(tk.END, f"[{time.strftime('%H:%M:%S')}] {message}\n")
        self.log_text.see(tk.END)

    def save_config(self, silent=False):
        data = {
            "items": [asdict(item) for item in self.items],
            "backup_root": self.backup_root_var.get(),
            "restore_backup_root": self.restore_existing_backup_root_var.get(),
        }
        Path(CONFIG_FILE).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if not silent:
            messagebox.showinfo(t(APP_TITLE), t("Saved: {path}", path=CONFIG_FILE))

    def load_config(self):
        path = Path(CONFIG_FILE)
        if not path.exists() and Path(LEGACY_CONFIG_FILE).exists():
            path = Path(LEGACY_CONFIG_FILE)
        if not path.exists():
            self.refresh_items()
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.items = [BackupItem(**item) for item in data.get("items", [])]
            self.backup_root_var.set(data.get("backup_root", self.backup_root_var.get()))
            self.restore_existing_backup_root_var.set(data.get("restore_backup_root", self.restore_existing_backup_root_var.get()))
            self.refresh_items()
        except Exception as exc:
            messagebox.showerror(t(APP_TITLE), str(exc))


class ItemDialog(tk.Toplevel):
    def __init__(self, parent, item):
        super().__init__(parent)
        self.title(t("Backup item"))
        self.result = None
        self.transient(parent)
        self.grab_set()

        self.enabled_var = tk.BooleanVar(value=item.enabled)
        self.name_var = tk.StringVar(value=item.name)
        self.path_var = tk.StringVar(value=item.path)

        body = ttk.Frame(self, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Checkbutton(body, text=t("Enabled"), variable=self.enabled_var).grid(row=0, column=0, sticky=tk.W, columnspan=3)
        ttk.Label(body, text=t("Name")).grid(row=1, column=0, sticky=tk.W, pady=4)
        ttk.Entry(body, textvariable=self.name_var, width=80).grid(row=1, column=1, sticky=tk.EW, pady=4)
        ttk.Label(body, text=t("Path")).grid(row=2, column=0, sticky=tk.W, pady=4)
        ttk.Entry(body, textvariable=self.path_var, width=80).grid(row=2, column=1, sticky=tk.EW, pady=4)
        ttk.Button(body, text=t("Browse"), command=self.browse).grid(row=2, column=2, padx=4)
        body.columnconfigure(1, weight=1)

        buttons = ttk.Frame(self, padding=(12, 0, 12, 12))
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text=t("OK"), command=self.ok).pack(side=tk.RIGHT, padx=4)
        ttk.Button(buttons, text=t("Cancel"), command=self.destroy).pack(side=tk.RIGHT, padx=4)

    def browse(self):
        chosen = filedialog.askdirectory(title=t("Choose folder"))
        if chosen:
            self.path_var.set(chosen)

    def ok(self):
        name = self.name_var.get().strip()
        path = self.path_var.get().strip()
        if not name or not path:
            messagebox.showerror(t(APP_TITLE), t("Name and path are required."))
            return
        self.result = BackupItem(name=name, path=path, enabled=self.enabled_var.get())
        self.destroy()


def sanitize_filename(value):
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if char in invalid else char for char in value)
    cleaned = cleaned.strip().strip(".")
    return cleaned or "item"


if __name__ == "__main__":
    app = BackupRestoreApp()
    app.mainloop()
