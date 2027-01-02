"""Comprehensive regression unit tests for daemon redactor, store, ACP executor, HTTP client, and main loop."""

from __future__ import annotations

import http.client
import http.server
import json
import os
import sqlite3
import ssl
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from providers.agy.acp import AcpSessionExecutor
from providers.agy.store import (
    TranscriptTailState,
    extract_user_text,
    get_session_summary,
    list_active_sessions,
    normalize_timestamp,
    parse_transcript_lines,
    parse_workspace_uris,
    read_incremental_messages,
    read_pending_ask_question,
    read_recent_messages,
    transcript_path_for,
    validate_session_id,
)
from core.client import BridgeApiError, MiaodaBridgeClient
from core.engine import SessionBridgeDaemon, load_env_file
from core.models import AgentCapabilities, ProviderHealth, TranscriptTailState as CoreTailState, make_session_key, parse_session_key, sanitize_message_payload, sanitize_session_summary
from providers.agy.provider import AgyProvider
from providers.base import AgentProvider
from providers.registry import ProviderRegistry, parse_enabled_agents
from core.media import (
    allowed_media_roots_for_session,
    attach_media_previews,
    compress_local_image,
    extract_candidate_media_refs,
    extract_media_previews,
    resolve_safe_media_path,
)
from core.notifier import (
    SessionAttentionMonitor,
    _escape_lark_md_inline,
    build_notification_card,
    build_session_url,
    classify_turn_completion,
    compute_feishu_webhook_sign,
    extract_closing_prose_tail,
    format_duration_zh,
    send_desktop_notification,
    send_feishu_card_via_webhook,
    validate_feishu_webhook_url,
)
from core.redactor import redact_text
from providers.agy.shared_server import (
    _DB_READ_ERROR,
    SharedServerExecutor,
    _pid_is_live_agy,
    get_session_lock_holder_pid,
    get_shared_server_pid,
    parse_tui_interaction,
    sanitize_pty_text,
)

VALID_SID = "500e8a09-269d-4da8-8f2a-f1561bf1eaf5"
TEST_APP_URL = "https://demo.feishuapp.com/app/app_test123456"
TEST_OPEN_ID = "ou_test_owner_1234567890"


class RedactorTests(unittest.TestCase):
    def test_redacts_json_quoted_keys_jwt_urls_and_tokens(self) -> None:
        raw = (
            '{"api_key": "fake_super_secret_123456", "app_secret": "lark_secret_abcdef123", '
            '"access_token": "t-g104abcde1234567890"}\n'
            'DB_PASSWORD="my secret pass with spaces"\n'
            "postgres://admin:SuperPass99@db.internal:5432/prod\n"
            "curl -u alice:MyCurlPass123 https://example.com\n"
            "Cookie: session=abcdef1234567890\n"
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c\n"
            "token=github_pat_1234567890abcdefghijklmno hf_1234567890abcdefghijklmno\n"
            f"path={Path.home()}/secret/file.txt\n"
        )
        cleaned, truncated = redact_text(raw)
        self.assertFalse(truncated)
        for leak in (
            "fake_super_secret_123456",
            "lark_secret_abcdef123",
            "t-g104abcde1234567890",
            "my secret pass with spaces",
            "SuperPass99",
            "MyCurlPass123",
            "abcdef1234567890",
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            "github_pat_1234567890",
            "hf_1234567890",
            str(Path.home()),
        ):
            self.assertNotIn(leak, cleaned, f"Secret leaked: {leak}")
        self.assertIn("~/secret/file.txt", cleaned)

    def test_redacts_full_and_truncated_pem_private_key(self) -> None:
        full_pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQE...\n-----END RSA PRIVATE KEY-----"
        trunc_pem = "prefix\n-----BEGIN EC PRIVATE KEY-----\nMHcCAQEEIPartialTruncatedKeyData"
        c1, _ = redact_text(full_pem)
        c2, _ = redact_text(trunc_pem)
        self.assertEqual(c1, "[REDACTED_PRIVATE_KEY]")
        self.assertNotIn("MHcCAQEEI", c2)
        self.assertIn("[REDACTED_PRIVATE_KEY]", c2)

    def test_truncates_strictly_within_max_chars(self) -> None:
        cleaned, truncated = redact_text("a" * 500, max_chars=100)
        self.assertTrue(truncated)
        self.assertLessEqual(len(cleaned), 100)

    def test_redos_linear_time_and_extra_patterns_without_false_positives(self) -> None:
        # Must remain linear-time (< 100ms each) on pathological 20KB & 5000-backslash inputs
        adversarial_inputs = [
            "A" * 20000 + "SECRET=x",
            'SECRET="' + "a" * 20000,
            'SECRET="' + "\\" * 5000 + "abc",
            '{"token": "' + "x" * 10000,
        ]
        for payload in adversarial_inputs:
            t0 = time.monotonic()
            redact_text(payload, max_chars=25000)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.1, f"ReDoS regression: took {elapsed:.3f}s")

        # Basic auth, inline Cookie, URL query preserving trailing param, no false positive on hyphenated words
        sample = (
            "Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==\n"
            "Header Cookie: sid=xyz123456\n"
            "https://app.example/cb?miaoda_oapi_key=oapi_secret_987654&keep=1\n"
            "t-shirt-size-comparison-table u-turn-maneuver-controller\n"
        )
        cleaned, _ = redact_text(sample)
        self.assertNotIn("dXNlcjpwYXNzd29yZDEyMw==", cleaned)
        self.assertNotIn("sid=xyz123456", cleaned)
        self.assertNotIn("oapi_secret_987654", cleaned)
        self.assertIn("&keep=1", cleaned)
        self.assertIn("t-shirt-size-comparison-table", cleaned)
        self.assertIn("u-turn-maneuver-controller", cleaned)

    def test_redacts_long_secrets_beyond_512_chars_in_linear_time(self) -> None:
        long_quoted = "Q" * 700
        long_unquoted = "U" * 400
        raw = (
            f'api_key="{long_quoted}"\n'
            f'client_secret="{long_quoted}_truncated_no_end\n'
            f"access_token={long_unquoted} trailing\n"
        )
        t0 = time.monotonic()
        cleaned, _ = redact_text(raw, max_chars=20000)
        self.assertLess(time.monotonic() - t0, 0.1)
        self.assertNotIn(long_quoted[:32], cleaned)
        self.assertNotIn(long_unquoted[:32], cleaned)
        self.assertIn("trailing", cleaned)


class AgyStoreTests(unittest.TestCase):
    def test_validate_session_id_and_reject_traversal_and_symlinks(self) -> None:
        self.assertEqual(validate_session_id(VALID_SID), VALID_SID)
        for bad in ("/tmp/evil", "../../etc", "not-a-uuid", VALID_SID + "/../x"):
            with self.assertRaises(ValueError):
                transcript_path_for(bad)

        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            outside = Path(td) / "outside"
            brain.mkdir()
            outside.mkdir()
            (brain / VALID_SID).symlink_to(outside)
            with self.assertRaises(ValueError):
                transcript_path_for(VALID_SID, brain_dir=brain)

    def test_normalize_timestamp_and_unquoted_workspace_uri(self) -> None:
        self.assertEqual(
            normalize_timestamp("2026-12-29 07:37:04.562510891+00:00"),
            "2026-12-29T07:37:04.562Z",
        )
        self.assertEqual(
            parse_workspace_uris('["file:///tmp/my%20repo/AI%2B%E6%95%99%E8%82%B2"]'),
            "/tmp/my repo/AI+教育",
        )
        self.assertEqual(
            extract_user_text("<USER_REQUEST>\n跑单测\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x"),
            "跑单测",
        )

    def test_cross_chunk_tool_outputs_empty_first_output_and_truncation_reset(self) -> None:
        line0 = json.dumps(
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-29T07:00:01Z",
                "content": "执行两个工具。",
                "tool_calls": [
                    {"name": "run_command", "args": {"toolSummary": "Tool A"}},
                    {"name": "run_command", "args": {"toolSummary": "Tool B"}},
                ],
            }
        )
        # Tool A outputs empty string, Tool B errors in a later incremental chunk
        line1 = json.dumps(
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-29T07:00:02Z",
                "content": "",
            }
        )
        line2 = json.dumps(
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "ERROR",
                "created_at": "2026-12-29T07:00:03Z",
                "content": "boom error from B",
            }
        )

        with tempfile.TemporaryDirectory() as td:
            brain = Path(td)
            tpath = brain / VALID_SID / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True)
            # Write line0 + partial half-written line1 without newline
            tpath.write_text(line0 + "\n" + line1[:20], encoding="utf-8")

            msgs1, st1, max1 = read_recent_messages(VALID_SID, limit=10, brain_dir=brain)
            self.assertEqual(len(msgs1), 1)
            self.assertEqual(max1, 0)
            # Offset must align strictly to end of line0, not swallow partial line1
            self.assertEqual(st1.offset, len((line0 + "\n").encode("utf-8")))

            # Complete line1 + line2
            with tpath.open("ab") as f:
                f.write((line1[20:] + "\n" + line2 + "\n").encode("utf-8"))

            msgs2, st2, max2 = read_incremental_messages(VALID_SID, st1, brain_dir=brain)
            self.assertEqual(max2, 2)
            self.assertEqual(len(msgs2), 1)
            # Tool A must NOT get Tool B's error; Tool B gets error + outputPreview
            self.assertEqual(msgs2[0]["tools"][0]["status"], "done")
            self.assertNotIn("outputPreview", msgs2[0]["tools"][0])
            self.assertEqual(msgs2[0]["tools"][1]["status"], "error")
            self.assertIn("boom error from B", msgs2[0]["tools"][1]["outputPreview"])

            # Simulate file compaction/truncation smaller than previous offset
            compacted_line = json.dumps(
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-29T07:05:00Z",
                    "content": "<USER_REQUEST>\n压缩后的新消息\n</USER_REQUEST>",
                }
            )
            tpath.write_text(compacted_line + "\n", encoding="utf-8")
            msgs3, st3, max3 = read_incremental_messages(VALID_SID, st2, brain_dir=brain)
            self.assertEqual(len(msgs3), 1)
            self.assertEqual(msgs3[0]["contentMd"], "压缩后的新消息")
            self.assertEqual(max3, 0)
            self.assertEqual(st3.offset, len((compacted_line + "\n").encode("utf-8")))

    def test_get_session_summary_filters_subagents(self) -> None:
        from providers.agy.store import list_active_sessions

        sid_non_top = VALID_SID
        sid_parent = "11111111-1111-4111-8111-111111111111"
        sid_depth = "22222222-2222-4222-8222-222222222222"
        sid_spawner = "33333333-3333-4333-8333-333333333333"
        sid_parent_tbl = "44444444-4444-4444-8444-444444444444"
        sid_real = "55555555-5555-4555-8555-555555555555"

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "summaries.db"
            con = sqlite3.connect(db)
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY, title text, preview text,
                    step_count integer, last_modified_time text, workspace_uris text,
                    status text, not_fully_idle integer, has_waiting_steps integer,
                    non_top_level integer, killed integer, pinned integer,
                    parent_conversation_id text, spawner_conversation_id text,
                    nesting_depth integer
                )
                """
            )
            con.execute(
                "CREATE TABLE conversation_parents (conversation_id text PRIMARY KEY, parent_id text NOT NULL)"
            )
            con.executemany(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (sid_non_top, "", "", 1, "2026-12-29T07:05:00Z", "[]", "IDLE", 0, 0, 1, 0, 0, "", "", 0),
                    (sid_parent, "", "", 10, "2026-12-29T07:04:00Z", "[]", "IDLE", 0, 0, 0, 0, 0, sid_real, "", 0),
                    (sid_depth, "", "", 10, "2026-12-29T07:03:00Z", "[]", "IDLE", 0, 0, 0, 0, 0, "", "", 1),
                    (sid_spawner, "", "", 10, "2026-12-29T07:02:00Z", "[]", "IDLE", 0, 0, 0, 0, 0, "", sid_real, 0),
                    (sid_parent_tbl, "", "", 10, "2026-12-29T07:01:00Z", "[]", "IDLE", 0, 0, 0, 0, 0, "", "", 0),
                    (sid_real, "", "首行预览标题\n第二行", 5, "2026-12-29T07:00:00Z", "[]", "IDLE", 0, 0, 0, 0, 0, "", "", 0),
                ],
            )
            con.execute(
                "INSERT INTO conversation_parents VALUES (?, ?)",
                (sid_parent_tbl, sid_real),
            )
            con.commit()
            con.close()

            for sub_sid in (sid_non_top, sid_parent, sid_depth, sid_spawner, sid_parent_tbl):
                self.assertIsNone(get_session_summary(sub_sid, db_path=db))

            listed = list_active_sessions(limit=20, db_path=db)
            self.assertEqual([item["sessionId"] for item in listed], [sid_real])
            self.assertEqual(listed[0]["title"], "首行预览标题")

    def test_schema_version_cache_invalidation_and_opt_in_session_retention(self) -> None:
        sid_new = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        sid_opt_in = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        sid_sub_later = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        sid_killed = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "summaries.db"
            con = sqlite3.connect(db)
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY, title text, preview text,
                    step_count integer, last_modified_time text, workspace_uris text,
                    status text, not_fully_idle integer, has_waiting_steps integer,
                    non_top_level integer, killed integer, pinned integer
                )
                """
            )
            con.executemany(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (sid_new, "Newest", "", 5, "2026-12-29T10:00:00Z", "[]", "IDLE", 0, 0, 0, 0, 0),
                    (sid_sub_later, "ChildLater", "", 3, "2026-12-29T09:30:00Z", "[]", "IDLE", 0, 0, 0, 0, 0),
                    (sid_opt_in, "OptedInOld", "", 2, "2026-12-29T08:00:00Z", "[]", "IDLE", 0, 0, 0, 0, 0),
                    (sid_killed, "DeletedOld", "", 1, "2026-12-29T07:00:00Z", "[]", "IDLE", 0, 0, 0, 1, 0),
                ],
            )
            con.commit()

            # Prime schema cache before conversation_parents table exists
            before = list_active_sessions(limit=10, db_path=db)
            self.assertIn(sid_sub_later, [s["sessionId"] for s in before])

            # In-place DDL increments PRAGMA schema_version -> cache MUST invalidate immediately
            con.execute(
                "CREATE TABLE conversation_parents (conversation_id text PRIMARY KEY, parent_id text NOT NULL)"
            )
            con.execute("INSERT INTO conversation_parents VALUES (?, ?)", (sid_sub_later, sid_new))
            con.commit()
            con.close()

            after = list_active_sessions(limit=10, db_path=db)
            self.assertNotIn(sid_sub_later, [s["sessionId"] for s in after])

            # Opted-in older session is retained even with limit=1, while killed/subagent stay excluded
            retained = list_active_sessions(
                limit=1,
                db_path=db,
                extra_session_ids={sid_opt_in, sid_killed, sid_sub_later},
            )
            self.assertEqual([s["sessionId"] for s in retained], [sid_new, sid_opt_in])

    def test_parse_transcript_lines_tail_limit_exact_equivalence_and_redaction(self) -> None:
        lines: list[str] = []
        step = 0
        for turn in range(60):
            lines.append(
                json.dumps(
                    {
                        "step_index": step,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-30T00:00:00Z",
                        "content": f"<USER_REQUEST>\nturn {turn} token=ghp_1234567890abcdef1234567890\n</USER_REQUEST>",
                    }
                )
            )
            step += 1
            lines.append(
                json.dumps(
                    {
                        "step_index": step,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T00:00:01Z",
                        "content": f"reply {turn}",
                        "tool_calls": [
                            {"name": "run_command", "args": {"toolSummary": f"cmd {turn}"}},
                        ],
                    }
                )
            )
            step += 1
            lines.append(
                json.dumps(
                    {
                        "step_index": step,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-12-30T00:00:02Z",
                        "content": f"out {turn} api_key=secret_val_{turn:04d} " + ("x" * 2000),
                    }
                )
            )
            step += 1
        # Trailing system error after final assistant with tools tests last_assistant_pos preservation
        lines.append(
            json.dumps(
                {
                    "step_index": step,
                    "source": "SYSTEM",
                    "type": "ERROR_MESSAGE",
                    "status": "ERROR",
                    "created_at": "2026-12-30T00:00:03Z",
                    "content": "trailing err token=sk-1234567890abcdefghijklmno",
                }
            )
        )

        full_msgs, full_last, full_cursor, full_max = parse_transcript_lines(VALID_SID, lines)
        fast_msgs, fast_last, fast_cursor, fast_max = parse_transcript_lines(
            VALID_SID, lines, tail_limit=10
        )

        self.assertEqual(fast_msgs, full_msgs[-10:])
        self.assertEqual(fast_last, full_last)
        self.assertEqual(fast_cursor, full_cursor)
        self.assertEqual(fast_max, full_max)
        # Ensure kept messages are still strictly redacted
        dumped = json.dumps(fast_msgs, ensure_ascii=False)
        self.assertNotIn("ghp_1234567890abcdef", dumped)
        self.assertNotIn("secret_val_0059", dumped)
        self.assertNotIn("sk-1234567890abcdef", dumped)

    def test_read_pending_ask_question_extracts_unanswered_and_clears_when_answered(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td)
            tpath = brain / VALID_SID / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True)

            questions_payload = json.dumps(
                [
                    {
                        "question": "Pick one mode",
                        "options": ["Alpha", "Beta"],
                        "is_multi_select": False,
                    },
                    {
                        "question": "Pick colors",
                        "options": ["Red", "Green", "Blue"],
                        "is_multi_select": True,
                    },
                ],
                ensure_ascii=False,
            )
            planner_line = json.dumps(
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-30T01:00:00Z",
                    "content": "",
                    "tool_calls": [
                        {
                            "name": "ask_question",
                            "args": {"questions": questions_payload},
                        }
                    ],
                }
            )
            tpath.write_text(planner_line + "\n", encoding="utf-8")

            qs = read_pending_ask_question(VALID_SID, brain_dir=brain)
            self.assertIsNotNone(qs)
            assert qs is not None
            self.assertEqual(len(qs), 2)
            self.assertEqual(qs[0]["question"], "Pick one mode")
            self.assertFalse(qs[0]["is_multi_select"])
            self.assertEqual(qs[1]["options"], ["Red", "Green", "Blue"])
            self.assertTrue(qs[1]["is_multi_select"])

            # Intermediate RUNNING GENERIC step does NOT clear pending ask_question
            running_gen = json.dumps(
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "content": "",
                }
            )
            with tpath.open("a", encoding="utf-8") as f:
                f.write(running_gen + "\n")
            self.assertEqual(len(read_pending_ask_question(VALID_SID, brain_dir=brain) or []), 2)

            # Completed GENERIC tool result clears pending ask_question
            done_gen = json.dumps(
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "A1: Beta\nA2: Red, Blue",
                }
            )
            with tpath.open("a", encoding="utf-8") as f:
                f.write(done_gen + "\n")
            self.assertIsNone(read_pending_ask_question(VALID_SID, brain_dir=brain))

            # New ask_question superseded by a subsequent USER_INPUT also clears
            with tpath.open("a", encoding="utf-8") as f:
                f.write(planner_line + "\n")
                f.write(
                    json.dumps(
                        {
                            "step_index": 5,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "status": "DONE",
                            "content": "<USER_REQUEST>\nnext\n</USER_REQUEST>",
                        }
                    )
                    + "\n"
                )
            self.assertIsNone(read_pending_ask_question(VALID_SID, brain_dir=brain))

            # Sibling tool batched BEFORE ask_question: 1st GENERIC DONE must NOT hide ask_question
            batched_planner = json.dumps(
                {
                    "step_index": 6,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": "/tmp/a.py"}},
                        {"name": "ask_question", "args": {"questions": questions_payload}},
                    ],
                }
            )
            sibling_done = json.dumps(
                {
                    "step_index": 7,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "file contents",
                }
            )
            ask_done = json.dumps(
                {
                    "step_index": 8,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "A1: Alpha\nA2: Red",
                }
            )
            with tpath.open("a", encoding="utf-8") as f:
                f.write(batched_planner + "\n" + sibling_done + "\n")
            qs_batched = read_pending_ask_question(VALID_SID, brain_dir=brain)
            self.assertIsNotNone(qs_batched)
            assert qs_batched is not None
            self.assertEqual(len(qs_batched), 2)

            with tpath.open("a", encoding="utf-8") as f:
                f.write(ask_done + "\n")
            self.assertIsNone(read_pending_ask_question(VALID_SID, brain_dir=brain))


class AcpExecutorTests(unittest.TestCase):
    def _write_fake_acp(self, path: Path, body: str) -> None:
        path.write_text(body, encoding="utf-8")

    def test_multi_line_burst_large_stderr_env_isolation_and_mode_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_acp = Path(td) / "fake_acp.py"
            self._write_fake_acp(
                fake_acp,
                """
import json, os, sys

# Verify BRIDGE_API_KEY was NOT leaked into child process environment
leaked = [k for k in os.environ if k.startswith("BRIDGE_")]

# Blast >128KB to stderr to verify stderr drainer prevents 64KB pipe deadlock
sys.stderr.write("E" * 140000 + "\\n")
sys.stderr.flush()

for line in sys.stdin:
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":1}}) + "\\n")
    elif method == "session/resume":
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"sessionId":req["params"]["sessionId"]}}) + "\\n")
    elif method == "session/set_mode":
        mode_id = req["params"]["modeId"]
        if mode_id == "plan":
            sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"error":{"code":-1,"message":"denied"}}) + "\\n")
        else:
            sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{}}) + "\\n")
    elif method == "session/prompt":
        # Write TWO lines in a single flush (triggers classic select+readline starvation if unfixed!)
        burst = (
            json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"text":f"leaked={leaked}"}}}})
            + "\\n"
            + json.dumps({"jsonrpc":"2.0","id":rid,"result":{"stopReason":"end_turn"}})
            + "\\n"
        )
        sys.stdout.write(burst)
    sys.stdout.flush()
""",
            )
            drafts: list[dict] = []
            executor = AcpSessionExecutor(
                on_draft_update=lambda _sid, d: drafts.append(d) if d else None,
                on_interaction_change=lambda _sid, _i: None,
                command_argv=[sys.executable, str(fake_acp)],
            )

            # Reject unsupported mode 'auto' fail-closed
            ok_auto, err_auto = executor.run_prompt(VALID_SID, td, "hi", mode="auto")
            self.assertFalse(ok_auto)
            self.assertIn("不允许", err_auto)

            # Reject missing workspace fail-closed (never fall back to $HOME)
            ok_ws, err_ws = executor.run_prompt(VALID_SID, "/nonexistent/dir/xyz", "hi", mode="accept-edits")
            self.assertFalse(ok_ws)
            self.assertIn("工作区目录不存在", err_ws)

            # Fail-closed when session/set_mode returns JSON-RPC error
            ok_plan, err_plan = executor.run_prompt(VALID_SID, td, "hi", mode="plan")
            self.assertFalse(ok_plan)
            self.assertIn("设置执行模式", err_plan)

            # Run normal burst + 140KB stderr + verify BRIDGE_API_KEY stripped from child env
            with mock.patch.dict(os.environ, {"BRIDGE_API_KEY": "super-secret-do-not-leak"}):
                ok, reason = executor.run_prompt(VALID_SID, td, "hi", mode="accept-edits", timeout_sec=15.0)
            self.assertTrue(ok, f"Expected ok, got {reason}")
            self.assertEqual(reason, "end_turn")

    def test_permission_option_allowlist_and_cancel_race(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_acp = Path(td) / "fake_perm_acp.py"
            self._write_fake_acp(
                fake_acp,
                """
import json, sys

for line in sys.stdin:
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":1}}) + "\\n")
    elif method == "session/resume":
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"sessionId":req["params"]["sessionId"]}}) + "\\n")
    elif method == "session/set_mode":
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{}}) + "\\n")
    elif method == "session/prompt":
        # Ask permission then echo outcome back
        sys.stdout.write(json.dumps({
            "jsonrpc":"2.0","id":99,"method":"session/request_permission",
            "params":{"title":"Run rm","options":[{"optionId":"allow_once","name":"允许","kind":"allow_once"}]}
        }) + "\\n")
        sys.stdout.flush()
        resp_line = sys.stdin.readline()
        perm_resp = json.loads(resp_line)
        outcome = perm_resp.get("result", {}).get("outcome", {})
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"stopReason": outcome.get("outcome","unknown")}}) + "\\n")
    sys.stdout.flush()
""",
            )
            seen_interaction = threading.Event()
            holder: dict[str, str] = {}

            def on_inter(_sid: str, inter: dict | None) -> None:
                if inter is not None:
                    holder["req_id"] = inter["requestId"]
                    seen_interaction.set()

            executor = AcpSessionExecutor(
                on_draft_update=lambda _s, _d: None,
                on_interaction_change=on_inter,
                command_argv=[sys.executable, str(fake_acp)],
            )
            result_box: list[tuple[bool, str]] = []
            t = threading.Thread(
                target=lambda: result_box.append(
                    executor.run_prompt(VALID_SID, td, "test", mode="accept-edits", timeout_sec=15.0)
                )
            )
            t.start()
            self.assertTrue(seen_interaction.wait(timeout=5.0))

            # Reject arbitrary/forged optionId & text-only reply fail-closed
            ok_bad, _ = executor.resolve_interaction(VALID_SID, holder["req_id"], "forged_allow_always", None)
            self.assertFalse(ok_bad)
            ok_txt, _ = executor.resolve_interaction(VALID_SID, holder["req_id"], None, "just text")
            self.assertFalse(ok_txt)

            # Cancel must unblock immediately and prevent subsequent resolve from approving
            self.assertTrue(executor.cancel(VALID_SID))
            ok_after_cancel, _ = executor.resolve_interaction(VALID_SID, holder["req_id"], "allow_once", None)
            self.assertFalse(ok_after_cancel)

            t.join(timeout=10.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(result_box[0], (False, "已取消当前轮次"))

    def test_acp_crash_during_permission_wait_exits_promptly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_acp = Path(td) / "fake_crash_perm.py"
            self._write_fake_acp(
                fake_acp,
                """
import json, sys, time

for line in sys.stdin:
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":1}}) + "\\n")
    elif method == "session/resume":
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"sessionId":req["params"]["sessionId"]}}) + "\\n")
    elif method == "session/set_mode":
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":{}}) + "\\n")
    elif method == "session/prompt":
        sys.stdout.write(json.dumps({
            "jsonrpc":"2.0","id":99,"method":"session/request_permission",
            "params":{"title":"Crash while waiting","options":[{"optionId":"allow_once","name":"允许","kind":"allow_once"}]}
        }) + "\\n")
        sys.stdout.flush()
        time.sleep(0.2)
        sys.exit(17)
    sys.stdout.flush()
""",
            )
            executor = AcpSessionExecutor(
                on_draft_update=lambda _s, _d: None,
                on_interaction_change=lambda _s, _i: None,
                command_argv=[sys.executable, str(fake_acp)],
            )
            t0 = time.monotonic()
            ok, msg = executor.run_prompt(VALID_SID, td, "test", mode="accept-edits", timeout_sec=15.0)
            elapsed = time.monotonic() - t0
            self.assertFalse(ok)
            self.assertIn("提前退出", msg)
            self.assertLess(elapsed, 4.0, f"wait_interaction hung after agy acp crash ({elapsed:.2f}s)")

    def test_grandchild_holding_stdout_after_parent_exit_does_not_hang_or_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pid_file = Path(td) / "grandchild.pid"
            fake_acp = Path(td) / "fake_grandchild_acp.py"
            self._write_fake_acp(
                fake_acp,
                f"""
import json, subprocess, sys
for line in sys.stdin:
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc":"2.0","id":rid,"result":{{"protocolVersion":1}}}}) + "\\n")
    elif method == "session/resume":
        sys.stdout.write(json.dumps({{"jsonrpc":"2.0","id":rid,"result":{{"sessionId":req["params"]["sessionId"]}}}}) + "\\n")
    elif method == "session/set_mode":
        sys.stdout.write(json.dumps({{"jsonrpc":"2.0","id":rid,"result":{{}}}}) + "\\n")
    elif method == "session/prompt":
        # Spawn a grandchild that keeps stdout open for 30s, then parent responds & exits immediately
        gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        open({str(pid_file)!r}, "w").write(str(gc.pid))
        sys.stdout.write(json.dumps({{"jsonrpc":"2.0","id":rid,"result":{{"stopReason":"end_turn"}}}}) + "\\n")
        sys.stdout.flush()
        sys.exit(0)
    sys.stdout.flush()
""",
            )
            executor = AcpSessionExecutor(
                on_draft_update=lambda _s, _d: None,
                on_interaction_change=lambda _s, _i: None,
                command_argv=[sys.executable, str(fake_acp)],
            )
            t0 = time.monotonic()
            ok, reason = executor.run_prompt(VALID_SID, td, "test", mode="accept-edits", timeout_sec=15.0)
            elapsed = time.monotonic() - t0
            self.assertTrue(ok, f"Expected ok, got {reason}")
            self.assertLess(elapsed, 6.0, f"Teardown hung on grandchild pipe ({elapsed:.2f}s)")
            gc_pid = int(pid_file.read_text().strip())
            # Grandchild in the process group must be terminated (no orphan left behind)
            alive = True
            for _ in range(10):
                try:
                    os.kill(gc_pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                    break
            self.assertFalse(alive, f"Grandchild pid={gc_pid} leaked after teardown")


class ClientAndEnvTests(unittest.TestCase):
    def test_client_enforces_https_blocks_redirect_and_handles_non_json(self) -> None:
        with self.assertRaises(ValueError):
            MiaodaBridgeClient("http://example.com", "key")

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                if self.path.endswith("/sync"):
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:9999/steal")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<html>login page</html>")

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            cli = MiaodaBridgeClient(f"http://127.0.0.1:{port}", "secret", allow_insecure_loopback=True)
            with self.assertRaises(BridgeApiError) as ctx1:
                cli.sync("h1", "h1", 0)
            self.assertEqual(ctx1.exception.status, 302)

            with self.assertRaises(BridgeApiError) as ctx2:
                cli.claim_commands("h1")
            self.assertIn("non-JSON", str(ctx2.exception))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_client_url_validation_non_retry_claim_ssl_retry_size_cap_and_server_time(self) -> None:
        for bad_url in (
            "https://user:pass@example.com/app/x",
            "https://example.com/app/x?foo=1",
            "https://example.com/app/x#frag",
            "https://example.com/app/x\r\nX-Inject: 1",
        ):
            with self.assertRaises(ValueError):
                MiaodaBridgeClient(bad_url, "key")

        cli = MiaodaBridgeClient("https://example.com/app/x", "key")
        try:
            # 1) claim_commands must NEVER retry on stale socket disconnect (prevents orphaned claims)
            fake_stale = mock.MagicMock()
            fake_stale.request.return_value = None
            fake_stale.getresponse.side_effect = http.client.RemoteDisconnected("closed")
            cli._release_conn(fake_stale)
            with mock.patch.object(cli, "_new_conn") as new_conn_mock:
                with self.assertRaises(http.client.RemoteDisconnected):
                    cli.claim_commands("h1")
                new_conn_mock.assert_not_called()

            # 2) sync DOES retry once on reused socket ssl.SSLEOFError before headers
            fake_ssl_stale = mock.MagicMock()
            fake_ssl_stale.getresponse.side_effect = ssl.SSLEOFError("eof")
            fake_fresh = mock.MagicMock()
            fake_resp = mock.MagicMock()
            fake_resp.status = 200
            fake_resp.read.return_value = json.dumps(
                {
                    "ok": True,
                    "serverTime": "2026-12-29T10:00:02.000Z",
                    "notifyEnabledSessionIds": [VALID_SID],
                }
            ).encode("utf-8")
            fake_resp.getheader.return_value = "close"
            fake_resp.will_close = True
            fake_resp.isclosed.return_value = True
            fake_fresh.getresponse.return_value = fake_resp
            cli._release_conn(fake_ssl_stale)
            with mock.patch.object(cli, "_new_conn", return_value=fake_fresh):
                res = cli.sync("h1", "h1", 0)
            self.assertTrue(res["ok"])
            # sync(meta=None) must NOT send default meta that would wipe sharedServer
            sent_body = json.loads(fake_fresh.request.call_args.kwargs["body"].decode("utf-8"))
            self.assertNotIn("meta", sent_body)
            self.assertEqual(cli.last_notify_enabled_session_ids, frozenset({VALID_SID}))

            # 3) Out-of-order older serverTime must NOT overwrite newer notifyEnabledSessionIds
            cli._capture_notify_ids(
                {"serverTime": "2026-12-29T10:00:01.000Z", "notifyEnabledSessionIds": []}
            )
            self.assertEqual(cli.last_notify_enabled_session_ids, frozenset({VALID_SID}))
            cli._capture_notify_ids(
                {"serverTime": "2026-12-29T10:00:03.000Z", "notifyEnabledSessionIds": []}
            )
            self.assertEqual(cli.last_notify_enabled_session_ids, frozenset())

            # 4) Response exceeding MAX_RESPONSE_BYTES raises BridgeApiError
            oversized_conn = mock.MagicMock()
            oversized_resp = mock.MagicMock()
            oversized_resp.status = 200
            oversized_resp.read.return_value = b"x" * 1025
            oversized_conn.getresponse.return_value = oversized_resp
            with (
                mock.patch("core.client.MAX_RESPONSE_BYTES", 1024),
                mock.patch.object(cli, "_new_conn", return_value=oversized_conn),
            ):
                with self.assertRaises(BridgeApiError) as over_ctx:
                    cli.sync("h1", "h1", 0)
                self.assertIn("exceeded", str(over_ctx.exception))
        finally:
            cli.close()

    def test_load_env_file_enforces_0600_and_no_os_environ_pollution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".env"
            p.write_text('BRIDGE_API_KEY="my_key_123"\nLD_PRELOAD=/evil.so\n', encoding="utf-8")
            os.chmod(p, 0o644)
            with self.assertRaises(RuntimeError):
                load_env_file(p, strict_permissions=True)

            os.chmod(p, 0o600)
            cfg = load_env_file(p, strict_permissions=True)
            self.assertEqual(cfg.get("BRIDGE_API_KEY"), "my_key_123")
            self.assertNotIn("LD_PRELOAD", cfg)
            self.assertNotEqual(os.environ.get("BRIDGE_API_KEY"), "my_key_123")


class _StubProvider(AgentProvider):
    def __init__(self, agent_type: str = "agy", installed: bool = True) -> None:
        super().__init__()
        self.agent_type = agent_type
        self._installed = installed
        self.sessions: list[dict] = []
        self.summary_fn = None
        self.recent_fn = None
        self.inc_fn = None
        self.run_mock = mock.MagicMock(return_value=(True, "end_turn"))
        self.list_calls: list[tuple[int, set[str] | None]] = []

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            agent_type=self.agent_type,
            installed=self._installed,
            ready=self._installed,
            transport="stub",
            capabilities=AgentCapabilities(),
        )

    def list_active_sessions(self, limit: int = 15, extra_native_ids: set[str] | None = None) -> list[dict]:
        self.list_calls.append((limit, extra_native_ids))
        return list(self.sessions)

    def get_session_summary(self, native_id: str) -> dict | None:
        if self.summary_fn is not None:
            return self.summary_fn(native_id)
        key = make_session_key(self.agent_type, native_id)
        for s in self.sessions:
            if s["sessionId"] == key:
                return dict(s)
        return None

    def read_recent_messages(self, native_id: str, limit: int = 35):
        if self.recent_fn is not None:
            return self.recent_fn(native_id, limit)
        return [], CoreTailState(), -1

    def read_incremental_messages(self, native_id: str, prev_state: CoreTailState):
        if self.inc_fn is not None:
            return self.inc_fn(native_id, prev_state)
        return [], prev_state, -1

    def run_prompt(self, native_id: str, workspace: str, prompt_text: str, mode: str = "accept-edits", command_id: str = "", is_pre_cancelled=None):
        return self.run_mock(native_id, workspace, prompt_text, mode, command_id, is_pre_cancelled)

    def is_running(self, native_id: str) -> bool:
        return False

    def active_count(self) -> int:
        return 0

    def cancel(self, native_id: str) -> bool:
        return False

    def detach_all(self) -> None:
        return None


class MultiAgentRegistryAndEngineTests(unittest.TestCase):
    def test_session_key_parsing_and_centralized_redaction(self) -> None:
        self.assertEqual(parse_session_key(f"agy:{VALID_SID}"), ("agy", VALID_SID))
        self.assertEqual(parse_session_key(VALID_SID), ("agy", VALID_SID))
        self.assertEqual(parse_session_key("claude:b9028be8-8170-4bc6-bcea-3b20e3211641"), ("claude", "b9028be8-8170-4bc6-bcea-3b20e3211641"))
        self.assertEqual(parse_session_key("codex:019ffa3c-5b89-7cb1-95e6-3f9451f9d13c"), ("codex", "019ffa3c-5b89-7cb1-95e6-3f9451f9d13c"))
        self.assertEqual(parse_session_key("cursor:06eeb688-0e39-4c85-be0a-697b57e23afd"), ("cursor", "06eeb688-0e39-4c85-be0a-697b57e23afd"))
        for bad in ("unknown:123456", "claude:../../etc", "agy:ab", ""):
            with self.assertRaises(ValueError):
                parse_session_key(bad)

        # Centralized redaction strips secrets even if a provider forgets
        raw_sum = {
            "sessionId": f"claude:{VALID_SID}",
            "agentType": "claude",
            "title": f"token=ghp_1234567890abcdef1234567890 in {Path.home()}/secret",
            "workspace": f"{Path.home()}/repo/demo",
            "lastPreview": "api_key=super_secret_9999",
            "runState": "idle",
        }
        clean_sum = sanitize_session_summary(raw_sum)
        self.assertNotIn("ghp_1234567890abcdef", clean_sum["title"])
        self.assertNotIn(str(Path.home()), clean_sum["workspace"])
        self.assertNotIn("super_secret_9999", clean_sum["lastPreview"])

        raw_msg = {
            "sessionId": f"codex:{VALID_SID}",
            "stepIndex": 1,
            "role": "assistant",
            "status": "done",
            "origin": "local",
            "contentMd": "secret sk-1234567890abcdefghijklmno",
            "tools": [{"name": "bash", "summary": f"cat {Path.home()}/.env", "outputPreview": "token=t-g104abcde1234567890"}],
        }
        clean_msg = sanitize_message_payload(raw_msg)
        self.assertNotIn("sk-1234567890", clean_msg["contentMd"])
        self.assertNotIn(str(Path.home()), clean_msg["tools"][0]["summary"])
        self.assertNotIn("t-g104abcde1234567890", clean_msg["tools"][0]["outputPreview"])

    def test_registry_aggregation_priority_sort_and_agent_filter(self) -> None:
        p_agy = _StubProvider("agy")
        p_claude = _StubProvider("claude")
        p_codex = _StubProvider("codex")
        p_agy.sessions = [{
            "sessionId": f"agy:{VALID_SID}", "agentType": "agy", "title": "AgyIdle",
            "workspace": "/tmp", "runState": "idle", "isPinned": False, "stepCount": 5,
            "lastPreview": "done", "sourceUpdatedAt": "2026-12-30T10:00:00Z",
        }]
        p_claude.sessions = [{
            "sessionId": "claude:11111111-1111-4111-8111-111111111111", "agentType": "claude",
            "title": "ClaudeWaiting", "workspace": "/tmp", "runState": "waiting", "isPinned": False,
            "stepCount": 2, "lastPreview": "ask", "sourceUpdatedAt": "2026-12-30T09:00:00Z",
        }]
        p_codex.sessions = [{
            "sessionId": "codex:22222222-2222-4222-8222-222222222222", "agentType": "codex",
            "title": "CodexRunning", "workspace": "/tmp", "runState": "running", "isPinned": False,
            "stepCount": 4, "lastPreview": "run", "sourceUpdatedAt": "2026-12-30T09:30:00Z",
        }]
        reg = ProviderRegistry([p_agy, p_claude, p_codex])
        listed = reg.list_active_sessions(limit=10)
        self.assertEqual([s["agentType"] for s in listed], ["claude", "codex", "agy"])

        # Filter to only agy,codex
        reg_filtered = ProviderRegistry([p_agy, p_claude, p_codex], enabled_filter=parse_enabled_agents("agy,codex"))
        self.assertEqual(sorted(reg_filtered.provider_types), ["agy", "codex"])
        ok, err = reg_filtered.run_prompt("claude:11111111-1111-4111-8111-111111111111", "/tmp", "hi")
        self.assertFalse(ok)
        self.assertIn("claude", err)

        # Hard <= 50 cloud DTO cap even when limit=50 + extra opted-in sessions exist
        p_many = _StubProvider("agy")
        p_many.sessions = [
            {
                "sessionId": f"agy:{i:08d}-1111-4111-8111-111111111111",
                "agentType": "agy",
                "title": f"S{i}",
                "workspace": "/tmp",
                "runState": "idle",
                "isPinned": False,
                "stepCount": 1,
                "lastPreview": "ok",
                "sourceUpdatedAt": f"2026-12-30T10:{i // 60:02d}:{i % 60:02d}Z",
            }
            for i in range(60)
        ]
        extras = {f"agy:{i:08d}-1111-4111-8111-111111111111" for i in range(5)}
        reg_many = ProviderRegistry([p_many])
        capped = reg_many.list_active_sessions(limit=50, extra_session_keys=extras)
        self.assertEqual(len(capped), 50)
        capped_ids = {s["sessionId"] for s in capped}
        self.assertTrue(extras.issubset(capped_ids))

    def test_agy_provider_read_recent_and_incremental_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td)
            tpath = brain / VALID_SID / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True)
            line0 = json.dumps(
                {
                    "step_index": 0,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-30T10:00:01Z",
                    "content": "running tool",
                    "tool_calls": [{"name": "run_command", "args": {"toolSummary": "ls"}}],
                }
            )
            line1 = json.dumps(
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-30T10:00:02Z",
                    "content": "ok output",
                }
            )
            tpath.write_text(line0 + "\n", encoding="utf-8")
            prov = AgyProvider(agy_bin="/bin/true", db_path=Path(td) / "none.db", brain_dir=brain)
            msgs1, st1, max1 = prov.read_recent_messages(VALID_SID, limit=10)
            self.assertEqual(len(msgs1), 1)
            self.assertEqual(msgs1[0]["sessionId"], f"agy:{VALID_SID}")
            self.assertEqual(max1, 0)
            self.assertIsNotNone(st1.last_assistant)

            with tpath.open("a", encoding="utf-8") as f:
                f.write(line1 + "\n")
            msgs2, st2, max2 = prov.read_incremental_messages(VALID_SID, st1)
            self.assertEqual(max2, 1)
            self.assertEqual(msgs2[0]["tools"][0]["status"], "done")
            self.assertIn("ok output", msgs2[0]["tools"][0]["outputPreview"])
            self.assertGreater(st2.offset, st1.offset)

    def test_daemon_offset_not_committed_on_failure_and_idle_diff_and_cold_start(self) -> None:
        sync_calls: list[dict] = []
        class FakeClient:
            def __init__(self) -> None:
                self.api_base = "https://fake.example"
                self.fail_batches = True
                self.last_notify_enabled_session_ids: frozenset[str] | None = None

            def sync(self, **kwargs: object) -> dict:
                sync_calls.append(kwargs)
                self.last_notify_enabled_session_ids = frozenset({f"agy:{VALID_SID}"})
                return {"ok": True}

            def sync_messages_batched(self, **kwargs: object) -> int:
                if self.fail_batches:
                    raise BridgeApiError(413, "too large")
                return len(kwargs.get("messages") or [])

            def ack_command(self, *args: object) -> dict:
                return {"ok": True}

            def close(self) -> None:
                return None

        stub = _StubProvider("agy")
        stub.sessions = [{
            "sessionId": f"agy:{VALID_SID}", "agentType": "agy", "title": "Main",
            "workspace": "/tmp", "_localWorkspace": "/tmp", "runState": "idle",
            "isPinned": False, "stepCount": 4, "lastPreview": "done",
            "sourceUpdatedAt": "2026-12-30T10:00:00Z",
        }]
        fake_msg = {
            "sessionId": f"agy:{VALID_SID}", "stepIndex": 1, "role": "assistant",
            "status": "done", "origin": "local", "contentMd": "hi", "tools": [],
            "truncated": False, "sourceCreatedAt": "2026-12-30T10:00:00Z",
        }
        stub.recent_fn = lambda _nid, _lim: ([fake_msg], CoreTailState(inode=123, offset=500), 1)
        cli = FakeClient()
        monitor = SessionAttentionMonitor(host_name="h1", enable_desktop=False, async_dispatch=False)
        daemon = SessionBridgeDaemon(cli, "host-1", "host-1", notifier=monitor, registry=ProviderRegistry([stub]))  # type: ignore[arg-type]
        try:
            sk = f"agy:{VALID_SID}"
            daemon._mark_watched(sk)
            # Tick 1 (cold start before allowlist hydration): replace_sessions=False, and 413 keeps tail uncommitted
            daemon._sync_once()
            self.assertFalse(sync_calls[0].get("replace_sessions"))
            self.assertNotIn(sk, daemon._tail_states)
            self.assertIn("agents", sync_calls[0]["meta"])

            # Tick 2 (hydrated + batch succeeds): replace_sessions=True + tail commits
            cli.fail_batches = False
            daemon._sync_once()
            self.assertTrue(sync_calls[1].get("replace_sessions"))
            self.assertEqual(daemon._tail_states[sk].offset, 500)

            # Tick 3 (unchanged idle): heartbeat-only (no sessions key!)
            stub.inc_fn = lambda _nid, st: ([], st, -1)
            prev_len = len(sync_calls)
            daemon._sync_once()
            self.assertNotIn("sessions", sync_calls[prev_len])
        finally:
            daemon._short_pool.shutdown(wait=True)
            daemon._prompt_pool.shutdown(wait=True)

    def test_daemon_cancel_409_and_detached_on_shutdown(self) -> None:
        acks: list[tuple] = []
        class FakeClient:
            api_base = "https://fake.example"
            ack_hook = None
            def sync(self, **kwargs: object) -> dict:
                return {"ok": True}
            def ack_command(self, host_id: str, cid: str, status: str, err: str = "") -> dict:
                acks.append((cid, status, err))
                if self.ack_hook is not None:
                    self.ack_hook(cid, status)
                return {"ok": True}
            def close(self) -> None:
                return None

        stub = _StubProvider("agy")
        sk = f"agy:{VALID_SID}"
        idle_summary = {
            "sessionId": sk, "agentType": "agy", "title": "Idle", "workspace": "/tmp",
            "_localWorkspace": "/tmp", "runState": "idle", "stepCount": 1,
            "sourceUpdatedAt": "2026-12-30T10:00:00Z",
        }
        stub.summary_fn = lambda _nid: dict(idle_summary)
        cli = FakeClient()
        daemon = SessionBridgeDaemon(cli, "host-1", "host-1", registry=ProviderRegistry([stub]))  # type: ignore[arg-type]
        try:
            # 409 conflict on ack("running") aborts before run_prompt
            def raise_409(cid: str, st: str) -> None:
                if cid == "cmd-409" and st == "running":
                    raise BridgeApiError(409, "expired")
            cli.ack_hook = raise_409
            daemon._exec_send_prompt({"id": "cmd-409", "sessionId": sk, "cmdType": "send_prompt", "payload": {"text": "hi", "mode": "plan"}})
            stub.run_mock.assert_not_called()

            # detached_on_shutdown acks "done"
            cli.ack_hook = None
            stub.run_mock.return_value = (True, "detached_on_shutdown")
            daemon._exec_send_prompt({"id": "cmd-det", "sessionId": sk, "cmdType": "send_prompt", "payload": {"text": "hi", "mode": "plan"}})
            self.assertTrue(any(cid == "cmd-det" and st == "done" for cid, st, _ in acks))
        finally:
            daemon._short_pool.shutdown(wait=True)
            daemon._prompt_pool.shutdown(wait=True)


class SharedServerExecutorTests(unittest.TestCase):
    def test_parse_tui_interaction_numbered_question_and_unnumbered_permission(self) -> None:
        q_screen = (
            b"\x1b[32m? Proceed with test?\x1b[0m\r\n"
            b"Question\r\n"
            b"\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\r\n"
            b"Question 1/1: Proceed with token=supersecret123456?\r\n"
            b"> 1. Yes\r\n"
            b"  2. No\r\n"
            b"  3. Write-in...\r\n"
            b"  \xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Select \xc2\xb7 esc Skip\r\n"
        )
        parsed = parse_tui_interaction(q_screen, VALID_SID)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.interaction["kind"], "question")
        self.assertNotIn("supersecret123456", parsed.interaction["title"])
        self.assertEqual(parsed.selected_index, 0)
        self.assertEqual(parsed.writein_index, 2)
        self.assertEqual(parsed.option_indices, {"idx:0": 0, "idx:1": 1})
        self.assertEqual(len(parsed.interaction["options"]), 3)

        p_screen = (
            b"Allow command execution?\r\n"
            b"> Yes, allow once\r\n"
            b"  No, reject\r\n"
            b"  \xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Confirm\r\n"
        )
        parsed2 = parse_tui_interaction(p_screen, VALID_SID, step_count=1)
        self.assertIsNotNone(parsed2)
        assert parsed2 is not None
        self.assertEqual(parsed2.interaction["kind"], "permission")
        self.assertIsNone(parsed2.writein_index)
        self.assertEqual(parsed2.option_indices, {"idx:0": 0, "idx:1": 1})
        self.assertEqual(parsed2.interaction["options"][1]["kind"], "reject")

        # Same prompt at a later step_count must produce a distinct requestId
        parsed2_next = parse_tui_interaction(p_screen, VALID_SID, step_count=2)
        assert parsed2_next is not None
        self.assertNotEqual(parsed2.request_id, parsed2_next.request_id)

        # Multi-line indented descriptions under numbered options MUST NOT shift indices!
        multiline_perm = (
            b"Allow shell command?\r\n"
            b"  rm -rf ./build\r\n"
            b"> 1. Allow once\r\n"
            b"     Execute this command once\r\n"
            b"  2. Allow always\r\n"
            b"     Always allow similar commands\r\n"
            b"  3. Reject\r\n"
            b"     Cancel without running\r\n"
            b"  \xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Confirm\r\n"
        )
        parsed3 = parse_tui_interaction(multiline_perm, VALID_SID, step_count=3)
        self.assertIsNotNone(parsed3)
        assert parsed3 is not None
        self.assertEqual(parsed3.option_indices, {"idx:0": 0, "idx:1": 1, "idx:2": 2})
        self.assertEqual(
            [o["label"] for o in parsed3.interaction["options"]],
            ["Allow once", "Allow always", "Reject", "跳过 / 拒绝 (Esc)"],
        )

        # >9 options must fail closed (return None) to stay within DTO @ArrayMaxSize(10)
        too_many = "\r\n".join(
            ["> 1. Opt1"] + [f"  {i}. Opt{i}" for i in range(2, 12)] + ["  ↑/↓ Navigate · enter Select"]
        ).encode("utf-8")
        self.assertIsNone(parse_tui_interaction(too_many, VALID_SID, step_count=4))

        # Spoofed menu buried in scrollback above >=8 non-empty lines must be ignored
        spoofed = (
            b"Allow fake?\r\n"
            b"> 1. Allow always\r\n"
            b"  2. Reject\r\n"
            b"  \xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Confirm\r\n"
            + b"".join(f"normal output line {i}\r\n".encode("utf-8") for i in range(10))
        )
        self.assertIsNone(parse_tui_interaction(spoofed, VALID_SID, step_count=5))

    def test_sanitize_pty_text_strips_control_and_escape_chars(self) -> None:
        self.assertEqual(sanitize_pty_text("ok\x1b[31m\x9b2J\x03\r\nnext\x00"), "ok [31m 2J   next")

    def test_agy_provider_routing_and_legacy_lock_conflict(self) -> None:
        provider = AgyProvider(agy_bin="/bin/true")
        provider.shared_executor.run_prompt = mock.MagicMock(return_value=(True, "shared_ok"))  # type: ignore[method-assign]
        provider.acp_executor.run_prompt = mock.MagicMock(return_value=(True, "acp_ok"))  # type: ignore[method-assign]

        with (
            mock.patch("providers.agy.provider.get_shared_server_pid", return_value=1859255),
            mock.patch("providers.agy.provider.get_session_lock_holder_pid", return_value=3247616),
        ):
            ok, msg = provider.run_prompt(VALID_SID, "/tmp", "hi", "plan")
            self.assertFalse(ok)
            self.assertIn("PID 3247616", msg)
            provider.shared_executor.run_prompt.assert_not_called()
            provider.acp_executor.run_prompt.assert_not_called()

        with (
            mock.patch("providers.agy.provider.get_shared_server_pid", return_value=1859255),
            mock.patch("providers.agy.provider.get_session_lock_holder_pid", return_value=1859255),
        ):
            ok, msg = provider.run_prompt(VALID_SID, "/tmp", "hi", "plan")
            self.assertTrue(ok)
            self.assertEqual(msg, "shared_ok")
            provider.shared_executor.run_prompt.assert_called_once()
            provider.acp_executor.run_prompt.assert_not_called()

        with (
            mock.patch("providers.agy.provider.get_shared_server_pid", return_value=None),
            mock.patch("providers.agy.provider.get_session_lock_holder_pid", return_value=None),
        ):
            ok, msg = provider.run_prompt(VALID_SID, "/tmp", "hi", "plan")
            self.assertTrue(ok)
            self.assertEqual(msg, "acp_ok")
            provider.acp_executor.run_prompt.assert_called_once()

    def test_shared_server_executor_trust_fail_closed_and_interaction_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db = td_path / "summaries.db"
            con = sqlite3.connect(db)
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY, status text,
                    not_fully_idle integer, has_waiting_steps integer,
                    step_count integer, last_modified_time text
                )
                """
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?)",
                (VALID_SID, "CASCADE_RUN_STATUS_IDLE", 0, 0, 2, "2026-12-29T09:00:00Z"),
            )
            con.commit()
            con.close()

            fake_trust = td_path / "fake_trust.sh"
            fake_trust.write_text(
                "#!/usr/bin/env bash\n"
                "echo 'Do you trust the contents of this project?'\n"
                "sleep 10\n",
                encoding="utf-8",
            )
            fake_trust.chmod(0o755)
            exec_trust = SharedServerExecutor(agy_bin=str(fake_trust), db_path=db, startup_timeout_sec=5.0)
            # Pre-cancelled BEFORE Popen must abort without spawning child
            ok_pre, msg_pre = exec_trust.run_prompt(
                VALID_SID, str(td_path), "hi", "plan", is_pre_cancelled=lambda: True
            )
            self.assertFalse(ok_pre)
            self.assertIn("取消", msg_pre)

            ok, msg = exec_trust.run_prompt(VALID_SID, str(td_path), "hi", "plan")
            self.assertFalse(ok)
            self.assertIn("信任目录", msg)

            key_log = td_path / "keys.bin"
            fake_agy = td_path / "fake_agy.py"
            fake_agy.write_text(
                f"""#!/usr/bin/env python3
import os, sqlite3, sys, time, tty
tty.setraw(0)
db = {str(db)!r}
sid = {VALID_SID!r}
key_log = {str(key_log)!r}
con = sqlite3.connect(db)
con.execute("UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_RUNNING', not_fully_idle=1, has_waiting_steps=1, step_count=3 WHERE conversation_id=?", (sid,))
con.commit()
con.close()
sys.stdout.write("? Proceed?\\r\\nQuestion 1/1: Proceed?\\r\\n> 1. Yes\\r\\n  2. No\\r\\n  \u2191/\u2193 Navigate \u00b7 enter Select\\r\\n")
sys.stdout.flush()
data = os.read(0, 64)
open(key_log, "wb").write(data)
con = sqlite3.connect(db)
con.execute("UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_IDLE', not_fully_idle=0, has_waiting_steps=0, step_count=4 WHERE conversation_id=?", (sid,))
con.commit()
con.close()
time.sleep(5)
""",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            seen_interactions: list[dict | None] = []
            exec_live = SharedServerExecutor(
                agy_bin=str(fake_agy),
                db_path=db,
                startup_timeout_sec=5.0,
                turn_timeout_sec=10.0,
            )

            def on_inter(sid: str, payload: dict | None) -> None:
                seen_interactions.append(payload)
                if payload is not None:
                    threading.Thread(
                        target=lambda: exec_live.resolve_interaction(sid, payload["requestId"], "idx:1"),
                        daemon=True,
                    ).start()

            ok2, info2 = exec_live.run_prompt(
                VALID_SID,
                str(td_path),
                "run test",
                "accept-edits",
                on_interaction_change=on_inter,
            )
            self.assertTrue(ok2, f"Expected ok, got {info2}")
            self.assertEqual(info2, "end_turn")
            self.assertTrue(any(item is not None and item["kind"] == "question" for item in seen_interactions))
            self.assertEqual(key_log.read_bytes(), b"\x1b[B\r")

    def test_fast_server_pid_from_json_and_comm_filtered_lock_scan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc_root = root / "proc"
            my_pid = os.getpid()
            # Simulate fake /proc/<my_pid>/comm = "agy" (alive PID = current process)
            (proc_root / str(my_pid)).mkdir(parents=True)
            (proc_root / str(my_pid) / "comm").write_text("agy\n", encoding="utf-8")

            server_json = root / "cli-server.json"
            server_json.write_text(
                json.dumps({"pid": my_pid, "csrfToken": "secret_csrf_never_logged", "mode": "daemon"}),
                encoding="utf-8",
            )
            with mock.patch("providers.agy.shared_server.subprocess.run") as sp_mock:
                got = get_shared_server_pid(server_json=server_json, proc_root=proc_root)
                self.assertEqual(got, my_pid)
                sp_mock.assert_not_called()

            # Non-agy comm on same PID must be rejected (PID reuse guard)
            (proc_root / str(my_pid) / "comm").write_text("python3\n", encoding="utf-8")
            (proc_root / str(my_pid) / "cmdline").write_bytes(b"/usr/bin/python3\x00app.py\x00")
            with mock.patch("providers.agy.shared_server.shutil.which", return_value=None):
                self.assertIsNone(get_shared_server_pid(server_json=server_json, proc_root=proc_root))

            # Cmdline verification: accept `agy remote-control serve`, reject interactive `agy -r <sid>`
            (proc_root / str(my_pid) / "comm").write_text("agy\n", encoding="utf-8")
            (proc_root / str(my_pid) / "cmdline").write_bytes(
                b"/usr/local/bin/agy\x00remote-control\x00serve\x00"
            )
            self.assertTrue(_pid_is_live_agy(my_pid, proc_root=proc_root))
            (proc_root / str(my_pid) / "cmdline").write_bytes(
                b"/usr/local/bin/agy\x00-r\x00500e8a09-269d-4da8-8f2a-f1561bf1eaf5\x00"
            )
            self.assertFalse(_pid_is_live_agy(my_pid, proc_root=proc_root))
            # Bare zero-arg standalone `agy` must also be rejected as shared server
            (proc_root / str(my_pid) / "cmdline").write_bytes(b"/usr/local/bin/agy\x00")
            self.assertFalse(_pid_is_live_agy(my_pid, proc_root=proc_root))

            # Comm-filtered lock scan skips non-agy PID and matches agy PID
            presence = root / "presence"
            presence.mkdir()
            # Missing lock file fast-paths to None
            self.assertIsNone(get_session_lock_holder_pid(VALID_SID, presence_dir=presence, proc_root=proc_root))

            # Symlinked lock file is rejected fail-closed
            target_file = root / "target.lock"
            target_file.write_text("", encoding="utf-8")
            sym_lock = presence / f"{VALID_SID}.lock"
            sym_lock.symlink_to(target_file)
            self.assertIsNone(get_session_lock_holder_pid(VALID_SID, presence_dir=presence, proc_root=proc_root))
            sym_lock.unlink()

            lock_file = presence / f"{VALID_SID}.lock"
            lock_file.write_text("", encoding="utf-8")

            # Fake PID 999991 (python3, holds lock link -> must be skipped by comm filter)
            p_other = proc_root / "999991"
            (p_other / "fd").mkdir(parents=True)
            (p_other / "comm").write_text("python3\n", encoding="utf-8")
            (p_other / "fd" / "3").symlink_to(lock_file.resolve())

            self.assertIsNone(get_session_lock_holder_pid(VALID_SID, presence_dir=presence, proc_root=proc_root))

            # Fake PID 999992 (agy, holds lock link -> must be returned)
            p_agy = proc_root / "999992"
            (p_agy / "fd").mkdir(parents=True)
            (p_agy / "comm").write_text("agy\n", encoding="utf-8")
            (p_agy / "fd" / "7").symlink_to(lock_file.resolve())

            self.assertEqual(
                get_session_lock_holder_pid(VALID_SID, presence_dir=presence, proc_root=proc_root),
                999992,
            )

    def test_detach_after_submit_reattach_on_waiting_and_graceful_detach_all(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db = td_path / "summaries.db"
            con = sqlite3.connect(db)
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY, status text,
                    not_fully_idle integer, has_waiting_steps integer,
                    step_count integer, last_modified_time text
                )
                """
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?)",
                (VALID_SID, "CASCADE_RUN_STATUS_IDLE", 0, 0, 2, "2026-12-29T09:00:00Z"),
            )
            con.commit()
            con.close()

            calls_log = td_path / "calls.jsonl"
            key_log = td_path / "reattach_keys.bin"
            fake_agy = td_path / "fake_detach_agy.py"
            fake_agy.write_text(
                f"""#!/usr/bin/env python3
import json, os, sqlite3, sys, time, tty
tty.setraw(0)
db = {str(db)!r}
sid = {VALID_SID!r}
calls_log = {str(calls_log)!r}
key_log = {str(key_log)!r}
is_submit = any(a.startswith("--prompt-interactive=") for a in sys.argv[1:])
with open(calls_log, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"pid": os.getpid(), "is_submit": is_submit}}) + "\\n")
if is_submit:
    con = sqlite3.connect(db)
    con.execute("UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_RUNNING', not_fully_idle=1, has_waiting_steps=0, step_count=3 WHERE conversation_id=?", (sid,))
    con.commit()
    con.close()
    time.sleep(30)
else:
    # On-demand re-attach for waiting step
    sys.stdout.write("? Approve?\\r\\n> 1. Yes\\r\\n  2. No\\r\\n  \u2191/\u2193 Navigate \u00b7 enter Select\\r\\n")
    sys.stdout.flush()
    data = os.read(0, 64)
    open(key_log, "wb").write(data)
    con = sqlite3.connect(db)
    con.execute("UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_IDLE', not_fully_idle=0, has_waiting_steps=0, step_count=5 WHERE conversation_id=?", (sid,))
    con.commit()
    con.close()
    time.sleep(10)
""",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            executor = SharedServerExecutor(
                agy_bin=str(fake_agy),
                db_path=db,
                startup_timeout_sec=5.0,
                turn_timeout_sec=15.0,
                detach_after_submit=True,
            )

            # Background server simulation: wait until submit PTY is terminated, then flip has_waiting_steps=1!
            def flip_waiting_after_detach() -> None:
                deadline = time.monotonic() + 8.0
                submit_pid = None
                while time.monotonic() < deadline:
                    if calls_log.exists():
                        lines = calls_log.read_text(encoding="utf-8").splitlines()
                        if lines:
                            submit_pid = json.loads(lines[0])["pid"]
                            break
                    time.sleep(0.05)
                if submit_pid is None:
                    return
                # Confirm executor detached & killed the submit PTY
                while time.monotonic() < deadline:
                    try:
                        os.kill(submit_pid, 0)
                        time.sleep(0.05)
                    except ProcessLookupError:
                        break
                con2 = sqlite3.connect(db)
                con2.execute(
                    "UPDATE conversation_summaries SET has_waiting_steps=1, step_count=4 WHERE conversation_id=?",
                    (VALID_SID,),
                )
                con2.commit()
                con2.close()

            bg = threading.Thread(target=flip_waiting_after_detach, daemon=True)
            bg.start()

            def on_inter(sid: str, payload: dict | None) -> None:
                if payload is not None:
                    threading.Thread(
                        target=lambda: executor.resolve_interaction(sid, payload["requestId"], "idx:0"),
                        daemon=True,
                    ).start()

            ok, info = executor.run_prompt(
                VALID_SID, str(td_path), "do task", "accept-edits", on_interaction_change=on_inter
            )
            bg.join(timeout=5.0)
            self.assertTrue(ok, f"Expected ok, got {info}")
            self.assertEqual(info, "end_turn")
            calls = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 2, f"Expected 1 submit + 1 re-attach PTY, got {calls}")
            self.assertTrue(calls[0]["is_submit"])
            self.assertFalse(calls[1]["is_submit"])
            self.assertEqual(key_log.read_bytes(), b"\r")

            # Verify detach_all() exits cleanly WITHOUT sending Esc (\x1b)
            esc_log = td_path / "esc_check.bin"
            fake_detach_only = td_path / "fake_detach_only.py"
            fake_detach_only.write_text(
                f"""#!/usr/bin/env python3
import os, select, sqlite3, sys, time, tty
tty.setraw(0)
db = {str(db)!r}
sid = {VALID_SID!r}
con = sqlite3.connect(db)
con.execute("UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_RUNNING', not_fully_idle=1, has_waiting_steps=1, step_count=6 WHERE conversation_id=?", (sid,))
con.commit()
con.close()
t0 = time.monotonic()
got = b""
while time.monotonic() - t0 < 5:
    r, _, _ = select.select([0], [], [], 0.1)
    if r:
        got += os.read(0, 64)
        open({str(esc_log)!r}, "wb").write(got)
""",
                encoding="utf-8",
            )
            fake_detach_only.chmod(0o755)
            exec_det = SharedServerExecutor(
                agy_bin=str(fake_detach_only), db_path=db, startup_timeout_sec=5.0, turn_timeout_sec=10.0
            )
            box: list[tuple[bool, str]] = []
            t_det = threading.Thread(
                target=lambda: box.append(exec_det.run_prompt(VALID_SID, str(td_path), "x", "plan"))
            )
            t_det.start()
            # Poll DB deterministically until child marks step_count=6, then wait past one DB poll
            wait_end = time.monotonic() + 5.0
            while time.monotonic() < wait_end:
                con_chk = sqlite3.connect(db)
                cur_step = con_chk.execute(
                    "SELECT step_count FROM conversation_summaries WHERE conversation_id=?",
                    (VALID_SID,),
                ).fetchone()[0]
                con_chk.close()
                if cur_step == 6:
                    break
                time.sleep(0.05)
            time.sleep(0.45)
            exec_det.detach_all()
            t_det.join(timeout=6.0)
            self.assertFalse(t_det.is_alive())
            self.assertEqual(box[0], (True, "detached_on_shutdown"))
            self.assertFalse(esc_log.exists(), "detach_all must NEVER send Escape to running turn!")

            # Verify detach_all() after explicit cancel() returns cancelled (never detached_on_shutdown)
            box2: list[tuple[bool, str]] = []
            t_det2 = threading.Thread(
                target=lambda: box2.append(exec_det.run_prompt(VALID_SID, str(td_path), "x2", "plan"))
            )
            t_det2.start()
            wait_end2 = time.monotonic() + 5.0
            while time.monotonic() < wait_end2 and not exec_det.is_running(VALID_SID):
                time.sleep(0.02)
            time.sleep(0.45)
            exec_det.cancel(VALID_SID)
            exec_det.detach_all()
            t_det2.join(timeout=6.0)
            self.assertFalse(t_det2.is_alive())
            self.assertEqual(box2[0], (False, "已取消当前轮次"))

    def test_transient_db_read_error_preserves_waiting_interaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_agy = td_path / "fake_db_err.py"
            fake_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import sys, time\n"
                "sys.stdout.write('? Allow?\\r\\n> 1. Yes\\r\\n  2. No\\r\\n  \u2191/\u2193 Navigate \u00b7 enter Select\\r\\n')\n"
                "sys.stdout.flush()\n"
                "time.sleep(5)\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            waiting_row = {
                "status": "RUNNING",
                "not_fully_idle": True,
                "has_waiting_steps": True,
                "step_count": 3,
                "last_modified_time": "2026-12-29T10:00:01Z",
            }
            idle_row = {
                "status": "IDLE",
                "not_fully_idle": False,
                "has_waiting_steps": False,
                "step_count": 4,
                "last_modified_time": "2026-12-29T10:00:02Z",
            }
            calls = {"n": 0}
            seen: list[dict | None] = []

            def fake_db_state(_sid: str, db_path: Path = Path("/nonexistent")) -> object:
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"status": "IDLE", "not_fully_idle": False, "has_waiting_steps": False, "step_count": 2, "last_modified_time": "2026-12-29T10:00:00Z"}
                if calls["n"] <= 3:
                    return waiting_row
                if calls["n"] == 4:
                    return _DB_READ_ERROR
                return idle_row

            exec_err = SharedServerExecutor(
                agy_bin=str(fake_agy),
                db_path=td_path / "dummy.db",
                startup_timeout_sec=5.0,
                turn_timeout_sec=10.0,
                detach_after_submit=False,
            )
            with mock.patch("providers.agy.shared_server._read_session_db_state", side_effect=fake_db_state):
                ok, info = exec_err.run_prompt(
                    VALID_SID,
                    str(td_path),
                    "test",
                    "plan",
                    on_interaction_change=lambda _s, inter: seen.append(inter),
                )
            self.assertTrue(ok, f"Expected ok, got {info}")
            # Interaction appeared once and was NOT prematurely cleared by the transient _DB_READ_ERROR
            non_null = [x for x in seen if x is not None]
            self.assertEqual(len(non_null), 1)

    def test_pre_keystroke_reverify_fails_closed_when_pty_becomes_unparseable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            key_log = td_path / "keys_should_not_exist.bin"
            fake_agy = td_path / "fake_unparseable.py"
            fake_agy.write_text(
                f"""#!/usr/bin/env python3
import os, select, sys, time, tty
tty.setraw(0)
sys.stdout.write("? Allow?\\r\\n> 1. Yes\\r\\n  2. No\\r\\n  \u2191/\u2193 Navigate \u00b7 enter Select\\r\\n")
sys.stdout.flush()
time.sleep(0.55)
# Mutate screen into unparseable scrollback right before mobile reply is written
sys.stdout.write("\\r\\n".join(f"noise line {{i}}" for i in range(12)) + "\\r\\n")
sys.stdout.flush()
t0 = time.monotonic()
while time.monotonic() - t0 < 2.0:
    r, _, _ = select.select([0], [], [], 0.1)
    if r:
        open({str(key_log)!r}, "wb").write(os.read(0, 64))
""",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            waiting_row = {
                "status": "RUNNING",
                "not_fully_idle": True,
                "has_waiting_steps": True,
                "step_count": 3,
                "last_modified_time": "2026-12-29T10:00:01Z",
            }
            idle_row = {
                "status": "IDLE",
                "not_fully_idle": False,
                "has_waiting_steps": False,
                "step_count": 4,
                "last_modified_time": "2026-12-29T10:00:02Z",
            }
            start = [0.0]

            def fake_db_state(_sid: str, db_path: Path = Path("/nonexistent")) -> object:
                if start[0] == 0.0:
                    start[0] = time.monotonic()
                    return {
                        "status": "IDLE",
                        "not_fully_idle": False,
                        "has_waiting_steps": False,
                        "step_count": 2,
                        "last_modified_time": "2026-12-29T10:00:00Z",
                    }
                if time.monotonic() - start[0] < 1.6:
                    return waiting_row
                return idle_row

            exec_fc = SharedServerExecutor(
                agy_bin=str(fake_agy),
                db_path=td_path / "dummy.db",
                startup_timeout_sec=5.0,
                turn_timeout_sec=10.0,
                detach_after_submit=False,
            )

            def delayed_resolve(sid: str, inter: dict | None) -> None:
                if inter is not None and not inter["requestId"].startswith("tui-fallback-"):
                    def _worker() -> None:
                        # Wait until fake_agy mutates screen into unparseable noise, then submit Allow
                        time.sleep(0.55)
                        exec_fc.resolve_interaction(sid, inter["requestId"], "idx:0")
                    threading.Thread(target=_worker, daemon=True).start()

            with mock.patch("providers.agy.shared_server._read_session_db_state", side_effect=fake_db_state):
                ok, info = exec_fc.run_prompt(
                    VALID_SID,
                    str(td_path),
                    "test",
                    "plan",
                    on_interaction_change=delayed_resolve,
                )
            self.assertTrue(ok, f"Expected ok, got {info}")
            self.assertFalse(
                key_log.exists(),
                "Fail-closed re-verify must NOT write keystrokes after PTY prompt became unparseable!",
            )

    def test_parse_tui_interaction_multi_select_full_and_differential_redraw(self) -> None:
        ask_qs = [
            {"question": "请选择发布模式", "options": ["灰度发布（推荐）", "全量发布"], "is_multi_select": False},
            {"question": "选择要启用的检查项", "options": ["静态类型检查", "安全扫描", "端到端回归"], "is_multi_select": True},
        ]

        # 1) Full-screen numbered multi-select with pre-checked item & Write-in...
        full_multi = (
            b"Question 1/1: Pick tags\r\n"
            b"> 1. [ ] TagA\r\n"
            b"  2. [x] TagB\r\n"
            b"  3. Write-in...\r\n"
            b"  \xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 space Toggle \xc2\xb7 enter Submit \xc2\xb7 esc Skip\r\n"
        )
        p_full = parse_tui_interaction(full_multi, VALID_SID, step_count=10)
        self.assertIsNotNone(p_full)
        assert p_full is not None
        self.assertTrue(p_full.multi_select)
        self.assertEqual(p_full.checked_indices, frozenset({1}))
        self.assertEqual(p_full.selected_index, 0)
        self.assertEqual(p_full.writein_index, 2)
        self.assertEqual(p_full.option_indices, {"idx:0": 0, "idx:1": 1})
        self.assertTrue(p_full.interaction["multiSelect"])
        self.assertTrue(p_full.interaction["allowFreeText"])
        self.assertNotIn("questionProgress", p_full.interaction)

        # 2) Bubble Tea differential redraw for Question 2/2 (no leading numbers or '>' cursor)
        diff_q2 = (
            "2/2: 选择要启用的检查项\r\n"
            "[ ] 静态类型检查\r\n"
            "[ ] 安全扫描\r\n"
            "[ ] 端到端回归\r\n"
            "  4. Write-in...\r\n"
            "  ↑/↓ Navigate · ← Back · space Toggle · enter Submit All · esc Skip\r\n"
        ).encode("utf-8")
        p_diff = parse_tui_interaction(diff_q2, VALID_SID, step_count=11, ask_questions=ask_qs)
        self.assertIsNotNone(p_diff)
        assert p_diff is not None
        self.assertTrue(p_diff.multi_select)
        self.assertEqual(p_diff.question_progress, "2/2")
        self.assertEqual(p_diff.interaction["questionProgress"], "2/2")
        self.assertEqual(p_diff.interaction["title"], "选择要启用的检查项")
        self.assertEqual(p_diff.checked_indices, frozenset())
        self.assertEqual(p_diff.selected_index, 0)
        self.assertEqual(p_diff.writein_index, 3)
        self.assertEqual(
            [o["label"] for o in p_diff.interaction["options"]],
            ["静态类型检查", "安全扫描", "端到端回归", "跳过 / 拒绝 (Esc)"],
        )

        # 3) Partial numbered redraw after toggling #1 and #3 (missing #2) still extracts checked & cursor
        partial_num_diff = (
            "2/2: 选择要启用的检查项\r\n"
            "  1. [x] 静态类型检查\r\n"
            "> 3. [x] 端到端回归\r\n"
            "  4. Write-in...\r\n"
            "  ↑/↓ Navigate · ← Back · space Toggle · enter Submit All · esc Skip\r\n"
        ).encode("utf-8")
        p_part = parse_tui_interaction(partial_num_diff, VALID_SID, step_count=11, ask_questions=ask_qs)
        self.assertIsNotNone(p_part)
        assert p_part is not None
        self.assertTrue(p_part.multi_select)
        self.assertEqual(p_part.checked_indices, frozenset({0, 2}))
        self.assertEqual(p_part.selected_index, 2)
        self.assertEqual(p_part.request_id, p_diff.request_id)

        # 4) Truncated/wrapped single-select option labels get enriched from ask_questions
        wrapped_q1 = (
            "Question 1/2: 请选择发布模式\r\n"
            "> 1. 灰度发布（推\r\n"
            "  2. 全量发布\r\n"
            "  3. Write-in...\r\n"
            "  ↑/↓ Navigate · → Next · enter Select · esc Skip\r\n"
        ).encode("utf-8")
        p_q1 = parse_tui_interaction(wrapped_q1, VALID_SID, step_count=11, ask_questions=ask_qs)
        self.assertIsNotNone(p_q1)
        assert p_q1 is not None
        self.assertFalse(p_q1.multi_select)
        self.assertEqual(p_q1.interaction["questionProgress"], "1/2")
        self.assertEqual(p_q1.interaction["options"][0]["label"], "灰度发布（推荐）")

        # 5) Stale Q1/2 full frame preceding Q2/2 diff frame in same buffer MUST NOT bleed Q1 options
        stale_q1_plus_q2 = (
            "Question 1/2: 请选择发布模式\r\n"
            "> 1. 灰度发布（推荐）\r\n"
            "  2. 全量发布\r\n"
            "  3. Write-in...\r\n"
            "  ↑/↓ Navigate · → Next · enter Select · esc Skip\r\n"
            "2/2: 选择要启用的检查项\r\n"
            "[ ] 静态类型检查\r\n"
            "[ ] 安全扫描\r\n"
            "[ ] 端到端回归\r\n"
            "  4. Write-in...\r\n"
            "  ↑/↓ Navigate · ← Back · space Toggle · enter Submit All · esc Skip\r\n"
        ).encode("utf-8")
        p_isolated = parse_tui_interaction(stale_q1_plus_q2, VALID_SID, step_count=12, ask_questions=ask_qs)
        self.assertIsNotNone(p_isolated)
        assert p_isolated is not None
        self.assertTrue(p_isolated.multi_select)
        self.assertEqual(p_isolated.question_progress, "2/2")
        self.assertEqual(
            [o["label"] for o in p_isolated.interaction["options"]],
            ["静态类型检查", "安全扫描", "端到端回归", "跳过 / 拒绝 (Esc)"],
        )

        # 6) Unchecking an option ([x] -> [ ]) in diff redraw clears checked_indices
        unchecked_diff = (
            "2/2: 选择要启用的检查项\r\n"
            "  1. [x] 静态类型检查\r\n"
            "> 1. [ ] 静态类型检查\r\n"
            "  4. Write-in...\r\n"
            "  ↑/↓ Navigate · ← Back · space Toggle · enter Submit All · esc Skip\r\n"
        ).encode("utf-8")
        p_unchk = parse_tui_interaction(unchecked_diff, VALID_SID, step_count=12, ask_questions=ask_qs)
        self.assertIsNotNone(p_unchk)
        assert p_unchk is not None
        self.assertEqual(p_unchk.checked_indices, frozenset())
        self.assertEqual(p_unchk.selected_index, 0)

        # 7) Single-select Q2/2 diff redraw tracks '> 2.' cursor accurately & fails closed if '>' missing
        single_qs = [
            {"question": "Step1", "options": ["A", "B"], "is_multi_select": False},
            {"question": "Confirm action", "options": ["No, keep safe", "Yes, delete DB"], "is_multi_select": False},
        ]
        single_q2_cursor2 = (
            "2/2: Confirm action\r\n"
            "> 2. Yes, delete DB\r\n"
            "  3. Write-in...\r\n"
            "  ↑/↓ Navigate · ← Back · enter Select · esc Skip\r\n"
        ).encode("utf-8")
        p_s2 = parse_tui_interaction(single_q2_cursor2, VALID_SID, step_count=13, ask_questions=single_qs)
        self.assertIsNotNone(p_s2)
        assert p_s2 is not None
        self.assertEqual(p_s2.selected_index, 1)

        single_q2_no_cursor = (
            "2/2: Confirm action\r\n"
            "  No, keep safe\r\n"
            "  Yes, delete DB\r\n"
            "  ↑/↓ Navigate · ← Back · enter Select · esc Skip\r\n"
        ).encode("utf-8")
        self.assertIsNone(
            parse_tui_interaction(single_q2_no_cursor, VALID_SID, step_count=13, ask_questions=single_qs)
        )

        # 8) Shared >16-char prefix collision fails closed when unnumbered, matches exact index when numbered
        prefix_qs = [
            {
                "question": "Pick scan level",
                "options": [
                    "Enable automated security checks (fast)",
                    "Enable automated security checks (full)",
                ],
                "is_multi_select": True,
            }
        ]
        ambiguous_unnumbered = (
            "Question 1/1: Pick scan level\r\n"
            "> [x] Enable automated security checks\r\n"
            "  ↑/↓ Navigate · space Toggle · enter Submit · esc Skip\r\n"
        ).encode("utf-8")
        self.assertIsNone(
            parse_tui_interaction(ambiguous_unnumbered, VALID_SID, step_count=14, ask_questions=prefix_qs)
        )
        exact_numbered = (
            "Question 1/1: Pick scan level\r\n"
            "> 2. [x] Enable automated security checks\r\n"
            "  ↑/↓ Navigate · space Toggle · enter Submit · esc Skip\r\n"
        ).encode("utf-8")
        p_exact = parse_tui_interaction(exact_numbered, VALID_SID, step_count=14, ask_questions=prefix_qs)
        self.assertIsNotNone(p_exact)
        assert p_exact is not None
        self.assertEqual(p_exact.checked_indices, frozenset({1}))
        self.assertEqual(p_exact.selected_index, 1)

    def test_multi_select_keystrokes_toggle_xor_and_writein_single_enter(self) -> None:
        executor = SharedServerExecutor()
        parsed_multi = parse_tui_interaction(
            (
                b"Question 1/1: Pick colors\r\n"
                b"> 1. [ ] Red\r\n"
                b"  2. [x] Green\r\n"
                b"  3. [ ] Blue\r\n"
                b"  4. Write-in...\r\n"
                b"  \xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 space Toggle \xc2\xb7 enter Submit \xc2\xb7 esc Skip\r\n"
            ),
            VALID_SID,
            step_count=5,
        )
        assert parsed_multi is not None

        # Case 1: Green (idx 1) is pre-checked; user wants Red (0) + Blue (2) -> toggles 0, 1, 2 then Enter
        r_fd, w_fd = os.pipe()
        try:
            executor._write_keystrokes(w_fd, parsed_multi, None, "", opt_ids=["idx:0", "idx:2"])
            os.close(w_fd)
            w_fd = -1
            sent = os.read(r_fd, 4096)
        finally:
            if w_fd >= 0:
                os.close(w_fd)
            os.close(r_fd)
        self.assertEqual(sent, b" \x1b[B \x1b[B \r")

        # Case 2: Multi-select + Write-in text -> toggles 0 & 1 (uncheck Green), moves to idx 3, Enter, "Custom\r" (NO extra Enter!)
        r_fd2, w_fd2 = os.pipe()
        try:
            executor._write_keystrokes(w_fd2, parsed_multi, None, "CustomTag99", opt_ids=["idx:0"])
            os.close(w_fd2)
            w_fd2 = -1
            sent2 = os.read(r_fd2, 4096)
        finally:
            if w_fd2 >= 0:
                os.close(w_fd2)
            os.close(r_fd2)
        self.assertEqual(sent2, b" \x1b[B \x1b[B\x1b[B\rCustomTag99\r")

        # Case 3: Cursor already sits on Write-in (idx 3) and desired set == checked_indices ->
        # MUST move off Write-in before pressing Enter so it submits checkboxes instead of opening Write-in!
        parsed_on_writein = parse_tui_interaction(
            (
                b"Question 1/1: Pick colors\r\n"
                b"  1. [x] Red\r\n"
                b"  2. [ ] Green\r\n"
                b"  3. [ ] Blue\r\n"
                b"> 4. Write-in...\r\n"
                b"  \xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 space Toggle \xc2\xb7 enter Submit \xc2\xb7 esc Skip\r\n"
            ),
            VALID_SID,
            step_count=6,
        )
        assert parsed_on_writein is not None
        self.assertEqual(parsed_on_writein.selected_index, 3)
        self.assertEqual(parsed_on_writein.writein_index, 3)
        r_fd3, w_fd3 = os.pipe()
        try:
            executor._write_keystrokes(w_fd3, parsed_on_writein, None, "", opt_ids=["idx:0"])
            os.close(w_fd3)
            w_fd3 = -1
            sent3 = os.read(r_fd3, 4096)
        finally:
            if w_fd3 >= 0:
                os.close(w_fd3)
            os.close(r_fd3)
        self.assertEqual(sent3, b"\x1b[A\x1b[A\x1b[A\r")

    def test_desktop_waiting_observer_detach_reattach_on_reply_and_trust_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db = td_path / "summaries.db"
            brain = td_path / "brain"
            tpath = brain / VALID_SID / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True)
            tpath.write_text(
                json.dumps(
                    {
                        "step_index": 3,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "content": "",
                        "tool_calls": [
                            {
                                "name": "ask_question",
                                "args": {
                                    "questions": json.dumps(
                                        [
                                            {
                                                "question": "Pick colors",
                                                "options": ["Red", "Green", "Blue"],
                                                "is_multi_select": True,
                                            }
                                        ]
                                    )
                                },
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            con = sqlite3.connect(db)
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY, status text,
                    not_fully_idle integer, has_waiting_steps integer,
                    step_count integer, last_modified_time text
                )
                """
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?)",
                (VALID_SID, "CASCADE_RUN_STATUS_RUNNING", 1, 1, 3, "2026-12-30T01:00:00Z"),
            )
            con.commit()
            con.close()

            calls_log = td_path / "obs_calls.jsonl"
            key_log = td_path / "obs_keys.bin"
            fake_agy = td_path / "fake_obs_agy.py"
            fake_agy.write_text(
                f"""#!/usr/bin/env python3
import json, os, select, sqlite3, sys, time, tty
tty.setraw(0)
db = {str(db)!r}
sid = {VALID_SID!r}
calls_log = {str(calls_log)!r}
key_log = {str(key_log)!r}
with open(calls_log, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"pid": os.getpid()}}) + "\\n")
sys.stdout.write(
    "Question 1/1: Pick colors\\r\\n"
    "> 1. [ ] Red\\r\\n"
    "  2. [ ] Green\\r\\n"
    "  3. [ ] Blue\\r\\n"
    "  4. Write-in...\\r\\n"
    "  \u2191/\u2193 Navigate \u00b7 space Toggle \u00b7 enter Submit \u00b7 esc Skip\\r\\n"
)
sys.stdout.flush()
buf = b""
t0 = time.monotonic()
while time.monotonic() - t0 < 10.0:
    r, _, _ = select.select([0], [], [], 0.1)
    if r:
        ch = os.read(0, 128)
        if ch:
            buf += ch
            if b"\\r" in buf:
                open(key_log, "wb").write(buf)
                con = sqlite3.connect(db)
                con.execute("UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_IDLE', not_fully_idle=0, has_waiting_steps=0, step_count=4 WHERE conversation_id=?", (sid,))
                con.commit()
                con.close()
                time.sleep(2.0)
                break
""",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            seen_inter: list[dict | None] = []
            got_card = threading.Event()
            exec_obs = SharedServerExecutor(
                agy_bin=str(fake_agy),
                db_path=db,
                brain_dir=brain,
                detach_after_submit=True,
                observer_idle_detach_sec=0.8,
            )

            def on_inter(_sid: str, payload: dict | None) -> None:
                seen_inter.append(payload)
                if payload is not None:
                    got_card.set()

            self.assertTrue(
                exec_obs.start_waiting_observer(VALID_SID, str(td_path), on_interaction_change=on_inter)
            )
            self.assertTrue(got_card.wait(timeout=5.0))
            card = next(x for x in seen_inter if x is not None)
            self.assertTrue(card["multiSelect"])
            self.assertTrue(card["allowFreeText"])

            # Validation rejects single option_id on multi-select fail-closed
            ok_single, _ = exec_obs.resolve_interaction(VALID_SID, card["requestId"], option_id="idx:0")
            self.assertFalse(ok_single)

            # Wait for Detach-After-Parse RAM guard to terminate PTY #1 while keeping observer alive
            pid1 = json.loads(calls_log.read_text(encoding="utf-8").splitlines()[0])["pid"]
            detach_deadline = time.monotonic() + 5.0
            pid1_dead = False
            while time.monotonic() < detach_deadline:
                try:
                    os.kill(pid1, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    pid1_dead = True
                    break
            self.assertTrue(pid1_dead, "Observer must detach & terminate idle PTY to save RAM")
            self.assertTrue(exec_obs.is_observing_waiting(VALID_SID))

            # Now submit multi-select reply -> must re-attach PTY #2 on demand and deliver keystrokes
            ok_reply, err_reply = exec_obs.resolve_interaction(
                VALID_SID, card["requestId"], option_ids=["idx:0", "idx:2"]
            )
            self.assertTrue(ok_reply, err_reply)

            done_deadline = time.monotonic() + 8.0
            while time.monotonic() < done_deadline and exec_obs.is_observing_waiting(VALID_SID):
                time.sleep(0.05)
            self.assertFalse(exec_obs.is_observing_waiting(VALID_SID))
            calls = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 2, f"Expected initial attach + re-attach PTY, got {calls}")
            self.assertEqual(key_log.read_bytes(), b" \x1b[B\x1b[B \r")
            self.assertIsNone(seen_inter[-1])

            # Untrusted workspace triggers backoff so _sync_once will not fork-loop every 2.5s
            fake_trust = td_path / "fake_obs_trust.sh"
            fake_trust.write_text(
                "#!/usr/bin/env bash\necho 'Do you trust the contents of this project?'\nsleep 5\n",
                encoding="utf-8",
            )
            fake_trust.chmod(0o755)
            con = sqlite3.connect(db)
            con.execute(
                "UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_RUNNING', not_fully_idle=1, has_waiting_steps=1 WHERE conversation_id=?",
                (VALID_SID,),
            )
            con.commit()
            con.close()
            exec_trust_obs = SharedServerExecutor(agy_bin=str(fake_trust), db_path=db, brain_dir=brain)
            self.assertTrue(exec_trust_obs.start_waiting_observer(VALID_SID, str(td_path)))
            t_wait = time.monotonic() + 5.0
            while time.monotonic() < t_wait and exec_trust_obs.is_observing_waiting(VALID_SID):
                time.sleep(0.05)
            self.assertFalse(exec_trust_obs.is_observing_waiting(VALID_SID))
            self.assertFalse(
                exec_trust_obs.start_waiting_observer(VALID_SID, str(td_path)),
                "Observer must honor backoff after untrusted workspace prompt",
            )
            exec_trust_obs.clear_observer_backoff(VALID_SID)
            self.assertTrue(exec_trust_obs.start_waiting_observer(VALID_SID, str(td_path)))
            exec_trust_obs.stop_waiting_observer(VALID_SID)

            # Verify stop_waiting_observer (handoff to run_prompt / shutdown) does NOT clobber on_interaction_change(None)
            handoff_events: list[dict | None] = []
            handoff_ready = threading.Event()
            exec_handoff = SharedServerExecutor(
                agy_bin=str(fake_agy),
                db_path=db,
                brain_dir=brain,
                detach_after_submit=False,
            )

            def on_handoff(_sid: str, payload: dict | None) -> None:
                handoff_events.append(payload)
                if payload is not None:
                    handoff_ready.set()

            self.assertTrue(
                exec_handoff.start_waiting_observer(
                    VALID_SID, str(td_path), on_interaction_change=on_handoff
                )
            )
            self.assertTrue(handoff_ready.wait(timeout=5.0))
            exec_handoff.stop_waiting_observer(VALID_SID)
            t_ho = time.monotonic() + 5.0
            while time.monotonic() < t_ho and exec_handoff.is_observing_waiting(VALID_SID):
                time.sleep(0.05)
            self.assertFalse(exec_handoff.is_observing_waiting(VALID_SID))
            self.assertTrue(
                all(ev is not None for ev in handoff_events),
                f"stop_waiting_observer must NOT emit None clobber during handoff/shutdown: {handoff_events}",
            )


class KeepAliveAndSnapshotDiffTests(unittest.TestCase):
    def test_client_reuses_keep_alive_socket_and_recovers_on_close(self) -> None:
        conn_count = 0
        req_count = 0
        lock = threading.Lock()

        class KeepAliveHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: object) -> None:
                return

            def setup(self) -> None:
                nonlocal conn_count
                with lock:
                    conn_count += 1
                super().setup()

            def do_POST(self) -> None:
                nonlocal req_count
                with lock:
                    req_count += 1
                    cur = req_count
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                body = json.dumps({"ok": True, "commands": []}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                # Force close on 3rd request to verify seamless reconnect on 4th
                if cur == 3:
                    self.send_header("Connection", "close")
                else:
                    self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        cli = MiaodaBridgeClient(f"http://127.0.0.1:{port}", "secret", allow_insecure_loopback=True)
        try:
            for _ in range(3):
                cli.claim_commands("h1")
            self.assertEqual(conn_count, 1, "Expected 3 consecutive requests to reuse 1 Keep-Alive TCP socket")
            cli.claim_commands("h1")
            self.assertEqual(conn_count, 2, "Expected clean reconnect after server Connection: close")
        finally:
            cli.close()
            srv.shutdown()
            srv.server_close()

class NotifierTests(unittest.TestCase):
    def test_build_notification_card_schema_redaction_and_semantics(self) -> None:
        card = build_notification_card(
            kind="waiting",
            session_id=VALID_SID,
            session_title="测试 <at id=all> _italic_ ~strike~ \\ token=ghp_1234567890abcdef1234567890",
            workspace=f"{Path.home()}/repo/demo",
            host_name="dev-box",
            detail="Allow command with api_key=super_secret_value_999?",
            app_url=TEST_APP_URL,
        )
        self.assertEqual(card["schema"], "2.0")
        self.assertEqual(card["header"]["template"], "orange")
        self.assertEqual(card["header"]["icon"]["token"], "approval_colorful")
        raw = json.dumps(card, ensure_ascii=False)
        self.assertNotIn("ghp_1234567890abcdef", raw)
        self.assertNotIn("super_secret_value_999", raw)
        self.assertNotIn(str(Path.home()), raw)
        # Escaped <at id=all> inside lark_md fields
        self.assertNotIn("<at id=all>", raw)
        self.assertIn(f"{TEST_APP_URL}/session/agy:{VALID_SID}", raw)

        # Escaping covers \, _, ~ without double-escaping &#92;
        escaped = _escape_lark_md_inline(r"a&b\c_d~e*f")
        self.assertEqual(escaped, "a&amp;b&#92;c&#95;d&#126;e&#42;f")

        # build_session_url rejects credentials, query, fragment, and control chars
        for bad_app_url in (
            "https://u:p@demo.feishuapp.com/app/x",
            "https://demo.feishuapp.com/app/x?a=1",
            "https://demo.feishuapp.com/app/x#frag",
            "https://demo.feishuapp.com/app/x\n",
        ):
            self.assertEqual(build_session_url(bad_app_url, VALID_SID), "")

        # Desktop notification escapes Pango markup tags
        with (
            mock.patch.dict(os.environ, {"DISPLAY": ":0"}),
            mock.patch("core.notifier.shutil.which", return_value="/usr/bin/notify-send"),
            mock.patch("core.notifier.subprocess.run") as run_mock,
        ):
            run_mock.return_value = mock.MagicMock(returncode=0)
            self.assertTrue(send_desktop_notification("t", "<b>bold & hi</b>"))
            argv = run_mock.call_args.args[0]
            self.assertEqual(argv[-1], "&lt;b&gt;bold &amp; hi&lt;/b&gt;")

        # Non-https app_url omits open_url button safely; turn_ready / long_done alias use neutral blue copy
        card_no_url = build_notification_card(
            kind="long_done",
            session_id=VALID_SID,
            session_title="方案评审",
            workspace="/tmp",
            host_name="dev-box",
            detail="已给出两种方案待你选择",
            app_url="http://insecure.example",
            duration_sec=185.0,
        )
        self.assertEqual(card_no_url["header"]["template"], "blue")
        self.assertEqual(card_no_url["header"]["title"]["content"], "AI Agent 需要你查看或回复")
        self.assertEqual(format_duration_zh(185.0), "3分5秒")
        raw_ready = json.dumps(card_no_url, ensure_ascii=False)
        self.assertIn("待你查看", raw_ready)
        claude_card = build_notification_card("waiting", f"claude:{VALID_SID}", "T", "/tmp", "h", "d", TEST_APP_URL)
        self.assertIn("Claude", claude_card["header"]["subtitle"]["content"])
        self.assertIn(f"{TEST_APP_URL}/session/claude:{VALID_SID}", json.dumps(claude_card))
        for forbidden_phrase in ("长任务", "长耗时", "已执行完毕"):
            self.assertNotIn(forbidden_phrase, raw_ready)
        self.assertFalse(any(e["tag"] == "button" for e in card_no_url["body"]["elements"]))

    def test_attention_monitor_edge_triggers_180s_threshold_and_cooldown(self) -> None:
        now_box = [1000.0]
        sent_cards: list[tuple[str, dict, str]] = []
        sent_desktop: list[tuple[str, str, str]] = []

        monitor = SessionAttentionMonitor(
            host_name="dev-box",
            app_url=TEST_APP_URL,
            feishu_open_id=TEST_OPEN_ID,
            enable_desktop=True,
            cooldown_sec=30.0,
            require_opt_in=True,
            clock=lambda: now_box[0],
            feishu_sender=lambda oid, card, key: (sent_cards.append((oid, card, key)) or True, "om_1"),
            desktop_sender=lambda t, b, u: (sent_desktop.append((t, b, u)) or True),
            async_dispatch=False,
        )
        self.assertEqual(monitor.long_turn_threshold_sec, 180.0)
        self.assertEqual(monitor.feishu_send_as, "bot", "Default Feishu sender must be bot for mobile push banners")

        other_sid = "99999999-9999-4999-8999-999999999999"

        def make_patch(
            state: str, step: int = 1, inter: dict | None = None, sid: str = VALID_SID
        ) -> dict:
            return {
                "sessionId": sid,
                "title": "主会话" if sid == VALID_SID else "另一会话",
                "workspace": "~/repo/demo",
                "runState": state,
                "stepCount": step,
                "lastPreview": "preview",
                "pendingInteraction": inter,
            }

        # 0) Default OFF: when no session is opted in, waiting/error/turn_ready must stay completely silent
        monitor.observe_sessions([make_patch("idle", step=1), make_patch("idle", step=1, sid=other_sid)])
        now_box[0] = 1005.0
        monitor.observe_sessions([make_patch("waiting", step=2), make_patch("error", step=2, sid=other_sid)])
        monitor.observe_interaction(VALID_SID, "主会话", "~/repo/demo", {"requestId": "req-off", "title": "Allow?"})
        monitor.notify_command_failed(VALID_SID, "主会话", "~/repo/demo", "err-off")
        self.assertEqual(len(sent_cards), 0, "Default OFF sessions must never send notifications")

        # Enable ONLY VALID_SID; other_sid remains OFF and completely isolated!
        monitor.set_allowed_sessions({VALID_SID})
        now_box[0] = 1008.0
        monitor.observe_sessions([make_patch("idle", step=2), make_patch("idle", step=2, sid=other_sid)])

        # 1) Turn under 3min (120s < 180s) running -> idle stays SILENT
        now_box[0] = 1010.0
        monitor.observe_sessions([make_patch("running", step=2), make_patch("running", step=2, sid=other_sid)])
        now_box[0] = 1130.0
        monitor.observe_sessions([make_patch("idle", step=3), make_patch("waiting", step=3, sid=other_sid)])
        self.assertEqual(len(sent_cards), 0, "Sub-3min turn on opted-in & waiting on opted-out must both stay silent")

        # 2) Turn >= 3min (185s >= 180s) running -> idle fires ONE blue turn_ready card for VALID_SID ONLY
        now_box[0] = 1200.0
        monitor.observe_sessions([make_patch("running", step=4), make_patch("running", step=4, sid=other_sid)])
        now_box[0] = 1385.0
        monitor.observe_sessions([make_patch("idle", step=6), make_patch("idle", step=6, sid=other_sid)])
        self.assertEqual(len(sent_cards), 1)
        self.assertEqual(sent_cards[-1][1]["header"]["template"], "blue")
        self.assertIn("待你查看", json.dumps(sent_cards[-1][1], ensure_ascii=False))

        # 3) Entering waiting fires ONE orange card; repeated polls with same state do NOT duplicate
        now_box[0] = 1420.0
        monitor.observe_sessions([make_patch("waiting", step=7)])
        now_box[0] = 1425.0
        monitor.observe_sessions([make_patch("waiting", step=7)])
        self.assertEqual(len(sent_cards), 2)
        self.assertEqual(sent_cards[-1][1]["header"]["template"], "orange")

        # 4) Transition to error fires ONE red card; notify_command_failed within cooldown dedups
        now_box[0] = 1470.0
        monitor.observe_sessions([make_patch("error", step=8)])
        self.assertEqual(len(sent_cards), 3)
        self.assertEqual(sent_cards[-1][1]["header"]["template"], "red")
        now_box[0] = 1480.0
        monitor.notify_command_failed(VALID_SID, "主会话", "~/repo/demo", "boom")
        self.assertEqual(len(sent_cards), 3, "Cooldown must prevent duplicate error notification")

        # 5) observe_interaction fires immediately and prevents duplicate on subsequent observe_sessions
        now_box[0] = 1540.0
        inter = {"requestId": "tui-abc123", "title": "Allow rm?", "detail": "rm -rf ./tmp"}
        monitor.observe_interaction(VALID_SID, "主会话", "~/repo/demo", inter)
        self.assertEqual(len(sent_cards), 4)
        monitor.observe_sessions([make_patch("waiting", step=9, inter=inter)])
        self.assertEqual(len(sent_cards), 4, "observe_sessions must not duplicate observe_interaction")
        self.assertEqual(len(sent_desktop), 4)

        # 5b) step:N -> req:tui-... upgrade during 30s cooldown must NOT re-fire duplicate after cooldown,
        # nor should transient req:tui-... -> step:N downgrade on the same step re-fire!
        now_box[0] = 1580.0
        monitor.observe_sessions([make_patch("idle", step=9)])
        now_box[0] = 1590.0
        monitor.observe_sessions([make_patch("waiting", step=10, inter=None)])
        self.assertEqual(len(sent_cards), 5)
        now_box[0] = 1591.0
        inter_q1 = {"requestId": "tui-q1-dedup", "title": "Pick one"}
        monitor.observe_interaction(VALID_SID, "主会话", "~/repo/demo", inter_q1)
        self.assertEqual(len(sent_cards), 5, "Cooldown suppresses immediate upgrade duplicate")
        now_box[0] = 1630.0  # > 30s after 1590.0
        monitor.observe_sessions([make_patch("waiting", step=10, inter=inter_q1)])
        self.assertEqual(len(sent_cards), 5, "Upgraded sig absorbed; must NOT re-fire after cooldown")
        now_box[0] = 1670.0
        monitor.observe_sessions([make_patch("waiting", step=10, inter=None)])
        self.assertEqual(len(sent_cards), 5, "Same-step downgrade req->step must NOT re-fire")

        # 6) Turning VALID_SID OFF immediately stops future alerts
        monitor.set_allowed_sessions(set())
        now_box[0] = 1710.0
        monitor.observe_sessions([make_patch("error", step=11)])
        self.assertEqual(len(sent_cards), 5)

    def test_dispatch_redacts_desktop_title_before_slice_and_isolates_feishu_exception(self) -> None:
        desktop_seen: list[tuple[str, str, str]] = []

        def boom_feishu(_oid: str, _card: dict, _key: str) -> tuple[bool, str]:
            raise RuntimeError("network boom")

        monitor = SessionAttentionMonitor(
            host_name="dev-box",
            app_url=TEST_APP_URL,
            feishu_open_id=TEST_OPEN_ID,
            enable_desktop=True,
            require_opt_in=False,
            feishu_sender=boom_feishu,
            desktop_sender=lambda t, b, u: (desktop_seen.append((t, b, u)) or True),
            async_dispatch=False,
        )
        # Token starts at char 28 so naive [:40] slicing before redact_text would truncate & leak prefix
        secret_title = "Session debug key context sk-1234567890abcdefghijklmno"
        monitor.notify_command_failed(VALID_SID, secret_title, "/tmp", "failed")
        self.assertEqual(len(desktop_seen), 1)
        self.assertNotIn("sk-123456", desktop_seen[0][0])

    def test_feishu_webhook_validation_signing_redaction_and_priority(self) -> None:
        valid_hook = "https://open.feishu.cn/open-apis/bot/v2/hook/test-12345678-abcd"
        valid_lark = "https://open.larksuite.com/open-apis/bot/v2/hook/test_98765432_efgh"
        self.assertEqual(validate_feishu_webhook_url(valid_hook), valid_hook)
        self.assertEqual(validate_feishu_webhook_url(valid_lark), valid_lark)
        for bad in (
            "http://open.feishu.cn/open-apis/bot/v2/hook/test-12345678-abcd",
            "https://evil.example.com/open-apis/bot/v2/hook/test-12345678-abcd",
            "https://open.feishu.cn/open-apis/bot/v2/hook/test-12345678?foo=1",
            "https://user:pass@open.feishu.cn/open-apis/bot/v2/hook/test-12345678",
            "https://open.feishu.cn:8443/open-apis/bot/v2/hook/test-12345678",
            "https://open.feishu.cn/open-apis/other/path/test-12345678",
            "https://open.feishu.cn/open-apis/bot/v2/hook/short",
        ):
            self.assertEqual(validate_feishu_webhook_url(bad), "", f"Must reject {bad!r}")

        # Exact Feishu HMAC-SHA256 vector: HMAC(key=f"{ts}\n{secret}", msg=b"") -> Base64
        import base64
        import hashlib
        import hmac

        expected = base64.b64encode(
            hmac.new(b"1700000000\nmy-test-secret", b"", digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(compute_feishu_webhook_sign("my-test-secret", 1700000000), expected)

        # Redactor must mask Feishu/Lark custom bot webhook tokens in outbound logs
        cleaned, _ = redact_text(f"notify via {valid_hook} done")
        self.assertNotIn("test-12345678-abcd", cleaned)
        self.assertIn("https://open.feishu.cn/open-apis/bot/v2/hook/[REDACTED_WEBHOOK]", cleaned)

        # Invalid URL fails closed without leaking the URL
        ok, err = send_feishu_card_via_webhook("https://evil.example/secret-token", {"schema": "2.0"})
        self.assertFalse(ok)
        self.assertNotIn("secret-token", err)

        # SessionAttentionMonitor prioritizes webhook over lark-cli when webhook is configured
        webhook_calls: list[tuple[str, dict, str]] = []
        cli_calls: list[tuple[str, dict, str]] = []
        monitor = SessionAttentionMonitor(
            host_name="dev-box",
            app_url=TEST_APP_URL,
            feishu_open_id=TEST_OPEN_ID,
            feishu_webhook_url=valid_hook,
            feishu_webhook_secret="my-test-secret",
            enable_desktop=False,
            require_opt_in=False,
            feishu_sender=lambda oid, card, key: (cli_calls.append((oid, card, key)) or (True, "om_1")),
            webhook_sender=lambda url, card, sec: (webhook_calls.append((url, card, sec)) or (True, "webhook:ok")),
            async_dispatch=False,
        )
        self.assertEqual(monitor.feishu_channel, "webhook+sign")
        monitor.notify_command_failed(f"agy:{VALID_SID}", "Webhook测试", "/tmp", "test err")
        self.assertEqual(len(webhook_calls), 1)
        self.assertEqual(len(cli_calls), 0)
        self.assertEqual(webhook_calls[0][0], valid_hook)
        self.assertEqual(webhook_calls[0][2], "my-test-secret")

        # load_env_file accepts BRIDGE_NOTIFY_WEBHOOK_URL and BRIDGE_NOTIFY_WEBHOOK_SECRET
        with tempfile.TemporaryDirectory() as td:
            envp = Path(td) / ".env"
            envp.write_text(
                f"BRIDGE_NOTIFY_WEBHOOK_URL={valid_hook}\n"
                "BRIDGE_NOTIFY_WEBHOOK_SECRET=sec_value_123\n",
                encoding="utf-8",
            )
            os.chmod(envp, 0o600)
            loaded = load_env_file(envp, strict_permissions=True)
            self.assertEqual(loaded["BRIDGE_NOTIFY_WEBHOOK_URL"], valid_hook)
            self.assertEqual(loaded["BRIDGE_NOTIFY_WEBHOOK_SECRET"], "sec_value_123")

    def test_classify_turn_completion_and_immediate_decision_alert(self) -> None:
        # Positive decision/confirmation asks
        self.assertEqual(classify_turn_completion("改动已验证完毕。\n确认现在执行线上发布吗？"), "decision_needed")
        self.assertEqual(classify_turn_completion("这里有方案 A 和方案 B，你更倾向哪种？"), "decision_needed")
        self.assertEqual(classify_turn_completion("Please confirm before I push this branch."), "decision_needed")
        # Negative: boilerplate polite closing or code blocks must NOT false-trigger
        self.assertEqual(classify_turn_completion("已全部完成，有问题随时找我。"), "turn_ready")
        self.assertEqual(
            classify_turn_completion("已完成重构。\n```python\n# 请确认是否继续\nprint('ok')\n```\n测试 80/80 通过。"),
            "turn_ready",
        )
        self.assertEqual(classify_turn_completion("已更新配置并重启服务，随时告诉我是否还有其他调整。"), "turn_ready")

        now_box = [2000.0]
        sent: list[tuple[str, dict]] = []
        monitor = SessionAttentionMonitor(
            host_name="dev-box",
            app_url=TEST_APP_URL,
            feishu_open_id=TEST_OPEN_ID,
            enable_desktop=False,
            long_turn_threshold_sec=180.0,
            cooldown_sec=30.0,
            require_opt_in=True,
            clock=lambda: now_box[0],
            feishu_sender=lambda _oid, card, _key: (sent.append((card["header"]["template"], card)) or (True, "om_dec")),
            async_dispatch=False,
        )
        sid = f"agy:{VALID_SID}"
        monitor.set_allowed_sessions({sid})
        # Seed idle
        monitor.observe_sessions([{"sessionId": sid, "title": "测试", "workspace": "/tmp", "runState": "idle", "stepCount": 1, "sourceUpdatedAt": "2026-12-30T10:00:00Z"}])
        # Running for only 20 seconds (< 180s) then ending with a decision question -> immediate orange decision_needed card!
        now_box[0] = 2010.0
        monitor.observe_sessions([{"sessionId": sid, "title": "测试", "workspace": "/tmp", "runState": "running", "stepCount": 2, "sourceUpdatedAt": "2026-12-30T10:00:10Z"}])
        now_box[0] = 2030.0
        monitor.observe_sessions(
            [{"sessionId": sid, "title": "测试", "workspace": "/tmp", "runState": "idle", "stepCount": 3, "lastPreview": "已完成前置检查...", "sourceUpdatedAt": "2026-12-30T10:00:30Z"}],
            assistant_tails={sid: "已完成前置检查。\n\n确认现在执行上线并重启服务吗？回复「确认」继续。"},
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "orange")
        self.assertIn("待你决策", json.dumps(sent[0][1], ensure_ascii=False))

    def test_watchdog_cloud_recovery_and_provider_outage_recovery(self) -> None:
        now_box = [5000.0]
        sent: list[dict] = []
        monitor = SessionAttentionMonitor(
            host_name="dev-box",
            app_url=TEST_APP_URL,
            feishu_open_id=TEST_OPEN_ID,
            enable_desktop=False,
            watchdog_threshold_sec=180.0,
            require_opt_in=True,
            clock=lambda: now_box[0],
            feishu_sender=lambda _oid, card, _key: (sent.append(card) or (True, "om_wd")),
            async_dispatch=False,
        )
        # 1) Short cloud drop (60s < 180s) must NOT alert on recovery
        monitor.observe_cloud_connectivity(False)
        now_box[0] = 5060.0
        monitor.observe_cloud_connectivity(True)
        self.assertEqual(len(sent), 0)

        # 2) Prolonged cloud outage (210s >= 180s) fires ONE green recovery card upon reconnect
        now_box[0] = 5100.0
        monitor.observe_cloud_connectivity(False)
        now_box[0] = 5310.0
        monitor.observe_cloud_connectivity(True)
        monitor.observe_cloud_connectivity(True)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[-1]["header"]["template"], "green")
        self.assertIn("系统看门狗", sent[-1]["header"]["subtitle"]["content"])

        # 3) Provider watchdog: uninstalled cursor (never ready) must NOT alert; previously-ready agy dropping >=180s fires 1 red + 1 green on recovery
        monitor.observe_provider_health(
            {
                "agy": {"displayName": "Antigravity", "installed": True, "ready": True, "detail": "ok"},
                "cursor": {"displayName": "Cursor", "installed": True, "ready": False, "detail": "missing"},
            }
        )
        now_box[0] = 5600.0
        monitor.observe_provider_health(
            {
                "agy": {"displayName": "Antigravity", "installed": True, "ready": False, "detail": "socket closed"},
                "cursor": {"displayName": "Cursor", "installed": True, "ready": False, "detail": "missing"},
            }
        )
        self.assertEqual(len(sent), 1)  # down 0s, not yet >= 180s
        now_box[0] = 5790.0
        monitor.observe_provider_health(
            {
                "agy": {"displayName": "Antigravity", "installed": True, "ready": False, "detail": "socket closed"},
                "cursor": {"displayName": "Cursor", "installed": True, "ready": False, "detail": "missing"},
            }
        )
        monitor.observe_provider_health(
            {
                "agy": {"displayName": "Antigravity", "installed": True, "ready": False, "detail": "socket closed"},
            }
        )
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[-1]["header"]["template"], "red")
        self.assertIn("Antigravity", json.dumps(sent[-1], ensure_ascii=False))
        self.assertNotIn("Cursor", json.dumps(sent[-1], ensure_ascii=False))

        now_box[0] = 5850.0
        monitor.observe_provider_health(
            {"agy": {"displayName": "Antigravity", "installed": True, "ready": True, "detail": "ok"}}
        )
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[-1]["header"]["template"], "green")

    def test_classifier_code_stripping_suppression_no_fallthrough_and_transport_degradation(self) -> None:
        # 1) Long trailing code block (>700 chars) must be stripped before tail slicing so closing question is seen
        md_with_long_code = (
            "已完成两种实现对比，确认现在选择方案 A 还是方案 B 吗？\n"
            "```python\n" + ("print('padding_line')\n" * 60) + "```\n"
        )
        prose_tail = extract_closing_prose_tail(md_with_long_code)
        self.assertIn("方案 A", prose_tail)
        self.assertEqual(classify_turn_completion(prose_tail), "decision_needed")

        # 2) Declarative summary mentioning 方案 A / 方案 B without asking user must stay turn_ready
        self.assertEqual(
            classify_turn_completion("新增开关控制是否开启预览，对比方案 A 与方案 B 后采用方案 A，测试全部通过。"),
            "turn_ready",
        )

        # 3) Suppressed decision_needed (cooldown) on a >=threshold turn must NOT fall through to turn_ready
        now_box = [7000.0]
        sent: list[dict] = []
        monitor = SessionAttentionMonitor(
            host_name="dev-box",
            app_url=TEST_APP_URL,
            feishu_open_id=TEST_OPEN_ID,
            enable_desktop=False,
            long_turn_threshold_sec=10.0,
            cooldown_sec=30.0,
            watchdog_threshold_sec=180.0,
            require_opt_in=True,
            clock=lambda: now_box[0],
            feishu_sender=lambda _oid, card, _key: (sent.append(card) or (True, "om_sup")),
            async_dispatch=False,
        )
        sid = f"agy:{VALID_SID}"
        monitor.set_allowed_sessions({sid})
        monitor.observe_sessions([{"sessionId": sid, "title": "T", "workspace": "/tmp", "runState": "idle", "stepCount": 1}])
        now_box[0] = 7010.0
        monitor.observe_sessions([{"sessionId": sid, "title": "T", "workspace": "/tmp", "runState": "running", "stepCount": 2}])
        now_box[0] = 7025.0
        monitor.observe_sessions(
            [{"sessionId": sid, "title": "T", "workspace": "/tmp", "runState": "idle", "stepCount": 3}],
            assistant_tails={sid: "确认现在发布上线吗？"},
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[-1]["header"]["template"], "orange")
        # Next turn exceeds long_turn_threshold_sec (14s >= 10s) but is still inside 30s decision_needed cooldown
        now_box[0] = 7026.0
        monitor.observe_sessions([{"sessionId": sid, "title": "T", "workspace": "/tmp", "runState": "running", "stepCount": 4}])
        now_box[0] = 7040.0
        monitor.observe_sessions(
            [{"sessionId": sid, "title": "T", "workspace": "/tmp", "runState": "idle", "stepCount": 5}],
            assistant_tails={sid: "确认采用方案 B 吗？"},
        )
        self.assertEqual(len(sent), 1, "Suppressed decision_needed must not fall through to turn_ready")

        # 4) Transport degradation (shared-server -> acp) triggers watchdog alert and recovery, with cooldown anti-flap
        now_box[0] = 8000.0
        monitor.observe_provider_health(
            {"agy": {"displayName": "Antigravity", "installed": True, "ready": True, "transport": "shared-server", "detail": "ok"}}
        )
        now_box[0] = 8010.0
        monitor.observe_provider_health(
            {"agy": {"displayName": "Antigravity", "installed": True, "ready": True, "transport": "acp", "detail": "fallback"}}
        )
        now_box[0] = 8200.0
        monitor.observe_provider_health(
            {"agy": {"displayName": "Antigravity", "installed": True, "ready": True, "transport": "acp", "detail": "fallback"}}
        )
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[-1]["header"]["template"], "red")
        self.assertIn("降级", json.dumps(sent[-1], ensure_ascii=False))
        # Recovery within 5s is throttled by watchdog cooldown (>=30s), then allowed after 35s? Wait: recovery itself
        # uses the same watchdog cooldown; verify recovery fires cleanly after cooldown passes
        now_box[0] = 8240.0
        monitor.observe_provider_health(
            {"agy": {"displayName": "Antigravity", "installed": True, "ready": True, "transport": "shared-server", "detail": "ok"}}
        )
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[-1]["header"]["template"], "green")


class MediaPreviewTests(unittest.TestCase):
    def test_containment_blocks_escape_symlinks_and_secret_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            outside = Path(td) / "outside"
            ws.mkdir()
            outside.mkdir()
            secret_dir = ws / ".ssh"
            secret_dir.mkdir()
            (outside / "leak.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
            (secret_dir / "id.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
            (ws / "link_out.png").symlink_to(outside / "leak.png")
            valid = ws / "ok.png"
            valid.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

            self.assertEqual(resolve_safe_media_path(str(valid), [ws]), valid.resolve())
            self.assertEqual(resolve_safe_media_path(f"file://{valid}", [ws]), valid.resolve())
            self.assertIsNone(resolve_safe_media_path(str(outside / "leak.png"), [ws]))
            self.assertIsNone(resolve_safe_media_path(str(ws / "link_out.png"), [ws]))
            self.assertIsNone(resolve_safe_media_path(str(secret_dir / "id.png"), [ws]))
            self.assertIsNone(resolve_safe_media_path(f"{ws}/../outside/leak.png", [ws]))
            self.assertIsNone(resolve_safe_media_path(f"{ws}/evil.svg", [ws]))

    def test_image_compression_and_markdown_extraction_and_ffmpeg_video_keyframes(self) -> None:
        import shutil
        import subprocess
        from PIL import Image  # type: ignore[import-not-found]

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()
            img_path = ws / "plot.png"
            Image.new("RGBA", (1800, 900), (30, 120, 220, 255)).save(img_path, format="PNG")

            compressed = compress_local_image(img_path)
            self.assertIsNotNone(compressed)
            assert compressed is not None
            self.assertEqual(compressed["kind"], "image")
            self.assertEqual(compressed["mimeType"], "image/jpeg")
            self.assertTrue(compressed["dataUrl"].startswith("data:image/jpeg;base64,"))
            self.assertLessEqual(compressed["width"], 1280)

            md = f"验收图表见 [plot.png](file://{img_path}) 与不存在的 /etc/passwd.png"
            refs = extract_candidate_media_refs(md)
            self.assertTrue(any("plot.png" in r for r in refs))

            msgs = [
                {
                    "sessionId": f"agy:{VALID_SID}",
                    "stepIndex": 1,
                    "role": "assistant",
                    "status": "done",
                    "origin": "local",
                    "contentMd": md,
                    "tools": [],
                    "truncated": False,
                    "sourceCreatedAt": "2026-12-30T10:00:00Z",
                }
            ]
            attach_media_previews(msgs, f"agy:{VALID_SID}", local_workspace=str(ws))
            self.assertEqual(len(msgs[0].get("media") or []), 1)

            # Real ffmpeg 4-keyframe video preview smoke if ffmpeg is available
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg:
                vid_path = ws / "demo.mp4"
                res = subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        "testsrc=duration=3:size=320x180:rate=10",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        str(vid_path),
                    ],
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                if res.returncode == 0 and vid_path.exists():
                    previews = extract_media_previews(f"推理视频：{vid_path}", [ws])
                    self.assertEqual(len(previews), 4)
                    self.assertTrue(all(p["kind"] == "video_frame" for p in previews))
                    self.assertTrue(all(p["sourceVideo"] == "demo.mp4" for p in previews))
                    self.assertTrue(
                        all(p["dataUrl"].startswith("data:image/jpeg;base64,") for p in previews)
                    )

    def test_media_security_magic_bytes_bomb_null_byte_symlink_and_overbroad_roots(self) -> None:
        import struct

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()

            # 1) Disguised HLS playlist named .mp4 must be rejected by magic-byte check BEFORE ffprobe/ffmpeg runs
            fake_hls = ws / "evil.mp4"
            fake_hls.write_text("#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:1.0,\nhttp://169.254.169.254/latest\n", encoding="utf-8")
            with mock.patch("core.media.subprocess.run") as run_mock:
                self.assertEqual(extract_media_previews(f"video: {fake_hls}", [ws]), [])
                run_mock.assert_not_called()

            # 2) Disguised SVG named .png must be rejected without calling ffmpeg or returning raw SVG
            fake_svg = ws / "evil.png"
            fake_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', encoding="utf-8")
            with mock.patch("core.media.subprocess.run") as run_mock:
                self.assertIsNone(compress_local_image(fake_svg))
                run_mock.assert_not_called()

            # 3) Decompression bomb PNG header (20000x20000 = 400MP > 25MP limit) rejected hard without raw/ffmpeg fallback
            bomb_png = ws / "bomb.png"
            ihdr = struct.pack(">IIBBBBB", 20000, 20000, 8, 2, 0, 0, 0)
            bomb_png.write_bytes(b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00")
            with mock.patch("core.media.subprocess.run") as run_mock:
                self.assertIsNone(compress_local_image(bomb_png))
                run_mock.assert_not_called()

            # 4) %00 null byte in file:// URL returns None cleanly (no ValueError)
            self.assertIsNone(resolve_safe_media_path(f"file://{ws}/a%00.png", [ws]))

            # 5) Symlink changing target extension to non-media (.txt) is rejected post-realpath
            txt_file = ws / "secret.txt"
            txt_file.write_text("not a video", encoding="utf-8")
            link_mp4 = ws / "disguised.mp4"
            link_mp4.symlink_to(txt_file)
            self.assertIsNone(resolve_safe_media_path(str(link_mp4), [ws]))

            # 6) Overbroad roots (/, $HOME, /tmp) are never added to allowed_media_roots_for_session
            for overbroad in ("/", str(Path.home()), "/tmp"):
                roots = allowed_media_roots_for_session(f"codex:{VALID_SID}", local_workspace=overbroad)
                self.assertNotIn(Path(overbroad).resolve(), roots)

    def test_media_non_media_links_do_not_starve_cap_and_timeout_not_cached(self) -> None:
        import subprocess as _sp
        from core.media import _media_cache

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()
            links = "\n".join(f"[f{i}.py](file://{ws}/f{i}.py#L10)" for i in range(15))
            img = ws / "chart.png"
            vid = ws / "clip.mp4"
            md = f"{links}\n`file://{img}`\nvideo: {vid}"
            refs = extract_candidate_media_refs(md)
            self.assertEqual(len(refs), 2)
            self.assertTrue(any("chart.png" in r for r in refs))
            self.assertTrue(any("clip.mp4" in r for r in refs))

            # Transient ffmpeg TimeoutExpired must NOT poison _media_cache with []
            vid.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 40)
            _media_cache.clear()
            with (
                mock.patch("core.media.shutil.which", return_value="/usr/bin/ffmpeg"),
                mock.patch("core.media._probe_video_duration_sec", return_value=(10.0, False)),
                mock.patch("core.media.subprocess.run", side_effect=_sp.TimeoutExpired("ffmpeg", 5.0)),
            ):
                res = extract_media_previews(f"video: {vid}", [ws], budget_sec=8.0)
                self.assertEqual(res, [])
            self.assertNotIn(
                (str(vid.resolve()), vid.stat().st_ino, vid.stat().st_mtime_ns, vid.stat().st_size),
                _media_cache,
            )

            # Transient ffprobe TimeoutExpired must NOT permanently cache a 1-frame fallback
            fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
            with (
                mock.patch("core.media.shutil.which", return_value="/usr/bin/ffmpeg"),
                mock.patch("core.media._probe_video_duration_sec", return_value=(None, True)),
                mock.patch(
                    "core.media.subprocess.run",
                    return_value=mock.MagicMock(returncode=0, stdout=fake_jpeg),
                ),
            ):
                res2 = extract_media_previews(f"video: {vid}", [ws], budget_sec=8.0)
                self.assertEqual(len(res2), 1)
            self.assertNotIn(
                (str(vid.resolve()), vid.stat().st_ino, vid.stat().st_mtime_ns, vid.stat().st_size),
                _media_cache,
            )

    def test_redos_linear_time_agy_extract_and_tui_regexes_and_redactor_headers_and_fifo(self) -> None:
        from providers.agy.shared_server import _DIFF_CHECKBOX_RE, _NUMBERED_CHECKBOX_RE, _NUMBERED_OPT_RE

        # 1) Linear-time unclosed <USER_REQUEST> (no O(N^3) ReDoS)
        t0 = time.monotonic()
        extract_user_text("<USER_REQUEST>" + " " * 10000)
        self.assertLess(time.monotonic() - t0, 0.1)

        # 2) Linear-time TUI regexes on whitespace-padded line (no O(N^2) ReDoS)
        t1 = time.monotonic()
        bad_line = " " * 10000 + "x"
        for rx in (_DIFF_CHECKBOX_RE, _NUMBERED_CHECKBOX_RE, _NUMBERED_OPT_RE):
            self.assertIsNone(rx.match(bad_line))
        self.assertLess(time.monotonic() - t1, 0.1)

        # 3) Redactor catches hyphenated headers and sk_live_/npm_/pypi- prefixes
        raw = (
            "curl -H 'x-api-key: my_anthropic_proxy_secret_12345' https://api.example.com\n"
            "X-API-Key: supersecretvalue123456\n"
            "private-key: my_raw_private_key_12345\n"
            "stripe=sk_live_51NxYz1234567890abcdef npm=npm_1234567890abcdef1234567890 pypi=pypi-1234567890abcdef1234567890\n"
        )
        cleaned, _ = redact_text(raw)
        for leak in (
            "my_anthropic_proxy_secret_12345",
            "supersecretvalue123456",
            "my_raw_private_key_12345",
            "sk_live_51NxYz1234567890abcdef",
            "npm_1234567890abcdef1234567890",
            "pypi-1234567890abcdef1234567890",
        ):
            self.assertNotIn(leak, cleaned)

        # 4) agy store rejects FIFO without hanging (O_NONBLOCK + S_ISREG)
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td)
            tpath = brain / VALID_SID / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True)
            os.mkfifo(tpath)
            t2 = time.monotonic()
            msgs, _, max_step = read_recent_messages(VALID_SID, brain_dir=brain)
            self.assertLess(time.monotonic() - t2, 1.0)
            self.assertEqual(msgs, [])
            self.assertEqual(max_step, -1)

        # 5) ProviderRegistry.collect_health redacts personal home path in exception detail
        class _BoomProvider(_StubProvider):
            def health(self) -> ProviderHealth:
                raise OSError(f"cannot open {Path.home()}/secret/token.json")

        reg = ProviderRegistry([_BoomProvider("agy")])
        health = reg.collect_health()
        self.assertNotIn(str(Path.home()), health["agy"]["detail"])


if __name__ == "__main__":
    unittest.main()
