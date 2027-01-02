"""Unit tests for Cursor CLI (`cursor`) provider, store, and stream-json executor."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

# Ensure daemon/ is importable when invoked from repo root
_DAEMON_DIR = str(Path(__file__).resolve().parents[1])
if _DAEMON_DIR not in sys.path:
    sys.path.insert(0, _DAEMON_DIR)

from providers.cursor.executor import (  # noqa: E402
    MISSING_CLI_DETAIL,
    build_cursor_argv,
    resolve_cursor_bin,
)
from providers.cursor.provider import CursorProvider  # noqa: E402
from providers.cursor.store import (  # noqa: E402
    infer_workspace_from_slug,
    validate_session_id,
)

UUID_A = "11111111-2222-3333-4444-555555555555"
UUID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
UUID_C = "99999999-8888-7777-6666-555555555555"


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fp:
        for rec in records:
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as fp:
        for rec in records:
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _make_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestCursorStoreAndDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.fake_fs = self.root / "fakefs"
        (self.fake_fs / "srv" / "repos" / "demo-app").mkdir(parents=True, exist_ok=True)
        (self.fake_fs / "srv" / "repos" / "my_service").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_workspace_slug_inference(self) -> None:
        # Exact hyphenated directory match
        disp, local = infer_workspace_from_slug("srv-repos-demo-app", fs_root=self.fake_fs)
        self.assertEqual(local, str(self.fake_fs / "srv" / "repos" / "demo-app"))
        self.assertTrue(disp.endswith("srv/repos/demo-app"))

        # Underscore directory normalized to hyphen by Cursor
        disp2, local2 = infer_workspace_from_slug("srv-repos-my-service", fs_root=self.fake_fs)
        self.assertEqual(local2, str(self.fake_fs / "srv" / "repos" / "my_service"))
        self.assertTrue(disp2.endswith("srv/repos/my_service"))

        # Partial existing prefix -> display resolves prefix, local fails closed ("")
        disp3, local3 = infer_workspace_from_slug("srv-repos-deleted-repo", fs_root=self.fake_fs)
        self.assertEqual(local3, "")
        self.assertTrue(disp3.endswith("srv/repos/deleted-repo"))

        # Unresolvable / special slugs -> clean slug display, empty local workspace
        self.assertEqual(infer_workspace_from_slug("empty-window", fs_root=self.fake_fs), ("empty-window", ""))
        self.assertEqual(
            infer_workspace_from_slug("nonexistent-workspace-slug", fs_root=self.fake_fs),
            ("nonexistent-workspace-slug", ""),
        )
        # Path traversal slug rejected
        self.assertEqual(infer_workspace_from_slug("../etc/passwd", fs_root=self.fake_fs), ("", ""))

    def test_discovery_parsing_tools_turn_ended_and_redaction(self) -> None:
        secret_tok = "sk-" + "testTokenValue1234567890abcdef"
        jsonl_a = self.projects_dir / "srv-repos-demo-app" / "agent-transcripts" / UUID_A / f"{UUID_A}.jsonl"
        _write_jsonl(
            jsonl_a,
            [
                {
                    "role": "user",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": f"<user_query>\nInspect auth with API_KEY={secret_tok}\n</user_query>",
                            }
                        ]
                    },
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "Checking config file now."},
                            {
                                "type": "tool_use",
                                "id": "tu-1",
                                "name": "Read",
                                "input": {"path": "/srv/repos/demo-app/config.yaml"},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu-2",
                                "name": "Shell",
                                "input": {"command": f"curl -H 'Authorization: Bearer {secret_tok}' https://example.com"},
                            },
                        ]
                    },
                },
                {
                    "role": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu-1",
                                "content": f"token={secret_tok}\nport=8080",
                                "is_error": False,
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu-2",
                                "content": "HTTP 500 error",
                                "is_error": True,
                            },
                        ]
                    },
                },
                {"type": "turn_ended", "status": "success"},
            ],
        )

        # Second session with no user prompt (unnamed) ending in turn_ended error
        jsonl_b = self.projects_dir / "empty-window" / "agent-transcripts" / UUID_B / f"{UUID_B}.jsonl"
        _write_jsonl(
            jsonl_b,
            [
                {
                    "type": "turn_ended",
                    "status": "error",
                    "error": f"Upstream failed with password={secret_tok}",
                }
            ],
        )

        provider = CursorProvider(
            cursor_bin=str(self.root / "nonexistent-cursor-agent"),
            projects_dir=self.projects_dir,
            fs_root=self.fake_fs,
        )
        sessions = provider.list_active_sessions(limit=10)
        by_id = {s["sessionId"]: s for s in sessions}
        self.assertIn(f"cursor:{UUID_A}", by_id)
        self.assertIn(f"cursor:{UUID_B}", by_id)

        sa = by_id[f"cursor:{UUID_A}"]
        self.assertEqual(sa["agentType"], "cursor")
        self.assertNotIn(secret_tok, sa["title"])
        self.assertNotIn("<user_query>", sa["title"])
        self.assertIn("[REDACTED]", sa["title"])
        self.assertEqual(sa["stepCount"], 4)
        self.assertEqual(sa["runState"], "idle")
        self.assertEqual(sa["_localWorkspace"], str(self.fake_fs / "srv" / "repos" / "demo-app"))

        sb = by_id[f"cursor:{UUID_B}"]
        self.assertEqual(sb["title"], "(未命名会话)")
        self.assertEqual(sb["runState"], "error")
        self.assertEqual(sb["workspace"], "empty-window")
        self.assertEqual(sb["_localWorkspace"], "")
        self.assertNotIn(secret_tok, sb["lastPreview"])

        msgs_a, state_a, max_step_a = provider.read_recent_messages(UUID_A, limit=20)
        self.assertEqual(max_step_a, 3)
        self.assertEqual(len(msgs_a), 2)  # user + assistant (tool_result merged into assistant, success turn_ended silent)
        self.assertEqual(msgs_a[0]["sessionId"], f"cursor:{UUID_A}")
        self.assertEqual(msgs_a[0]["role"], "user")
        self.assertEqual(msgs_a[0]["stepIndex"], 0)
        self.assertNotIn(secret_tok, msgs_a[0]["contentMd"])

        asst = msgs_a[1]
        self.assertEqual(asst["role"], "assistant")
        self.assertEqual(asst["stepIndex"], 1)
        self.assertEqual(len(asst["tools"]), 2)
        self.assertEqual(asst["tools"][0]["name"], "Read")
        self.assertEqual(asst["tools"][0]["summary"], "config.yaml")
        self.assertEqual(asst["tools"][0]["status"], "done")
        self.assertIn("port=8080", asst["tools"][0]["outputPreview"])
        self.assertNotIn(secret_tok, asst["tools"][0]["outputPreview"])
        self.assertEqual(asst["tools"][1]["status"], "error")
        self.assertNotIn(secret_tok, asst["tools"][1]["summary"])
        self.assertGreater(state_a.offset, 0)

        msgs_b, _, _ = provider.read_recent_messages(UUID_B, limit=20)
        self.assertEqual(len(msgs_b), 1)
        self.assertEqual(msgs_b[0]["role"], "system")
        self.assertEqual(msgs_b[0]["status"], "error")
        self.assertNotIn(secret_tok, msgs_b[0]["contentMd"])

    def test_symlink_and_path_traversal_rejected(self) -> None:
        outside_file = self.root / "outside.jsonl"
        _write_jsonl(
            outside_file,
            [{"role": "user", "message": {"content": [{"type": "text", "text": "secret outside"}]}}],
        )

        # Symlinked jsonl file inside valid uuid dir
        sym_dir = self.projects_dir / "srv-repos-demo-app" / "agent-transcripts" / UUID_A
        sym_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(outside_file, sym_dir / f"{UUID_A}.jsonl")

        # Symlinked project directory
        outside_proj = self.root / "outside-proj"
        _write_jsonl(
            outside_proj / "agent-transcripts" / UUID_B / f"{UUID_B}.jsonl",
            [{"role": "user", "message": {"content": [{"type": "text", "text": "escaped"}]}}],
        )
        os.symlink(outside_proj, self.projects_dir / "symlink-proj")

        # Symlinked projects_dir root itself rejected
        sym_projects_root = self.root / "projects-symlink"
        os.symlink(outside_proj, sym_projects_root)
        provider_sym_root = CursorProvider(
            cursor_bin=str(self.root / "nonexistent-cursor-agent"),
            projects_dir=sym_projects_root,
        )
        self.assertEqual(provider_sym_root.list_active_sessions(limit=10), [])
        self.assertFalse(provider_sym_root.health().installed)

        provider = CursorProvider(
            cursor_bin=str(self.root / "nonexistent-cursor-agent"),
            projects_dir=self.projects_dir,
        )
        self.assertEqual(provider.list_active_sessions(limit=10), [])
        self.assertIsNone(provider.get_session_summary(UUID_A))
        self.assertIsNone(provider.get_session_summary(UUID_B))
        self.assertIsNone(provider.get_session_summary("../etc/passwd"))
        with self.assertRaises(ValueError):
            validate_session_id("../../escape")

    def test_incremental_tailing_and_same_inode_truncation_reset(self) -> None:
        jsonl = self.projects_dir / "srv-repos-demo-app" / "agent-transcripts" / UUID_C / f"{UUID_C}.jsonl"
        _write_jsonl(
            jsonl,
            [
                {"role": "user", "message": {"content": [{"type": "text", "text": "First prompt"}]}},
                {
                    "role": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "Running tool..."},
                            {"type": "tool_use", "id": "t1", "name": "Shell", "input": {"command": "echo ok"}},
                        ]
                    },
                },
            ],
        )
        orig_inode = jsonl.stat().st_ino

        provider = CursorProvider(
            cursor_bin=str(self.root / "nonexistent-cursor-agent"),
            projects_dir=self.projects_dir,
        )
        msgs1, st1, max1 = provider.read_recent_messages(UUID_C, limit=35)
        self.assertEqual(len(msgs1), 2)
        self.assertEqual(max1, 1)
        self.assertEqual(st1.inode, orig_inode)

        # No new data -> empty incremental read
        msgs_empty, st_same, max_empty = provider.read_incremental_messages(UUID_C, st1)
        self.assertEqual(msgs_empty, [])
        self.assertEqual(max_empty, -1)
        self.assertEqual(st_same.offset, st1.offset)

        # Append a tool_result + follow-up assistant reply + turn_ended
        _append_jsonl(
            jsonl,
            [
                {
                    "role": "user",
                    "message": {
                        "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok\n", "is_error": False}]
                    },
                },
                {"role": "assistant", "message": {"content": [{"type": "text", "text": "All done."}]}},
                {"type": "turn_ended", "status": "success"},
            ],
        )
        msgs2, st2, max2 = provider.read_incremental_messages(UUID_C, st1)
        self.assertEqual(max2, 4)
        self.assertGreater(st2.offset, st1.offset)
        # Re-emits updated assistant at stepIndex=1 (with outputPreview) + new assistant at stepIndex=3
        by_step = {m["stepIndex"]: m for m in msgs2}
        self.assertIn(1, by_step)
        self.assertEqual(by_step[1]["tools"][0]["outputPreview"], "ok")
        self.assertIn(3, by_step)
        self.assertEqual(by_step[3]["contentMd"], "All done.")

        # Half-written line without trailing newline must wait cleanly until flushed
        with jsonl.open("a", encoding="utf-8") as fp:
            fp.write('{"role": "assistant", "message": {"content": [{"type": "text", "text": "Partial')
        msgs_partial, st_partial, max_partial = provider.read_incremental_messages(UUID_C, st2)
        self.assertEqual(msgs_partial, [])
        self.assertEqual(max_partial, -1)
        self.assertEqual(st_partial.offset, st2.offset)

        with jsonl.open("a", encoding="utf-8") as fp:
            fp.write(' finished"}]}}\n')
        msgs_flushed, st_flushed, max_flushed = provider.read_incremental_messages(UUID_C, st_partial)
        self.assertEqual(max_flushed, 5)
        self.assertEqual(len(msgs_flushed), 1)
        self.assertEqual(msgs_flushed[0]["stepIndex"], 5)
        self.assertEqual(msgs_flushed[0]["contentMd"], "Partial finished")

        # Same-inode truncation reset (open with "r+" + truncate(0) preserves exact inode!)
        with jsonl.open("r+", encoding="utf-8") as fp:
            fp.seek(0)
            fp.truncate(0)
            fp.write(
                json.dumps(
                    {"role": "user", "message": {"content": [{"type": "text", "text": "Fresh after reset"}]}}
                )
                + "\n"
            )
            fp.flush()
        self.assertEqual(jsonl.stat().st_ino, orig_inode)
        self.assertLess(jsonl.stat().st_size, st_flushed.offset)

        msgs3, st3, max3 = provider.read_incremental_messages(UUID_C, st_flushed)
        self.assertEqual(max3, 0)
        self.assertEqual(len(msgs3), 1)
        self.assertEqual(msgs3[0]["stepIndex"], 0)
        self.assertEqual(msgs3[0]["contentMd"], "Fresh after reset")
        self.assertEqual(st3.inode, orig_inode)
        self.assertEqual(st3.offset, jsonl.stat().st_size)


class TestCursorBinaryResolutionAndExecutor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.projects_dir = self.fake_home / ".cursor" / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dangling_symlink_detected_as_not_installed(self) -> None:
        local_bin = self.fake_home / ".local" / "bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        missing_target = self.fake_home / ".local" / "share" / "cursor-agent" / "versions" / "2026.01.01" / "cursor-agent"
        dangling_ca = local_bin / "cursor-agent"
        dangling_ag = local_bin / "agent"
        os.symlink(missing_target, dangling_ca)
        os.symlink(missing_target, dangling_ag)

        # Direct dangling symlink resolution returns None
        self.assertIsNone(resolve_cursor_bin(str(dangling_ca)))
        self.assertIsNone(
            resolve_cursor_bin("cursor-agent", home_dir=self.fake_home, search_path=str(local_bin))
        )

        # Without transcripts: installed=False, ready=False, can_send_prompt=False
        provider_empty = CursorProvider(
            cursor_bin="cursor-agent",
            projects_dir=self.projects_dir,
            home_dir=self.fake_home,
            search_path=str(local_bin),
        )
        h_empty = provider_empty.health()
        self.assertFalse(h_empty.installed)
        self.assertFalse(h_empty.ready)
        self.assertFalse(h_empty.capabilities.can_send_prompt)
        self.assertEqual(h_empty.detail, MISSING_CLI_DETAIL)

        # With existing transcripts + dangling symlink: installed=True, ready=False, can_send_prompt=False
        jsonl = self.projects_dir / "empty-window" / "agent-transcripts" / UUID_A / f"{UUID_A}.jsonl"
        _write_jsonl(jsonl, [{"role": "user", "message": {"content": [{"type": "text", "text": "hi"}]}}])

        h_browse = provider_empty.health()
        self.assertTrue(h_browse.installed)
        self.assertFalse(h_browse.ready)
        self.assertFalse(h_browse.capabilities.can_send_prompt)
        self.assertEqual(h_browse.detail, MISSING_CLI_DETAIL)

        # run_prompt fails closed cleanly
        ok, err = provider_empty.run_prompt(UUID_A, str(self.workspace), "hello", mode="accept-edits")
        self.assertFalse(ok)
        self.assertEqual(err, MISSING_CLI_DETAIL)

    def test_versions_directory_fallback_picks_newest_executable(self) -> None:
        versions = self.fake_home / ".local" / "share" / "cursor-agent" / "versions"
        old_bin = _make_executable(versions / "2026.01.01-old" / "cursor-agent", "#!/bin/sh\nexit 0\n")
        new_bin = _make_executable(versions / "2026.12.01-new" / "cursor-agent", "#!/bin/sh\nexit 0\n")
        os.utime(old_bin, (1_700_000_000, 1_700_000_000))
        os.utime(new_bin, (1_750_000_000, 1_750_000_000))

        # Put a dangling symlink in ~/.local/bin to verify fallback continues to versions/*
        local_bin = self.fake_home / ".local" / "bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        os.symlink(versions / "deleted-ver" / "cursor-agent", local_bin / "cursor-agent")

        resolved = resolve_cursor_bin("cursor-agent", home_dir=self.fake_home, search_path=str(local_bin))
        self.assertEqual(resolved, str(new_bin))

    def test_strict_mode_allowlist_and_never_passes_force_or_yolo(self) -> None:
        argv_edit = build_cursor_argv("/usr/bin/cursor-agent", UUID_A, "fix bug", mode="accept-edits")
        self.assertEqual(
            argv_edit,
            [
                "/usr/bin/cursor-agent",
                "--resume",
                UUID_A,
                "--print",
                "--output-format",
                "stream-json",
                "--",
                "fix bug",
            ],
        )
        self.assertNotIn("--mode", argv_edit)
        for forbidden in ("--force", "-f", "--yolo", "--dangerously-skip-permissions"):
            self.assertNotIn(forbidden, argv_edit)

        argv_plan = build_cursor_argv("/usr/bin/cursor-agent", UUID_A, "plan refactor", mode="plan")
        self.assertIn("--mode", argv_plan)
        idx = argv_plan.index("--mode")
        self.assertEqual(argv_plan[idx + 1], "plan")
        for forbidden in ("--force", "-f", "--yolo", "--dangerously-skip-permissions"):
            self.assertNotIn(forbidden, argv_plan)

        for bad_mode in ("yolo", "force", "full-auto", "plan --force", ""):
            with self.assertRaises(ValueError):
                build_cursor_argv("/usr/bin/cursor-agent", UUID_A, "hi", mode=bad_mode)

    def test_fake_cursor_agent_stream_json_execution_and_env_sanitization(self) -> None:
        capture_file = self.root / "capture.json"
        secret_inline = "sk-" + "secret1234567890abcdef"
        fake_bin = _make_executable(
            self.root / "bin" / "cursor-agent",
            f"""#!/usr/bin/env python3
import json, os, sys, time

capture = {{
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "has_bridge_env": any(k.startswith("BRIDGE_") for k in os.environ),
    "has_agy_env": any(k.startswith("ANTIGRAVITY_") for k in os.environ),
}}
with open({str(capture_file)!r}, "w", encoding="utf-8") as fp:
    json.dump(capture, fp)

print(json.dumps({{"type": "system", "subtype": "init", "session_id": "{UUID_A}"}}), flush=True)
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Part 1 with {secret_inline}. "}}]}}}}), flush=True)
print(json.dumps({{"type": "tool_call", "subtype": "started", "call_id": "c1", "tool_call": {{"shellToolCall": {{"args": {{"command": "pytest -q"}}}}}}}}), flush=True)
time.sleep(0.55)
print(json.dumps({{"type": "tool_call", "subtype": "completed", "call_id": "c1", "tool_call": {{"shellToolCall": {{"args": {{"command": "pytest -q"}}, "result": {{"success": {{"stdout": "1 passed"}}}}}}}}}}), flush=True)
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Part 2 complete."}}]}}}}), flush=True)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "Part 1 + Part 2"}}), flush=True)
sys.stderr.write("minor stderr diagnostic\\n")
sys.stderr.flush()
""",
        )

        drafts: list[tuple[str, dict[str, Any] | None]] = []

        def on_draft(sk: str, draft: dict[str, Any] | None) -> None:
            drafts.append((sk, draft))

        provider = CursorProvider(
            cursor_bin=str(fake_bin),
            projects_dir=self.projects_dir,
            on_draft_update=on_draft,
        )

        health = provider.health()
        self.assertTrue(health.installed)
        self.assertTrue(health.ready)
        self.assertTrue(health.capabilities.can_send_prompt)
        self.assertTrue(health.capabilities.can_cancel)
        self.assertTrue(health.capabilities.can_stream_draft)
        self.assertFalse(health.capabilities.can_live_sync_desktop)

        # Inject sensitive env vars into parent process temporarily to verify stripping
        prev_bridge = os.environ.get("BRIDGE_API_KEY")
        prev_agy = os.environ.get("ANTIGRAVITY_TEST_TOKEN")
        os.environ["BRIDGE_API_KEY"] = "super-secret-bridge-key"
        os.environ["ANTIGRAVITY_TEST_TOKEN"] = "super-secret-agy-token"
        try:
            ok, info = provider.run_prompt(
                native_id=UUID_A,
                workspace=str(self.workspace),
                prompt_text="- review module",
                mode="plan",
                command_id="cmd-123",
            )
        finally:
            if prev_bridge is None:
                os.environ.pop("BRIDGE_API_KEY", None)
            else:
                os.environ["BRIDGE_API_KEY"] = prev_bridge
            if prev_agy is None:
                os.environ.pop("ANTIGRAVITY_TEST_TOKEN", None)
            else:
                os.environ["ANTIGRAVITY_TEST_TOKEN"] = prev_agy

        self.assertTrue(ok, f"Expected success, got: {info}")
        self.assertEqual(info, "end_turn")
        self.assertEqual(provider.active_count(), 0)
        self.assertFalse(provider.is_running(UUID_A))

        captured = json.loads(capture_file.read_text(encoding="utf-8"))
        self.assertFalse(captured["has_bridge_env"])
        self.assertFalse(captured["has_agy_env"])
        self.assertEqual(captured["cwd"], str(self.workspace.resolve()))
        self.assertEqual(
            captured["argv"],
            ["--resume", UUID_A, "--print", "--output-format", "stream-json", "--mode", "plan", "--", "- review module"],
        )

        # Verify canonical session key & redacted real-time drafts
        self.assertGreaterEqual(len(drafts), 2)
        self.assertTrue(all(sk == f"cursor:{UUID_A}" for sk, _ in drafts))
        last_draft = drafts[-1][1]
        assert last_draft is not None
        self.assertIn("Part 1", last_draft["contentMd"])
        self.assertIn("Part 2 complete.", last_draft["contentMd"])
        self.assertNotIn(secret_inline, last_draft["contentMd"])
        self.assertEqual(len(last_draft["tools"]), 1)
        self.assertEqual(last_draft["tools"][0]["name"], "shell")
        self.assertEqual(last_draft["tools"][0]["summary"], "pytest -q")
        self.assertEqual(last_draft["tools"][0]["status"], "done")
        self.assertEqual(last_draft["tools"][0]["outputPreview"], "1 passed")

    def test_cancel_terminates_process_group_cleanly(self) -> None:
        ready_flag = self.root / "started.flag"
        fake_bin = _make_executable(
            self.root / "bin" / "slow-cursor-agent",
            f"""#!/usr/bin/env python3
import json, pathlib, subprocess, sys, time

# Spawn a child process in the same process group to confirm PGID teardown
child = subprocess.Popen(["sleep", "30"])
pathlib.Path({str(ready_flag)!r}).write_text(str(child.pid), encoding="utf-8")
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Working..."}}]}}}}), flush=True)
time.sleep(30)
""",
        )

        provider = CursorProvider(cursor_bin=str(fake_bin), projects_dir=self.projects_dir)
        result_holder: list[tuple[bool, str]] = []

        def _worker() -> None:
            res = provider.run_prompt(
                native_id=UUID_B,
                workspace=str(self.workspace),
                prompt_text="long task",
                mode="accept-edits",
            )
            result_holder.append(res)

        t = threading.Thread(target=_worker)
        t.start()

        deadline = time.monotonic() + 5.0
        while not ready_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready_flag.exists(), "Fake cursor-agent did not start in time")
        child_pid = int(ready_flag.read_text(encoding="utf-8").strip())
        self.assertTrue(provider.is_running(UUID_B))
        self.assertEqual(provider.active_count(), 1)

        self.assertTrue(provider.cancel(UUID_B))
        t.join(timeout=8.0)
        self.assertFalse(t.is_alive(), "run_prompt thread did not exit after cancel()")
        self.assertEqual(len(result_holder), 1)
        ok, msg = result_holder[0]
        self.assertFalse(ok)
        self.assertIn("取消", msg)
        self.assertEqual(provider.active_count(), 0)

        # Verify grandchild process in the same process group was also reaped
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_stream_json_error_result_and_pre_cancel(self) -> None:
        fake_err_bin = _make_executable(
            self.root / "bin" / "err-cursor-agent",
            """#!/usr/bin/env python3
import json
print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "error": "rate limit exceeded"}), flush=True)
""",
        )
        provider = CursorProvider(cursor_bin=str(fake_err_bin), projects_dir=self.projects_dir)

        # Pre-cancelled skips spawning completely
        ok_pre, msg_pre = provider.run_prompt(
            UUID_A, str(self.workspace), "noop", is_pre_cancelled=lambda: True
        )
        self.assertFalse(ok_pre)
        self.assertIn("取消", msg_pre)

        # Stream error result surfaces cleanly
        ok_err, msg_err = provider.run_prompt(UUID_A, str(self.workspace), "trigger error")
        self.assertFalse(ok_err)
        self.assertIn("rate limit exceeded", msg_err)

        # Invalid mode rejected fail-closed
        ok_mode, msg_mode = provider.run_prompt(UUID_A, str(self.workspace), "hi", mode="yolo")
        self.assertFalse(ok_mode)
        self.assertIn("不允许", msg_mode)

    def test_cursor_extract_user_text_linear_time_redos_guard(self) -> None:
        from providers.cursor.store import _extract_user_text

        t0 = time.monotonic()
        _extract_user_text("<user_query>" + " " * 10000)
        self.assertLess(time.monotonic() - t0, 0.1)
        self.assertEqual(_extract_user_text("<user_query>\n  hello \n</user_query>"), "hello")


if __name__ == "__main__":
    unittest.main()
