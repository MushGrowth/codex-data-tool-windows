import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from codex_session_reconcile import (
    ProjectSessionReconciler,
    SessionDecision,
    codex_process_running,
)


def mapping(source_path, target_path, archive, source_leaf, enabled=True):
    return SimpleNamespace(
        name=source_leaf,
        source_path=source_path,
        target_path=str(target_path),
        archive=archive,
        source_leaf=source_leaf,
        kind="directory",
        enabled=enabled,
    )


class SessionReconcileTests(unittest.TestCase):
    def make_reconciler(self, root, mappings):
        return ProjectSessionReconciler(
            backup_dir=root / "backup",
            manifest={"home": r"C:\Users\Source"},
            mappings=mappings,
            dry_run=False,
            backup_root=root / "safety",
            run_stamp="test-run",
            log=lambda _message: None,
            progress=lambda _current, _total, _message: None,
            cancel_event=SimpleNamespace(is_set=lambda: False),
        )

    def test_running_detection_includes_chatgpt(self):
        result = SimpleNamespace(stdout='"ChatGPT.exe","100","Console","1","1,000 K"\n')
        with mock.patch("codex_session_reconcile.subprocess.run", return_value=result):
            self.assertTrue(codex_process_running())

    def test_running_detection_ignores_unrelated_processes(self):
        result = SimpleNamespace(stdout='"explorer.exe","100","Console","1","1,000 K"\n')
        with mock.patch("codex_session_reconcile.subprocess.run", return_value=result):
            self.assertFalse(codex_process_running())

    def test_infers_project_from_session_content_without_short_name_collision(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            backup = root / "backup"
            backup.mkdir()
            target = root / "Projects"
            (target / "M").mkdir(parents=True)
            (target / "MobaXtermTool").mkdir()
            archive_path = backup / "projects.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("Projects/M/readme.md", "m")
                archive.writestr("Projects/MobaXtermTool/app.py", "app")

            reconciler = self.make_reconciler(
                root,
                [mapping(r"D:\Source\Projects", target, "projects.zip", "Projects")],
            )
            reconciler._discover_project_candidates()
            lines = [
                {"payload": {"command": r"open D:\Source\Projects\MobaXtermTool\app.py"}},
                {"payload": {"workdir": r"D:\Source\Projects\MobaXtermTool"}},
                {"payload": {"path": r"D:\Source\Projects\MobaXtermTool\readme.md"}},
                {"payload": {"note": r"D:\Source\Projects\M\readme.md"}},
            ]
            data = "".join(json.dumps(item) + "\n" for item in lines).encode()
            project, reason, visible = reconciler._resolve_project(
                {"cwd": r"C:\Users\Source\Documents\Codex\temp"},
                lambda: io.BytesIO(data),
            )
            self.assertEqual(Path(project).name, "MobaXtermTool")
            self.assertEqual(reason, "session content inferred")
            self.assertTrue(visible)

    def test_database_project_wins_over_referenced_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            backup = root / "backup"
            backup.mkdir()
            target = root / "Projects"
            (target / "Daily").mkdir(parents=True)
            (target / "M").mkdir()
            with zipfile.ZipFile(backup / "projects.zip", "w") as archive:
                archive.writestr("Projects/Daily/app.py", "app")
                archive.writestr("Projects/M/context.md", "context")
            reconciler = self.make_reconciler(
                root,
                [mapping(r"D:\Source\Projects", target, "projects.zip", "Projects")],
            )
            reconciler._discover_project_candidates()
            data = (
                json.dumps({"payload": {"path": r"D:\Source\Projects\M\context.md"}}) + "\n"
            ).encode() * 5
            project, reason, _visible = reconciler._resolve_project(
                {"cwd": r"D:\Source\Projects\Daily"}, lambda: io.BytesIO(data)
            )
            self.assertEqual(Path(project).name, "Daily")
            self.assertEqual(reason, "database cwd mapped")

    def test_guardian_record_is_not_user_visible(self):
        row = {
            "source": '{"subagent":{"other":"guardian"}}',
            "first_user_message": "Approval request being assessed",
        }
        self.assertTrue(ProjectSessionReconciler._is_guardian_row(row))

    def test_rewrites_only_session_metadata_cwd(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "rollout.jsonl"
            first = {"type": "session_meta", "payload": {"id": "thread", "cwd": r"D:\Old"}}
            second = {"type": "response_item", "payload": {"text": "keep me"}}
            path.write_text(
                json.dumps(first, ensure_ascii=False) + "\n" + json.dumps(second) + "\n",
                encoding="utf-8",
            )
            self.assertTrue(
                ProjectSessionReconciler._rewrite_session_metadata(path, r"C:\New\Project")
            )
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(json.loads(lines[0])["payload"]["cwd"], r"C:\New\Project")
            self.assertEqual(json.loads(lines[1]), second)
            self.assertFalse(
                ProjectSessionReconciler._rewrite_session_metadata(path, r"C:\New\Project")
            )

    def test_database_merge_row_keeps_local_title_and_uses_resolved_project(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reconciler = self.make_reconciler(root, [])
            thread_id = "00000000-0000-0000-0000-000000000001"
            reconciler.backup_rows = {
                thread_id: {"id": thread_id, "cwd": r"D:\Old", "title": "Backup title"}
            }
            reconciler.local_rows = {
                thread_id: {"id": thread_id, "cwd": r"C:\Temp", "title": "Renamed locally"}
            }
            reconciler.decisions = [
                SessionDecision(
                    action="restore_session_backup_append",
                    reason="append",
                    thread_id=thread_id,
                    project_path=r"C:\Projects\Resolved",
                    backup_member="backup.jsonl",
                    local_path=str(root / "local.jsonl"),
                    backup_size=20,
                    local_size=10,
                    backup_updated_at_ms=20,
                    local_updated_at_ms=10,
                    association_reason="session content inferred",
                    visible=True,
                )
            ]
            row = reconciler._selected_backup_rows()[thread_id]
            self.assertEqual(row["title"], "Renamed locally")
            self.assertEqual(row["cwd"], r"C:\Projects\Resolved")

    def test_global_state_merge_registers_project_and_removes_projectless_hint(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            codex_root = root / ".codex"
            codex_root.mkdir()
            project = root / "Projects" / "Alpha"
            project.mkdir(parents=True)
            codex_mapping = mapping(r"C:\Users\Source\.codex", codex_root, "codex.zip", ".codex")
            reconciler = self.make_reconciler(root, [codex_mapping])
            reconciler.local_global_state_path = codex_root / ".codex-global-state.json"
            thread_id = "00000000-0000-0000-0000-000000000002"
            reconciler.local_global_state_path.write_text(
                json.dumps(
                    {
                        "electron-saved-workspace-roots": [str(root / "Existing")],
                        "project-order": [],
                        "projectless-thread-ids": [thread_id],
                        "thread-workspace-root-hints": {thread_id: str(root / "Temp")},
                    }
                ),
                encoding="utf-8",
            )
            reconciler.decisions = [
                SessionDecision(
                    action="keep_session_same",
                    reason="same",
                    thread_id=thread_id,
                    project_path=str(project),
                    backup_member="",
                    local_path=str(root / "rollout.jsonl"),
                    backup_size=1,
                    local_size=1,
                    backup_updated_at_ms=1,
                    local_updated_at_ms=1,
                    association_reason="session content inferred",
                    visible=True,
                )
            ]
            reconciler._merge_global_state()
            state = json.loads(reconciler.local_global_state_path.read_text(encoding="utf-8"))
            self.assertIn(str(project), state["electron-saved-workspace-roots"])
            self.assertIn(str(project), state["project-order"])
            self.assertNotIn(thread_id, state["projectless-thread-ids"])
            self.assertNotIn(thread_id, state["thread-workspace-root-hints"])

    def test_full_apply_updates_database_rollout_and_project_registry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            backup = root / "backup"
            backup.mkdir()
            codex_target = root / ".codex"
            project_target = root / "Projects"
            project_target.mkdir()
            thread_id = "00000000-0000-0000-0000-000000000003"

            source_db = root / "source.sqlite"
            connection = sqlite3.connect(source_db)
            try:
                connection.execute(
                    "CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, title TEXT, "
                    "rollout_path TEXT, updated_at INTEGER, updated_at_ms INTEGER)"
                )
                connection.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        thread_id,
                        r"C:\Users\Source\Documents\Codex\temp",
                        "Alpha work",
                        r"C:\Users\Source\.codex\sessions\rollout.jsonl",
                        1,
                        1000,
                    ),
                )
                connection.commit()
            finally:
                connection.close()

            session_lines = [
                {"type": "session_meta", "payload": {"id": thread_id, "cwd": r"C:\Users\Source\Documents\Codex\temp"}},
                {"type": "response_item", "payload": {"workdir": r"D:\Source\Projects\Alpha"}},
                {"type": "response_item", "payload": {"path": r"D:\Source\Projects\Alpha\app.py"}},
                {"type": "response_item", "payload": {"path": r"D:\Source\Projects\Alpha\README.md"}},
            ]
            session_member = f".codex/sessions/2026/01/rollout-{thread_id}.jsonl"
            with zipfile.ZipFile(backup / "codex.zip", "w") as archive:
                archive.write(source_db, ".codex/state_5.sqlite")
                archive.writestr(
                    ".codex/.codex-global-state.json",
                    json.dumps({"electron-saved-workspace-roots": []}),
                )
                archive.writestr(
                    session_member,
                    "".join(json.dumps(item) + "\n" for item in session_lines),
                )
            with zipfile.ZipFile(backup / "projects.zip", "w") as archive:
                archive.writestr("Projects/Alpha/app.py", "print('alpha')")

            mappings = [
                mapping(r"C:\Users\Source\.codex", codex_target, "codex.zip", ".codex"),
                mapping(r"D:\Source\Projects", project_target, "projects.zip", "Projects"),
            ]
            reconciler = ProjectSessionReconciler(
                backup_dir=backup,
                manifest={"home": r"C:\Users\Source"},
                mappings=mappings,
                dry_run=False,
                backup_root=root / "safety",
                run_stamp="integration",
                log=lambda _message: None,
                progress=lambda _current, _total, _message: None,
                cancel_event=SimpleNamespace(is_set=lambda: False),
            )
            reconciler.scan()
            with mock.patch("codex_session_reconcile.codex_process_running", return_value=False):
                reconciler.preflight_apply()
                reconciler.apply()

            project = str(project_target / "Alpha")
            connection = sqlite3.connect(codex_target / "state_5.sqlite")
            try:
                row = connection.execute(
                    "SELECT cwd, title, rollout_path FROM threads WHERE id = ?", (thread_id,)
                ).fetchone()
            finally:
                connection.close()
            self.assertEqual(row[0], project)
            self.assertEqual(row[1], "Alpha work")
            rollout = Path(row[2])
            self.assertTrue(rollout.exists())
            with rollout.open("r", encoding="utf-8") as source:
                self.assertEqual(json.loads(source.readline())["payload"]["cwd"], project)
            state = json.loads(
                (codex_target / ".codex-global-state.json").read_text(encoding="utf-8")
            )
            self.assertIn(project, state["electron-saved-workspace-roots"])
            self.assertIn(project, state["project-order"])


if __name__ == "__main__":
    unittest.main()
