#!/usr/bin/env python3
"""Skill-usage panel: the 30-day skill frequency read from local session stores.

ccusage reports tokens and cost, never which skills an agent loaded, so this
panel reads the agents' own session files. These tests pin the three signals and
— more importantly — the two ways the count was inflated while it was written:

  1. counting `<skill name=...>` inside *tool results*: this repo's own code
     defines that injection block, so every session that touched the harness
     source counted as a load;
  2. counting `/skill:name` inside assistant prose and file contents, which
     produced thousands of phantom invocations.

Each fixture session file is written into a temp dir and passed as `roots`, so
the real ~/.pi, ~/.claude and ~/.codex stores are never read.

Run with:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import server  # noqa: E402

DAY = 86400.0
NOW = 1_800_000_000.0  # fixed clock: no test depends on the wall clock
FRESH = "2027-01-10T12:00:00.000Z"  # inside the 30-day window at NOW
STALE = "2026-10-01T12:00:00.000Z"  # well outside it


def iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))


class SkillScanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        server._SKILLS_CACHE.clear()

    def _write(self, rel: str, records: list[dict], age_days: float = 1.0) -> Path:
        path = Path(self.tmp) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        stamp = NOW - age_days * DAY
        os.utime(path, (stamp, stamp))
        return path

    def _scan(self, days: int = 30, roots=None) -> dict:
        return server.scan_skill_usage(
            days, roots=roots if roots is not None else [("pi", self.tmp)], now=NOW
        )

    def _row(self, data: dict, name: str) -> dict:
        for row in data["skills"]:
            if row["name"] == name:
                return row
        self.fail(f"{name} missing from {[r['name'] for r in data['skills']]}")

    # --- the three signals -------------------------------------------------
    def test_pi_injected_skill_block_counts_as_a_load(self) -> None:
        """pi injects a loaded skill as a user message; that is the primary count."""
        self._write(
            "proj/a.jsonl",
            [
                {"type": "message", "timestamp": FRESH,
                 "message": {"role": "user", "content": [
                     {"type": "text", "text": '<skill name="skill-gate" location="/s/skill-gate/SKILL.md">\nbody\n</skill>'}]}},
            ],
        )
        row = self._row(self._scan(), "skill-gate")
        self.assertEqual((row["loads"], row["commands"], row["reads"], row["sessions"]), (1, 0, 0, 1))

    def test_slash_command_counts_as_a_command(self) -> None:
        self._write(
            "proj/b.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": "/skill:grilling is this plan sound?"}}],
        )
        row = self._row(self._scan(), "grilling")
        self.assertEqual((row["commands"], row["loads"], row["sessions"]), (1, 0, 1))

    def test_reading_a_skill_file_counts_as_a_read(self) -> None:
        self._write(
            "proj/c.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "assistant", "content": [
                  {"type": "toolCall", "name": "read",
                   "arguments": {"path": "/Users/x/.agents/skills/ponytail/SKILL.md"}}]}}],
        )
        row = self._row(self._scan(), "ponytail")
        self.assertEqual((row["reads"], row["loads"], row["sessions"]), (1, 0, 1))

    def test_claude_read_and_skill_tool_shapes_are_understood(self) -> None:
        """claude nests tool calls as tool_use/input and names the Skill tool."""
        self._write(
            "p/d.jsonl",
            [
                {"type": "assistant", "timestamp": FRESH,
                 "message": {"role": "assistant", "content": [
                     {"type": "tool_use", "name": "Read", "input": {"file_path": "/s/cloudtrans/SKILL.md"}},
                     {"type": "tool_use", "name": "Skill", "input": {"skill": "herdr"}}]}},
            ],
        )
        data = self._scan(roots=[("claude", self.tmp)])
        self.assertEqual(self._row(data, "cloudtrans")["reads"], 1)
        self.assertEqual(self._row(data, "herdr")["reads"], 1)

    def test_codex_response_item_shape_is_understood(self) -> None:
        self._write(
            "2027/01/10/rollout-x.jsonl",
            [{"type": "response_item", "timestamp": FRESH,
              "payload": {"type": "message", "role": "user", "content": [
                  {"type": "input_text", "text": '<skill name="cloudtrans" location="/s/cloudtrans/SKILL.md">'}]}}],
        )
        row = self._row(self._scan(roots=[("codex", self.tmp)]), "cloudtrans")
        self.assertEqual(row["loads"], 1)

    def test_codex_assistant_message_text_is_not_counted(self) -> None:
        """codex nests messages like pi, so its role gate must hold too."""
        self._write(
            "2027/01/10/rollout-y.jsonl",
            [{"type": "response_item", "timestamp": FRESH,
              "payload": {"type": "message", "role": "assistant", "content": [
                  {"type": "output_text", "text": '<skill name="cloudtrans" location="/s/x/SKILL.md"> /skill:grilling'}]}}],
        )
        self.assertEqual(self._scan(roots=[("codex", self.tmp)])["total"], 0)

    # --- the two inflation traps ------------------------------------------
    def test_injection_block_inside_a_tool_result_is_not_a_load(self) -> None:
        """Tool results carry file contents and this repo's own source code."""
        self._write(
            "proj/e.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "toolResult", "content": [
                  {"type": "text", "text": 'skillBlock = `<skill name="skill-gate" location=".../SKILL.md">`'}]}}],
        )
        self.assertEqual(self._scan()["total"], 0)

    def test_slash_command_in_assistant_prose_is_not_a_command(self) -> None:
        self._write(
            "proj/f.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "assistant", "content": [
                  {"type": "text", "text": "run /skill:grilling /skill:grilling to check"}]}}],
        )
        self.assertEqual(self._scan()["total"], 0)

    def test_a_listed_but_never_loaded_skill_is_not_counted(self) -> None:
        """The system-prompt listing uses <skill><name>, not the load block."""
        self._write(
            "proj/g.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": [
                  {"type": "text", "text": "<skills><skill><name>grilling</name></skill></skills>"}]}}],
        )
        self.assertEqual(self._scan()["total"], 0)

    # --- window + session counting ----------------------------------------
    def test_one_session_counts_once_however_often_it_loads(self) -> None:
        self._write(
            "proj/h.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": [
                  {"type": "text", "text": '<skill name="herdr" location="/s/herdr/SKILL.md">' * 3}]}}],
        )
        row = self._row(self._scan(), "herdr")
        self.assertEqual((row["loads"], row["sessions"]), (3, 1))

    def test_same_skill_in_two_sessions_counts_two_sessions(self) -> None:
        for name in ("i", "j"):
            self._write(
                f"proj/{name}.jsonl",
                [{"type": "message", "timestamp": FRESH,
                  "message": {"role": "user", "content": "/skill:herdr"}}],
            )
        self.assertEqual(self._row(self._scan(), "herdr")["sessions"], 2)

    def test_records_older_than_the_window_are_ignored(self) -> None:
        """A live session file can be touched today and still hold old records."""
        self._write(
            "proj/k.jsonl",
            [{"type": "message", "timestamp": STALE,
              "message": {"role": "user", "content": "/skill:grilling"}}],
            age_days=1.0,
        )
        self.assertEqual(self._scan()["total"], 0)

    def test_files_outside_the_window_are_skipped(self) -> None:
        self._write(
            "proj/old.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": "/skill:grilling"}}],
            age_days=45.0,
        )
        data = self._scan()
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["sessionsScanned"], 0)

    def test_rows_are_ranked_by_sessions_then_loads(self) -> None:
        self._write("proj/m.jsonl", [
            {"type": "message", "timestamp": FRESH, "message": {"role": "user", "content": "/skill:rare"}},
        ])
        for n in ("n", "o"):
            self._write(f"proj/{n}.jsonl", [
                {"type": "message", "timestamp": FRESH,
                 "message": {"role": "user", "content": '<skill name="common" location="/s/common/SKILL.md">'}},
            ])
        names = [r["name"] for r in self._scan()["skills"]]
        self.assertEqual(names, ["common", "rare"])

    def test_last_used_is_the_newest_record(self) -> None:
        older, newer = iso(NOW - 5 * DAY), iso(NOW - 1 * DAY)
        self._write("proj/p.jsonl", [
            {"type": "message", "timestamp": older, "message": {"role": "user", "content": "/skill:grilling"}},
            {"type": "message", "timestamp": newer, "message": {"role": "user", "content": "/skill:grilling"}},
        ])
        row = self._row(self._scan(), "grilling")
        self.assertEqual(row["lastUsed"], iso(NOW - 1 * DAY).replace(".000Z", "Z"))


class SkillCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        server._SKILLS_CACHE.clear()
        self._real = server.scan_skill_usage
        self.calls = 0

    def tearDown(self) -> None:
        server.scan_skill_usage = self._real
        server._SKILLS_CACHE.clear()

    def _count(self, days: int = 30, roots=None, now=None) -> dict:
        self.calls += 1
        return {"days": days, "sessionsScanned": 0, "total": 0, "skills": []}

    def test_second_request_hits_the_cache_instead_of_rescanning(self) -> None:
        """The scan reads every session file, so it must follow the slow cadence."""
        server.scan_skill_usage = self._count
        server.skills(30)
        server.skills(30)
        self.assertEqual(self.calls, 1)

    def test_cache_expires_after_the_slow_period(self) -> None:
        server.scan_skill_usage = self._count
        server.skills(30)
        expires_at = server._SKILLS_CACHE[30][0]
        server._SKILLS_CACHE[30] = (time.time() - 1, server._SKILLS_CACHE[30][1])
        server.skills(30)
        self.assertEqual(self.calls, 2)
        self.assertGreater(expires_at, time.time())


class SkillWiringTest(unittest.TestCase):
    """The endpoint, its cadence and the panel must agree with each other."""

    def setUp(self) -> None:
        self.html = (Path(__file__).resolve().parent.parent / "lib" / "index.html").read_text(encoding="utf-8")

    def test_endpoint_uses_the_slow_cadence(self) -> None:
        self.assertEqual(server.TTL["/api/skills"], server._SLOW_INTERVAL)

    def test_scan_does_not_shell_out_to_ccusage(self) -> None:
        """Skill data is not a ccusage report; it must not consume a run slot."""
        src = Path(server.__file__).read_text(encoding="utf-8")
        block = src[src.index("def scan_skill_usage"):src.index("def skills(")]
        self.assertNotIn("run_ccusage", block)
        self.assertNotIn("subprocess", block)

    def test_frontend_polls_the_panel_on_the_aux_cadence(self) -> None:
        self.assertIn("/api/skills?days=30", self.html)
        self.assertIn("renderSkills(", self.html)
        # fetched with the other always-visible panels, not on the view timer
        aux = self.html[self.html.index("async function auxTick"):]
        self.assertIn("fetchSkills()", aux[: aux.index("}")])
        self.assertIn(f"const AUX_MS={server._SLOW_INTERVAL * 1000}", self.html)

    def test_panel_has_an_empty_state(self) -> None:
        self.assertIn('id="skillsList"', self.html)
        self.assertIn("no skill loaded in the last 30 days", self.html)


if __name__ == "__main__":
    unittest.main()
