import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import zipfile
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from codex_backup_restore_tool import extended_path, sanitize_filename
from windows_paths import (
    external_path_key,
    external_relative_parts,
    local_path_key,
    strip_windows_extended_prefix,
)


SESSION_ID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?=\.jsonl$)"
)
STATE_DB_RE = re.compile(r"^state_(\d+)\.sqlite$")
SESSION_ROOTS = {"sessions", "archived_sessions"}


@dataclass
class SessionRecord:
    thread_id: str
    location: str
    relative_path: str
    size: int
    project_path: str
    updated_at_ms: int
    db_row: dict | None


@dataclass
class SessionDecision:
    action: str
    reason: str
    thread_id: str
    project_path: str
    backup_member: str
    local_path: str
    backup_size: int
    local_size: int
    backup_updated_at_ms: int
    local_updated_at_ms: int


def _thread_id_from_name(name):
    match = SESSION_ID_RE.search(Path(name).name)
    return match.group(1).lower() if match else ""


def is_managed_codex_member(mapping, info):
    """Return True for files handled by the project-session reconciler."""
    if str(mapping.source_leaf).lower() != ".codex":
        return False
    member = PurePosixPath(info.filename.rstrip("/"))
    try:
        relative = member.relative_to(PurePosixPath(mapping.source_leaf))
    except ValueError:
        return False
    if relative.parts and relative.parts[0].lower() in SESSION_ROOTS:
        return True
    if len(relative.parts) == 1:
        name = relative.name.lower()
        return bool(STATE_DB_RE.fullmatch(name) or re.fullmatch(r"state_\d+\.sqlite-(wal|shm)", name))
    return False


def codex_process_running():
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Codex.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in result.stdout.splitlines():
            if line.strip().lower().startswith('"codex.exe"'):
                return True
    except Exception:
        pass
    return False


class ProjectSessionReconciler:
    def __init__(
        self,
        backup_dir,
        manifest,
        mappings,
        dry_run,
        backup_root,
        run_stamp,
        log,
        progress,
        cancel_event,
    ):
        self.backup_dir = Path(backup_dir)
        self.manifest = manifest
        self.mappings = [item for item in mappings if item.enabled]
        self.dry_run = dry_run
        self.backup_root = Path(backup_root).expanduser()
        self.run_stamp = run_stamp
        self.log = log
        self.progress = progress
        self.cancel_event = cancel_event
        self.decisions = []
        self.project_summaries = []
        self.codex_mapping = next((m for m in self.mappings if str(m.source_leaf).lower() == ".codex"), None)
        self.backup_rows = {}
        self.local_rows = {}
        self.backup_db_member = ""
        self.local_db_path = None
        self.summary = {
            "restore_session_missing": 0,
            "restore_session_backup_append": 0,
            "keep_session_local_append": 0,
            "keep_session_same": 0,
            "keep_session_local_only": 0,
            "preserve_session_conflict": 0,
            "session_error": 0,
            "session_db_rows_merged": 0,
            "session_db_status": "not_run",
        }

    def check_cancelled(self):
        if self.cancel_event.is_set():
            raise InterruptedError("Operation cancelled")

    @property
    def codex_root(self):
        return Path(self.codex_mapping.target_path) if self.codex_mapping else Path.home() / ".codex"

    def map_project_path(self, value):
        raw = strip_windows_extended_prefix(value)
        if not raw:
            return "(未关联项目)"
        for mapping in sorted(
            self.mappings,
            key=lambda item: len(external_path_key(item.source_path)),
            reverse=True,
        ):
            relative = external_relative_parts(raw, mapping.source_path)
            if relative is not None:
                return str(Path(mapping.target_path).joinpath(*relative))

        source_home = strip_windows_extended_prefix(self.manifest.get("home", ""))
        if source_home:
            relative = external_relative_parts(raw, source_home)
            if relative is not None:
                return str(Path.home().joinpath(*relative))
        return raw

    def _find_state_db_member(self, archive):
        candidates = []
        for info in archive.infolist():
            path = PurePosixPath(info.filename)
            if len(path.parts) == 2 and path.parts[0].lower() == ".codex":
                match = STATE_DB_RE.fullmatch(path.name.lower())
                if match:
                    candidates.append((int(match.group(1)), info.filename))
        return max(candidates, default=(0, ""))[1]

    def _find_local_state_db(self):
        candidates = []
        if self.codex_root.exists():
            for path in self.codex_root.glob("state_*.sqlite"):
                match = STATE_DB_RE.fullmatch(path.name.lower())
                if match:
                    candidates.append((int(match.group(1)), path))
        return max(candidates, default=(0, None))[1]

    def _read_threads(self, db_path):
        connection = sqlite3.connect(str(db_path))
        connection.row_factory = sqlite3.Row
        try:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'"
            ).fetchone()
            if not exists:
                return {}, []
            columns = [row[1] for row in connection.execute("PRAGMA table_info(threads)")]
            rows = {str(row["id"]).lower(): dict(row) for row in connection.execute("SELECT * FROM threads")}
            return rows, columns
        finally:
            connection.close()

    def _snapshot_local_db(self, target):
        source = sqlite3.connect(str(self.local_db_path), timeout=15)
        destination = sqlite3.connect(str(target))
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()

    def _extract_backup_db(self, archive, temp_dir):
        if not self.backup_db_member:
            return None
        target = Path(temp_dir) / Path(self.backup_db_member).name
        names = set(archive.namelist())
        for member, destination in [
            (self.backup_db_member, target),
            (self.backup_db_member + "-wal", Path(str(target) + "-wal")),
            (self.backup_db_member + "-shm", Path(str(target) + "-shm")),
        ]:
            if member not in names:
                continue
            with archive.open(member) as source, destination.open("wb") as output:
                shutil.copyfileobj(source, output, length=4 * 1024 * 1024)
        return target

    @staticmethod
    def _updated_at_ms(row):
        if not row:
            return 0
        value = row.get("updated_at_ms")
        if value is not None:
            return int(value or 0)
        return int(row.get("updated_at") or 0) * 1000

    def _backup_sessions(self, archive):
        records = {}
        for info in archive.infolist():
            if info.is_dir():
                continue
            path = PurePosixPath(info.filename)
            if len(path.parts) < 3 or path.parts[0].lower() != ".codex" or path.parts[1].lower() not in SESSION_ROOTS:
                continue
            thread_id = _thread_id_from_name(info.filename)
            if not thread_id:
                continue
            relative = str(PurePosixPath(*path.parts[1:]))
            row = self.backup_rows.get(thread_id)
            records[thread_id] = SessionRecord(
                thread_id=thread_id,
                location=info.filename,
                relative_path=relative,
                size=info.file_size,
                project_path=self.map_project_path(row.get("cwd") if row else ""),
                updated_at_ms=self._updated_at_ms(row),
                db_row=row,
            )
        return records

    def _local_sessions(self):
        records = {}
        for root_name in sorted(SESSION_ROOTS):
            root = self.codex_root / root_name
            if not root.exists():
                continue
            for path in root.rglob("*.jsonl"):
                thread_id = _thread_id_from_name(path.name)
                if not thread_id:
                    continue
                try:
                    size = os.path.getsize(extended_path(path))
                except OSError:
                    continue
                row = self.local_rows.get(thread_id)
                records[thread_id] = SessionRecord(
                    thread_id=thread_id,
                    location=str(path),
                    relative_path=path.relative_to(self.codex_root).as_posix(),
                    size=size,
                    project_path=self.map_project_path(row.get("cwd") if row else ""),
                    updated_at_ms=self._updated_at_ms(row),
                    db_row=row,
                )
        return records

    @staticmethod
    def _prefix_relation(archive, member, local_path, backup_size, local_size):
        compare_size = min(backup_size, local_size)
        remaining = compare_size
        with archive.open(member, "r") as backup_stream, open(extended_path(local_path), "rb") as local_stream:
            while remaining:
                amount = min(4 * 1024 * 1024, remaining)
                backup_chunk = backup_stream.read(amount)
                local_chunk = local_stream.read(len(backup_chunk))
                if backup_chunk != local_chunk:
                    return "diverged"
                if not backup_chunk:
                    return "diverged"
                remaining -= len(backup_chunk)
        if backup_size == local_size:
            return "same"
        if backup_size > local_size:
            return "local_prefix"
        return "backup_prefix"

    def scan(self):
        if not self.codex_mapping:
            self.summary["session_db_status"] = "codex_item_disabled"
            return self.summary
        archive_path = self.backup_dir / self.codex_mapping.archive
        with tempfile.TemporaryDirectory(prefix="codex-session-scan-") as temp_dir:
            with zipfile.ZipFile(archive_path, "r") as archive:
                self.backup_db_member = self._find_state_db_member(archive)
                backup_db = self._extract_backup_db(archive, temp_dir)
                if backup_db:
                    self.backup_rows, _ = self._read_threads(backup_db)
                self.local_db_path = self._find_local_state_db()
                if self.local_db_path:
                    local_snapshot = Path(temp_dir) / "local-state-snapshot.sqlite"
                    self._snapshot_local_db(local_snapshot)
                    self.local_rows, _ = self._read_threads(local_snapshot)

                backup_sessions = self._backup_sessions(archive)
                local_sessions = self._local_sessions()
                all_ids = sorted(set(backup_sessions) | set(local_sessions))
                total = len(all_ids)
                for index, thread_id in enumerate(all_ids, start=1):
                    self.check_cancelled()
                    backup = backup_sessions.get(thread_id)
                    local = local_sessions.get(thread_id)
                    if backup and local:
                        relation = self._prefix_relation(
                            archive, backup.location, local.location, backup.size, local.size
                        )
                        if relation == "same":
                            action, reason = "keep_session_same", "会话内容完全一致"
                        elif relation == "local_prefix":
                            action, reason = "restore_session_backup_append", "本机会话是备份会话的完整前缀"
                        elif relation == "backup_prefix":
                            action, reason = "keep_session_local_append", "备份会话是本机会话的完整前缀"
                        else:
                            action, reason = "preserve_session_conflict", "同一会话 ID 已产生内容分叉"
                        project = backup.project_path if action == "restore_session_backup_append" else local.project_path
                        target = local.location
                    elif backup:
                        action, reason = "restore_session_missing", "本机不存在此会话 ID"
                        project = backup.project_path
                        target = str(self.codex_root.joinpath(*PurePosixPath(backup.relative_path).parts))
                    else:
                        action, reason = "keep_session_local_only", "备份中不存在此本机会话 ID"
                        project = local.project_path
                        target = local.location

                    decision = SessionDecision(
                        action=action,
                        reason=reason,
                        thread_id=thread_id,
                        project_path=project,
                        backup_member=backup.location if backup else "",
                        local_path=target,
                        backup_size=backup.size if backup else 0,
                        local_size=local.size if local else 0,
                        backup_updated_at_ms=backup.updated_at_ms if backup else 0,
                        local_updated_at_ms=local.updated_at_ms if local else 0,
                    )
                    self.decisions.append(decision)
                    self.summary[action] += 1
                    if index % 10 == 0 or index == total:
                        self.progress(index, max(total, 1), f"会话对账 {index}/{total}")

        self._build_project_summaries()
        return self.summary

    def _build_project_summaries(self):
        grouped = defaultdict(lambda: defaultdict(int))
        for decision in self.decisions:
            grouped[decision.project_path][decision.action] += 1
        self.project_summaries = []
        for project, counts in sorted(grouped.items(), key=lambda item: item[0].lower()):
            self.project_summaries.append({
                "project_path": project,
                "restore": counts["restore_session_missing"] + counts["restore_session_backup_append"],
                "keep": counts["keep_session_local_append"] + counts["keep_session_same"] + counts["keep_session_local_only"],
                "conflict": counts["preserve_session_conflict"],
                "backup_only": counts["restore_session_missing"],
                "backup_append": counts["restore_session_backup_append"],
                "local_append": counts["keep_session_local_append"],
                "same": counts["keep_session_same"],
                "local_only": counts["keep_session_local_only"],
                "file_restore": 0,
                "file_keep": 0,
                "file_conflict": 0,
            })

    def attach_file_decisions(self, file_decisions):
        """Attach ordinary project-file decisions to the most specific session project."""
        by_project = {item["project_path"]: item for item in self.project_summaries}
        candidates = sorted(
            (path for path in by_project if path != "(未关联项目)"),
            key=lambda value: len(local_path_key(value)),
            reverse=True,
        )
        for decision in file_decisions:
            target_key = local_path_key(decision.target)
            for project in candidates:
                project_key = local_path_key(project)
                if target_key == project_key or target_key.startswith(project_key + os.sep):
                    if decision.action.startswith("restore_"):
                        key = "file_restore"
                    elif decision.action == "preserve_file_conflict":
                        key = "file_conflict"
                    else:
                        key = "file_keep"
                    by_project[project][key] += 1
                    break

    def _restore_session_file(self, archive, decision):
        target = Path(decision.local_path)
        os.makedirs(extended_path(target.parent), exist_ok=True)
        temp_target = target.parent / f".{target.name}.session-merge-{threading.get_ident()}.tmp"
        try:
            with archive.open(decision.backup_member, "r") as source, open(extended_path(temp_target), "wb") as output:
                shutil.copyfileobj(source, output, length=4 * 1024 * 1024)
            os.replace(extended_path(temp_target), extended_path(target))
        finally:
            if os.path.exists(extended_path(temp_target)):
                os.unlink(extended_path(temp_target))

    def _backup_existing_session(self, decision):
        target = Path(decision.local_path)
        if not target.exists():
            return None
        destination = self.backup_root / self.run_stamp / "session-files" / decision.thread_id / target.name
        os.makedirs(extended_path(destination.parent), exist_ok=True)
        shutil.copy2(extended_path(target), extended_path(destination))
        return destination

    def _preserve_conflict(self, archive, decision):
        conflict_root = self.codex_root / "reconciliation_conflicts" / decision.thread_id
        conflict_name = f"backup-{self.run_stamp}-{Path(decision.backup_member).name}"
        destination = conflict_root / conflict_name
        os.makedirs(extended_path(destination.parent), exist_ok=True)
        with archive.open(decision.backup_member, "r") as source, open(extended_path(destination), "wb") as output:
            shutil.copyfileobj(source, output, length=4 * 1024 * 1024)
        return destination

    def _backup_local_database(self):
        if not self.local_db_path:
            return
        destination = self.backup_root / self.run_stamp / "session-index" / self.local_db_path.name
        os.makedirs(extended_path(destination.parent), exist_ok=True)
        self._snapshot_local_db(destination)
        self.log(f"会话索引安全备份：{destination}")

    def _selected_backup_rows(self):
        chosen = {}
        for decision in self.decisions:
            if decision.action not in {"restore_session_missing", "restore_session_backup_append", "keep_session_same"}:
                continue
            row = self.backup_rows.get(decision.thread_id)
            if not row:
                continue
            if decision.action == "keep_session_same":
                local_row = self.local_rows.get(decision.thread_id)
                if self._updated_at_ms(local_row) > self._updated_at_ms(row):
                    continue
            rewritten = dict(row)
            rewritten["cwd"] = self.map_project_path(row.get("cwd", ""))
            rewritten["rollout_path"] = str(Path(decision.local_path))
            chosen[decision.thread_id] = rewritten
        return chosen

    @staticmethod
    def _thread_columns(connection):
        return [row[1] for row in connection.execute("PRAGMA table_info(threads)")]

    def _merge_database(self, backup_db_path):
        rows = self._selected_backup_rows()
        if not rows:
            self.summary["session_db_status"] = "no_rows_needed"
            return

        if self.local_db_path is None:
            self.codex_root.mkdir(parents=True, exist_ok=True)
            self.local_db_path = self.codex_root / Path(backup_db_path).name
            source = sqlite3.connect(str(backup_db_path), timeout=15)
            destination = sqlite3.connect(str(self.local_db_path), timeout=15)
            try:
                source.backup(destination)
            finally:
                destination.close()
                source.close()
            self.local_rows = {}
        else:
            self._backup_local_database()

        backup_connection = sqlite3.connect(str(backup_db_path))
        local_connection = sqlite3.connect(str(self.local_db_path), timeout=30)
        try:
            backup_columns = self._thread_columns(backup_connection)
            local_columns = self._thread_columns(local_connection)
            if not backup_columns or backup_columns != local_columns:
                raise RuntimeError("备份与本机 threads 表结构不一致，已停止会话索引合并")
            placeholders = ",".join("?" for _ in local_columns)
            updates = ",".join(f'"{column}"=excluded."{column}"' for column in local_columns if column != "id")
            sql = (
                f'INSERT INTO threads ({",".join(chr(34) + c + chr(34) for c in local_columns)}) '
                f"VALUES ({placeholders}) ON CONFLICT(id) DO UPDATE SET {updates}"
            )
            local_connection.execute("BEGIN IMMEDIATE")
            for row in rows.values():
                local_connection.execute(sql, [row.get(column) for column in local_columns])
            local_connection.commit()
            self.summary["session_db_rows_merged"] = len(rows)
            self.summary["session_db_status"] = "merged"
        except Exception:
            local_connection.rollback()
            self.summary["session_db_status"] = "schema_incompatible_or_error"
            raise
        finally:
            local_connection.close()
            backup_connection.close()

    def _validate_database_compatibility(self, backup_db_path):
        backup_connection = sqlite3.connect(str(backup_db_path))
        local_connection = sqlite3.connect(str(self.local_db_path), timeout=15) if self.local_db_path else None
        try:
            backup_columns = self._thread_columns(backup_connection)
            if not backup_columns:
                raise RuntimeError("备份会话索引中不存在 threads 表")
            if local_connection:
                local_columns = self._thread_columns(local_connection)
                if backup_columns != local_columns:
                    raise RuntimeError("备份与本机 threads 表结构不一致，未写入任何会话文件")
        finally:
            if local_connection:
                local_connection.close()
            backup_connection.close()

    def preflight_apply(self):
        if not self.codex_mapping or self.dry_run:
            return
        if codex_process_running():
            raise RuntimeError("检测到 Codex 正在运行。请完全关闭 Codex 后再执行项目—会话合并。")
        archive_path = self.backup_dir / self.codex_mapping.archive
        with tempfile.TemporaryDirectory(prefix="codex-session-preflight-") as temp_dir:
            with zipfile.ZipFile(archive_path, "r") as archive:
                backup_db = self._extract_backup_db(archive, temp_dir)
                if not backup_db:
                    raise RuntimeError("备份包中缺少会话索引数据库，未写入任何文件")
                self._validate_database_compatibility(backup_db)

    def apply(self):
        if not self.codex_mapping or self.dry_run:
            self.summary["session_db_status"] = "dry_run" if self.dry_run else "codex_item_disabled"
            return
        if codex_process_running():
            raise RuntimeError("检测到 Codex 正在运行。请完全关闭 Codex 后再执行项目—会话合并。")

        archive_path = self.backup_dir / self.codex_mapping.archive
        with tempfile.TemporaryDirectory(prefix="codex-session-apply-") as temp_dir:
            with zipfile.ZipFile(archive_path, "r") as archive:
                backup_db = self._extract_backup_db(archive, temp_dir)
                if not backup_db:
                    self.summary["session_db_status"] = "backup_database_missing"
                    raise RuntimeError("备份包中缺少会话索引数据库，未写入任何会话文件")
                self._validate_database_compatibility(backup_db)

                file_rollbacks = []
                conflict_files = []
                database_was_missing = self.local_db_path is None
                try:
                    for decision in self.decisions:
                        self.check_cancelled()
                        if decision.action in {"restore_session_missing", "restore_session_backup_append"}:
                            target = Path(decision.local_path)
                            existed = target.exists()
                            safety_copy = self._backup_existing_session(decision)
                            file_rollbacks.append((target, safety_copy, existed))
                            self._restore_session_file(archive, decision)
                            self.log(f"[{decision.action}] {decision.thread_id} -> {decision.local_path}")
                        elif decision.action == "preserve_session_conflict":
                            conflict_files.append(self._preserve_conflict(archive, decision))
                            self.log(f"[SESSION_CONFLICT] {decision.thread_id}：保留本机，另存备份分支")

                    self._merge_database(backup_db)
                except Exception:
                    for target, safety_copy, existed in reversed(file_rollbacks):
                        if existed and safety_copy:
                            shutil.copy2(extended_path(safety_copy), extended_path(target))
                        elif not existed and os.path.exists(extended_path(target)):
                            os.unlink(extended_path(target))
                    for path in conflict_files:
                        if path and os.path.exists(extended_path(path)):
                            os.unlink(extended_path(path))
                    if database_was_missing and self.local_db_path and os.path.exists(extended_path(self.local_db_path)):
                        os.unlink(extended_path(self.local_db_path))
                        self.local_db_path = None
                    raise

    def write_reports(self, report_dir):
        report_dir = Path(report_dir)
        report_dir.mkdir(parents=True, exist_ok=True)
        sessions_path = report_dir / f"session-reconciliation-{self.run_stamp}.csv"
        projects_path = report_dir / f"project-session-summary-{self.run_stamp}.csv"
        with sessions_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(asdict(self.decisions[0]).keys()) if self.decisions else [
                "action", "reason", "thread_id", "project_path", "backup_member", "local_path",
                "backup_size", "local_size", "backup_updated_at_ms", "local_updated_at_ms",
            ])
            writer.writeheader()
            for decision in self.decisions:
                writer.writerow(asdict(decision))
        with projects_path.open("w", newline="", encoding="utf-8-sig") as handle:
            fieldnames = [
                "project_path", "file_restore", "file_keep", "file_conflict", "restore", "keep", "conflict",
                "backup_only", "backup_append", "local_append", "same", "local_only",
            ]
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(self.project_summaries)
        return sessions_path, projects_path

    def result(self):
        return {
            "summary": dict(self.summary),
            "projects": list(self.project_summaries),
            "sessions": [asdict(item) for item in self.decisions],
        }
