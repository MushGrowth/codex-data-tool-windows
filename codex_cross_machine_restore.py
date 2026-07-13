import csv
import hashlib
import json
import os
import platform
import queue
import shutil
import sys
import threading
import time
import tkinter as tk
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from tkinter import filedialog, messagebox, ttk

from codex_backup_restore_tool import (
    extended_path,
    format_bytes,
    sanitize_filename,
    sha256_file,
)
from codex_session_reconcile import (
    ProjectSessionReconciler,
    codex_process_running,
    is_managed_codex_member,
)
from localization import t
from windows_paths import external_relative_parts, manifest_is_windows


APP_TITLE = "Codex Cross-machine Restore"
MANIFEST_NAME = "manifest.json"
CONFIG_FILE = "codex_cross_machine_restore_config_windows.json"
LEGACY_CONFIG_FILE = "codex_cross_machine_restore_config.json"
TIME_TOLERANCE_SECONDS = 2


@dataclass
class RestoreMapping:
    name: str
    source_path: str
    target_path: str
    archive: str
    source_leaf: str
    kind: str
    enabled: bool = True
    mapping_note: str = ""


@dataclass
class RestoreDecision:
    action: str
    reason: str
    item_name: str
    archive: str
    member: str
    target: str
    size: int
    backup_mtime: float
    local_mtime: float | None


class RestoreCancelled(Exception):
    pass


def zip_timestamp(info):
    return time.mktime(info.date_time + (0, 0, -1))


def safe_relative_member(member_name, source_leaf):
    member = PurePosixPath(member_name)
    leaf = PurePosixPath(source_leaf)
    if member.is_absolute() or ".." in member.parts:
        raise ValueError(f"Unsafe archive member: {member_name}")
    if member == leaf:
        return PurePosixPath()
    try:
        return member.relative_to(leaf)
    except ValueError as exc:
        raise ValueError(f"Archive member is outside {source_leaf}: {member_name}") from exc


def auto_target_path(manifest, item):
    home = Path.home()
    source_path = item.get("source_path", "")
    source_leaf = item.get("source_leaf", "")
    normalized = source_path.replace("/", "\\").lower()
    appdata = os.environ.get("APPDATA")
    localappdata = os.environ.get("LOCALAPPDATA")
    if source_leaf == ".codex":
        return str(home / ".codex"), "standard"
    if normalized.endswith("\\appdata\\roaming\\codex") and appdata:
        return str(Path(appdata) / "Codex"), "standard"
    if normalized.endswith("\\appdata\\roaming\\openai") and appdata:
        return str(Path(appdata) / "OpenAI"), "standard"
    if normalized.endswith("\\appdata\\local\\codex") and localappdata:
        return str(Path(localappdata) / "Codex"), "standard"
    if normalized.endswith("\\appdata\\local\\openai") and localappdata:
        return str(Path(localappdata) / "OpenAI"), "standard"
    if normalized.endswith("\\documents\\codex"):
        return str(home / "Documents" / "Codex"), "standard"
    if source_leaf == ".gitconfig":
        return str(home / ".gitconfig"), "standard"
    if source_leaf == ".ssh":
        return str(home / ".ssh"), "standard"

    source_home = manifest.get("home", "")
    if source_home:
        relative = external_relative_parts(source_path, source_home)
        if relative is not None:
            return str(home.joinpath(*relative)), "user-home"
    return str(home / "ImportedProjects" / (source_leaf or "ImportedData")), "review"


def target_for_member(mapping, info):
    target_root = Path(mapping.target_path)
    if mapping.kind == "file":
        return target_root
    relative = safe_relative_member(info.filename.rstrip("/"), mapping.source_leaf)
    return target_root.joinpath(*relative.parts)


class CrossMachineRestoreEngine:
    def __init__(self, backup_dir, mappings, dry_run, backup_enabled, backup_root, log, progress, cancel_event):
        self.backup_dir = Path(backup_dir)
        self.mappings = [item for item in mappings if item.enabled]
        self.dry_run = dry_run
        self.backup_enabled = backup_enabled
        self.backup_root = Path(backup_root).expanduser()
        self.log = log
        self.progress = progress
        self.cancel_event = cancel_event
        self.manifest = json.loads((self.backup_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        self.decisions = []
        self.directories = []
        self.session_reconciler = None
        self.run_stamp = time.strftime("%Y%m%d-%H%M%S")
        self.summary = {
            "restore_missing": 0,
            "restore_backup_newer": 0,
            "skip_local_newer": 0,
            "skip_same": 0,
            "preserve_file_conflict": 0,
            "error": 0,
            "bytes_to_restore": 0,
        }

    def check_cancelled(self):
        if self.cancel_event.is_set():
            raise RestoreCancelled()

    def verify_archives(self):
        for index, mapping in enumerate(self.mappings, start=1):
            self.check_cancelled()
            archive_path = self.backup_dir / mapping.archive
            if not archive_path.exists():
                raise FileNotFoundError(f"Missing archive: {archive_path}")
            self.log(t("Verifying archive {name}...", name=mapping.archive))
            actual = sha256_file(archive_path)
            expected = next((item.get("sha256") for item in self.manifest.get("items", []) if item.get("archive") == mapping.archive), None)
            if not expected or actual != expected:
                raise ValueError(f"SHA256 mismatch: {archive_path}")
            self.progress(index, len(self.mappings), t("Verified {index}/{total}", index=index, total=len(self.mappings)))

    @staticmethod
    def contents_equal(archive, info, target):
        with archive.open(info, "r") as backup_stream, open(extended_path(target), "rb") as local_stream:
            while True:
                backup_chunk = backup_stream.read(4 * 1024 * 1024)
                local_chunk = local_stream.read(len(backup_chunk) if backup_chunk else 1)
                if backup_chunk != local_chunk:
                    return False
                if not backup_chunk:
                    return True

    def decide(self, archive, mapping, info, target):
        backup_mtime = zip_timestamp(info)
        target_io = extended_path(target)
        if not os.path.exists(target_io):
            return RestoreDecision("restore_missing", "local file missing", mapping.name, mapping.archive, info.filename, str(target), info.file_size, backup_mtime, None)

        stat = os.stat(target_io)
        delta = backup_mtime - stat.st_mtime
        if delta > TIME_TOLERANCE_SECONDS:
            return RestoreDecision("restore_backup_newer", "backup file newer", mapping.name, mapping.archive, info.filename, str(target), info.file_size, backup_mtime, stat.st_mtime)
        if delta < -TIME_TOLERANCE_SECONDS:
            return RestoreDecision("skip_local_newer", "local file newer", mapping.name, mapping.archive, info.filename, str(target), info.file_size, backup_mtime, stat.st_mtime)
        if info.file_size == stat.st_size and self.contents_equal(archive, info, target):
            return RestoreDecision("skip_same", "content identical", mapping.name, mapping.archive, info.filename, str(target), info.file_size, backup_mtime, stat.st_mtime)
        return RestoreDecision(
            "preserve_file_conflict",
            "timestamps too close but content differs",
            mapping.name,
            mapping.archive,
            info.filename,
            str(target),
            info.file_size,
            backup_mtime,
            stat.st_mtime,
        )

    def scan(self):
        total_members = 0
        archive_members = []
        for mapping in self.mappings:
            archive_path = self.backup_dir / mapping.archive
            with zipfile.ZipFile(archive_path, "r") as archive:
                members = archive.infolist()
            archive_members.append((mapping, archive_path, members))
            total_members += len(members)

        processed = 0
        for mapping, archive_path, members in archive_members:
            with zipfile.ZipFile(archive_path, "r") as archive:
                for info in members:
                    self.check_cancelled()
                    if is_managed_codex_member(mapping, info):
                        processed += 1
                        if processed % 200 == 0 or processed == total_members:
                            self.progress(processed, max(total_members, 1), t("Compared {current}/{total}", current=processed, total=total_members))
                        continue
                    target = target_for_member(mapping, info)
                    if info.is_dir():
                        self.directories.append(target)
                    else:
                        decision = self.decide(archive, mapping, info, target)
                        self.decisions.append(decision)
                        self.summary[decision.action] += 1
                        if decision.action.startswith("restore_"):
                            self.summary["bytes_to_restore"] += decision.size
                    processed += 1
                    if processed % 200 == 0 or processed == total_members:
                        self.progress(processed, max(total_members, 1), t("Compared {current}/{total}", current=processed, total=total_members))

    def backup_target(self, mapping, target):
        try:
            relative = target.relative_to(Path(mapping.target_path).parent if mapping.kind == "file" else Path(mapping.target_path))
        except ValueError:
            relative = Path(target.name)
        root_hash = hashlib.sha256(mapping.target_path.encode("utf-8")).hexdigest()[:8]
        item_root = self.backup_root / self.run_stamp / f"{sanitize_filename(mapping.name)[:40]}-{root_hash}"
        backup_target = item_root.joinpath(*relative.parts)
        os.makedirs(extended_path(backup_target.parent), exist_ok=True)
        shutil.copy2(extended_path(target), extended_path(backup_target))

    def restore_file(self, archive, mapping, info, target):
        os.makedirs(extended_path(target.parent), exist_ok=True)
        temp_target = target.parent / f".{target.name}.codex-restore-{threading.get_ident()}.tmp"
        try:
            with archive.open(info, "r") as source, open(extended_path(temp_target), "wb") as output:
                shutil.copyfileobj(source, output, length=4 * 1024 * 1024)
            mtime = zip_timestamp(info)
            os.utime(extended_path(temp_target), (mtime, mtime))
            if os.path.exists(extended_path(target)) and self.backup_enabled:
                self.backup_target(mapping, target)
            os.replace(extended_path(temp_target), extended_path(target))
        finally:
            if os.path.exists(extended_path(temp_target)):
                os.unlink(extended_path(temp_target))

    def preserve_file_conflict(self, archive, mapping, info, decision):
        root_hash = hashlib.sha256(mapping.target_path.encode("utf-8")).hexdigest()[:8]
        relative = safe_relative_member(info.filename.rstrip("/"), mapping.source_leaf)
        destination = (
            self.backup_root
            / self.run_stamp
            / "file-conflicts"
            / f"{sanitize_filename(mapping.name)[:40]}-{root_hash}"
        ).joinpath(*relative.parts)
        os.makedirs(extended_path(destination.parent), exist_ok=True)
        with archive.open(info, "r") as source, open(extended_path(destination), "wb") as output:
            shutil.copyfileobj(source, output, length=4 * 1024 * 1024)
        self.log(f"[FILE_CONFLICT] 保留本机：{decision.target}；备份分支另存：{destination}")

    def apply(self):
        if self.dry_run:
            self.log(t("Dry run enabled; no files were restored."))
            return

        for directory in sorted(set(self.directories), key=lambda path: len(path.parts)):
            os.makedirs(extended_path(directory), exist_ok=True)

        actions = [
            decision for decision in self.decisions
            if decision.action.startswith("restore_") or decision.action == "preserve_file_conflict"
        ]
        by_archive = {}
        for decision in actions:
            by_archive.setdefault(decision.archive, []).append(decision)

        completed = 0
        total = len(actions)
        mapping_by_archive = {mapping.archive: mapping for mapping in self.mappings}
        for archive_name, decisions in by_archive.items():
            mapping = mapping_by_archive[archive_name]
            archive_path = self.backup_dir / archive_name
            with zipfile.ZipFile(archive_path, "r") as archive:
                info_by_name = {info.filename: info for info in archive.infolist()}
                for decision in decisions:
                    self.check_cancelled()
                    try:
                        if decision.action == "preserve_file_conflict":
                            self.preserve_file_conflict(archive, mapping, info_by_name[decision.member], decision)
                        else:
                            self.restore_file(archive, mapping, info_by_name[decision.member], Path(decision.target))
                            self.log(f"[{decision.action.upper()}] {decision.target}")
                    except Exception as exc:
                        self.summary["error"] += 1
                        self.log(f"[ERROR] {decision.target}: {exc}")
                    completed += 1
                    if completed % 20 == 0 or completed == total:
                        self.progress(completed, max(total, 1), t("Restored {index}/{total}", index=completed, total=total))

    def write_report(self):
        report_dir = Path.cwd() / "cross_machine_restore_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        csv_path = report_dir / f"cross-machine-restore-{self.run_stamp}.csv"
        json_path = report_dir / f"cross-machine-summary-{self.run_stamp}.json"
        with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(["action", "reason", "item", "archive", "member", "target", "bytes", "backup_mtime", "local_mtime"])
            for decision in self.decisions:
                writer.writerow([
                    decision.action,
                    decision.reason,
                    decision.item_name,
                    decision.archive,
                    decision.member,
                    decision.target,
                    decision.size,
                    datetime.fromtimestamp(decision.backup_mtime).isoformat(sep=" "),
                    datetime.fromtimestamp(decision.local_mtime).isoformat(sep=" ") if decision.local_mtime else "",
                ])
        result = {
            "file_summary": self.summary,
            "session_reconciliation": self.session_reconciler.result() if self.session_reconciler else None,
        }
        json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        if self.session_reconciler:
            self.session_reconciler.write_reports(report_dir)
        self.log(t("Report written: {path}", path=csv_path))

    def run(self):
        if not self.mappings:
            raise ValueError(t("No restore items enabled."))
        if not self.dry_run and any(str(item.source_leaf).lower() == ".codex" for item in self.mappings) and codex_process_running():
            raise RuntimeError("检测到 Codex 正在运行。请完全关闭 Codex 后再执行项目—会话合并。")
        self.verify_archives()
        self.log(t("Comparing backup files with local files..."))
        self.scan()
        self.log("正在按项目归属对账 Codex 会话；同一会话仅在内容为完整追加关系时自动合并……")
        self.session_reconciler = ProjectSessionReconciler(
            backup_dir=self.backup_dir,
            manifest=self.manifest,
            mappings=self.mappings,
            dry_run=self.dry_run,
            backup_root=self.backup_root,
            run_stamp=self.run_stamp,
            log=self.log,
            progress=self.progress,
            cancel_event=self.cancel_event,
        )
        self.session_reconciler.scan()
        self.session_reconciler.attach_file_decisions(self.decisions)
        self.session_reconciler.preflight_apply()
        self.apply()
        self.session_reconciler.apply()
        self.write_report()
        return {
            "file_summary": dict(self.summary),
            "session_summary": dict(self.session_reconciler.summary),
            "projects": list(self.session_reconciler.project_summaries),
        }


class TargetPathDialog(tk.Toplevel):
    def __init__(self, parent, mapping):
        super().__init__(parent)
        self.title(t("Edit restore target"))
        self.result = None
        self.transient(parent)
        self.grab_set()
        self.mapping = mapping
        self.path_var = tk.StringVar(value=mapping.target_path)

        body = ttk.Frame(self, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=t("Backup source path")).grid(row=0, column=0, sticky=tk.W, pady=4)
        ttk.Label(body, text=mapping.source_path, wraplength=620).grid(row=0, column=1, sticky=tk.W, pady=4)
        ttk.Label(body, text=t("Local target path")).grid(row=1, column=0, sticky=tk.W, pady=4)
        ttk.Entry(body, textvariable=self.path_var, width=76).grid(row=1, column=1, sticky=tk.EW, pady=4)
        ttk.Button(body, text=t("Browse"), command=self.browse).grid(row=1, column=2, padx=4)
        body.columnconfigure(1, weight=1)

        buttons = ttk.Frame(self, padding=(12, 0, 12, 12))
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text=t("OK"), command=self.ok).pack(side=tk.RIGHT, padx=4)
        ttk.Button(buttons, text=t("Cancel"), command=self.destroy).pack(side=tk.RIGHT, padx=4)

    def browse(self):
        if self.mapping.kind == "file":
            chosen = filedialog.asksaveasfilename(initialfile=Path(self.path_var.get()).name)
        else:
            chosen = filedialog.askdirectory(title=t("Choose folder"))
        if chosen:
            self.path_var.set(chosen)

    def ok(self):
        value = self.path_var.get().strip()
        if not value:
            messagebox.showerror(t(APP_TITLE), t("Target path is required."))
            return
        self.result = value
        self.destroy()


class CrossMachineRestoreApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(t(APP_TITLE))
        self.geometry("1180x880")
        self.minsize(980, 720)
        self.next_screen = None
        self.run_was_dry = True
        self.backup_dir_var = tk.StringVar()
        self.dry_run_var = tk.BooleanVar(value=True)
        self.backup_overwritten_var = tk.BooleanVar(value=True)
        self.backup_root_var = tk.StringVar(value=str(Path.home() / "CodexCrossMachineBackups"))
        self.status_var = tk.StringVar(value=t("Ready"))
        self.mappings = []
        self.manifest = None
        self.message_queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker = None
        self.create_widgets()
        self.load_config()
        self.after(100, self.drain_queue)

    def create_widgets(self):
        package = ttk.LabelFrame(self, text=t("Backup package"), padding=10)
        package.pack(fill=tk.X, padx=10, pady=10)
        ttk.Entry(package, textvariable=self.backup_dir_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(package, text=t("Browse"), command=self.choose_backup).pack(side=tk.LEFT, padx=4)
        ttk.Button(package, text=t("Inspect and map"), command=self.inspect_backup).pack(side=tk.LEFT, padx=4)

        note = ttk.Label(
            self,
            text=t("Standard Codex paths are mapped to the current operating-system user automatically. Cross-platform app-data items are disabled; review custom project targets before starting."),
            padding=(10, 0, 10, 8),
            wraplength=1140,
        )
        note.pack(fill=tk.X)

        frame = ttk.Frame(self, padding=(10, 0, 10, 8))
        frame.pack(fill=tk.BOTH, expand=True)
        columns = ("enabled", "name", "source", "target", "note")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse")
        headings = {
            "enabled": t("enabled"),
            "name": t("name"),
            "source": t("Backup source path"),
            "target": t("Local target path"),
            "note": t("Mapping"),
        }
        for column, width in [("enabled", 70), ("name", 180), ("source", 330), ("target", 390), ("note", 120)]:
            self.tree.heading(column, text=headings[column])
            self.tree.column(column, width=width, anchor=tk.W)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.tree.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<Double-1>", lambda _event: self.edit_target())

        actions = ttk.Frame(self, padding=(10, 0, 10, 8))
        actions.pack(fill=tk.X)
        ttk.Button(actions, text=t("Edit restore target"), command=self.edit_target).pack(side=tk.LEFT, padx=4)
        ttk.Button(actions, text=t("Toggle Enabled"), command=self.toggle_selected).pack(side=tk.LEFT, padx=4)
        ttk.Button(actions, text=t("Save Config"), command=self.save_config).pack(side=tk.RIGHT, padx=4)

        reconciliation = ttk.LabelFrame(self, text=t("Project-session reconciliation"), padding=8)
        reconciliation.pack(fill=tk.X, padx=10, pady=(0, 8))
        project_columns = ("project", "file_restore", "file_keep", "file_conflict", "session_restore", "session_keep", "conflict")
        self.project_tree = ttk.Treeview(reconciliation, columns=project_columns, show="headings", height=5)
        project_headings = {
            "project": t("Associated project"),
            "file_restore": t("Files to restore"),
            "file_keep": t("Files kept"),
            "file_conflict": t("File conflicts"),
            "session_restore": t("Sessions to merge"),
            "session_keep": t("Sessions kept"),
            "conflict": t("Session conflicts"),
        }
        for column, width in [("project", 500), ("file_restore", 90), ("file_keep", 80), ("file_conflict", 90), ("session_restore", 100), ("session_keep", 90), ("conflict", 90)]:
            self.project_tree.heading(column, text=project_headings[column])
            self.project_tree.column(column, width=width, anchor=tk.W if column == "project" else tk.CENTER)
        self.project_tree.pack(fill=tk.X)

        options = ttk.LabelFrame(self, text=t("Options"), padding=10)
        options.pack(fill=tk.X, padx=10, pady=(0, 8))
        ttk.Checkbutton(options, text=t("Dry run first"), variable=self.dry_run_var).grid(row=0, column=0, sticky=tk.W, padx=4)
        ttk.Checkbutton(options, text=t("Backup overwritten files"), variable=self.backup_overwritten_var).grid(row=0, column=1, sticky=tk.W, padx=4)
        ttk.Label(options, text=t("Backup root")).grid(row=1, column=0, sticky=tk.W, padx=4, pady=(8, 0))
        ttk.Entry(options, textvariable=self.backup_root_var).grid(row=1, column=1, sticky=tk.EW, padx=4, pady=(8, 0))
        ttk.Button(options, text=t("Browse"), command=self.choose_backup_root).grid(row=1, column=2, padx=4, pady=(8, 0))
        options.columnconfigure(1, weight=1)

        run = ttk.Frame(self, padding=(10, 0, 10, 8))
        run.pack(fill=tk.X)
        self.progress = ttk.Progressbar(run, mode="determinate")
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Label(run, textvariable=self.status_var, width=35).pack(side=tk.LEFT)
        self.run_button = ttk.Button(run, text=t("Start cross-machine restore"), command=self.start_restore)
        self.run_button.pack(side=tk.RIGHT, padx=4)
        self.cancel_button = ttk.Button(run, text=t("Cancel"), command=self.cancel_restore, state=tk.DISABLED)
        self.cancel_button.pack(side=tk.RIGHT, padx=4)
        self.return_button = ttk.Button(run, text=t("Return to main menu"), command=self.return_to_main)
        self.return_button.pack(side=tk.RIGHT, padx=4)

        log_frame = ttk.LabelFrame(self, text=t("Progress Log"), padding=10)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        self.log_text = tk.Text(log_frame, height=12, wrap=tk.WORD)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.configure(yscrollcommand=log_scroll.set)

    def choose_backup(self):
        chosen = filedialog.askdirectory(title=t("Choose a Codex backup folder"))
        if chosen:
            self.backup_dir_var.set(chosen)
            self.inspect_backup()

    def choose_backup_root(self):
        chosen = filedialog.askdirectory(title=t("Choose backup folder"))
        if chosen:
            self.backup_root_var.set(chosen)

    def inspect_backup(self):
        backup_dir = Path(self.backup_dir_var.get())
        manifest_path = backup_dir / MANIFEST_NAME
        if not manifest_path.exists():
            messagebox.showerror(t(APP_TITLE), t("manifest.json not found in {path}", path=backup_dir))
            return
        try:
            self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not manifest_is_windows(self.manifest):
                raise RuntimeError(t("This tool only restores backup packages created on Windows."))
            saved_targets = self.load_saved_targets()
            self.mappings = []
            for item in self.manifest.get("items", []):
                auto_target, note = auto_target_path(self.manifest, item)
                target = saved_targets.get(item.get("source_path"), auto_target)
                self.mappings.append(RestoreMapping(
                    name=item.get("name", item.get("source_leaf", "")),
                    source_path=item.get("source_path", ""),
                    target_path=target,
                    archive=item.get("archive", ""),
                    source_leaf=item.get("source_leaf", ""),
                    kind=item.get("kind", "directory"),
                    enabled=bool(item.get("enabled", True)),
                    mapping_note=note,
                ))
            self.refresh_tree()
            self.set_project_result_mode(False)
            self.append_log(t("Loaded and mapped backup manifest: {path}", path=manifest_path))
            self.append_log(t(
                "Backup platform: {source_system} {source_arch}; target platform: {target_system} {target_arch}",
                source_system=self.manifest.get("source_system", self.manifest.get("platform", "unknown")),
                source_arch=self.manifest.get("source_architecture", "unknown"),
                target_system=platform.system(),
                target_arch=platform.machine(),
            ))
        except Exception as exc:
            messagebox.showerror(t(APP_TITLE), str(exc))

    def refresh_tree(self):
        self.tree.delete(*self.tree.get_children())
        note_text = {
            "standard": t("Standard path"),
            "user-home": t("User path remapped"),
            "review": t("Review required"),
            "manual": t("Manual mapping"),
        }
        for index, item in enumerate(self.mappings):
            self.tree.insert("", tk.END, iid=str(index), values=(
                t("yes") if item.enabled else t("no"),
                item.name,
                item.source_path,
                item.target_path,
                note_text.get(item.mapping_note, item.mapping_note),
            ))

    def edit_target(self):
        selected = self.tree.selection()
        if not selected:
            return
        mapping = self.mappings[int(selected[0])]
        dialog = TargetPathDialog(self, mapping)
        self.wait_window(dialog)
        if dialog.result:
            mapping.target_path = dialog.result
            mapping.mapping_note = "manual"
            self.refresh_tree()

    def toggle_selected(self):
        selected = self.tree.selection()
        if selected:
            item = self.mappings[int(selected[0])]
            item.enabled = not item.enabled
            self.refresh_tree()

    def start_restore(self):
        if self.worker and self.worker.is_alive():
            return
        if not self.manifest or not self.mappings:
            messagebox.showerror(t(APP_TITLE), t("Inspect a backup package first."))
            return
        if not any(item.enabled for item in self.mappings):
            messagebox.showerror(t(APP_TITLE), t("No restore items enabled."))
            return
        if not self.dry_run_var.get() and any(item.enabled and str(item.source_leaf).lower() == ".codex" for item in self.mappings):
            if not messagebox.askokcancel(
                t(APP_TITLE),
                t("Actual project-session merge will update the Codex session index. Close Codex completely before continuing."),
            ):
                return
        self.save_config(silent=True)
        self.run_was_dry = self.dry_run_var.get()
        self.cancel_event.clear()
        self.log_text.delete("1.0", tk.END)
        self.progress["value"] = 0
        self.project_tree.delete(*self.project_tree.get_children())
        self.set_project_result_mode(False)
        self.run_button.configure(state=tk.DISABLED)
        self.cancel_button.configure(state=tk.NORMAL)
        self.return_button.configure(state=tk.DISABLED)
        self.status_var.set(t("Running"))
        self.worker = threading.Thread(target=self.run_worker, daemon=True)
        self.worker.start()

    def run_worker(self):
        try:
            engine = CrossMachineRestoreEngine(
                backup_dir=self.backup_dir_var.get(),
                mappings=list(self.mappings),
                dry_run=self.dry_run_var.get(),
                backup_enabled=self.backup_overwritten_var.get(),
                backup_root=self.backup_root_var.get(),
                log=lambda message: self.message_queue.put(("log", message)),
                progress=lambda current, total, message: self.message_queue.put(("progress", current, total, message)),
                cancel_event=self.cancel_event,
            )
            summary = engine.run()
            self.message_queue.put(("done", summary))
        except (RestoreCancelled, InterruptedError):
            self.message_queue.put(("cancelled", None))
        except Exception as exc:
            self.message_queue.put(("error", str(exc)))

    def cancel_restore(self):
        self.cancel_event.set()
        self.status_var.set(t("Cancelling..."))

    def drain_queue(self):
        try:
            while True:
                event = self.message_queue.get_nowait()
                kind = event[0]
                if kind == "log":
                    self.append_log(event[1])
                elif kind == "progress":
                    _, current, total, message = event
                    self.progress["maximum"] = max(total, 1)
                    self.progress["value"] = current
                    self.status_var.set(message)
                elif kind == "done":
                    self.finish_run()
                    self.set_project_result_mode(not self.run_was_dry)
                    self.refresh_project_results(event[1].get("projects", []))
                    self.append_log(f"Done: {event[1]}")
                    messagebox.showinfo(t(APP_TITLE), t("Cross-machine restore completed. Check the log and report folder."))
                elif kind == "cancelled":
                    self.finish_run()
                    self.append_log(t("Operation cancelled."))
                elif kind == "error":
                    self.finish_run()
                    self.append_log(f"ERROR: {event[1]}")
                    messagebox.showerror(t(APP_TITLE), event[1])
        except queue.Empty:
            pass
        self.after(100, self.drain_queue)

    def refresh_project_results(self, projects):
        self.project_tree.delete(*self.project_tree.get_children())
        for index, item in enumerate(projects):
            self.project_tree.insert("", tk.END, iid=f"project-{index}", values=(
                item.get("project_path", ""),
                item.get("file_restore", 0),
                item.get("file_keep", 0),
                item.get("file_conflict", 0),
                item.get("restore", 0),
                item.get("keep", 0),
                item.get("conflict", 0),
            ))

    def set_project_result_mode(self, completed):
        self.project_tree.heading(
            "file_restore",
            text=t("Files restored") if completed else t("Files to restore"),
        )
        self.project_tree.heading(
            "session_restore",
            text=t("Sessions merged") if completed else t("Sessions to merge"),
        )

    def finish_run(self):
        self.run_button.configure(state=tk.NORMAL)
        self.cancel_button.configure(state=tk.DISABLED)
        self.return_button.configure(state=tk.NORMAL)
        self.status_var.set(t("Ready"))

    def return_to_main(self):
        if self.worker and self.worker.is_alive():
            messagebox.showwarning(t(APP_TITLE), t("Wait for the current operation to finish before returning to the main menu."))
            return
        self.next_screen = "launcher"
        self.destroy()

    def append_log(self, message):
        self.log_text.insert(tk.END, f"[{time.strftime('%H:%M:%S')}] {message}\n")
        self.log_text.see(tk.END)

    def load_saved_targets(self):
        path = Path(CONFIG_FILE)
        if not path.exists() and Path(LEGACY_CONFIG_FILE).exists():
            path = Path(LEGACY_CONFIG_FILE)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data.get("targets", {})
        except Exception:
            return {}

    def save_config(self, silent=False):
        data = {
            "backup_dir": self.backup_dir_var.get(),
            "dry_run": self.dry_run_var.get(),
            "backup_overwritten": self.backup_overwritten_var.get(),
            "backup_root": self.backup_root_var.get(),
            "targets": {item.source_path: item.target_path for item in self.mappings},
        }
        Path(CONFIG_FILE).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if not silent:
            messagebox.showinfo(t(APP_TITLE), t("Saved: {path}", path=CONFIG_FILE))

    def load_config(self):
        path = Path(CONFIG_FILE)
        if not path.exists() and Path(LEGACY_CONFIG_FILE).exists():
            path = Path(LEGACY_CONFIG_FILE)
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.backup_dir_var.set(data.get("backup_dir", ""))
            self.dry_run_var.set(data.get("dry_run", True))
            self.backup_overwritten_var.set(data.get("backup_overwritten", True))
            self.backup_root_var.set(data.get("backup_root", self.backup_root_var.get()))
            if self.backup_dir_var.get() and (Path(self.backup_dir_var.get()) / MANIFEST_NAME).exists():
                self.inspect_backup()
        except Exception as exc:
            messagebox.showerror(t(APP_TITLE), str(exc))


if __name__ == "__main__":
    app = CrossMachineRestoreApp()
    app.mainloop()
