"""Comprehensive unit tests for the OpenAI Codex provider (store, app-server proxy, exec resume fallback)."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import stat
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from typing import Any

DAEMON_DIR = Path(__file__).resolve().parents[1]
if str(DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(DAEMON_DIR))

from core.models import TranscriptTailState, sanitize_message_payload, sanitize_session_summary
from providers.codex import CodexProvider
from providers.codex.app_server import (
    CodexAppServerExecutor,
    detect_app_server_socket,
    discover_codex_binary,
)
from providers.codex.store import (
    get_session_summary,
    list_active_sessions,
    normalize_app_server_turns,
    parse_rollout_lines,
    read_incremental_rollout_messages,
    read_recent_rollout_messages,
    validate_rollout_path,
)


def _write_executable(path: Path, script_body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script_body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_unix_socket(tmp_root: Path, name: str = "ctl.sock") -> tuple[socket.socket, Path]:
    # Keep Unix socket path short (< 100 bytes) under /tmp
    sock_path = tmp_root / name
    if sock_path.exists() or sock_path.is_symlink():
        sock_path.unlink()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(1)
    return srv, sock_path


class TestCodexStoreSQLite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="codex_store_")
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_full_db(self, db_path: Path) -> None:
        con = sqlite3.connect(str(db_path))
        con.executescript(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT,
                created_at INTEGER,
                updated_at INTEGER,
                created_at_ms INTEGER,
                updated_at_ms INTEGER,
                source TEXT,
                thread_source TEXT,
                attached_thread_parent_id TEXT,
                agent_path TEXT,
                agent_nickname TEXT,
                tokens_used INTEGER DEFAULT 0,
                has_user_event INTEGER DEFAULT 0,
                cwd TEXT,
                title TEXT,
                name TEXT,
                first_user_message TEXT,
                preview TEXT,
                archived INTEGER DEFAULT 0,
                is_pinned INTEGER DEFAULT 0
            );
            CREATE TABLE thread_spawn_edges (
                parent_thread_id TEXT,
                child_thread_id TEXT,
                status TEXT
            );
            """
        )
        rows = [
            # Top-level active with title + secret to test redaction (no custom name)
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a81001",
                str(self.tmp_dir / "sessions" / "r1.jsonl"),
                1795000000,
                1795000100,
                1795000000000,
                1795000100500,
                "cli",
                "user",
                None,
                None,
                None,
                5000,
                1,
                str(self.tmp_dir),
                "Fix API_KEY=sk-secretvalue12345678901234 bug",
                None,
                "first user",
                "preview text",
                0,
                0,
            ),
            # Top-level pinned with explicit `name` taking precedence over raw `title`
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a81002",
                "",
                1794000000,
                1794000050,
                1794000000000,
                1794000050000,
                "cli",
                "user",
                None,
                None,
                None,
                12000,
                1,
                str(self.tmp_dir),
                "/resume raw prompt",
                "Pinned Thread Name",
                "first msg",
                "preview 2",
                0,
                1,
            ),
            # Top-level fallback -> first_user_message
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a81003",
                "",
                1793000000,
                1793000010,
                1793000000000,
                1793000010000,
                "cli",
                "user",
                None,
                None,
                None,
                800,
                1,
                str(self.tmp_dir),
                "",
                "",
                "Line one prompt\nLine two detail",
                "fallback preview",
                0,
                0,
            ),
            # Top-level fallback -> preview
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a81004",
                "",
                1792000000,
                1792000010,
                1792000000000,
                1792000010000,
                "cli",
                "user",
                None,
                None,
                None,
                600,
                0,
                str(self.tmp_dir),
                "",
                "",
                "",
                "Only preview exists",
                0,
                0,
            ),
            # Top-level with real token usage but empty text -> fallback (未命名会话)
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a81005",
                "",
                1791000000,
                1791000010,
                1791000000000,
                1791000010000,
                "cli",
                "user",
                None,
                None,
                None,
                4200,
                0,
                str(self.tmp_dir),
                "",
                "",
                "",
                "",
                0,
                0,
            ),
            # Excluded: archived != 0
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a82001",
                "",
                1796000000,
                1796000000,
                1796000000000,
                1796000000000,
                "cli",
                "user",
                None,
                None,
                None,
                1000,
                1,
                str(self.tmp_dir),
                "Archived thread",
                None,
                None,
                None,
                1,
                0,
            ),
            # Excluded: thread_source = 'subagent'
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a82002",
                "",
                1796000000,
                1796000000,
                1796000000000,
                1796000000000,
                "cli",
                "subagent",
                None,
                None,
                None,
                1000,
                0,
                str(self.tmp_dir),
                "Subagent by thread_source",
                None,
                None,
                None,
                0,
                0,
            ),
            # Excluded: attached_thread_parent_id IS NOT NULL
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a82003",
                "",
                1796000000,
                1796000000,
                1796000000000,
                1796000000000,
                "cli",
                "user",
                "019ffa3b-ae58-7d93-b1e3-2e29a5a81001",
                None,
                None,
                1000,
                0,
                str(self.tmp_dir),
                "Attached child",
                None,
                None,
                None,
                0,
                0,
            ),
            # Excluded: source LIKE '{"subagent"%'
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a82004",
                "",
                1796000000,
                1796000000,
                1796000000000,
                1796000000000,
                '{"subagent":{"parent":"abc"}}',
                "user",
                None,
                None,
                None,
                1000,
                0,
                str(self.tmp_dir),
                "JSON subagent source",
                None,
                None,
                None,
                0,
                0,
            ),
            # Excluded: in thread_spawn_edges.child_thread_id
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a82005",
                "",
                1796000000,
                1796000000,
                1796000000000,
                1796000000000,
                "cli",
                "user",
                None,
                None,
                None,
                1000,
                0,
                str(self.tmp_dir),
                "Spawn edge child",
                None,
                None,
                None,
                0,
                0,
            ),
            # Excluded: zero-turn empty IDE/TUI blank shell thread
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a82006",
                "",
                1796500000,
                1796500000,
                1796500000000,
                1796500000000,
                "vscode",
                "user",
                None,
                None,
                None,
                0,
                0,
                str(self.tmp_dir),
                "",
                None,
                "",
                "",
                0,
                0,
            ),
            # Excluded: subagent identified by agent_path / agent_nickname
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a82007",
                "",
                1796500000,
                1796500000,
                1796500000000,
                1796500000000,
                "vscode",
                "user",
                None,
                "/root/review_helper",
                "Descartes",
                2500,
                0,
                str(self.tmp_dir),
                "Helper subagent",
                None,
                None,
                None,
                0,
                0,
            ),
        ]
        con.executemany(
            """
            INSERT INTO threads (
                id, rollout_path, created_at, updated_at, created_at_ms, updated_at_ms,
                source, thread_source, attached_thread_parent_id, agent_path, agent_nickname,
                tokens_used, has_user_event, cwd, title, name,
                first_user_message, preview, archived, is_pinned
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        con.execute(
            "INSERT INTO thread_spawn_edges (parent_thread_id, child_thread_id, status) VALUES (?, ?, ?)",
            (
                "019ffa3b-ae58-7d93-b1e3-2e29a5a81001",
                "019ffa3b-ae58-7d93-b1e3-2e29a5a82005",
                "completed",
            ),
        )
        con.commit()
        con.close()

    def test_missing_db_graceful(self) -> None:
        missing = self.tmp_dir / "does_not_exist.sqlite"
        self.assertEqual(list_active_sessions(db_path=missing), [])
        self.assertIsNone(
            get_session_summary("019ffa3b-ae58-7d93-b1e3-2e29a5a81001", db_path=missing)
        )

    def test_top_level_filtering_ordering_fallbacks_and_redaction(self) -> None:
        db = self.tmp_dir / "state_5.sqlite"
        self._create_full_db(db)

        items = list_active_sessions(limit=10, db_path=db)
        ids = [it["sessionId"] for it in items]
        self.assertEqual(
            ids,
            [
                "codex:019ffa3b-ae58-7d93-b1e3-2e29a5a81002",  # pinned first
                "codex:019ffa3b-ae58-7d93-b1e3-2e29a5a81001",  # newest non-pinned
                "codex:019ffa3b-ae58-7d93-b1e3-2e29a5a81003",
                "codex:019ffa3b-ae58-7d93-b1e3-2e29a5a81004",
                "codex:019ffa3b-ae58-7d93-b1e3-2e29a5a81005",
            ],
        )

        # Verify title fallback chain & secret redaction
        self.assertEqual(items[0]["title"], "Pinned Thread Name")
        self.assertTrue(items[0]["isPinned"])
        self.assertNotIn("sk-secretvalue", items[1]["title"])
        self.assertIn("[REDACTED]", items[1]["title"])
        self.assertEqual(items[2]["title"], "Line one prompt")
        self.assertEqual(items[3]["title"], "Only preview exists")
        self.assertEqual(items[4]["title"], "(未命名会话)")

        # Sanitization boundary compatibility
        for it in items:
            sanitized = sanitize_session_summary(it)
            self.assertEqual(sanitized["agentType"], "codex")
            self.assertTrue(sanitized["sessionId"].startswith("codex:"))

        # Subagents, archived threads, and zero-turn blank shells are excluded by get_session_summary too
        for excluded_nid in (
            "019ffa3b-ae58-7d93-b1e3-2e29a5a82001",
            "019ffa3b-ae58-7d93-b1e3-2e29a5a82002",
            "019ffa3b-ae58-7d93-b1e3-2e29a5a82003",
            "019ffa3b-ae58-7d93-b1e3-2e29a5a82004",
            "019ffa3b-ae58-7d93-b1e3-2e29a5a82005",
            "019ffa3b-ae58-7d93-b1e3-2e29a5a82006",
            "019ffa3b-ae58-7d93-b1e3-2e29a5a82007",
        ):
            self.assertIsNone(get_session_summary(excluded_nid, db_path=db))

    def test_extra_native_ids_retained_beyond_limit(self) -> None:
        db = self.tmp_dir / "state_5.sqlite"
        self._create_full_db(db)
        items = list_active_sessions(
            limit=2,
            db_path=db,
            extra_native_ids={"019ffa3b-ae58-7d93-b1e3-2e29a5a81005"},
        )
        ids = {it["sessionId"] for it in items}
        self.assertIn("codex:019ffa3b-ae58-7d93-b1e3-2e29a5a81005", ids)

    def test_minimal_legacy_schema_without_optional_columns(self) -> None:
        db = self.tmp_dir / "legacy.sqlite"
        con = sqlite3.connect(str(db))
        con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, updated_at INTEGER)")
        con.execute(
            "INSERT INTO threads (id, cwd, updated_at) VALUES (?, ?, ?)",
            ("legacy-thread-0001", str(self.tmp_dir), 1795000000),
        )
        con.commit()
        con.close()

        items = list_active_sessions(limit=5, db_path=db)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["sessionId"], "codex:legacy-thread-0001")
        self.assertEqual(items[0]["title"], "(未命名会话)")
        self.assertFalse(items[0]["isPinned"])


class TestCodexRolloutAndNormalization(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="codex_rollout_")
        self.codex_dir = Path(self._tmp.name) / ".codex"
        self.codex_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_rollout_path_rejects_symlinks_and_escape(self) -> None:
        sessions = self.codex_dir / "sessions"
        sessions.mkdir()
        real_file = sessions / "ok.jsonl"
        real_file.write_text("{}\n", encoding="utf-8")

        outside = Path(self._tmp.name) / "outside.jsonl"
        outside.write_text("{}\n", encoding="utf-8")

        sym_inside = sessions / "sym.jsonl"
        sym_inside.symlink_to(real_file)

        sym_escape = sessions / "escape.jsonl"
        sym_escape.symlink_to(outside)

        self.assertEqual(validate_rollout_path(real_file, allowed_root=self.codex_dir), real_file.resolve())
        self.assertIsNone(validate_rollout_path(outside, allowed_root=self.codex_dir))
        self.assertIsNone(validate_rollout_path(sym_inside, allowed_root=self.codex_dir))
        self.assertIsNone(validate_rollout_path(sym_escape, allowed_root=self.codex_dir))
        self.assertIsNone(validate_rollout_path("relative/path.jsonl", allowed_root=self.codex_dir))

    def test_rollout_parsing_redaction_and_incremental_tail(self) -> None:
        rollout = self.codex_dir / "sessions" / "rollout-1.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        sid = "codex:019ffa3b-ae58-7d93-b1e3-2e29a5a89999"

        initial_events = [
            {
                "timestamp": "2026-12-30T01:00:00Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "Check token=ghp_abcdefghijklmnopqrstuvwxyz123456"},
            },
            # Duplicate response_item user message should collapse cleanly
            {
                "timestamp": "2026-12-30T01:00:00Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Check token=ghp_abcdefghijklmnopqrstuvwxyz123456"}],
                },
            },
            {
                "timestamp": "2026-12-30T01:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "call_id": "call-1",
                    "arguments": json.dumps({"cmd": "pytest -q"}),
                },
            },
            {
                "timestamp": "2026-12-30T01:00:03Z",
                "type": "response_item",
                "payload": {
                    "type": "local_shell_call",
                    "call_id": "call-2",
                    "status": "completed",
                    "action": {"type": "exec", "command": ["git", "status"]},
                },
            },
        ]
        rollout.write_text(
            "\n".join(json.dumps(e) for e in initial_events) + "\n",
            encoding="utf-8",
        )

        msgs, tail_state, max_step = read_recent_rollout_messages(
            sid, rollout, limit=20, allowed_root=self.codex_dir
        )
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["role"], "user")
        self.assertNotIn("ghp_abcdef", msgs[0]["contentMd"])
        self.assertIn("[REDACTED]", msgs[0]["contentMd"])
        self.assertEqual(msgs[1]["role"], "assistant")
        self.assertEqual(len(msgs[1]["tools"]), 2)
        self.assertEqual(msgs[1]["tools"][0]["name"], "exec_command")
        self.assertEqual(msgs[1]["tools"][1]["name"], "shell")
        self.assertEqual(max_step, 1)

        # Incremental append: function_call_output + final agent_message + partial line
        appended = [
            {
                "timestamp": "2026-12-30T01:00:04Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "call-1",
                    "output": json.dumps(
                        {
                            "output": "3 passed; Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature123456",
                            "metadata": {"exit_code": 0},
                        }
                    ),
                },
            },
            {
                "timestamp": "2026-12-30T01:00:05Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "All checks green."},
            },
        ]
        with rollout.open("a", encoding="utf-8") as f:
            for ev in appended:
                f.write(json.dumps(ev) + "\n")
            f.write('{"type":"event_msg","partial":true')  # incomplete line without newline

        inc_msgs, state2, inc_max = read_incremental_rollout_messages(
            sid, rollout, tail_state, allowed_root=self.codex_dir
        )
        self.assertEqual(len(inc_msgs), 1)
        self.assertEqual(inc_msgs[0]["stepIndex"], 1)
        self.assertEqual(inc_msgs[0]["contentMd"], "All checks green.")
        out_preview = inc_msgs[0]["tools"][0].get("outputPreview", "")
        self.assertIn("3 passed", out_preview)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", out_preview)
        self.assertEqual(inc_max, 1)

        # Verify centralized sanitizer accepts every message cleanly
        for m in msgs + inc_msgs:
            clean = sanitize_message_payload(m)
            self.assertEqual(clean["sessionId"], sid)

        # Truncation triggers automatic reset
        rollout.write_text(
            json.dumps(
                {
                    "timestamp": "2026-12-30T01:05:00Z",
                    "type": "user_message",
                    "message": "After rotation",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        rot_msgs, state3, rot_max = read_incremental_rollout_messages(
            sid, rollout, state2, allowed_root=self.codex_dir
        )
        self.assertEqual(len(rot_msgs), 1)
        self.assertEqual(rot_msgs[0]["contentMd"], "After rotation")
        self.assertEqual(rot_max, 0)
        self.assertGreater(state3.offset, 0)

    def test_normalize_app_server_turns(self) -> None:
        turns = [
            {
                "id": "turn-1",
                "status": "completed",
                "startedAt": 1795000000,
                "completedAt": 1795000010,
                "error": None,
                "items": [
                    {
                        "type": "userMessage",
                        "id": "u-1",
                        "content": [{"type": "text", "text": "Inspect repo"}],
                    },
                    {
                        "type": "commandExecution",
                        "id": "c-1",
                        "command": "ls -la",
                        "status": "completed",
                        "aggregatedOutput": "README.md\nAPI_KEY=sk-1234567890abcdefghij",
                        "exitCode": 0,
                    },
                    {
                        "type": "fileChange",
                        "id": "f-1",
                        "status": "completed",
                        "changes": [{"path": "/repo/app.py", "kind": "update", "diff": "+print(1)"}],
                    },
                    {
                        "type": "agentMessage",
                        "id": "a-1",
                        "text": "Done inspecting repo.",
                    },
                ],
            },
            {
                "id": "turn-2",
                "status": "failed",
                "startedAt": 1795000020,
                "completedAt": 1795000022,
                "error": {"message": "Rate limit exceeded"},
                "items": [
                    {
                        "type": "userMessage",
                        "id": "u-2",
                        "content": [{"type": "text", "text": "Run again"}],
                    }
                ],
            },
        ]
        msgs = normalize_app_server_turns(turns, "codex:019ffa3b-ae58-7d93-b1e3-2e29a5a87777")
        self.assertEqual(len(msgs), 4)
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user", "system"])
        self.assertEqual([m["stepIndex"] for m in msgs], [0, 1, 2, 3])
        self.assertEqual(len(msgs[1]["tools"]), 2)
        self.assertEqual(msgs[1]["tools"][0]["name"], "shell")
        self.assertNotIn("sk-1234567890", msgs[1]["tools"][0]["outputPreview"])
        self.assertEqual(msgs[1]["tools"][1]["name"], "file_change")
        self.assertEqual(msgs[3]["status"], "error")
        self.assertEqual(msgs[3]["contentMd"], "Rate limit exceeded")


class TestCodexDiscoveryAndSocket(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="codex_disc_")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_discovery_skips_dangling_symlink_and_picks_newest_release(self) -> None:
        codex_dir = self.tmp / ".codex"
        local_bin = self.tmp / ".local" / "bin" / "codex"
        local_bin.parent.mkdir(parents=True)
        # Dangling symlink at ~/.local/bin/codex!
        local_bin.symlink_to(codex_dir / "packages" / "standalone" / "missing" / "bin" / "codex")

        old_rel = _write_executable(
            codex_dir / "packages" / "app-server-daemon" / "releases" / "0.99.0-linux" / "bin" / "codex",
            "#!/bin/sh\nexit 0\n",
        )
        new_rel = _write_executable(
            codex_dir / "packages" / "app-server-daemon" / "releases" / "0.180.0-linux" / "bin" / "codex",
            "#!/bin/sh\nexit 0\n",
        )
        self.assertTrue(old_rel.exists() and new_rel.exists())

        found = discover_codex_binary(
            "codex",
            codex_dir=codex_dir,
            local_bin=local_bin,
            which_fn=lambda _name: None,
        )
        self.assertEqual(found, str(new_rel))

        # Explicit executable takes top priority
        explicit = _write_executable(self.tmp / "custom_codex", "#!/bin/sh\nexit 0\n")
        found_explicit = discover_codex_binary(
            str(explicit),
            codex_dir=codex_dir,
            local_bin=local_bin,
            which_fn=lambda _name: None,
        )
        self.assertEqual(found_explicit, str(explicit))

    def test_detect_app_server_socket(self) -> None:
        srv, real_sock = _make_unix_socket(self.tmp, "daemon.sock")
        try:
            # Direct socket
            self.assertEqual(detect_app_server_socket(real_sock), real_sock.resolve())

            # Symlink pointing to real socket (mirrors ~/.codex/app-server-control/app-server-control.sock)
            sym_sock = self.tmp / "app-server-control.sock"
            sym_sock.symlink_to(real_sock)
            self.assertEqual(detect_app_server_socket(sym_sock), real_sock.resolve())

            # Regular file must be rejected
            reg = self.tmp / "not-a-sock"
            reg.write_text("hi", encoding="utf-8")
            self.assertIsNone(detect_app_server_socket(reg))

            # Broken symlink must be rejected
            broken = self.tmp / "broken.sock"
            broken.symlink_to(self.tmp / "missing.sock")
            self.assertIsNone(detect_app_server_socket(broken))
        finally:
            srv.close()


FAKE_CODEX_SCRIPT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json
    import os
    import signal
    import sys
    import time

    log_path = os.environ.get("FAKE_CODEX_LOG")
    scenario = os.environ.get("FAKE_CODEX_SCENARIO", "full")

    def log_event(obj):
        if not log_path:
            return
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\\n")

    def emit(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    log_event({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "has_bridge_env": any(k.startswith("BRIDGE_") for k in os.environ),
        "has_agy_env": any(k.startswith("ANTIGRAVITY_") for k in os.environ),
    })

    # Fallback transport: `codex exec ... resume ...`
    if len(sys.argv) >= 2 and sys.argv[1] == "exec":
        if scenario == "exec_slow_cancel":
            emit({"type": "item.updated", "item": {"type": "agent_message", "text": "Working..."}})
            time.sleep(10.0)
            sys.exit(0)
        emit({"type": "item.started", "item": {"id": "cmd-1", "type": "command_execution", "command": "echo ok"}})
        emit({"type": "item.completed", "item": {"id": "cmd-1", "type": "command_execution", "command": "echo ok", "aggregated_output": "ok"}})
        emit({"type": "item.completed", "item": {"id": "msg-1", "type": "agent_message", "text": "Fallback reply complete"}})
        sys.exit(0)

    # Primary transport: `codex app-server proxy`
    if len(sys.argv) >= 3 and sys.argv[1] == "app-server" and sys.argv[2] == "proxy":
        turn_id = "turn-001"
        thread_id = ""
        pending_responses = {}

        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            msg = json.loads(line)
            log_event({"rx": msg})

            # Client responses to server requests
            if "id" in msg and "method" not in msg:
                pending_responses[msg["id"]] = msg
                if scenario == "full":
                    if msg["id"] == "srv-cmd-1":
                        # Next: fileChange approval
                        emit({
                            "id": "srv-file-1",
                            "method": "item/fileChange/requestApproval",
                            "params": {
                                "threadId": thread_id,
                                "turnId": turn_id,
                                "itemId": "fc-1",
                                "reason": "Apply patch to app.py",
                                "grantRoot": os.getcwd(),
                                "startedAtMs": 1795000000100,
                            },
                        })
                    elif msg["id"] == "srv-file-1":
                        # Next: permissions approval
                        emit({
                            "id": "srv-perm-1",
                            "method": "item/permissions/requestApproval",
                            "params": {
                                "threadId": thread_id,
                                "turnId": turn_id,
                                "itemId": "perm-1",
                                "cwd": os.getcwd(),
                                "reason": "Need network access",
                                "permissions": {"network": {"enabled": True}},
                                "startedAtMs": 1795000000200,
                            },
                        })
                    elif msg["id"] == "srv-perm-1":
                        # Next: requestUserInput (2 questions: multiSelect + write-in isOther)
                        emit({
                            "id": "srv-input-1",
                            "method": "item/tool/requestUserInput",
                            "params": {
                                "threadId": thread_id,
                                "turnId": turn_id,
                                "itemId": "ui-1",
                                "isBlocking": True,
                                "questions": [
                                    {
                                        "id": "q_targets",
                                        "header": "Targets",
                                        "question": "Select targets to build",
                                        "isOther": False,
                                        "isMultiSelect": True,
                                        "options": [
                                            {"label": "Linux", "description": "x86_64"},
                                            {"label": "macOS", "description": "arm64"},
                                        ],
                                    },
                                    {
                                        "id": "q_note",
                                        "header": "Release Note",
                                        "question": "Pick or write a release tag",
                                        "isOther": True,
                                        "options": [
                                            {"label": "v1.0", "description": "Stable"},
                                        ],
                                    },
                                ],
                            },
                        })
                    elif msg["id"] == "srv-input-1":
                        emit({
                            "method": "item/agentMessage/delta",
                            "params": {
                                "threadId": thread_id,
                                "turnId": turn_id,
                                "itemId": "am-1",
                                "delta": " All approved!",
                            },
                        })
                        emit({
                            "method": "turn/completed",
                            "params": {
                                "threadId": thread_id,
                                "turn": {"id": turn_id, "status": "completed", "items": [], "error": None},
                            },
                        })
                        break
                continue

            method = msg.get("method")
            rpc_id = msg.get("id")
            params = msg.get("params") or {}

            if method == "initialize":
                emit({"id": rpc_id, "result": {"userAgent": "codex-fake/1.0"}})
            elif method == "initialized":
                continue
            elif method == "thread/read":
                tid = params["threadId"]
                emit({
                    "id": rpc_id,
                    "result": {
                        "thread": {
                            "id": tid,
                            "turns": [
                                {
                                    "id": "t-hist-1",
                                    "status": "completed",
                                    "startedAt": 1795000000,
                                    "completedAt": 1795000005,
                                    "error": None,
                                    "items": [
                                        {
                                            "type": "userMessage",
                                            "id": "u-1",
                                            "content": [{"type": "text", "text": "Hydrate me"}],
                                        },
                                        {
                                            "type": "agentMessage",
                                            "id": "a-1",
                                            "text": "Hydrated from app-server!",
                                        },
                                    ],
                                }
                            ],
                        }
                    },
                })
            elif method == "thread/resume":
                thread_id = params["threadId"]
                emit({"id": rpc_id, "result": {"thread": {"id": thread_id}}})
            elif method == "turn/start":
                thread_id = params["threadId"]
                emit({"id": rpc_id, "result": {"turn": {"id": turn_id, "status": "inProgress", "items": []}}})
                emit({
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": thread_id,
                        "turnId": turn_id,
                        "itemId": "am-1",
                        "delta": "Hello from Codex",
                    },
                })
                if scenario == "full":
                    emit({
                        "id": "srv-cmd-1",
                        "method": "item/commandExecution/requestApproval",
                        "params": {
                            "threadId": thread_id,
                            "turnId": turn_id,
                            "itemId": "ce-1",
                            "command": "pytest -q",
                            "cwd": os.getcwd(),
                            "reason": "Run unit tests",
                            "startedAtMs": 1795000000000,
                        },
                    })
                elif scenario == "plan_simple":
                    emit({
                        "method": "turn/completed",
                        "params": {
                            "threadId": thread_id,
                            "turn": {"id": turn_id, "status": "completed", "items": [], "error": None},
                        },
                    })
                    break
                elif scenario == "cancel":
                    # Stay open waiting for turn/interrupt
                    continue
                elif scenario == "desktop_resolve":
                    emit({
                        "id": "srv-desktop-1",
                        "method": "item/commandExecution/requestApproval",
                        "params": {
                            "threadId": thread_id,
                            "turnId": turn_id,
                            "itemId": "ce-2",
                            "command": "ls",
                            "cwd": os.getcwd(),
                            "startedAtMs": 1795000000000,
                        },
                    })
                    time.sleep(0.25)
                    emit({
                        "method": "serverRequest/resolved",
                        "params": {"threadId": thread_id, "requestId": "srv-desktop-1"},
                    })
                    emit({
                        "method": "turn/completed",
                        "params": {
                            "threadId": thread_id,
                            "turn": {"id": turn_id, "status": "completed", "items": [], "error": None},
                        },
                    })
                    break
                elif scenario == "detach":
                    continue
            elif method == "turn/interrupt":
                emit({"id": rpc_id, "result": {}})
                emit({
                    "method": "turn/completed",
                    "params": {
                        "threadId": params.get("threadId", thread_id),
                        "turn": {"id": params.get("turnId", turn_id), "status": "interrupted", "items": [], "error": None},
                    },
                })
                break
        sys.exit(0)

    sys.stderr.write(f"unexpected args: {sys.argv}\\n")
    sys.exit(2)
    """
)


class TestCodexAppServerAndProvider(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="codex_e2e_")
        self.tmp = Path(self._tmp.name)
        self.codex_dir = self.tmp / ".codex"
        self.codex_dir.mkdir(parents=True)
        self.workspace = self.tmp / "repo"
        self.workspace.mkdir()
        self.fake_bin = _write_executable(self.tmp / "fake_codex.py", FAKE_CODEX_SCRIPT)
        self.log_file = self.tmp / "rpc_log.jsonl"
        self.sock_dir = self.codex_dir / "app-server-control"
        self.sock_dir.mkdir(parents=True)
        self.srv_sock, self.sock_path = _make_unix_socket(self.tmp, "as.sock")
        self.control_sock = self.sock_dir / "app-server-control.sock"
        self.control_sock.symlink_to(self.sock_path)

        # Seed minimal state_5.sqlite with one migrated thread (no rollout file on disk)
        self.db_path = self.codex_dir / "state_5.sqlite"
        self.native_id = "019ffa3b-ae58-7d93-b1e3-2e29a5a85555"
        con = sqlite3.connect(str(self.db_path))
        con.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT,
                updated_at_ms INTEGER,
                cwd TEXT,
                title TEXT,
                archived INTEGER DEFAULT 0,
                is_pinned INTEGER DEFAULT 0
            )
            """
        )
        con.execute(
            "INSERT INTO threads (id, rollout_path, updated_at_ms, cwd, title, archived, is_pinned) "
            "VALUES (?, ?, ?, ?, ?, 0, 0)",
            (self.native_id, "", 1795000000000, str(self.workspace), "Live Codex Session"),
        )
        con.commit()
        con.close()

        self._saved_env = {
            k: os.environ.get(k)
            for k in ("FAKE_CODEX_LOG", "FAKE_CODEX_SCENARIO", "BRIDGE_API_KEY", "ANTIGRAVITY_TOKEN")
        }
        os.environ["FAKE_CODEX_LOG"] = str(self.log_file)
        os.environ["BRIDGE_API_KEY"] = "must-never-leak-to-codex"
        os.environ["ANTIGRAVITY_TOKEN"] = "must-never-leak-agy"

    def tearDown(self) -> None:
        self.srv_sock.close()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _read_log(self) -> list[dict[str, Any]]:
        if not self.log_file.exists():
            return []
        return [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_health_and_provider_capabilities_with_live_socket(self) -> None:
        provider = CodexProvider(
            codex_bin=str(self.fake_bin),
            codex_dir=self.codex_dir,
            local_bin=self.tmp / "none",
        )
        h = provider.health()
        self.assertTrue(h.installed)
        self.assertTrue(h.ready)
        self.assertEqual(h.transport, "app-server")
        self.assertTrue(h.capabilities.can_live_sync_desktop)
        self.assertTrue(h.capabilities.can_interact_permission)
        self.assertTrue(h.capabilities.can_interact_multiselect)
        self.assertEqual(h.capabilities.supported_modes, ("accept-edits", "plan"))

        sessions = provider.list_active_sessions(limit=5)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["sessionId"], f"codex:{self.native_id}")

    def test_full_app_server_flow_with_approvals_and_user_input(self) -> None:
        os.environ["FAKE_CODEX_SCENARIO"] = "full"
        drafts: list[tuple[str, dict[str, Any] | None]] = []
        interactions: list[tuple[str, dict[str, Any] | None]] = []
        inter_cv = threading.Condition()

        def on_draft(sk: str, draft: dict[str, Any] | None) -> None:
            drafts.append((sk, draft))

        def on_inter(sk: str, inter: dict[str, Any] | None) -> None:
            with inter_cv:
                interactions.append((sk, inter))
                inter_cv.notify_all()

        provider = CodexProvider(
            codex_bin=str(self.fake_bin),
            codex_dir=self.codex_dir,
            local_bin=self.tmp / "none",
            on_draft_update=on_draft,
            on_interaction_change=on_inter,
        )

        result_holder: list[tuple[bool, str]] = []

        def _run() -> None:
            res = provider.run_prompt(
                native_id=self.native_id,
                workspace=str(self.workspace),
                prompt_text="Run tests and update app",
                mode="accept-edits",
                command_id="cmd-e2e-1",
            )
            result_holder.append(res)

        t = threading.Thread(target=_run, daemon=True)
        t.start()

        def wait_next_interaction(prev_seen: int) -> dict[str, Any]:
            deadline = time.monotonic() + 8.0
            with inter_cv:
                while time.monotonic() < deadline:
                    for idx in range(prev_seen, len(interactions)):
                        if interactions[idx][1] is not None:
                            return interactions[idx][1]  # type: ignore[return-value]
                    inter_cv.wait(timeout=0.1)
            self.fail(f"Timed out waiting for interaction after index {prev_seen}; got={interactions}")

        # 1. Command execution approval (test fail-closed invalid option first!)
        inter1 = wait_next_interaction(0)
        self.assertEqual(inter1["kind"], "permission")
        bad_ok, _ = provider.resolve_interaction(self.native_id, inter1["requestId"], option_id="danger-allow")
        self.assertFalse(bad_ok)
        ok, err = provider.resolve_interaction(self.native_id, inter1["requestId"], option_id="accept")
        self.assertTrue(ok, err)

        # 2. File change approval
        seen = len(interactions)
        inter2 = wait_next_interaction(seen)
        self.assertEqual(inter2["kind"], "permission")
        ok, err = provider.resolve_interaction(self.native_id, inter2["requestId"], option_id="acceptForSession")
        self.assertTrue(ok, err)

        # 3. Permissions approval
        seen = len(interactions)
        inter3 = wait_next_interaction(seen)
        self.assertEqual(inter3["kind"], "permission")
        ok, err = provider.resolve_interaction(self.native_id, inter3["requestId"], option_id="grant_turn")
        self.assertTrue(ok, err)

        # 4. requestUserInput Q1 (multiSelect=True, isOther=False)
        seen = len(interactions)
        inter4 = wait_next_interaction(seen)
        self.assertEqual(inter4["kind"], "question")
        self.assertTrue(inter4["multiSelect"])
        self.assertFalse(inter4["allowFreeText"])
        self.assertEqual(inter4.get("questionProgress"), "1/2")
        # Fail-closed: free text rejected when allowFreeText=False
        bad_txt, _ = provider.resolve_interaction(self.native_id, inter4["requestId"], text="custom")
        self.assertFalse(bad_txt)
        # Fail-closed: unknown option ID rejected
        bad_opt, _ = provider.resolve_interaction(self.native_id, inter4["requestId"], option_ids=["opt-0", "opt-99"])
        self.assertFalse(bad_opt)
        ok, err = provider.resolve_interaction(self.native_id, inter4["requestId"], option_ids=["opt-0", "opt-1"])
        self.assertTrue(ok, err)

        # 5. requestUserInput Q2 (isOther=True write-in)
        seen = len(interactions)
        inter5 = wait_next_interaction(seen)
        self.assertEqual(inter5["kind"], "question")
        self.assertTrue(inter5["allowFreeText"])
        self.assertEqual(inter5.get("questionProgress"), "2/2")
        # Empty write-in rejected
        bad_empty, _ = provider.resolve_interaction(self.native_id, inter5["requestId"], option_id="other", text="   ")
        self.assertFalse(bad_empty)
        ok, err = provider.resolve_interaction(self.native_id, inter5["requestId"], option_id="other", text="v2.0-rc1")
        self.assertTrue(ok, err)

        t.join(timeout=10.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(result_holder, [(True, "completed")])
        self.assertFalse(provider.is_running(self.native_id))

        # Verify streamed draft content & canonical session key
        self.assertTrue(any(sk == f"codex:{self.native_id}" for sk, _ in drafts))
        final_drafts = [d for _, d in drafts if d and d.get("status") == "done"]
        self.assertTrue(final_drafts)
        self.assertIn("Hello from Codex", final_drafts[-1]["contentMd"])
        self.assertIn("All approved!", final_drafts[-1]["contentMd"])

        # Verify exact JSON-RPC payloads & env sanitization recorded by fake server
        log_entries = self._read_log()
        meta = log_entries[0]
        self.assertFalse(meta["has_bridge_env"])
        self.assertFalse(meta["has_agy_env"])
        self.assertEqual(meta["argv"], ["app-server", "proxy"])

        rx_msgs = [e["rx"] for e in log_entries if "rx" in e]
        methods = [m.get("method") for m in rx_msgs if "method" in m]
        self.assertEqual(methods[:4], ["initialize", "initialized", "thread/resume", "turn/start"])

        init_req = rx_msgs[0]
        self.assertEqual(init_req["params"]["clientInfo"], {"name": "agent-session-bridge", "version": "1.0.0"})
        # `initialized` notification strictly has no `params`
        self.assertNotIn("params", rx_msgs[1])

        resume_req = rx_msgs[2]
        self.assertEqual(resume_req["params"]["sandbox"], "workspace-write")
        self.assertEqual(resume_req["params"]["approvalPolicy"], "on-request")
        self.assertEqual(resume_req["params"]["approvalsReviewer"], "user")

        turn_req = rx_msgs[3]
        self.assertEqual(turn_req["params"]["sandboxPolicy"]["type"], "workspaceWrite")
        self.assertEqual(turn_req["params"]["approvalPolicy"], "on-request")
        self.assertEqual(turn_req["params"]["input"], [{"type": "text", "text": "Run tests and update app"}])

        # Verify exact approval & user-input JSON-RPC responses
        responses_by_id = {m["id"]: m["result"] for m in rx_msgs if "result" in m}
        self.assertEqual(responses_by_id["srv-cmd-1"], {"decision": "accept"})
        self.assertEqual(responses_by_id["srv-file-1"], {"decision": "acceptForSession"})
        self.assertEqual(
            responses_by_id["srv-perm-1"],
            {"permissions": {"network": {"enabled": True}}, "scope": "turn"},
        )
        self.assertEqual(
            responses_by_id["srv-input-1"],
            {
                "answers": {
                    "q_targets": {"answers": ["Linux", "macOS"]},
                    "q_note": {"answers": ["v2.0-rc1"]},
                }
            },
        )

    def test_plan_mode_enforces_read_only_and_rejects_invalid_mode(self) -> None:
        os.environ["FAKE_CODEX_SCENARIO"] = "plan_simple"
        provider = CodexProvider(
            codex_bin=str(self.fake_bin),
            codex_dir=self.codex_dir,
            local_bin=self.tmp / "none",
        )
        # Invalid mode rejected fail-closed before launching anything
        ok_bad, msg_bad = provider.run_prompt(
            self.native_id, str(self.workspace), "hi", mode="danger-full-access"
        )
        self.assertFalse(ok_bad)
        self.assertIn("模式", msg_bad)

        ok, status = provider.run_prompt(
            self.native_id, str(self.workspace), "Review architecture", mode="plan"
        )
        self.assertTrue(ok, status)
        rx_msgs = [e["rx"] for e in self._read_log() if "rx" in e]
        resume_req = next(m for m in rx_msgs if m.get("method") == "thread/resume")
        turn_req = next(m for m in rx_msgs if m.get("method") == "turn/start")
        self.assertEqual(resume_req["params"]["sandbox"], "read-only")
        self.assertEqual(resume_req["params"]["approvalPolicy"], "on-request")
        self.assertEqual(turn_req["params"]["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})

    def test_turn_interrupt_cancel(self) -> None:
        os.environ["FAKE_CODEX_SCENARIO"] = "cancel"
        started_evt = threading.Event()

        def on_draft(_sk: str, draft: dict[str, Any] | None) -> None:
            if draft and "Hello from Codex" in str(draft.get("contentMd") or ""):
                started_evt.set()

        provider = CodexProvider(
            codex_bin=str(self.fake_bin),
            codex_dir=self.codex_dir,
            local_bin=self.tmp / "none",
            on_draft_update=on_draft,
        )
        res_holder: list[tuple[bool, str]] = []
        t = threading.Thread(
            target=lambda: res_holder.append(
                provider.run_prompt(self.native_id, str(self.workspace), "Long task")
            ),
            daemon=True,
        )
        t.start()
        self.assertTrue(started_evt.wait(timeout=5.0))
        self.assertTrue(provider.is_running(self.native_id))
        self.assertTrue(provider.cancel(self.native_id))

        t.join(timeout=8.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(res_holder), 1)
        self.assertFalse(res_holder[0][0])
        self.assertIn("取消", res_holder[0][1])

        rx_msgs = [e["rx"] for e in self._read_log() if "rx" in e]
        interrupts = [m for m in rx_msgs if m.get("method") == "turn/interrupt"]
        self.assertEqual(len(interrupts), 1)
        self.assertEqual(
            interrupts[0]["params"],
            {"threadId": self.native_id, "turnId": "turn-001"},
        )

    def test_server_request_resolved_externally_clears_mobile_card(self) -> None:
        os.environ["FAKE_CODEX_SCENARIO"] = "desktop_resolve"
        seen_interactions: list[dict[str, Any] | None] = []
        provider = CodexProvider(
            codex_bin=str(self.fake_bin),
            codex_dir=self.codex_dir,
            local_bin=self.tmp / "none",
            on_interaction_change=lambda _sk, inter: seen_interactions.append(inter),
        )
        ok, info = provider.run_prompt(self.native_id, str(self.workspace), "Run ls")
        self.assertTrue(ok, info)
        self.assertTrue(any(i is not None for i in seen_interactions))
        self.assertIsNone(seen_interactions[-1])
        # Must NOT send a duplicate response after serverRequest/resolved
        rx_msgs = [e["rx"] for e in self._read_log() if "rx" in e]
        self.assertFalse(any(m.get("id") == "srv-desktop-1" for m in rx_msgs))

    def test_detach_all_graceful_shutdown_without_interrupt(self) -> None:
        os.environ["FAKE_CODEX_SCENARIO"] = "detach"
        ready_evt = threading.Event()
        provider = CodexProvider(
            codex_bin=str(self.fake_bin),
            codex_dir=self.codex_dir,
            local_bin=self.tmp / "none",
            on_draft_update=lambda _sk, d: ready_evt.set() if d and d.get("contentMd") else None,
        )
        res_holder: list[tuple[bool, str]] = []
        t = threading.Thread(
            target=lambda: res_holder.append(
                provider.run_prompt(self.native_id, str(self.workspace), "Keep running")
            ),
            daemon=True,
        )
        t.start()
        self.assertTrue(ready_evt.wait(timeout=5.0))
        provider.detach_all()
        t.join(timeout=6.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(res_holder, [(True, "detached_on_shutdown")])
        rx_msgs = [e["rx"] for e in self._read_log() if "rx" in e]
        self.assertFalse(any(m.get("method") == "turn/interrupt" for m in rx_msgs))

    def test_thread_read_history_hydration_and_incremental_when_rollout_absent(self) -> None:
        provider = CodexProvider(
            codex_bin=str(self.fake_bin),
            codex_dir=self.codex_dir,
            local_bin=self.tmp / "none",
        )
        msgs, state, max_step = provider.read_recent_messages(self.native_id, limit=20)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["sessionId"], f"codex:{self.native_id}")
        self.assertEqual(msgs[0]["contentMd"], "Hydrate me")
        self.assertEqual(msgs[1]["contentMd"], "Hydrated from app-server!")
        self.assertEqual(max_step, 1)
        self.assertEqual(state.extra.get("source"), "app-server")

        # Unchanged incremental read returns empty delta
        inc_msgs, _state2, inc_max = provider.read_incremental_messages(self.native_id, state)
        self.assertEqual(inc_msgs, [])
        self.assertEqual(inc_max, -1)

    def test_exec_resume_fallback_and_cancel_when_socket_unavailable(self) -> None:
        # Remove control socket to force fallback transport
        self.control_sock.unlink()
        drafts: list[dict[str, Any] | None] = []
        provider = CodexProvider(
            codex_bin=str(self.fake_bin),
            codex_dir=self.codex_dir,
            local_bin=self.tmp / "none",
            on_draft_update=lambda _sk, d: drafts.append(d),
        )
        h = provider.health()
        self.assertEqual(h.transport, "exec-resume")
        self.assertFalse(h.capabilities.can_live_sync_desktop)
        self.assertTrue(h.capabilities.can_send_prompt)

        os.environ["FAKE_CODEX_SCENARIO"] = "exec_ok"
        ok, info = provider.run_prompt(
            self.native_id, str(self.workspace), "Do fallback work", mode="plan"
        )
        self.assertTrue(ok, info)
        self.assertTrue(any(d and "Fallback reply complete" in str(d.get("contentMd")) for d in drafts))

        meta = self._read_log()[0]
        argv = meta["argv"]
        self.assertEqual(argv[0], "exec")
        self.assertIn("-s", argv)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertIn("resume", argv)
        self.assertNotIn("danger-full-access", argv)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertEqual(argv[-2:], [self.native_id, "Do fallback work"])

        # Fallback process-group cancel
        os.environ["FAKE_CODEX_SCENARIO"] = "exec_slow_cancel"
        started = threading.Event()
        provider2 = CodexProvider(
            codex_bin=str(self.fake_bin),
            codex_dir=self.codex_dir,
            local_bin=self.tmp / "none",
            on_draft_update=lambda _sk, d: started.set() if d and d.get("contentMd") else None,
        )
        res_holder: list[tuple[bool, str]] = []
        t = threading.Thread(
            target=lambda: res_holder.append(
                provider2.run_prompt(self.native_id, str(self.workspace), "Slow fallback")
            ),
            daemon=True,
        )
        t.start()
        self.assertTrue(started.wait(timeout=5.0))
        self.assertTrue(provider2.cancel(self.native_id))
        t.join(timeout=8.0)
        self.assertFalse(t.is_alive())
        self.assertFalse(res_holder[0][0])
        self.assertIn("取消", res_holder[0][1])

    def test_websocket_framed_proxy_end_to_end(self) -> None:
        """Verify RFC 6455 WebSocket framing (matching real Codex v0.180+ app-server proxy)."""
        import base64
        import hashlib
        import select
        import struct

        ws_sock_path = self.tmp / "ws_real.sock"
        ws_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        ws_srv.bind(str(ws_sock_path))
        ws_srv.listen(4)
        ws_srv.settimeout(0.2)
        stop_srv = threading.Event()
        received_methods: list[str] = []

        def _send_unmasked(conn: socket.socket, payload: bytes, opcode: int = 0x1, fin: bool = True) -> None:
            b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
            n = len(payload)
            hdr = bytearray([b1])
            if n < 126:
                hdr.append(n)
            elif n < 65536:
                hdr.append(126)
                hdr.extend(struct.pack("!H", n))
            else:
                hdr.append(127)
                hdr.extend(struct.pack("!Q", n))
            conn.sendall(bytes(hdr) + payload)

        def _recv_exact(conn: socket.socket, n: int) -> bytes:
            buf = bytearray()
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    raise EOFError("eof")
                buf.extend(chunk)
            return bytes(buf)

        def _ws_server_loop() -> None:
            while not stop_srv.is_set():
                try:
                    conn, _ = ws_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                conn.settimeout(5.0)
                try:
                    hdr = bytearray()
                    while b"\r\n\r\n" not in hdr:
                        c = conn.recv(4096)
                        if not c:
                            break
                        hdr.extend(c)
                    if b"\r\n\r\n" not in hdr:
                        continue
                    key = ""
                    for line in bytes(hdr).decode("latin-1").split("\r\n"):
                        if line.lower().startswith("sec-websocket-key:"):
                            key = line.split(":", 1)[1].strip()
                    accept = base64.b64encode(
                        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                    ).decode()
                    conn.sendall(
                        (
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode()
                    )
                    # Handle incoming masked client frames
                    while not stop_srv.is_set():
                        try:
                            b1, b2 = _recv_exact(conn, 2)
                        except (EOFError, OSError):
                            break
                        op = b1 & 0x0F
                        masked = bool(b2 & 0x80)
                        length = b2 & 0x7F
                        if length == 126:
                            length = struct.unpack("!H", _recv_exact(conn, 2))[0]
                        elif length == 127:
                            length = struct.unpack("!Q", _recv_exact(conn, 8))[0]
                        mask = _recv_exact(conn, 4) if masked else b""
                        data = _recv_exact(conn, length)
                        if masked:
                            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
                        if op == 0x8:
                            break
                        if op == 0xA:
                            continue  # PONG
                        if op != 0x1:
                            continue
                        msg = json.loads(data.decode("utf-8"))
                        method = msg.get("method")
                        if method:
                            received_methods.append(method)
                        rpc_id = msg.get("id")
                        if method == "initialize":
                            # Send a Ping first to exercise client Ping->Pong handling!
                            _send_unmasked(conn, b"hb", opcode=0x9, fin=True)
                            # Send response fragmented across 2 frames!
                            resp_bytes = json.dumps({"id": rpc_id, "result": {"userAgent": "ws-codex"}}).encode()
                            mid = len(resp_bytes) // 2
                            _send_unmasked(conn, resp_bytes[:mid], opcode=0x1, fin=False)
                            _send_unmasked(conn, resp_bytes[mid:], opcode=0x0, fin=True)
                        elif method == "initialized":
                            continue
                        elif method == "thread/read":
                            tid = msg["params"]["threadId"]
                            _send_unmasked(
                                conn,
                                json.dumps(
                                    {
                                        "id": rpc_id,
                                        "result": {
                                            "thread": {
                                                "id": tid,
                                                "turns": [
                                                    {
                                                        "id": "ws-t1",
                                                        "status": "completed",
                                                        "startedAt": 1795000000,
                                                        "items": [
                                                            {
                                                                "type": "agentMessage",
                                                                "id": "a1",
                                                                "text": "WS hydrated ok",
                                                            }
                                                        ],
                                                    }
                                                ],
                                            }
                                        },
                                    }
                                ).encode(),
                            )
                        elif method == "thread/resume":
                            _send_unmasked(conn, json.dumps({"id": rpc_id, "result": {"thread": {"id": self.native_id}}}).encode())
                        elif method == "turn/start":
                            _send_unmasked(conn, json.dumps({"id": rpc_id, "result": {"turn": {"id": "ws-turn-1", "status": "inProgress", "items": []}}}).encode())
                            _send_unmasked(
                                conn,
                                json.dumps(
                                    {
                                        "method": "item/agentMessage/delta",
                                        "params": {
                                            "threadId": self.native_id,
                                            "turnId": "ws-turn-1",
                                            "itemId": "am1",
                                            "delta": "Streamed over WS!",
                                        },
                                    }
                                ).encode(),
                            )
                            _send_unmasked(
                                conn,
                                json.dumps(
                                    {
                                        "method": "turn/completed",
                                        "params": {
                                            "threadId": self.native_id,
                                            "turn": {"id": "ws-turn-1", "status": "completed", "items": [], "error": None},
                                        },
                                    }
                                ).encode(),
                            )
                            break
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

        srv_thread = threading.Thread(target=_ws_server_loop, daemon=True)
        srv_thread.start()

        # Byte-stream proxy script matching real `codex app-server proxy`
        proxy_script = _write_executable(
            self.tmp / "fake_ws_proxy.py",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import os, select, socket, sys
                assert sys.argv[1:3] == ["app-server", "proxy"], sys.argv
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect({str(ws_sock_path)!r})
                stdin_fd = sys.stdin.fileno()
                stdout_fd = sys.stdout.fileno()
                sock_fd = s.fileno()
                while True:
                    r, _, _ = select.select([stdin_fd, sock_fd], [], [], 5.0)
                    if stdin_fd in r:
                        data = os.read(stdin_fd, 65536)
                        if not data:
                            break
                        s.sendall(data)
                    if sock_fd in r:
                        data = s.recv(65536)
                        if not data:
                            break
                        os.write(stdout_fd, data)
                s.close()
                """
            ),
        )

        # Point control_sock to our live WS socket
        self.control_sock.unlink()
        self.control_sock.symlink_to(ws_sock_path)

        try:
            drafts: list[dict[str, Any] | None] = []
            provider = CodexProvider(
                codex_bin=str(proxy_script),
                codex_dir=self.codex_dir,
                local_bin=self.tmp / "none",
                on_draft_update=lambda _sk, d: drafts.append(d),
            )
            msgs, state, max_step = provider.read_recent_messages(self.native_id, limit=10)
            self.assertEqual(len(msgs), 1)
            self.assertEqual(msgs[0]["contentMd"], "WS hydrated ok")
            self.assertEqual(max_step, 0)
            self.assertEqual(state.extra.get("source"), "app-server")

            ok, info = provider.run_prompt(self.native_id, str(self.workspace), "Hello WS")
            self.assertTrue(ok, info)
            self.assertTrue(any(d and "Streamed over WS!" in str(d.get("contentMd")) for d in drafts))
            self.assertIn("thread/read", received_methods)
            self.assertIn("thread/resume", received_methods)
            self.assertIn("turn/start", received_methods)
        finally:
            stop_srv.set()
            ws_srv.close()
            srv_thread.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
