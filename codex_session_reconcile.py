import csv
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import zipfile
from collections import Counter, defaultdict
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
GLOBAL_STATE_NAMES = {".codex-global-state.json", ".codex-global-state.json.bak"}
UNASSOCIATED_PROJECT = "(未关联项目)"
CODEX_PROCESS_NAMES = {"chatgpt.exe", "codex.exe", "codex-code-mode-host.exe"}


@dataclass
class SessionRecord:
    thread_id: str
    location: str
    relative_path: str
    size: int
    project_path: str
    updated_at_ms: int
    db_row: dict | None
    association_reason: str
    visible: bool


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
    association_reason: str
    visible: bool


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
        return bool(
            STATE_DB_RE.fullmatch(name)
            or re.fullmatch(r"state_\d+\.sqlite-(wal|shm)", name)
            or name in GLOBAL_STATE_NAMES
        )
    return False


def codex_process_running():
    try:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in result.stdout.splitlines():
            match = re.match(r'^"([^"]+)"', line.strip())
            if match and match.group(1).casefold() in CODEX_PROCESS_NAMES:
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
        self.backup_global_state = {}
        self.local_global_state = {}
        self.local_global_state_path = self.codex_root / ".codex-global-state.json"
        self.project_candidates = {}
        self.project_search_paths = defaultdict(set)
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
            "session_project_inferred": 0,
            "project_registrations_merged": 0,
            "guardian_sessions_ignored": 0,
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
            return UNASSOCIATED_PROJECT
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

    @staticmethod
    def _is_guardian_row(row):
        if not row:
            return False
        source = str(row.get("source") or "").casefold()
        first_message = str(row.get("first_user_message") or "").casefold()
        title = str(row.get("title") or "").casefold()
        return (
            "guardian" in source
            or ("approval request" in first_message and "assessing" in first_message)
            or ("approval request" in title and "assessing" in title)
        )

    @staticmethod
    def _iter_strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from ProjectSessionReconciler._iter_strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from ProjectSessionReconciler._iter_strings(item)

    @staticmethod
    def _normalized_embedded_text(value):
        text = str(value or "").replace("/", "\\")
        while "\\\\" in text:
            text = text.replace("\\\\", "\\")
        return strip_windows_extended_prefix(text).casefold()

    @staticmethod
    def _count_path_occurrences(text, search_path):
        needle = ProjectSessionReconciler._normalized_embedded_text(search_path)
        if not needle:
            return 0
        pattern = re.compile(re.escape(needle) + r"(?=\\|[\s\"'`;,\]\)}]|$)")
        return len(pattern.findall(text))

    @staticmethod
    def _find_global_state_member(archive):
        for info in archive.infolist():
            path = PurePosixPath(info.filename)
            if (
                len(path.parts) == 2
                and path.parts[0].casefold() == ".codex"
                and path.name.casefold() == ".codex-global-state.json"
            ):
                return info.filename
        return ""

    @staticmethod
    def _read_json_file(path):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}

    def _read_backup_global_state(self, archive):
        member = self._find_global_state_member(archive)
        if not member:
            return {}
        try:
            return json.loads(archive.read(member).decode("utf-8"))
        except (KeyError, UnicodeDecodeError, ValueError, TypeError):
            return {}

    def _project_mappings(self):
        result = []
        for mapping in self.mappings:
            source = strip_windows_extended_prefix(mapping.source_path).replace("/", "\\").casefold()
            leaf = str(mapping.source_leaf).casefold()
            if mapping.kind != "directory" or leaf in {".codex", ".ssh"}:
                continue
            if "\\appdata\\" in source or source.endswith("\\documents\\codex"):
                continue
            result.append(mapping)
        return result

    def _add_project_candidate(self, target_path, *search_paths):
        target = str(Path(target_path))
        key = local_path_key(target)
        self.project_candidates[key] = target
        self.project_search_paths[key].add(target)
        for value in search_paths:
            if value:
                self.project_search_paths[key].add(strip_windows_extended_prefix(value))

    def _discover_project_candidates(self):
        self.project_candidates = {}
        self.project_search_paths = defaultdict(set)
        for mapping in self._project_mappings():
            children = set()
            archive_path = self.backup_dir / mapping.archive
            if archive_path.exists():
                with zipfile.ZipFile(archive_path, "r") as archive:
                    for info in archive.infolist():
                        path = PurePosixPath(info.filename.rstrip("/"))
                        try:
                            relative = path.relative_to(PurePosixPath(mapping.source_leaf))
                        except ValueError:
                            continue
                        if relative.parts:
                            children.add(relative.parts[0])
            target_root = Path(mapping.target_path)
            if target_root.exists():
                try:
                    children.update(path.name for path in target_root.iterdir() if path.is_dir())
                except OSError:
                    pass
            for child in children:
                self._add_project_candidate(
                    target_root / child,
                    str(Path(mapping.source_path) / child),
                    str(target_root / child),
                )

        for state, should_map in [
            (self.backup_global_state, True),
            (self.local_global_state, False),
        ]:
            for key in ("electron-saved-workspace-roots", "project-order", "pinned-project-ids"):
                for raw in state.get(key, []) if isinstance(state.get(key, []), list) else []:
                    mapped = self.map_project_path(raw) if should_map else strip_windows_extended_prefix(raw)
                    mapped_key = local_path_key(mapped)
                    if mapped_key in self.project_candidates or Path(mapped).is_dir():
                        self._add_project_candidate(mapped, raw, mapped)

    def _candidate_for_path(self, value):
        if not value or value == UNASSOCIATED_PROJECT:
            return ""
        value_key = local_path_key(value)
        matches = []
        for key, project in self.project_candidates.items():
            if value_key == key or value_key.startswith(key + os.sep):
                matches.append(project)
        return max(matches, key=lambda item: len(local_path_key(item)), default="")

    def _infer_project_from_stream(self, stream):
        counts = Counter()
        text_stream = io.TextIOWrapper(stream, encoding="utf-8", errors="replace") if not isinstance(stream, io.TextIOBase) else stream
        try:
            for line in text_stream:
                try:
                    value = json.loads(line)
                except (ValueError, TypeError):
                    continue
                for text in self._iter_strings(value):
                    normalized = self._normalized_embedded_text(text)
                    for key, paths in self.project_search_paths.items():
                        for search_path in paths:
                            needle = self._normalized_embedded_text(search_path)
                            if needle:
                                counts[key] += self._count_path_occurrences(normalized, needle)
        finally:
            if isinstance(text_stream, io.TextIOWrapper):
                try:
                    text_stream.detach()
                except Exception:
                    pass
        ranked = counts.most_common(2)
        if not ranked or ranked[0][1] < 3:
            return ""
        best_key, best_count = ranked[0]
        second_count = ranked[1][1] if len(ranked) > 1 else 0
        if second_count and best_count < second_count * 3:
            return ""
        return self.project_candidates.get(best_key, "")

    def _resolve_project(self, row, stream_factory):
        mapped = self.map_project_path(row.get("cwd") if row else "")
        direct = self._candidate_for_path(mapped)
        if direct:
            return direct, "database cwd mapped", not self._is_guardian_row(row)
        inferred = ""
        if stream_factory:
            try:
                with stream_factory() as stream:
                    inferred = self._infer_project_from_stream(stream)
            except (OSError, KeyError, RuntimeError, zipfile.BadZipFile):
                inferred = ""
        if inferred:
            return inferred, "session content inferred", not self._is_guardian_row(row)
        return UNASSOCIATED_PROJECT, "no reliable project association", not self._is_guardian_row(row)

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
            project_path, association_reason, visible = self._resolve_project(
                row,
                lambda member=info: archive.open(member, "r"),
            )
            records[thread_id] = SessionRecord(
                thread_id=thread_id,
                location=info.filename,
                relative_path=relative,
                size=info.file_size,
                project_path=project_path,
                updated_at_ms=self._updated_at_ms(row),
                db_row=row,
                association_reason=association_reason,
                visible=visible,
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
                project_path, association_reason, visible = self._resolve_project(
                    row,
                    lambda source=path: open(extended_path(source), "rb"),
                )
                records[thread_id] = SessionRecord(
                    thread_id=thread_id,
                    location=str(path),
                    relative_path=path.relative_to(self.codex_root).as_posix(),
                    size=size,
                    project_path=project_path,
                    updated_at_ms=self._updated_at_ms(row),
                    db_row=row,
                    association_reason=association_reason,
                    visible=visible,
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
                self.backup_global_state = self._read_backup_global_state(archive)
                self.local_global_state = self._read_json_file(self.local_global_state_path)
                self._discover_project_candidates()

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
                        selected_record = backup if action == "restore_session_backup_append" else local
                        if selected_record.project_path == UNASSOCIATED_PROJECT:
                            alternative = local if selected_record is backup else backup
                            if alternative.project_path != UNASSOCIATED_PROJECT:
                                selected_record = alternative
                        project = selected_record.project_path
                        association_reason = selected_record.association_reason
                        visible = selected_record.visible
                        target = local.location
                    elif backup:
                        action, reason = "restore_session_missing", "本机不存在此会话 ID"
                        project = backup.project_path
                        association_reason = backup.association_reason
                        visible = backup.visible
                        target = str(self.codex_root.joinpath(*PurePosixPath(backup.relative_path).parts))
                    else:
                        action, reason = "keep_session_local_only", "备份中不存在此本机会话 ID"
                        project = local.project_path
                        association_reason = local.association_reason
                        visible = local.visible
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
                        association_reason=association_reason,
                        visible=visible,
                    )
                    self.decisions.append(decision)
                    self.summary[action] += 1
                    if visible and association_reason == "session content inferred":
                        self.summary["session_project_inferred"] += 1
                    if not visible:
                        self.summary["guardian_sessions_ignored"] += 1
                    if index % 10 == 0 or index == total:
                        self.progress(index, max(total, 1), f"会话对账 {index}/{total}")

        self._build_project_summaries()
        return self.summary

    def _build_project_summaries(self):
        grouped = defaultdict(lambda: defaultdict(int))
        for decision in self.decisions:
            if not decision.visible:
                continue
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
            (path for path in by_project if path != UNASSOCIATED_PROJECT),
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

    @staticmethod
    def _rewrite_session_metadata(target, project_path):
        target = Path(target)
        if not target.exists() or project_path == UNASSOCIATED_PROJECT:
            return False
        temp = target.parent / f".{target.name}.project-metadata-{threading.get_ident()}.tmp"
        try:
            with open(extended_path(target), "r", encoding="utf-8", newline="") as source:
                first = source.readline()
                if not first:
                    return False
                newline = "\r\n" if first.endswith("\r\n") else "\n"
                value = json.loads(first)
                if value.get("type") != "session_meta":
                    return False
                payload = value.setdefault("payload", {})
                if local_path_key(strip_windows_extended_prefix(payload.get("cwd", ""))) == local_path_key(
                    strip_windows_extended_prefix(project_path)
                ):
                    return False
                payload["cwd"] = project_path
                with open(extended_path(temp), "w", encoding="utf-8", newline="") as output:
                    output.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + newline)
                    shutil.copyfileobj(source, output)
            os.replace(extended_path(temp), extended_path(target))
            return True
        finally:
            if os.path.exists(extended_path(temp)):
                os.unlink(extended_path(temp))

    def _mapped_backup_state_roots(self, key):
        result = []
        values = self.backup_global_state.get(key, [])
        if not isinstance(values, list):
            return result
        for raw in values:
            mapped = self.map_project_path(raw)
            candidate = self._candidate_for_path(mapped)
            if candidate and candidate not in result:
                result.append(candidate)
        return result

    @staticmethod
    def _append_unique(values, additions):
        result = []
        seen = set()
        for value in list(values or []) + list(additions or []):
            text = str(value)
            key = local_path_key(text)
            if key in seen:
                continue
            seen.add(key)
            result.append(text)
        return result

    def _merge_global_state(self):
        state_path = self.local_global_state_path
        existed = state_path.exists()
        current = self._read_json_file(state_path) if existed else {}
        session_projects = []
        associated_ids = set()
        for decision in self.decisions:
            if decision.project_path != UNASSOCIATED_PROJECT:
                associated_ids.add(decision.thread_id)
            if decision.visible and decision.project_path != UNASSOCIATED_PROJECT:
                session_projects.append(decision.project_path)

        saved_additions = self._mapped_backup_state_roots("electron-saved-workspace-roots") + session_projects
        order_additions = self._mapped_backup_state_roots("project-order") + session_projects
        pinned_additions = self._mapped_backup_state_roots("pinned-project-ids")
        current["electron-saved-workspace-roots"] = self._append_unique(
            current.get("electron-saved-workspace-roots", []), saved_additions
        )
        current["project-order"] = self._append_unique(current.get("project-order", []), order_additions)
        if current.get("pinned-project-ids") or pinned_additions:
            current["pinned-project-ids"] = self._append_unique(
                current.get("pinned-project-ids", []), pinned_additions
            )
        current["projectless-thread-ids"] = [
            item for item in current.get("projectless-thread-ids", []) if item not in associated_ids
        ]
        for key in ("thread-workspace-root-hints", "thread-projectless-output-directories"):
            mapping = current.get(key)
            if isinstance(mapping, dict):
                for thread_id in associated_ids:
                    mapping.pop(thread_id, None)

        backup_path = self.backup_root / self.run_stamp / "session-index" / ".codex-global-state.json"
        os.makedirs(extended_path(backup_path.parent), exist_ok=True)
        if existed:
            shutil.copy2(extended_path(state_path), extended_path(backup_path))
        temp = state_path.parent / f".{state_path.name}.merge-{threading.get_ident()}.tmp"
        try:
            os.makedirs(extended_path(state_path.parent), exist_ok=True)
            Path(extended_path(temp)).write_text(
                json.dumps(current, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            json.loads(Path(extended_path(temp)).read_text(encoding="utf-8"))
            os.replace(extended_path(temp), extended_path(state_path))
        finally:
            if os.path.exists(extended_path(temp)):
                os.unlink(extended_path(temp))
        self.summary["project_registrations_merged"] = len(
            self._append_unique([], saved_additions)
        )
        self.log(f"Codex 项目登记已合并：{self.summary['project_registrations_merged']} 项")
        return backup_path if existed else None, existed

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
            backup_row = self.backup_rows.get(decision.thread_id)
            local_row = self.local_rows.get(decision.thread_id)
            if decision.action in {"restore_session_missing", "restore_session_backup_append"}:
                row = backup_row
            else:
                row = local_row or backup_row
            if not row:
                continue
            rewritten = dict(row)
            if local_row:
                for field in ("title", "description", "archived", "archived_at"):
                    if field in local_row and local_row.get(field) is not None:
                        rewritten[field] = local_row.get(field)
            rewritten["cwd"] = (
                decision.project_path
                if decision.project_path != UNASSOCIATED_PROJECT
                else self.map_project_path(row.get("cwd", ""))
            )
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
                rollback_targets = set()
                conflict_files = []
                database_was_missing = self.local_db_path is None
                state_rollback = None
                state_existed = False
                try:
                    for decision in self.decisions:
                        self.check_cancelled()
                        if decision.action in {"restore_session_missing", "restore_session_backup_append"}:
                            target = Path(decision.local_path)
                            existed = target.exists()
                            safety_copy = self._backup_existing_session(decision)
                            file_rollbacks.append((target, safety_copy, existed))
                            rollback_targets.add(local_path_key(target))
                            self._restore_session_file(archive, decision)
                            self.log(f"[{decision.action}] {decision.thread_id} -> {decision.local_path}")
                        elif decision.action == "preserve_session_conflict":
                            conflict_files.append(self._preserve_conflict(archive, decision))
                            self.log(f"[SESSION_CONFLICT] {decision.thread_id}：保留本机，另存备份分支")

                    for decision in self.decisions:
                        if decision.project_path == UNASSOCIATED_PROJECT:
                            continue
                        target = Path(decision.local_path)
                        if not target.exists():
                            continue
                        target_key = local_path_key(target)
                        if target_key not in rollback_targets:
                            safety_copy = self._backup_existing_session(decision)
                            file_rollbacks.append((target, safety_copy, True))
                            rollback_targets.add(target_key)
                        if self._rewrite_session_metadata(target, decision.project_path):
                            self.log(
                                f"[SESSION_PROJECT] {decision.thread_id} -> {decision.project_path} "
                                f"({decision.association_reason})"
                            )

                    state_rollback, state_existed = self._merge_global_state()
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
                    if state_existed and state_rollback and state_rollback.exists():
                        shutil.copy2(extended_path(state_rollback), extended_path(self.local_global_state_path))
                    elif not state_existed and self.local_global_state_path.exists():
                        os.unlink(extended_path(self.local_global_state_path))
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
