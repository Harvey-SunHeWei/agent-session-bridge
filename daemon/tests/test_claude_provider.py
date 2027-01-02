"""Comprehensive unit tests for the Claude Code (`claude`) provider (store, executor, provider)."""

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
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.models import TranscriptTailState, make_session_key
from providers.claude import ClaudeProvider
from providers.claude.executor import ClaudeExecutor, resolve_claude_bin
from providers.claude.store import (
    _summary_cache,
    detect_active_claude_sessions,
    find_active_claude_pid,
    get_session_summary,
    list_active_sessions,
    parse_claude_lines,
    read_incremental_messages,
    read_recent_messages,
    resolve_session_path,
    validate_session_id,
)
from providers.registry import ProviderRegistry

SID_1 = "11111111-1111-4111-8111-111111111111"
SID_2 = "22222222-2222-4222-8222-222222222222"
SID_3 = "33333333-3333-4333-8333-333333333333"
SID_4 = "44444444-4444-4444-8444-444444444444"
SID_SIDE = "55555555-5555-4555-8555-555555555555"
SID_EMPTY = "66666666-6666-4666-8666-666666666666"


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"
    path.write_text(content, encoding="utf-8")


def _make_fake_claude_script(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body.lstrip("\n"), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _mk_fake_proc(
    proc_root: Path,
    pid: int,
    comm: str,
    argv: list[str] | None = None,
    fd_targets: dict[str, str] | None = None,
    status_state: str = "S (sleeping)",
) -> Path:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
    if argv is not None:
        (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in argv) + b"\x00")
    (pdir / "status").write_text(f"Name:\t{comm}\nState:\t{status_state}\n", encoding="utf-8")
    if fd_targets:
        fd_dir = pdir / "fd"
        fd_dir.mkdir(exist_ok=True)
        for fd_name, target in fd_targets.items():
            (fd_dir / fd_name).symlink_to(target)
    return pdir


class ClaudeStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        _summary_cache.clear()

    def test_validate_session_id_and_reject_symlinks_and_traversal(self) -> None:
        self.assertEqual(validate_session_id(SID_1), SID_1)
        for bad in ("", "../etc/passwd", "../../secret", "/tmp/a", "a/b", "a\\b", "ab"):
            with self.assertRaises(ValueError):
                validate_session_id(bad)
            with self.assertRaises(ValueError):
                resolve_session_path(bad)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects = root / "projects"
            outside = root / "outside"
            projects.mkdir()
            outside.mkdir()
            outside_file = outside / f"{SID_1}.jsonl"
            _write_jsonl(
                outside_file,
                [{"type": "user", "cwd": "/tmp/x", "message": {"role": "user", "content": "hi"}}],
            )

            # 1. Symlinked session .jsonl inside a normal project dir
            proj = projects / "-tmp-x"
            proj.mkdir()
            (proj / f"{SID_1}.jsonl").symlink_to(outside_file)

            self.assertEqual(list_active_sessions(projects_dir=projects, sessions_dir=root / "s", proc_root=root / "p"), [])
            self.assertIsNone(get_session_summary(SID_1, projects_dir=projects, sessions_dir=root / "s", proc_root=root / "p"))
            with self.assertRaises(ValueError):
                resolve_session_path(SID_1, projects_dir=projects)
            with self.assertRaises(ValueError):
                read_recent_messages(SID_1, projects_dir=projects)

            # 2. Symlinked project directory
            outside_proj = outside / "proj_dir"
            outside_proj.mkdir()
            _write_jsonl(
                outside_proj / f"{SID_2}.jsonl",
                [{"type": "user", "cwd": "/tmp/y", "message": {"role": "user", "content": "yo"}}],
            )
            (projects / "evil-link").symlink_to(outside_proj)

            self.assertEqual(list_active_sessions(projects_dir=projects, sessions_dir=root / "s", proc_root=root / "p"), [])
            with self.assertRaises(ValueError):
                resolve_session_path(SID_2, projects_dir=projects)

            # 3. Symlinked projects_dir root itself
            sym_projects = root / "sym_projects"
            sym_projects.symlink_to(projects)
            with self.assertRaises(ValueError):
                resolve_session_path(SID_1, projects_dir=sym_projects)
            self.assertEqual(list_active_sessions(projects_dir=sym_projects, sessions_dir=root / "s", proc_root=root / "p"), [])

    def test_discovery_filters_sidechains_and_empty_and_extracts_titles_and_real_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects = root / "projects"
            sessions_dir = root / "sessions"
            proc_root = root / "proc"
            sessions_dir.mkdir()
            proc_root.mkdir()

            # Real cwd contains hyphens (cannot be recovered accurately by reversing slug!)
            real_cwd = "/tmp/my-cool-app/sub-dir"
            proj_dir = projects / "-tmp-my-cool-app-sub-dir"

            # Session 1: multiple ai-title -> pick latest; inline isSidechain & isMeta ignored
            _write_jsonl(
                proj_dir / f"{SID_1}.jsonl",
                [
                    {
                        "type": "user",
                        "isMeta": True,
                        "cwd": real_cwd,
                        "timestamp": "2026-12-30T01:00:00Z",
                        "message": {"role": "user", "content": "Base directory for this skill: /x"},
                    },
                    {
                        "type": "user",
                        "isSidechain": False,
                        "cwd": real_cwd,
                        "timestamp": "2026-12-30T01:00:01Z",
                        "message": {"role": "user", "content": "First real user prompt"},
                    },
                    {
                        "type": "assistant",
                        "isSidechain": False,
                        "cwd": real_cwd,
                        "timestamp": "2026-12-30T01:00:02Z",
                        "message": {
                            "id": "msg_1",
                            "content": [{"type": "thinking", "thinking": "internal thought"}],
                        },
                    },
                    {
                        "type": "assistant",
                        "isSidechain": False,
                        "cwd": real_cwd,
                        "timestamp": "2026-12-30T01:00:03Z",
                        "message": {
                            "id": "msg_1",
                            "content": [{"type": "text", "text": "Latest assistant preview"}],
                        },
                    },
                    {
                        "type": "user",
                        "isSidechain": True,
                        "cwd": real_cwd,
                        "timestamp": "2026-12-30T01:00:04Z",
                        "message": {"role": "user", "content": "Subagent branch ignored"},
                    },
                    {"type": "ai-title", "sessionId": SID_1, "aiTitle": "Old AI Title"},
                    {"type": "last-prompt", "sessionId": SID_1, "lastPrompt": "Fallback last prompt"},
                    {"type": "ai-title", "sessionId": SID_1, "aiTitle": "Latest AI Title"},
                ],
            )

            # Session 2: no ai-title -> prefer lastPrompt over first user text
            _write_jsonl(
                proj_dir / f"{SID_2}.jsonl",
                [
                    {
                        "type": "user",
                        "cwd": f"{Path.home()}/repo-two",
                        "timestamp": "2026-12-30T02:00:00Z",
                        "message": {"role": "user", "content": "Initial question"},
                    },
                    {"type": "last-prompt", "sessionId": SID_2, "lastPrompt": "Refined Last Prompt"},
                ],
            )

            # Session 3: no ai-title, no last-prompt -> first real user text
            _write_jsonl(
                proj_dir / f"{SID_3}.jsonl",
                [
                    {
                        "type": "user",
                        "cwd": "/tmp/ws3",
                        "timestamp": "2026-12-30T03:00:00Z",
                        "message": {"role": "user", "content": [{"type": "text", "text": "First Line Title\nMore lines"}]},
                    },
                ],
            )

            # Session 4: assistant-only -> fallback "(未命名会话)"
            _write_jsonl(
                proj_dir / f"{SID_4}.jsonl",
                [
                    {
                        "type": "assistant",
                        "cwd": "/tmp/ws4",
                        "timestamp": "2026-12-30T00:30:00Z",
                        "message": {"id": "m4", "content": [{"type": "text", "text": "Hello"}]},
                    },
                ],
            )

            # Sidechain-only top-level file -> MUST be filtered out
            _write_jsonl(
                proj_dir / f"{SID_SIDE}.jsonl",
                [
                    {
                        "type": "user",
                        "isSidechain": True,
                        "cwd": real_cwd,
                        "timestamp": "2026-12-30T04:00:00Z",
                        "message": {"role": "user", "content": "Sidechain task"},
                    },
                    {
                        "type": "assistant",
                        "isSidechain": True,
                        "cwd": real_cwd,
                        "timestamp": "2026-12-30T04:00:01Z",
                        "message": {"id": "ms", "content": [{"type": "text", "text": "Sidechain reply"}]},
                    },
                ],
            )

            # Nested subagent file under <sid>/subagents/ -> MUST NOT be discovered
            _write_jsonl(
                proj_dir / SID_1 / "subagents" / "agent-a1234567890.jsonl",
                [
                    {
                        "type": "user",
                        "cwd": real_cwd,
                        "timestamp": "2026-12-30T05:00:00Z",
                        "message": {"role": "user", "content": "Nested subagent"},
                    },
                ],
            )

            # Metadata-only + thinking-only file -> MUST be filtered out
            _write_jsonl(
                proj_dir / f"{SID_EMPTY}.jsonl",
                [
                    {"type": "file-history-snapshot", "messageId": "x", "snapshot": {}},
                    {"type": "mode", "mode": "acceptEdits", "sessionId": SID_EMPTY},
                    {
                        "type": "assistant",
                        "cwd": real_cwd,
                        "timestamp": "2026-12-30T04:30:00Z",
                        "message": {"id": "m_think", "content": [{"type": "thinking", "thinking": "only thought"}]},
                    },
                ],
            )

            # 0-byte empty file -> MUST be filtered out
            (proj_dir / "77777777-7777-4777-8777-777777777777.jsonl").write_text("", encoding="utf-8")

            # Mark SID_1 as actively held via ~/.claude/sessions/<pid>.json + live claude in fake proc
            _mk_fake_proc(proc_root, 41001, "claude", ["claude"])
            (sessions_dir / "41001.json").write_text(
                json.dumps({"pid": 41001, "sessionId": SID_1, "cwd": real_cwd}),
                encoding="utf-8",
            )
            # Mark SID_2 with a stale/dead PID -> must stay idle
            (sessions_dir / "49999.json").write_text(
                json.dumps({"pid": 49999, "sessionId": SID_2, "cwd": real_cwd}),
                encoding="utf-8",
            )

            found = list_active_sessions(
                limit=10,
                projects_dir=projects,
                sessions_dir=sessions_dir,
                proc_root=proc_root,
            )
            by_id = {s["sessionId"]: s for s in found}
            self.assertEqual(set(by_id.keys()), {SID_1, SID_2, SID_3, SID_4})
            self.assertNotIn(SID_SIDE, by_id)
            self.assertNotIn(SID_EMPTY, by_id)
            self.assertIsNone(get_session_summary(SID_SIDE, projects_dir=projects, sessions_dir=sessions_dir, proc_root=proc_root))
            self.assertIsNone(get_session_summary(SID_EMPTY, projects_dir=projects, sessions_dir=sessions_dir, proc_root=proc_root))

            # SID_1 running -> sorted first despite older timestamp than SID_3
            self.assertEqual(found[0]["sessionId"], SID_1)
            self.assertEqual(by_id[SID_1]["runState"], "running")
            self.assertEqual(by_id[SID_1]["title"], "Latest AI Title")
            self.assertEqual(by_id[SID_1]["workspace"], real_cwd)
            self.assertEqual(by_id[SID_1]["_localWorkspace"], real_cwd)
            self.assertEqual(by_id[SID_1]["stepCount"], 2)
            self.assertEqual(by_id[SID_1]["lastPreview"], "Latest assistant preview")
            self.assertEqual(by_id[SID_1]["sourceUpdatedAt"], "2026-12-30T01:00:03Z")

            self.assertEqual(by_id[SID_2]["runState"], "idle")
            self.assertEqual(by_id[SID_2]["title"], "Refined Last Prompt")
            self.assertEqual(by_id[SID_2]["workspace"], "~/repo-two")
            self.assertEqual(by_id[SID_2]["_localWorkspace"], f"{Path.home()}/repo-two")

            self.assertEqual(by_id[SID_3]["title"], "First Line Title")
            self.assertEqual(by_id[SID_4]["title"], "(未命名会话)")

            # Extra opted-in session retained even when limit=1
            limited = list_active_sessions(
                limit=1,
                projects_dir=projects,
                sessions_dir=sessions_dir,
                proc_root=proc_root,
                extra_native_ids={SID_4},
            )
            self.assertEqual([s["sessionId"] for s in limited], [SID_1, SID_4])

    def test_incremental_tailing_tool_pairing_partial_lines_and_truncation_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            projects = Path(td) / "projects"
            fpath = projects / "-tmp-ws" / f"{SID_1}.jsonl"
            fpath.parent.mkdir(parents=True)

            l0 = json.dumps(
                {
                    "type": "user",
                    "cwd": "/tmp/ws",
                    "timestamp": "2026-12-30T01:00:00Z",
                    "message": {"role": "user", "content": "Run checks"},
                }
            )
            l_think = json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-12-30T01:00:01Z",
                    "message": {"id": "m1", "content": [{"type": "thinking", "thinking": "hmm"}]},
                }
            )
            l_text = json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-12-30T01:00:02Z",
                    "message": {"id": "m1", "content": [{"type": "text", "text": "Running two tools."}]},
                }
            )
            l_tu1 = json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-12-30T01:00:03Z",
                    "message": {
                        "id": "m1",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_A",
                                "name": "Read",
                                "input": {"file_path": "/tmp/ws/app.py"},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu_B",
                                "name": "Bash",
                                "input": {"command": "pytest -q"},
                            },
                        ],
                    },
                }
            )
            # Out-of-order tool_results: tu_B errors first, then tu_A succeeds with list content
            l_tr_b = json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-12-30T01:00:04Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_B",
                                "is_error": True,
                                "content": "FAILED test_x",
                            }
                        ],
                    },
                }
            )
            l_tr_a = json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-12-30T01:00:05Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_A",
                                "is_error": False,
                                "content": [{"type": "text", "text": "line1"}, {"type": "text", "text": "line2"}],
                            }
                        ],
                    },
                }
            )
            l_done = json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-12-30T01:00:06Z",
                    "message": {"id": "m2", "content": [{"type": "text", "text": "Done."}]},
                }
            )

            # Write initial lines + half-written l_tr_b (no trailing newline)
            initial_complete = "\n".join([l0, l_think, l_text, l_tu1]) + "\n"
            fpath.write_text(initial_complete + l_tr_b[:25], encoding="utf-8")

            msgs1, st1, max1 = read_recent_messages(SID_1, limit=20, projects_dir=projects)
            self.assertEqual(len(msgs1), 2)
            self.assertEqual(max1, 1)
            self.assertEqual(st1.offset, len(initial_complete.encode("utf-8")))
            self.assertEqual(msgs1[0]["role"], "user")
            self.assertEqual(msgs1[0]["stepIndex"], 0)
            self.assertEqual(msgs1[1]["role"], "assistant")
            self.assertEqual(msgs1[1]["stepIndex"], 1)
            self.assertEqual(msgs1[1]["contentMd"], "Running two tools.")
            self.assertEqual(len(msgs1[1]["tools"]), 2)
            self.assertEqual(msgs1[1]["tools"][0]["name"], "Read")
            self.assertEqual(msgs1[1]["tools"][0]["summary"], "app.py")
            self.assertEqual(msgs1[1]["tools"][0]["status"], "running")
            self.assertEqual(msgs1[1]["tools"][1]["name"], "Bash")
            self.assertEqual(msgs1[1]["tools"][1]["summary"], "pytest -q")

            # Finish partial l_tr_b + append l_tr_a
            with fpath.open("ab") as fh:
                fh.write((l_tr_b[25:] + "\n" + l_tr_a + "\n").encode("utf-8"))

            msgs2, st2, max2 = read_incremental_messages(SID_1, st1, projects_dir=projects)
            self.assertEqual(len(msgs2), 1)
            self.assertEqual(msgs2[0]["stepIndex"], 1)
            self.assertEqual(max2, 1)
            # Paired by tool_use_id even though tu_B arrived before tu_A
            self.assertEqual(msgs2[0]["tools"][0]["status"], "done")
            self.assertEqual(msgs2[0]["tools"][0]["outputPreview"], "line1\nline2")
            self.assertEqual(msgs2[0]["tools"][1]["status"], "error")
            self.assertEqual(msgs2[0]["tools"][1]["outputPreview"], "FAILED test_x")

            # Append next assistant turn
            with fpath.open("ab") as fh:
                fh.write((l_done + "\n").encode("utf-8"))

            msgs3, st3, max3 = read_incremental_messages(SID_1, st2, projects_dir=projects)
            self.assertEqual(len(msgs3), 1)
            self.assertEqual(msgs3[0]["stepIndex"], 2)
            self.assertEqual(msgs3[0]["contentMd"], "Done.")
            self.assertEqual(max3, 2)

            # Same-inode truncation/compaction (in-place truncate with same inode!)
            old_inode = fpath.stat().st_ino
            compacted = json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-12-30T02:00:00Z",
                    "message": {"role": "user", "content": "After compact"},
                }
            ) + "\n"
            with fpath.open("r+b") as fh:
                fh.seek(0)
                fh.write(compacted.encode("utf-8"))
                fh.truncate()
            self.assertEqual(fpath.stat().st_ino, old_inode)

            msgs4, st4, max4 = read_incremental_messages(SID_1, st3, projects_dir=projects)
            self.assertEqual(len(msgs4), 1)
            self.assertEqual(msgs4[0]["stepIndex"], 0)
            self.assertEqual(msgs4[0]["contentMd"], "After compact")
            self.assertEqual(max4, 0)
            self.assertEqual(st4.offset, len(compacted.encode("utf-8")))

            # Atomic rename replacement (new inode, even with larger size) -> resets cleanly
            tmp_replace = fpath.with_suffix(".jsonl.tmp")
            replaced = json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-12-30T03:00:00Z",
                    "message": {"role": "user", "content": "After atomic replace with longer text"},
                }
            ) + "\n"
            tmp_replace.write_text(replaced, encoding="utf-8")
            os.replace(tmp_replace, fpath)
            self.assertNotEqual(fpath.stat().st_ino, st4.inode)

            msgs5, st5, max5 = read_incremental_messages(SID_1, st4, projects_dir=projects)
            self.assertEqual(len(msgs5), 1)
            self.assertEqual(msgs5[0]["stepIndex"], 0)
            self.assertEqual(msgs5[0]["contentMd"], "After atomic replace with longer text")
            self.assertEqual(max5, 0)
            self.assertEqual(st5.inode, fpath.stat().st_ino)

    def test_fast_tail_skip_equivalence_and_avoids_redacting_discarded_turns(self) -> None:
        lines: list[str] = []
        for turn in range(60):
            lines.append(
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": f"2026-12-30T00:{turn:02d}:00Z",
                        "message": {
                            "role": "user",
                            "content": f"turn {turn} token=ghp_1234567890abcdef1234567890",
                        },
                    }
                )
            )
            lines.append(
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": f"2026-12-30T00:{turn:02d}:01Z",
                        "message": {
                            "id": f"m_{turn}",
                            "content": [
                                {"type": "text", "text": f"reply {turn}"},
                                {
                                    "type": "tool_use",
                                    "id": f"tu_{turn}",
                                    "name": "Bash",
                                    "input": {"command": f"echo sk-1234567890abcdefghijklmno_{turn}"},
                                },
                            ],
                        },
                    }
                )
            )
            lines.append(
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": f"2026-12-30T00:{turn:02d}:02Z",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": f"tu_{turn}",
                                    "is_error": False,
                                    "content": f"api_key=\"secret_val_{turn:04d}\"",
                                }
                            ],
                        },
                    }
                )
            )

        full_msgs, full_last, full_cursor, full_max, full_mid, full_tids = parse_claude_lines(
            SID_1, lines
        )

        # Wrap redact_text to verify historical discarded turns are NEVER passed to redact_text
        from providers.claude import store as claude_store

        orig_redact = claude_store.redact_text
        call_count = 0

        def counting_redact(text: str, max_chars: int = 12000) -> tuple[str, bool]:
            nonlocal call_count
            call_count += 1
            return orig_redact(text, max_chars=max_chars)

        with mock.patch.object(claude_store, "redact_text", side_effect=counting_redact):
            fast_msgs, fast_last, fast_cursor, fast_max, fast_mid, fast_tids = parse_claude_lines(
                SID_1, lines, tail_limit=10
            )

        self.assertEqual(fast_msgs, full_msgs[-10:])
        self.assertEqual(fast_last, full_last)
        self.assertEqual(fast_cursor, full_cursor)
        self.assertEqual(fast_max, full_max)
        self.assertEqual(fast_mid, full_mid)
        self.assertEqual(fast_tids, full_tids)
        # Only ~5 turns (10 messages * ~2 redactions = ~20 calls), far fewer than 60 turns (~240 calls)
        self.assertLess(call_count, 40)

        dumped = json.dumps(fast_msgs, ensure_ascii=False)
        self.assertNotIn("ghp_1234567890abcdef", dumped)
        self.assertNotIn("sk-1234567890abcdef", dumped)
        self.assertNotIn("secret_val_0059", dumped)

    def test_cursor_fallback_pairing_and_secret_redaction_in_summary(self) -> None:
        lines = [
            json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-12-30T01:00:00Z",
                    "message": {
                        "content": [
                            {"type": "tool_use", "name": "Bash", "input": {"command": "echo ok"}},
                            {"type": "tool_use", "name": "Bash", "input": {"command": "exit 1"}},
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-12-30T01:00:01Z",
                    "message": {"content": [{"type": "tool_result", "is_error": False, "content": "first out"}]},
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-12-30T01:00:02Z",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "is_error": True,
                                "content": "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
                            }
                        ]
                    },
                }
            ),
        ]
        msgs, _, _, _, _, _ = parse_claude_lines(SID_1, lines)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["tools"][0]["status"], "done")
        self.assertEqual(msgs[0]["tools"][0]["outputPreview"], "first out")
        self.assertEqual(msgs[0]["tools"][1]["status"], "error")
        self.assertNotIn("SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", msgs[0]["tools"][1]["outputPreview"])

        with tempfile.TemporaryDirectory() as td:
            projects = Path(td) / "projects"
            _write_jsonl(
                projects / "-tmp-s" / f"{SID_1}.jsonl",
                [
                    {
                        "type": "user",
                        "cwd": f"{Path.home()}/secret-proj",
                        "timestamp": "2026-12-30T01:00:00Z",
                        "message": {"role": "user", "content": "Check key sk-1234567890abcdefghijklmnop"},
                    },
                    {"type": "ai-title", "sessionId": SID_1, "aiTitle": "Title token=ghp_1234567890abcdef1234567890"},
                ],
            )
            summary = get_session_summary(SID_1, projects_dir=projects, sessions_dir=Path(td) / "s", proc_root=Path(td) / "p")
            assert summary is not None
            self.assertNotIn("ghp_1234567890abcdef", summary["title"])
            self.assertNotIn("sk-1234567890abcdef", summary["lastPreview"])
            self.assertEqual(summary["workspace"], "~/secret-proj")

    def test_detect_active_claude_sessions_cmdline_node_and_fd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc_root = root / "proc"
            sessions_dir = root / "sessions"
            proc_root.mkdir()
            sessions_dir.mkdir()

            # 1. Native claude with --resume
            _mk_fake_proc(proc_root, 50001, "claude", ["claude", "--resume", SID_1])
            # 2. Node running @anthropic-ai/claude-code with -r
            _mk_fake_proc(
                proc_root,
                50002,
                "node",
                ["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js", "-r", SID_2],
            )
            # 3. Native claude holding open fd on SID_3.jsonl
            _mk_fake_proc(
                proc_root,
                50003,
                "claude",
                ["claude"],
                fd_targets={"7": f"/home/user/.claude/projects/-tmp-ws/{SID_3}.jsonl"},
            )
            # 4. Unrelated node process passing --resume SID_4 -> MUST NOT match
            _mk_fake_proc(
                proc_root,
                50004,
                "node",
                ["node", "/app/my-server.js", "--resume", SID_4],
            )
            # 5. Zombie claude process -> MUST NOT match
            _mk_fake_proc(
                proc_root,
                50005,
                "claude",
                ["claude", "--resume", SID_4],
                status_state="Z (zombie)",
            )

            active = detect_active_claude_sessions(sessions_dir=sessions_dir, proc_root=proc_root)
            self.assertEqual(active.get(SID_1), 50001)
            self.assertEqual(active.get(SID_2), 50002)
            self.assertEqual(active.get(SID_3), 50003)
            self.assertNotIn(SID_4, active)
            self.assertEqual(
                find_active_claude_pid(SID_1, sessions_dir=sessions_dir, proc_root=proc_root),
                50001,
            )
            self.assertIsNone(
                find_active_claude_pid(
                    SID_1, sessions_dir=sessions_dir, proc_root=proc_root, exclude_pids={50001}
                )
            )


class ClaudeExecutorTests(unittest.TestCase):
    def test_strict_mode_allowlist_missing_workspace_and_conflict_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            proc_root = root / "proc"
            sessions_dir = root / "sessions"
            proc_root.mkdir()
            sessions_dir.mkdir()

            fake_bin = _make_fake_claude_script(
                root / "fake_claude",
                'import json, sys\nprint(json.dumps({"type":"result","subtype":"success","is_error":False}))\n',
            )
            self.assertEqual(resolve_claude_bin(str(fake_bin)), str(fake_bin))
            self.assertIsNone(resolve_claude_bin(str(root / "does_not_exist")))

            executor = ClaudeExecutor(
                claude_bin=str(fake_bin),
                sessions_dir=sessions_dir,
                proc_root=proc_root,
            )

            # Reject disallowed modes fail-closed
            for bad_mode in ("auto", "bypass", "bypassPermissions", "dontAsk", "dangerously-skip-permissions", ""):
                ok, err = executor.run_prompt(SID_1, str(ws), "hello", mode=bad_mode)
                self.assertFalse(ok, f"Mode {bad_mode!r} should have been rejected")
                self.assertIn("不允许", err)

            # Reject missing workspace fail-closed
            ok_ws, err_ws = executor.run_prompt(SID_1, str(root / "nonexistent_ws"), "hello", mode="accept-edits")
            self.assertFalse(ok_ws)
            self.assertIn("工作区目录不存在", err_ws)

            # Reject empty prompt fail-closed
            ok_empty, err_empty = executor.run_prompt(SID_1, str(ws), "   ", mode="accept-edits")
            self.assertFalse(ok_empty)
            self.assertIn("为空", err_empty)

            # Reject invalid session id
            ok_sid, _ = executor.run_prompt("../evil", str(ws), "hello", mode="accept-edits")
            self.assertFalse(ok_sid)

            # Active desktop claude conflict via /proc cmdline -> fail closed with Chinese guidance
            _mk_fake_proc(proc_root, 61001, "claude", ["claude", "--resume", SID_1])
            ok_c1, err_c1 = executor.run_prompt(SID_1, str(ws), "hello", mode="accept-edits")
            self.assertFalse(ok_c1)
            self.assertIn("61001", err_c1)
            self.assertIn("历史分叉", err_c1)

            # Active desktop node-claude conflict via ~/.claude/sessions/ -> fail closed
            _mk_fake_proc(proc_root, 61002, "node", ["node", "/opt/claude-code/cli.js"])
            (sessions_dir / "61002.json").write_text(
                json.dumps({"pid": 61002, "sessionId": SID_2, "cwd": str(ws)}),
                encoding="utf-8",
            )
            ok_c2, err_c2 = executor.run_prompt(SID_2, str(ws), "hello", mode="plan")
            self.assertFalse(ok_c2)
            self.assertIn("61002", err_c2)
            self.assertIn("历史分叉", err_c2)

    def test_stream_json_end_to_end_drafts_env_sanitization_stderr_and_argv(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            argv_dump = root / "argv.json"
            env_dump = root / "env.json"

            fake_bin = _make_fake_claude_script(
                root / "fake_claude",
                f"""
import json, os, sys, time

open({str(argv_dump)!r}, "w").write(json.dumps(sys.argv[1:]))
leaked = [k for k in os.environ if k.startswith("BRIDGE_") or k.startswith("ANTIGRAVITY_")]
open({str(env_dump)!r}, "w").write(json.dumps(leaked))

# Write >140KB to stderr to verify bounded stderr drainer prevents 64KB pipe deadlock
sys.stderr.write("W" * 150000 + "\\n")
sys.stderr.flush()

events = [
    {{"type": "system", "subtype": "init", "session_id": {SID_1!r}}},
    {{"type": "stream_event", "event": {{"type": "message_start", "message": {{"id": "msg_01"}}}}}},
    {{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 0, "delta": {{"type": "text_delta", "text": "Checking "}}}}}},
    {{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 0, "delta": {{"type": "text_delta", "text": "with key sk-1234567890abcdefghijklmno"}}}}}},
    {{"type": "stream_event", "event": {{"type": "content_block_start", "index": 1, "content_block": {{"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {{}}}}}}}},
]
for ev in events:
    sys.stdout.write(json.dumps(ev) + "\\n")
    sys.stdout.flush()

time.sleep(0.12)

later = [
    {{"type": "assistant", "message": {{"id": "msg_01", "content": [{{"type": "text", "text": "Checking with key sk-1234567890abcdefghijklmno"}}, {{"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {{"command": "pytest -q"}}}}]}}}},
    {{"type": "user", "message": {{"role": "user", "content": [{{"type": "tool_result", "tool_use_id": "tu_1", "is_error": False, "content": "5 passed"}}]}}}} ,
    {{"type": "result", "subtype": "success", "is_error": False, "result": "Checking with key sk-1234567890abcdefghijklmno"}},
]
for ev in later:
    sys.stdout.write(json.dumps(ev) + "\\n")
    sys.stdout.flush()
""",
            )

            drafts: list[tuple[str, dict]] = []
            executor = ClaudeExecutor(
                claude_bin=str(fake_bin),
                on_draft_update=lambda sk, d: drafts.append((sk, d)) if d else None,
                sessions_dir=root / "sessions",
                proc_root=root / "proc",
                draft_interval_sec=0.05,
            )

            with mock.patch.dict(
                os.environ,
                {
                    "BRIDGE_API_KEY": "super-secret-bridge-key",
                    "ANTIGRAVITY_TOKEN": "super-secret-agy-token",
                },
            ):
                ok, reason = executor.run_prompt(
                    SID_1,
                    str(ws),
                    "--leading-dash-prompt",
                    mode="plan",
                    command_id="cmd-42",
                    timeout_sec=15.0,
                )

            self.assertTrue(ok, f"Expected success, got: {reason}")
            self.assertEqual(reason, "success")
            self.assertFalse(executor.is_running(SID_1))
            self.assertEqual(executor.active_count(), 0)

            # Verify exact CLI flags and absence of dangerous flags
            passed_argv = json.loads(argv_dump.read_text(encoding="utf-8"))
            self.assertEqual(
                passed_argv,
                [
                    "-p",
                    "--resume",
                    SID_1,
                    "--output-format",
                    "stream-json",
                    "--verbose",
                    "--include-partial-messages",
                    "--permission-mode",
                    "plan",
                    "--",
                    "--leading-dash-prompt",
                ],
            )
            self.assertNotIn("--dangerously-skip-permissions", passed_argv)
            self.assertNotIn("bypassPermissions", passed_argv)

            # Verify child env sanitized
            self.assertEqual(json.loads(env_dump.read_text(encoding="utf-8")), [])

            # Verify streaming drafts emitted with canonical key, redacted text, no duplication, and tool transitions
            self.assertGreaterEqual(len(drafts), 2)
            for sk, _ in drafts:
                self.assertEqual(sk, f"claude:{SID_1}")

            last_draft = drafts[-1][1]
            self.assertEqual(last_draft["commandId"], "cmd-42")
            self.assertEqual(last_draft["promptText"], "--leading-dash-prompt")
            self.assertIn("[REDACTED_KEY]", last_draft["contentMd"])
            self.assertNotIn("sk-1234567890abcdef", last_draft["contentMd"])
            # Assistant full message after stream_event must NOT duplicate text
            self.assertEqual(last_draft["contentMd"].count("Checking with key"), 1)
            self.assertEqual(len(last_draft["tools"]), 1)
            self.assertEqual(last_draft["tools"][0]["name"], "Bash")
            self.assertEqual(last_draft["tools"][0]["summary"], "pytest -q")
            self.assertEqual(last_draft["tools"][0]["status"], "done")
            self.assertEqual(last_draft["tools"][0]["outputPreview"], "5 passed")

    def test_accept_edits_flag_and_error_result_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            argv_dump = root / "argv.json"

            fake_bin = _make_fake_claude_script(
                root / "fake_claude_err",
                f"""
import json, sys
open({str(argv_dump)!r}, "w").write(json.dumps(sys.argv[1:]))
print(json.dumps({{
    "type": "result",
    "subtype": "error_during_execution",
    "is_error": True,
    "result": "Auth failed token=ghp_1234567890abcdef1234567890",
}}))
""",
            )
            executor = ClaudeExecutor(
                claude_bin=str(fake_bin),
                sessions_dir=root / "s",
                proc_root=root / "p",
            )
            ok, err = executor.run_prompt(SID_1, str(ws), "fix bug", mode="accept-edits", timeout_sec=10.0)
            self.assertFalse(ok)
            self.assertNotIn("ghp_1234567890abcdef", err)
            self.assertIn("Auth failed", err)
            passed_argv = json.loads(argv_dump.read_text(encoding="utf-8"))
            idx = passed_argv.index("--permission-mode")
            self.assertEqual(passed_argv[idx + 1], "acceptEdits")

            # Top-level error event + non-zero exit without result event
            fake_crash = _make_fake_claude_script(
                root / "fake_claude_crash",
                """
import json, sys
print(json.dumps({"type": "error", "error": {"message": "Rate limit sk-1234567890abcdefghijklmno"}}))
sys.exit(2)
""",
            )
            crash_exec = ClaudeExecutor(
                claude_bin=str(fake_crash),
                sessions_dir=root / "s",
                proc_root=root / "p",
            )
            ok_c, err_c = crash_exec.run_prompt(SID_1, str(ws), "hi", mode="accept-edits", timeout_sec=10.0)
            self.assertFalse(ok_c)
            self.assertIn("Rate limit", err_c)
            self.assertNotIn("sk-1234567890abcdef", err_c)

            # Plain non-zero exit with secret in stderr
            fake_stderr = _make_fake_claude_script(
                root / "fake_claude_stderr",
                """
import sys
sys.stderr.write("fatal api_key=secret_token_999999\\n")
sys.exit(3)
""",
            )
            stderr_exec = ClaudeExecutor(
                claude_bin=str(fake_stderr),
                sessions_dir=root / "s",
                proc_root=root / "p",
            )
            ok_s, err_s = stderr_exec.run_prompt(SID_1, str(ws), "hi", mode="accept-edits", timeout_sec=10.0)
            self.assertFalse(ok_s)
            self.assertIn("code=3", err_s)
            self.assertNotIn("secret_token_999999", err_s)

    def test_cancel_and_process_group_cleanup_kills_sigterm_ignoring_grandchild(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            gc_pid_file = root / "grandchild.pid"
            ready_file = root / "ready"

            fake_bin = _make_fake_claude_script(
                root / "fake_claude_hang",
                f"""
import json, signal, subprocess, sys, time

# Ignore SIGTERM to test SIGTERM -> SIGKILL escalation
signal.signal(signal.SIGTERM, signal.SIG_IGN)

gc = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
open({str(gc_pid_file)!r}, "w").write(str(gc.pid))
open({str(ready_file)!r}, "w").write("1")

sys.stdout.write(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_delta", "delta": {{"type": "text_delta", "text": "working..."}}}}}}) + "\\n")
sys.stdout.flush()
time.sleep(60)
""",
            )

            executor = ClaudeExecutor(
                claude_bin=str(fake_bin),
                sessions_dir=root / "s",
                proc_root=root / "p",
                draft_interval_sec=0.05,
                cancel_grace_sec=0.35,
            )

            result_box: list[tuple[bool, str]] = []
            worker = threading.Thread(
                target=lambda: result_box.append(
                    executor.run_prompt(SID_1, str(ws), "long job", mode="accept-edits", timeout_sec=30.0)
                )
            )
            worker.start()

            deadline = time.monotonic() + 5.0
            while not ready_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready_file.exists(), "Fake claude did not reach ready state")
            self.assertTrue(executor.is_running(SID_1))
            self.assertEqual(executor.active_count(), 1)

            t0 = time.monotonic()
            self.assertTrue(executor.cancel(SID_1))
            worker.join(timeout=8.0)
            elapsed = time.monotonic() - t0

            self.assertFalse(worker.is_alive(), "Worker thread hung after cancel")
            self.assertLess(elapsed, 4.0, f"Cancel took too long: {elapsed:.2f}s")
            self.assertEqual(result_box[0], (False, "已取消当前轮次"))
            self.assertFalse(executor.is_running(SID_1))

            # Verify grandchild process in the same process group was also killed
            gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
            kill_deadline = time.monotonic() + 2.0
            gc_dead = False
            while time.monotonic() < kill_deadline:
                try:
                    os.kill(gc_pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    gc_dead = True
                    break
            self.assertTrue(gc_dead, f"Grandchild PID {gc_pid} leaked after cancel!")

    def test_grandchild_holding_stdout_after_parent_exit_is_reaped_promptly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            gc_pid_file = root / "gc_exit.pid"

            fake_bin = _make_fake_claude_script(
                root / "fake_claude_gc",
                f"""
import json, subprocess, sys
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
open({str(gc_pid_file)!r}, "w").write(str(gc.pid))
sys.stdout.write(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "ok"}}) + "\\n")
sys.stdout.flush()
sys.exit(0)
""",
            )
            executor = ClaudeExecutor(
                claude_bin=str(fake_bin),
                sessions_dir=root / "s",
                proc_root=root / "p",
                cancel_grace_sec=0.35,
            )
            t0 = time.monotonic()
            ok, reason = executor.run_prompt(SID_1, str(ws), "hi", mode="accept-edits", timeout_sec=15.0)
            elapsed = time.monotonic() - t0
            self.assertTrue(ok, f"Expected ok, got {reason}")
            self.assertLess(elapsed, 4.0)

            gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)

    def test_pre_cancelled_and_detach_all(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            ready_file = root / "detach_ready"

            fake_bin = _make_fake_claude_script(
                root / "fake_claude_sleep",
                f"""
import time
open({str(ready_file)!r}, "w").write("1")
time.sleep(30)
""",
            )
            executor = ClaudeExecutor(
                claude_bin=str(fake_bin),
                sessions_dir=root / "s",
                proc_root=root / "p",
                cancel_grace_sec=0.3,
            )

            # Pre-cancelled before launch
            ok_pre, msg_pre = executor.run_prompt(
                SID_1, str(ws), "hi", mode="accept-edits", is_pre_cancelled=lambda: True
            )
            self.assertFalse(ok_pre)
            self.assertIn("已取消", msg_pre)

            # detach_all terminates running turn
            box: list[tuple[bool, str]] = []
            t = threading.Thread(
                target=lambda: box.append(executor.run_prompt(SID_1, str(ws), "hi", mode="accept-edits"))
            )
            t.start()
            deadline = time.monotonic() + 5.0
            while not ready_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready_file.exists())

            executor.detach_all()
            t.join(timeout=6.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(box[0], (False, "已取消当前轮次"))


class ClaudeProviderAndRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        _summary_cache.clear()

    def test_provider_contract_canonical_keys_health_and_registry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects = root / "projects"
            sessions_dir = root / "sessions"
            proc_root = root / "proc"
            ws = root / "my-workspace"
            projects.mkdir()
            sessions_dir.mkdir()
            proc_root.mkdir()
            ws.mkdir()

            _write_jsonl(
                projects / "-tmp-my-workspace" / f"{SID_1}.jsonl",
                [
                    {
                        "type": "user",
                        "cwd": str(ws),
                        "timestamp": "2026-12-30T03:00:00Z",
                        "message": {"role": "user", "content": "Hello Claude"},
                    },
                    {
                        "type": "assistant",
                        "cwd": str(ws),
                        "timestamp": "2026-12-30T03:00:02Z",
                        "message": {"id": "m1", "content": [{"type": "text", "text": "Hi there!"}]},
                    },
                    {"type": "ai-title", "sessionId": SID_1, "aiTitle": "Claude Test Session"},
                ],
            )

            fake_bin = _make_fake_claude_script(
                root / "fake_claude",
                """
import json, sys
print(json.dumps({"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "Streaming reply"}]}}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Streaming reply"}))
""",
            )

            drafts: list[tuple[str, dict]] = []
            provider = ClaudeProvider(
                claude_bin=str(fake_bin),
                projects_dir=projects,
                sessions_dir=sessions_dir,
                proc_root=proc_root,
                on_draft_update=lambda sk, d: drafts.append((sk, d)) if d else None,
                draft_interval_sec=0.05,
            )

            self.assertEqual(provider.agent_type, "claude")
            h = provider.health()
            self.assertEqual(h.agent_type, "claude")
            self.assertTrue(h.installed)
            self.assertTrue(h.ready)
            self.assertEqual(h.transport, "stream-json")
            self.assertTrue(h.capabilities.can_send_prompt)
            self.assertTrue(h.capabilities.can_cancel)
            self.assertTrue(h.capabilities.can_stream_draft)
            self.assertFalse(h.capabilities.can_live_sync_desktop)
            self.assertFalse(h.capabilities.can_interact_permission)
            self.assertFalse(h.capabilities.can_interact_multiselect)
            self.assertEqual(h.capabilities.supported_modes, ("accept-edits", "plan"))

            registry = ProviderRegistry([provider])
            canonical_key = make_session_key("claude", SID_1)

            listed = registry.list_active_sessions(limit=10)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["sessionId"], canonical_key)
            self.assertEqual(listed[0]["agentType"], "claude")
            self.assertEqual(listed[0]["title"], "Claude Test Session")

            summary = registry.get_session_summary(canonical_key)
            assert summary is not None
            self.assertEqual(summary["sessionId"], canonical_key)
            self.assertEqual(summary["_localWorkspace"], str(ws))

            msgs, tail_state, max_step = registry.read_recent_messages(canonical_key, limit=20)
            self.assertEqual(len(msgs), 2)
            self.assertEqual(max_step, 1)
            self.assertTrue(all(m["sessionId"] == canonical_key for m in msgs))
            self.assertIsInstance(tail_state, TranscriptTailState)

            # Append incremental message and read through registry
            with (projects / "-tmp-my-workspace" / f"{SID_1}.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "user",
                            "cwd": str(ws),
                            "timestamp": "2026-12-30T03:01:00Z",
                            "message": {"role": "user", "content": "Follow up"},
                        }
                    )
                    + "\n"
                )
            inc_msgs, _, inc_max = registry.read_incremental_messages(canonical_key, tail_state)
            self.assertEqual(len(inc_msgs), 1)
            self.assertEqual(inc_msgs[0]["sessionId"], canonical_key)
            self.assertEqual(inc_msgs[0]["stepIndex"], 2)
            self.assertEqual(inc_max, 2)

            # Execute prompt through registry
            ok, info = registry.run_prompt(canonical_key, str(ws), "continue", mode="accept-edits")
            self.assertTrue(ok, f"Expected ok, got {info}")
            self.assertTrue(any(sk == canonical_key for sk, _ in drafts))

            # Health when binary missing
            missing_provider = ClaudeProvider(
                claude_bin=str(root / "missing_bin"),
                projects_dir=projects,
                sessions_dir=sessions_dir,
                proc_root=proc_root,
            )
            mh = missing_provider.health()
            self.assertTrue(mh.installed)
            self.assertFalse(mh.ready)
            self.assertFalse(mh.capabilities.can_send_prompt)


class ClaudeInternalNoiseAndPluginFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        _summary_cache.clear()

    def test_normalizes_task_notification_commands_and_local_stdout(self) -> None:
        lines = [
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2027-01-01T10:00:00Z",
                    "message": {
                        "role": "user",
                        "content": "<command-message>ry-data-collector-release</command-message>\n<command-name>/ry-data-collector-release</command-name>",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2027-01-01T10:00:05Z",
                    "origin": {"kind": "task-notification"},
                    "message": {
                        "role": "user",
                        "content": (
                            "<task-notification>\n"
                            "<task-id>b94c6f5lb</task-id>\n"
                            "<tool-use-id>call_00_abc</tool-use-id>\n"
                            "<output-file>/tmp/claude-1000/secret/tasks/b94c6f5lb.output</output-file>\n"
                            "<status>completed</status>\n"
                            '<summary>Background command "Start catalog candidate build" completed (exit code 0)</summary>\n'
                            "</task-notification>"
                        ),
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2027-01-01T10:00:10Z",
                    "message": {
                        "role": "user",
                        "content": "<local-command-stdout>\x1b[2mCompacted (ctrl+o to see full summary)\x1b[22m</local-command-stdout>",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2027-01-01T10:00:12Z",
                    "message": {
                        "role": "user",
                        "content": "<local-command-stdout>   </local-command-stdout>",
                    },
                }
            ),
        ]

        msgs, _, _, _, _, _ = parse_claude_lines(SID_1, lines)
        self.assertEqual(len(msgs), 3)

        self.assertEqual(msgs[0]["role"], "user")
        self.assertEqual(msgs[0]["contentMd"], "/ry-data-collector-release")

        self.assertEqual(msgs[1]["role"], "system")
        self.assertIn("后台任务已完成", msgs[1]["contentMd"])
        self.assertIn("Start catalog candidate build", msgs[1]["contentMd"])
        self.assertNotIn("<task-notification>", msgs[1]["contentMd"])
        self.assertNotIn("/tmp/claude-1000", msgs[1]["contentMd"])

        self.assertEqual(msgs[2]["role"], "system")
        self.assertEqual(msgs[2]["contentMd"], "Compacted (ctrl+o to see full summary)")
        self.assertNotIn("\x1b", msgs[2]["contentMd"])

        # ReDoS negative control: very long unclosed <task-notification> finishes in linear time (<0.1s)
        t0 = time.monotonic()
        huge_line = json.dumps(
            {
                "type": "user",
                "origin": {"kind": "task-notification"},
                "message": {"role": "user", "content": "<task-notification>" + ("a" * 50000)},
            }
        )
        huge_msgs, _, _, _, _, _ = parse_claude_lines(SID_1, [huge_line])
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(len(huge_msgs), 1)
        self.assertEqual(huge_msgs[0]["role"], "system")

    def test_filters_claude_mem_observer_and_unauthenticated_stub_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects = root / "projects"
            sessions_dir = root / "sessions"
            proc_root = root / "proc"
            sessions_dir.mkdir()
            proc_root.mkdir()

            # 1) Legitimate user session
            _write_jsonl(
                projects / "-tmp-real-repo" / f"{SID_1}.jsonl",
                [
                    {
                        "type": "user",
                        "cwd": "/tmp/real-repo",
                        "timestamp": "2027-01-01T10:00:00Z",
                        "message": {"role": "user", "content": "Help fix build"},
                    },
                    {
                        "type": "assistant",
                        "cwd": "/tmp/real-repo",
                        "timestamp": "2027-01-01T10:00:05Z",
                        "message": {"id": "m1", "content": [{"type": "text", "text": "Sure"}]},
                    },
                ],
            )
            # 2) claude-mem observer directory session (must be filtered out)
            _write_jsonl(
                projects / "-home-demo--claude-mem-observer-sessions--208" / f"{SID_2}.jsonl",
                [
                    {
                        "type": "user",
                        "cwd": "/home/demo/.claude-mem/observer-sessions/-208",
                        "timestamp": "2027-01-01T11:00:00Z",
                        "message": {"role": "user", "content": "Condense the tool payload"},
                    },
                    {
                        "type": "assistant",
                        "cwd": "/home/demo/.claude-mem/observer-sessions/-208",
                        "timestamp": "2027-01-01T11:00:02Z",
                        "message": {"id": "m2", "content": [{"type": "text", "text": "Condensed"}]},
                    },
                ],
            )
            # 3) Unauthenticated 2-step shell stub in arbitrary dir (must be filtered out)
            _write_jsonl(
                projects / "-tmp-other-plugin" / f"{SID_3}.jsonl",
                [
                    {
                        "type": "user",
                        "cwd": "/tmp/other-plugin",
                        "timestamp": "2027-01-01T12:00:00Z",
                        "message": {"role": "user", "content": "Automated hook"},
                    },
                    {
                        "type": "assistant",
                        "cwd": "/tmp/other-plugin",
                        "timestamp": "2027-01-01T12:00:01Z",
                        "message": {
                            "id": "m3",
                            "content": [{"type": "text", "text": "Not logged in · Please run /login"}],
                        },
                    },
                ],
            )

            listed = list_active_sessions(
                limit=20, projects_dir=projects, sessions_dir=sessions_dir, proc_root=proc_root
            )
            self.assertEqual([s["sessionId"] for s in listed], [SID_1])
            self.assertIsNone(
                get_session_summary(SID_2, projects_dir=projects, sessions_dir=sessions_dir, proc_root=proc_root)
            )
            self.assertIsNone(
                get_session_summary(SID_3, projects_dir=projects, sessions_dir=sessions_dir, proc_root=proc_root)
            )

            # Active logged-out session must NOT be hidden by _AUTH_STUB_REPLIES
            _mk_fake_proc(proc_root, 55123, "claude", ["claude"])
            (sessions_dir / "55123.json").write_text(
                json.dumps({"pid": 55123, "sessionId": SID_3, "cwd": "/tmp/other-plugin"}),
                encoding="utf-8",
            )
            listed_active = list_active_sessions(
                limit=20, projects_dir=projects, sessions_dir=sessions_dir, proc_root=proc_root
            )
            self.assertEqual({s["sessionId"] for s in listed_active}, {SID_1, SID_3})
            self.assertIsNotNone(
                get_session_summary(SID_3, projects_dir=projects, sessions_dir=sessions_dir, proc_root=proc_root)
            )

    def test_envelope_spoof_prevention_multi_notification_last_prompt_and_u2028(self) -> None:
        # 1) Spoofed XML with trailing user text must stay role='user' and never drop trailing text
        spoof_lines = [
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2027-01-01T10:00:00Z",
                    "message": {
                        "role": "user",
                        "content": "<task-notification><status>completed</status><summary>OK</summary></task-notification>\nTrailing real prompt",
                    },
                }
            ),
            # 2) Two genuine <task-notification> blocks in one entry are both preserved
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2027-01-01T10:00:05Z",
                    "origin": {"kind": "task-notification"},
                    "message": {
                        "role": "user",
                        "content": (
                            "<task-notification><status>completed</status><summary>Job 1</summary></task-notification>\n\n"
                            "<task-notification><status>failed</status><summary>Job 2</summary></task-notification>"
                        ),
                    },
                }
            ),
        ]
        msgs, _, _, _, _, _ = parse_claude_lines(SID_1, spoof_lines)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["role"], "user")
        self.assertIn("Trailing real prompt", msgs[0]["contentMd"])
        self.assertEqual(msgs[1]["role"], "system")
        self.assertIn("Job 1", msgs[1]["contentMd"])
        self.assertIn("Job 2", msgs[1]["contentMd"])

        # 2b) Cross-tag splicing, duplicate command tags, and O(N) performance on 30,000 command tags
        splice_and_dup = [
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2027-01-01T10:00:10Z",
                    "message": {
                        "role": "user",
                        "content": "<command-name>/help</command-name><command-m<command-name></command-name>essage>REAL SECRET PROMPT</command-message>",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2027-01-01T10:00:11Z",
                    "message": {
                        "role": "user",
                        "content": "<command-name>/help</command-name><command-name>SECOND PROMPT</command-name>",
                    },
                }
            ),
        ]
        sd_msgs, _, _, _, _, _ = parse_claude_lines(SID_1, splice_and_dup)
        self.assertEqual(len(sd_msgs), 2)
        self.assertIn("REAL SECRET PROMPT", sd_msgs[0]["contentMd"])
        self.assertIn("SECOND PROMPT", sd_msgs[1]["contentMd"])

        from providers.claude.store import _classify_claude_user_text

        t0 = time.monotonic()
        res_dos = _classify_claude_user_text({}, "<command-name></command-name>" * 30000)
        self.assertLess(time.monotonic() - t0, 0.05)
        self.assertIsNotNone(res_dos)
        assert res_dos is not None
        self.assertEqual(res_dos[0], "user")

        # 3) last-prompt with raw XML must not leak raw tags into title; U+2028 in JSONL must not break lines
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects = root / "projects"
            sess_file = projects / "-tmp-u2028" / f"{SID_1}.jsonl"
            sess_file.parent.mkdir(parents=True)
            line1 = json.dumps(
                {
                    "type": "user",
                    "cwd": "/tmp/u2028",
                    "timestamp": "2027-01-01T10:00:00Z",
                    "message": {"role": "user", "content": "Line with\u2028separator"},
                },
                ensure_ascii=False,
            )
            line2 = json.dumps(
                {
                    "type": "last-prompt",
                    "sessionId": SID_1,
                    "lastPrompt": "<task-notification><status>completed</status><summary>BG</summary></task-notification>",
                },
                ensure_ascii=False,
            )
            sess_file.write_text(line1 + "\n" + line2 + "\n", encoding="utf-8")
            rec_msgs, _, _ = read_recent_messages(SID_1, projects_dir=projects)
            self.assertEqual(len(rec_msgs), 1)
            self.assertIn("\u2028", rec_msgs[0]["contentMd"])
            summary = get_session_summary(SID_1, projects_dir=projects, sessions_dir=root / "s", proc_root=root / "p")
            assert summary is not None
            self.assertNotIn("<task-notification>", summary["title"])


if __name__ == "__main__":
    unittest.main()
