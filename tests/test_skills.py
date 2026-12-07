#!/usr/bin/env python3
"""Skill-usage panel: the 30-day call counts read from local session stores.

ccusage reports tokens and cost, never which skills an agent loaded, so this
panel reads the agents' own session files. A call is an injection block or a
read of a skill's `SKILL.md`, and these tests pin that plus the ways the count was
inflated while it was written:

  1. counting `<skill name=...>` inside *tool results*: this repo's own code
     defines that injection block, so every session that touched the harness
     source counted as a load;
  2. counting `/skill:name` inside assistant prose and file contents, which
     produced thousands of phantom invocations;
  3. counting a typed `/skill:X` and the injection block it produces as two
     calls, and counting an injection plus the same turn's read of the file as
     two more.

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


def load(name: str, ts: str = FRESH) -> dict:
    """A pi skill-injection record: what actually puts a skill in the context."""
    return {"type": "message", "timestamp": ts,
            "message": {"role": "user", "content": [
                {"type": "text", "text": f'<skill name="{name}" location="/s/{name}/SKILL.md">\\nbody\\n</skill>'}]}}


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

    def _scan(self, days: int = 30, roots=None, containers=None) -> dict:
        # A fixture container by default: these tests are about the log side, and
        # the real installed-skill trees must never leak into the expected counts.
        # Rows are installed skills only, so a test that expects a row installs it.
        return server.scan_skill_usage(
            days,
            roots=roots if roots is not None else [("pi", self.tmp)],
            now=NOW,
            containers=[("agents", str(Path(self.tmp) / "installed"))]
            if containers is None else containers,
        )

    def _install(self, *names: str) -> None:
        """Install skills into the fixture root the default _scan() reads."""
        for name in names:
            path = Path(self.tmp) / "installed" / name / "SKILL.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"---\nname: {name}\ndescription: fixture\n---\n\nbody\n", encoding="utf-8")

    def _skill(self, rel: str, frontmatter: str) -> Path:
        path = Path(self.tmp) / rel / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{frontmatter}\n---\n\nbody\n", encoding="utf-8")
        return path

    def _row(self, data: dict, name: str) -> dict:
        for row in data["skills"]:
            if row["name"] == name:
                return row
        self.fail(f"{name} missing from {[r['name'] for r in data['skills']]}")

    # --- what counts as a call ----------------------------------------------
    def test_pi_injected_skill_block_counts_as_a_call(self) -> None:
        """pi injects a loaded skill as a user message; that is the primary count."""
        self._install("skill-gate")
        self._write(
            "proj/a.jsonl",
            [
                {"type": "message", "timestamp": FRESH,
                 "message": {"role": "user", "content": [
                     {"type": "text", "text": '<skill name="skill-gate" location="/s/skill-gate/SKILL.md">\nbody\n</skill>'}]}},
            ],
        )
        row = self._row(self._scan(), "skill-gate")
        self.assertEqual((row["calls"], row["byHarness"]), (1, {"pi": 1}))

    def test_typed_command_and_its_injection_are_one_call(self) -> None:
        """pi writes `/skill:X` and the injection block it produces as two records."""
        self._install("grilling")
        self._write(
            "proj/b.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": "/skill:grilling is this plan sound?"}},
             {"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": [
                  {"type": "text",
                   "text": '<skill name="grilling" location="/s/grilling/SKILL.md">\nbody\n</skill>\n\nis this plan sound?'}]}}],
        )
        row = self._row(self._scan(), "grilling")
        self.assertEqual((row["calls"], row["byHarness"]), (1, {"pi": 1}))

    def test_command_that_loaded_nothing_is_not_a_call(self) -> None:
        """`/skill:X` for a skill that never resolved put no instructions in context."""
        self._install("ghost")
        self._write(
            "proj/b2.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": "/skill:ghost do something"}}],
        )
        self.assertEqual(self._row(self._scan(), "ghost")["calls"], 0)

    def test_reading_a_skill_file_counts_as_a_call(self) -> None:
        self._install("ponytail")
        self._write(
            "proj/c.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "assistant", "content": [
                  {"type": "toolCall", "name": "read",
                   "arguments": {"path": "/Users/x/.agents/skills/ponytail/SKILL.md"}}]}}],
        )
        row = self._row(self._scan(), "ponytail")
        self.assertEqual((row["calls"], row["byHarness"]), (1, {"pi": 1}))

    def test_injection_then_read_of_the_same_skill_in_one_turn_is_one_call(self) -> None:
        """pi injects the skill, then the model also reads its file — one call."""
        self._install("skill-gate")
        self._write(
            "proj/pi-turn.jsonl",
            [load("skill-gate"),
             {"type": "message", "timestamp": FRESH,
              "message": {"role": "assistant", "content": [
                  {"type": "toolCall", "name": "read",
                   "arguments": {"path": "/s/skill-gate/SKILL.md"}}]}}],
        )
        self.assertEqual(self._row(self._scan(), "skill-gate")["calls"], 1)

    def test_a_different_skill_read_in_the_same_turn_still_counts(self) -> None:
        """A preflight read of another skill is its own call, not part of the first."""
        self._install("skill-gate", "skill-creator")
        self._write(
            "proj/pi-preflight.jsonl",
            [load("skill-gate"),
             {"type": "message", "timestamp": FRESH,
              "message": {"role": "assistant", "content": [
                  {"type": "toolCall", "name": "read",
                   "arguments": {"path": "/s/skill-creator/SKILL.md"}}]}}],
        )
        data = self._scan()
        self.assertEqual(self._row(data, "skill-gate")["calls"], 1)
        self.assertEqual(self._row(data, "skill-creator")["calls"], 1)

    def test_a_later_invocation_counts_again(self) -> None:
        """Only records seconds apart are one turn; a later call is a second call."""
        self._install("herdr")
        first, later = iso(NOW - DAY), iso(NOW - DAY + 600)
        self._write(
            "proj/pi-two-turns.jsonl",
            [load("herdr", first),
             {"type": "message", "timestamp": later,
              "message": {"role": "assistant", "content": [
                  {"type": "toolCall", "name": "read", "arguments": {"path": "/s/herdr/SKILL.md"}}]}}],
        )
        self.assertEqual(self._row(self._scan(), "herdr")["calls"], 2)

    def test_two_reads_of_the_same_skill_seconds_apart_are_one_call(self) -> None:
        self._install("herdr")
        self._write(
            "proj/pi-same-turn.jsonl",
            [{"type": "message", "timestamp": iso(NOW - DAY),
              "message": {"role": "assistant", "content": [
                  {"type": "toolCall", "name": "read", "arguments": {"path": "/s/herdr/SKILL.md"}}]}},
             {"type": "message", "timestamp": iso(NOW - DAY + 10),
              "message": {"role": "assistant", "content": [
                  {"type": "toolCall", "name": "read", "arguments": {"path": "/s/herdr/SKILL.md"}}]}}],
        )
        self.assertEqual(self._row(self._scan(), "herdr")["calls"], 1)

    def test_claude_read_and_skill_tool_shapes_are_understood(self) -> None:
        """claude nests tool calls as tool_use/input and names the Skill tool."""
        self._install("cloudtrans", "herdr")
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
        self.assertEqual(self._row(data, "cloudtrans")["byHarness"], {"claude": 1})
        self.assertEqual(self._row(data, "herdr")["byHarness"], {"claude": 1})

    def test_claude_base_directory_injection_counts_as_a_call(self) -> None:
        """claude names the skill by directory, in a record with no SKILL.md in it."""
        self._install("cloudtrans")
        self._write(
            "p/claude-skill.jsonl",
            [{"type": "user", "timestamp": FRESH,
              "message": {"role": "user", "content": [
                  {"type": "text",
                   "text": "Base directory for this skill: /Users/x/.claude/skills/cloudtrans\n\n# CloudTrans Operations Manual"}]}}],
        )
        row = self._row(self._scan(roots=[("claude", self.tmp)]), "cloudtrans")
        self.assertEqual((row["calls"], row["byHarness"]), (1, {"claude": 1}))

    def test_skill_tool_and_read_of_the_same_skill_in_one_message_is_one_call(self) -> None:
        self._install("herdr")
        self._write(
            "p/one-message.jsonl",
            [{"type": "assistant", "timestamp": FRESH,
              "message": {"role": "assistant", "content": [
                  {"type": "tool_use", "name": "Skill", "input": {"skill": "herdr"}},
                  {"type": "tool_use", "name": "Read", "input": {"file_path": "/s/herdr/SKILL.md"}}]}}],
        )
        row = self._row(self._scan(roots=[("claude", self.tmp)]), "herdr")
        self.assertEqual(row["calls"], 1)

    def test_codex_skill_block_shape_is_understood(self) -> None:
        """codex injects `<skill>\n<name>X</name>\n<path>...</path>`, not the attribute form."""
        self._install("cloudtrans")
        self._write(
            "2027/01/10/rollout-x.jsonl",
            [{"type": "response_item", "timestamp": FRESH,
              "payload": {"type": "message", "role": "user", "content": [
                  {"type": "input_text",
                   "text": "<skill>\n<name>cloudtrans</name>\n<path>/s/cloudtrans/SKILL.md</path>\nbody\n</skill>"}]}}],
        )
        row = self._row(self._scan(roots=[("codex", self.tmp)]), "cloudtrans")
        self.assertEqual((row["calls"], row["byHarness"]), (1, {"codex": 1}))

    def test_codex_assistant_message_text_is_not_counted(self) -> None:
        """codex nests messages like pi, so its role gate must hold too."""
        self._install("cloudtrans", "grilling")
        self._write(
            "2027/01/10/rollout-y.jsonl",
            [{"type": "response_item", "timestamp": FRESH,
              "payload": {"type": "message", "role": "assistant", "content": [
                  {"type": "output_text", "text": '<skill name="cloudtrans" location="/s/x/SKILL.md"> /skill:grilling'}]}}],
        )
        data = self._scan(roots=[("codex", self.tmp)])
        self.assertEqual([(r["name"], r["calls"]) for r in data["skills"]],
                         [("cloudtrans", 0), ("grilling", 0)])

    # --- the two inflation traps ------------------------------------------
    def test_injection_block_inside_a_tool_result_is_not_a_load(self) -> None:
        """Tool results carry file contents and this repo's own source code."""
        self._install("skill-gate")
        self._write(
            "proj/e.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "toolResult", "content": [
                  {"type": "text", "text": 'skillBlock = `<skill name="skill-gate" location=".../SKILL.md">`'}]}}],
        )
        self.assertEqual(self._row(self._scan(), "skill-gate")["calls"], 0)

    def test_slash_command_in_assistant_prose_is_not_a_command(self) -> None:
        self._install("grilling")
        self._write(
            "proj/f.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "assistant", "content": [
                  {"type": "text", "text": "run /skill:grilling /skill:grilling to check "
                                            "~/.agents/skills/grilling/SKILL.md"}]}}],
        )
        self.assertEqual(self._row(self._scan(), "grilling")["calls"], 0)

    def test_a_listed_but_never_loaded_skill_is_not_counted(self) -> None:
        """The system-prompt listing uses <skill><name>, not the load block."""
        self._install("grilling")
        self._write(
            "proj/g.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": [
                  {"type": "text", "text": "<skills><skill><name>grilling</name></skill></skills>"}]}}],
        )
        self.assertEqual(self._row(self._scan(), "grilling")["calls"], 0)

    def test_prose_quoting_the_injection_format_is_not_a_call(self) -> None:
        """Only a real injection carries location=; a quoted example does not."""
        self._install("grilling")
        self._write(
            "proj/quote.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": [
                  {"type": "text", "text": 'a doc quoting `<skill name="grilling">` with /s/x/SKILL.md'}]}}],
        )
        self.assertEqual(self._row(self._scan(), "grilling")["calls"], 0)

    # --- window + session counting ----------------------------------------
    def test_repeated_block_in_one_message_is_one_call(self) -> None:
        self._install("herdr")
        self._write(
            "proj/h.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": [
                  {"type": "text", "text": '<skill name="herdr" location="/s/herdr/SKILL.md">' * 3}]}}],
        )
        row = self._row(self._scan(), "herdr")
        self.assertEqual(row["calls"], 1)

    def test_calls_are_counted_across_sessions(self) -> None:
        self._install("herdr")
        for name in ("i", "j"):
            self._write(f"proj/{name}.jsonl", [load("herdr")])
        self.assertEqual(self._row(self._scan(), "herdr")["calls"], 2)

    def test_records_older_than_the_window_are_ignored(self) -> None:
        """A live session file can be touched today and still hold old records."""
        self._install("grilling")
        self._write("proj/k.jsonl", [load("grilling", STALE)], age_days=1.0)
        self.assertEqual(self._row(self._scan(), "grilling")["calls"], 0)

    def test_files_outside_the_window_are_skipped(self) -> None:
        self._install("grilling")
        self._write(
            "proj/old.jsonl",
            [{"type": "message", "timestamp": FRESH,
              "message": {"role": "user", "content": "/skill:grilling"}}],
            age_days=45.0,
        )
        data = self._scan()
        self.assertEqual(self._row(data, "grilling")["calls"], 0)
        self.assertEqual(data["sessionsScanned"], 0)

    def test_rows_are_ranked_by_calls(self) -> None:
        self._install("rare", "common")
        self._write("proj/m.jsonl", [load("rare")])
        for n in ("n", "o"):
            self._write(f"proj/{n}.jsonl", [load("common")])
        names = [r["name"] for r in self._scan()["skills"]]
        self.assertEqual(names, ["common", "rare"])

    def test_last_used_is_the_newest_record(self) -> None:
        self._install("grilling")
        older, newer = iso(NOW - 5 * DAY), iso(NOW - 1 * DAY)
        self._write("proj/p.jsonl", [load("grilling", older), load("grilling", newer)])
        row = self._row(self._scan(), "grilling")
        self.assertEqual(row["lastUsed"], iso(NOW - 1 * DAY).replace(".000Z", "Z"))


class SkillInventoryTest(unittest.TestCase):
    """The panel's denominator: installed skills the logs never mention.

    A log-only scan reports what was USED, so a skill nobody loaded is absent
    rather than zero — and those are the ones worth pruning. These tests pin the
    left join, the frontmatter cost, and the two reasons a skill is skipped or
    marked: a root's .ignore, and disable-model-invocation: true.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        server._SKILLS_CACHE.clear()
        self.skills_dir = Path(self.tmp) / "skills"
        self.skills_dir.mkdir()
        self.containers = [("agents", str(self.skills_dir))]

    def _skill(self, name: str, description: str = "does a thing", extra: str = "") -> Path:
        path = self.skills_dir / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f'---\nname: {name}\ndescription: "{description}"\n{extra}---\n\nbody\n', encoding="utf-8"
        )
        return path

    def _session(self, records: list[dict]) -> Path:
        path = Path(self.tmp) / "s.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        os.utime(path, (NOW - DAY, NOW - DAY))
        return path

    def _scan(self, containers=None) -> dict:
        return server.scan_skill_usage(
            30, roots=[], now=NOW, containers=self.containers if containers is None else containers
        )

    def test_never_used_skill_is_reported_as_zero_not_missing(self) -> None:
        self._skill("unused-skill", "unused description")
        row = self._scan()["skills"][0]
        self.assertEqual((row["name"], row["calls"], row["byHarness"], row["lastUsed"]), ("unused-skill", 0, {}, ""))
        self.assertTrue(row["installed"])

    def test_cost_is_name_plus_description(self) -> None:
        self._skill("docx", "open and edit documents")
        self.assertEqual(self._scan()["skills"][0]["cost"], len("docx") + len("open and edit documents"))

    def test_folded_and_escaped_frontmatter_is_measured_correctly(self) -> None:
        """Folded scalars and escaped quotes are common; both change the cost."""
        path = self.skills_dir / "twg" / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '---\nname: twg\ndescription: >-\n  Use when the user says "TWG" and\n  needs company context.\n---\n',
            encoding="utf-8",
        )
        desc = 'Use when the user says "TWG" and needs company context.'
        self.assertEqual(self._scan()["skills"][0]["cost"], len("twg") + len(desc))

    def test_disable_model_invocation_is_flagged_not_dropped(self) -> None:
        self._skill("manual-only", "only ever run by hand", "disable-model-invocation: true\n")
        data = self._scan()
        row = data["skills"][0]
        self.assertTrue(row["disabled"])
        # it costs the prompt nothing, so it must not inflate either total
        self.assertEqual((data["promptCost"], data["unusedCost"]), (0, 0))

    def test_root_ignore_file_is_respected(self) -> None:
        """~/.agents/skills/.ignore carries '*-workspace/': eval snapshots must not count."""
        self._skill("real-skill")
        self._skill("skill-gate-workspace")
        (self.skills_dir / ".ignore").write_text("# comment\n*-workspace/\n", encoding="utf-8")
        names = [r["name"] for r in self._scan()["skills"]]
        self.assertEqual(names, ["real-skill"])

    def test_a_read_of_an_eval_snapshot_is_not_reported(self) -> None:
        """Eval runs copy a skill to /tmp or a *-workspace/ tree and read it there."""
        self._skill("real-skill", "kept")
        self._session([{"type": "message", "timestamp": FRESH,
                        "message": {"role": "assistant", "content": [
                            {"type": "toolCall", "name": "read",
                             "arguments": {"path": "/tmp/oghr-acceptance/skill-v1/SKILL.md"}}]}},
                       {"type": "message", "timestamp": FRESH,
                        "message": {"role": "assistant", "content": [
                            {"type": "toolCall", "name": "read",
                             "arguments": {"path": "/r/skill-gate-workspace/iteration-2/candidate/SKILL.md"}}]}}])
        data = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)
        self.assertEqual([r["name"] for r in data["skills"]], ["real-skill"])

    def test_a_directory_name_folds_onto_the_frontmatter_name(self) -> None:
        """computer-use/ with `name: orca-computer-use` is one skill, not a ghost row."""
        path = self.skills_dir / "computer-use" / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("---\nname: orca-computer-use\ndescription: drives a GUI\n---\n\nbody\n",
                        encoding="utf-8")
        self._session([{"type": "message", "timestamp": FRESH,
                        "message": {"role": "assistant", "content": [
                            {"type": "toolCall", "name": "read",
                             "arguments": {"path": "/Users/x/.agents/skills/computer-use/SKILL.md"}}]}}])
        data = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)
        self.assertEqual([(r["name"], r["calls"]) for r in data["skills"]], [("orca-computer-use", 1)])
        # a folded call keeps its forced flag, and a typed command in the same
        # window promotes a call that a read had already recorded
        self._session([{"type": "message", "timestamp": FRESH,
                        "message": {"role": "user", "content": [
                            {"type": "text",
                             "text": '<skill name="computer-use" location="/x/SKILL.md">\nbody\n</skill>'}]}}])
        folded = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)
        row = next(r for r in folded["skills"] if r["name"] == "orca-computer-use")
        self.assertEqual(row["manual"], {"pi": 1})
        self.assertEqual(row["calls"], 1)  # still one call: same turn
        # the folded call keeps its own date, so the tab it came from can show it
        self.assertEqual(row["lastUsedByHarness"], {"pi": server._iso(server._entry_ts(FRESH))})

    def test_a_call_says_whether_it_was_forced_or_loaded_on_demand(self) -> None:
        """A typed command forces the load; otherwise the model read the file itself."""
        self._skill("injected", "loaded by a /skill: command")
        self._skill("pulled", "the model read this one")
        self._session([
            load("injected"),
            {"type": "message", "timestamp": FRESH,
             "message": {"role": "assistant", "content": [
                 {"type": "toolCall", "name": "read", "arguments": {"path": "/s/pulled/SKILL.md"}}]}},
        ])
        data = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)
        rows = {r["name"]: r for r in data["skills"]}
        self.assertEqual(rows["injected"]["manual"], {"pi": 1})
        self.assertEqual(rows["injected"]["calls"], 1)
        self.assertEqual(rows["pulled"]["manual"], {})
        self.assertEqual(rows["pulled"]["calls"], 1)
        self.assertEqual(data["perHarness"]["pi"]["manual"], 1)

    def test_each_harness_reports_what_it_has_and_what_it_used(self) -> None:
        """pi and codex share ~/.agents/skills, so ownership is the union of roots."""
        self._skill("shared", "in the agents tree")
        self._skill("pi-only", "only pi has this")
        self._session([load("shared")])
        data = server.scan_skill_usage(
            30, roots=[("pi", self.tmp)], now=NOW,
            containers=[("agents", str(self.skills_dir))],
        )
        pi = data["perHarness"]["pi"]
        self.assertEqual((pi["installed"], pi["called"], pi["calls"]), (2, 1, 1))
        # the chip explains where the count comes from, per harness
        self.assertEqual(pi["roots"], {"agents": 2})
        # the agents root belongs to codex too, even though no codex session ran here
        codex = data["perHarness"]["codex"]
        self.assertEqual((codex["installed"], codex["called"], codex["calls"]), (2, 0, 0))
        self.assertEqual(codex["roots"], {"agents": 2})
        self.assertEqual(data["perHarness"]["claude"]["installed"], 0)
        self.assertEqual(sorted(data["skills"][0]["harnesses"]), ["codex", "pi"])

    def test_a_pricier_duplicate_keeps_the_other_roots_ownership(self) -> None:
        """Same skill in the shared tree and in claude's: one row, three owners."""
        shared = Path(self.tmp) / "shared"
        claude = Path(self.tmp) / "claude"
        for root, desc in ((shared, "short"), (claude, "a much longer description")):
            path = root / "caveman" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(f"---\nname: caveman\ndescription: {desc}\n---\n", encoding="utf-8")
        inv = server.installed_skills(containers=[("agents", str(shared)), ("claude", str(claude))])
        self.assertEqual(sorted(inv["caveman"]["harnesses"]), ["claude", "codex", "pi"])
        self.assertIn("/claude/", inv["caveman"]["path"])  # the pricier copy is the one shown
        # ...but each harness keeps the copy IT reads, or the row tooltip sends you
        # to a file whose deletion would not remove the skill
        self.assertEqual(inv["caveman"]["copies"]["claude"]["source"], "claude")
        self.assertEqual(inv["caveman"]["copies"]["pi"]["source"], "agents")
        self.assertEqual(inv["caveman"]["copies"]["codex"]["source"], "agents")
        self.assertEqual(inv["caveman"]["cost"], len("caveman") + len("a much longer description"))

    def test_usage_joins_onto_the_inventory_row(self) -> None:
        self._skill("grilling", "press the user on a plan")
        self._session([load("grilling")])
        row = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)["skills"][0]
        self.assertEqual(
            (row["calls"], row["byHarness"], row["cost"]),
            (1, {"pi": 1}, len("grilling") + len("press the user on a plan")),
        )

    def test_every_row_carries_its_30_day_series_per_harness(self) -> None:
        """The panel plots the shape of the window, so each row needs per-day counts.

        They are bucketed per harness because every other number on a row is scoped
        to the active tab: a bar must never count a harness that row's call count
        excludes. Each series must add up to that harness's own call count — a chart
        that disagrees with the number beside it is worse than no chart.
        """
        self._skill("used-skill", "used often")
        self._skill("dead-skill", "never used")
        self._session([load("used-skill")])
        data = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)
        for row in data["skills"]:
            for harness, bars in row["series"].items():
                self.assertEqual(len(bars), 30, (row["name"], harness))
                self.assertEqual(sum(bars), row["byHarness"].get(harness, 0), (row["name"], harness))
        dead = next(r for r in data["skills"] if r["name"] == "dead-skill")
        self.assertEqual(dead["series"], {})

    def test_the_series_puts_the_call_on_its_own_day(self) -> None:
        """Index 0 is the oldest bucket, so a call must land on the day it happened."""
        self._skill("grilling", "press the user on a plan")
        self._session([load("grilling")])  # FRESH is five days before NOW
        row = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)["skills"][0]
        bars = row["series"]["pi"]
        self.assertEqual(sum(bars), 1)
        day0 = int((NOW - 29 * DAY) // DAY)
        want = int(server._entry_ts(FRESH) // DAY) - day0
        self.assertEqual(bars.index(1), want)
        self.assertEqual(bars[-1], 0)  # nothing happened today

    def test_a_call_in_the_windows_first_partial_day_is_kept(self) -> None:
        """The calls window starts mid-day; that day's bar must not drop the call.

        Dropping it would make the chart sum to less than the count beside it.
        """
        self._skill("grilling", "press the user on a plan")
        # 29.5 days back: inside the 30-day calls window but before the first UTC
        # day bucket, so a naive `int(ts//86400) - day0` gives -1
        edge = server._iso(NOW - 29.5 * DAY)
        self._session([load("grilling", ts=edge)])
        row = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)["skills"][0]
        self.assertEqual(row["calls"], 1)
        self.assertEqual(sum(row["series"]["pi"]), 1)
        self.assertEqual(row["series"]["pi"][0], 1)  # folded into the oldest bar

    def test_last_used_is_reported_per_harness_too(self) -> None:
        """A tab must date a row by its own harness, not by the latest call anywhere."""
        self._skill("grilling", "press the user on a plan")
        # pi called it 5 days before NOW; codex called it yesterday
        pi_rec = load("grilling", ts=server._iso(NOW - 5 * DAY))
        # codex nests messages differently: its own shape, or nothing is counted
        cx_rec = {"type": "response_item", "timestamp": server._iso(NOW - DAY),
                  "payload": {"type": "message", "role": "user", "content": [
                      {"type": "input_text",
                       "text": "<skill>\n<name>grilling</name>\n<path>/s/grilling/SKILL.md</path>\n"
                               "body\n</skill>"}]}}
        for harness, rec in (("pi", pi_rec), ("codex", cx_rec)):
            store = Path(self.tmp) / harness
            store.mkdir()
            path = store / "s.jsonl"
            path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            os.utime(path, (NOW - DAY, NOW - DAY))
        row = server.scan_skill_usage(
            30,
            roots=[("pi", str(Path(self.tmp) / "pi")), ("codex", str(Path(self.tmp) / "codex"))],
            now=NOW,
            containers=self.containers,
        )["skills"][0]
        self.assertEqual(row["lastUsed"], server._iso(NOW - DAY))  # newest, by anyone
        self.assertEqual(row["lastUsedByHarness"]["pi"], server._iso(NOW - 5 * DAY))
        self.assertEqual(row["lastUsedByHarness"]["codex"], server._iso(NOW - DAY))

    def test_a_skill_that_is_not_installed_is_not_reported(self) -> None:
        """The block reports installed skills; a log name with no file is not one."""
        self._session([load("deleted-skill")])
        data = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)
        self.assertEqual((data["skills"], data["total"], data["installed"]), ([], 0, 0))

    def test_unused_rows_sink_and_are_ordered_by_cost(self) -> None:
        """Usage first, then cost: the pruning list starts with the priciest dead weight."""
        self._skill("cheap", "x")
        self._skill("expensive", "a much longer description here")
        self._session([load("cheap")])
        names = [r["name"] for r in
                 server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)["skills"]]
        self.assertEqual(names, ["cheap", "expensive"])

    def test_summary_counts_only_skills_that_cost_the_prompt(self) -> None:
        self._skill("used", "a" * 10)
        self._skill("dead", "b" * 20)
        self._skill("dead-but-off", "c" * 30, "disable-model-invocation: true\n")
        self._session([load("used")])
        data = server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)
        self.assertEqual((data["installed"], data["unused"]), (3, 2))
        self.assertEqual(data["promptCost"], (4 + 10) + (4 + 20))
        self.assertEqual(data["unusedCost"], 4 + 20)

    def test_non_dict_json_lines_do_not_abort_the_scan(self) -> None:
        """A stray `null`/`42`/array line in a session file must not 500 the endpoint."""
        path = Path(self.tmp) / "s.jsonl"
        path.write_text(
            "null\n42\n[1, 2]\n"
            # a bare JSON string that DOES carry the marker: only the guard in the
            # record loop (not the byte pre-filter) can keep this from raising
            '"look at /s/ghost/SKILL.md"\n'
            + json.dumps(load("survivor")) + "\n",
            encoding="utf-8",
        )
        os.utime(path, (NOW - DAY, NOW - DAY))
        self._skill("survivor")
        self.assertEqual(
            server.scan_skill_usage(30, roots=[("pi", self.tmp)], now=NOW, containers=self.containers)["total"], 1
        )

    def test_home_is_abbreviated_only_as_a_prefix(self) -> None:
        home = Path("/Users/me")
        self.assertEqual(server._short_path(home / ".agents/skills/x/SKILL.md", home), "~/.agents/skills/x/SKILL.md")
        self.assertEqual(server._short_path(Path("/Users/me2/x/SKILL.md"), home), "/Users/me2/x/SKILL.md")

    def test_project_containers_come_from_session_working_dirs(self) -> None:
        pairs = server.project_skill_containers(["/repo/a", "/repo/a", "/repo/b"])
        self.assertEqual(
            pairs,
            [("project", "/repo/a/.pi/skills"), ("project-shared", "/repo/a/.agents/skills"),
             ("project", "/repo/b/.pi/skills"), ("project-shared", "/repo/b/.agents/skills")],
        )

    def test_eval_working_directories_do_not_contribute_skill_trees(self) -> None:
        """Eval runs copy skills into /tmp and *-workspace/ snapshots: not inventory."""
        pairs = server.project_skill_containers(
            ["/tmp/eval-run", "/private/var/folders/x/T/probe", "/r/skill-gate-workspace",
             "/r/skills/evals/fixture", "/repo/live"]
        )
        self.assertEqual(
            pairs, [("project", "/repo/live/.pi/skills"),
                    ("project-shared", "/repo/live/.agents/skills")]
        )

    def test_session_cwd_is_read_from_each_harness_shape(self) -> None:
        self.assertEqual(
            server._session_cwd("pi", [b'{"type": "session", "cwd": "/repo/pi"}']), "/repo/pi"
        )
        self.assertEqual(
            server._session_cwd("claude", [b'{"type": "user", "cwd": "/repo/claude/"}']), "/repo/claude"
        )
        self.assertEqual(
            server._session_cwd(
                "codex",
                [b'{"type": "session_meta", "payload": {"cwd": "/repo/codex"}}'],
            ),
            "/repo/codex",
        )
        self.assertEqual(server._session_cwd("pi", [b"not json"]), "")

    def test_project_skills_of_a_session_cwd_are_inventoried(self) -> None:
        repo = Path(self.tmp) / "repo"
        (repo / ".agents" / "skills" / "local-skill").mkdir(parents=True)
        (repo / ".agents" / "skills" / "local-skill" / "SKILL.md").write_text(
            "---\nname: local-skill\ndescription: repo-local\n---\n", encoding="utf-8"
        )
        self._session([{"type": "session", "cwd": str(repo), "timestamp": FRESH},
                       load("local-skill")])
        data = server.scan_skill_usage(
            30, roots=[("pi", self.tmp)], now=NOW,
            containers=[("project", str(repo / ".agents" / "skills"))],
        )
        row = next(r for r in data["skills"] if r["name"] == "local-skill")
        self.assertEqual((row["installed"], row["source"], row["calls"]), (True, "project", 1))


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

    def test_cache_expires_after_one_period(self) -> None:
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

    def test_endpoint_uses_the_hourly_cadence(self) -> None:
        self.assertEqual(server.TTL["/api/skills"], server._SKILLS_INTERVAL)
        self.assertGreater(server._SKILLS_INTERVAL, server._SLOW_INTERVAL)

    def test_scan_does_not_shell_out_to_ccusage(self) -> None:
        """Skill data is not a ccusage report; it must not consume a run slot."""
        src = Path(server.__file__).read_text(encoding="utf-8")
        block = src[src.index("def scan_skill_usage"):src.index("def skills(")]
        self.assertNotIn("run_ccusage", block)
        self.assertNotIn("subprocess", block)

    def test_frontend_polls_the_panel_hourly_not_with_the_view(self) -> None:
        self.assertIn("/api/skills?days=30", self.html)
        self.assertIn("renderSkills(", self.html)
        # its own hourly timer: the scan reads the session logs, so it must not ride
        # the 60s view tick or the 10-minute budget/trend tick
        self.assertIn(f"const SKILLS_MS={server._SKILLS_INTERVAL * 1000}", self.html)
        self.assertIn("setInterval(loadSkills, SKILLS_MS)", self.html)
        aux = self.html[self.html.index("async function auxTick"):]
        self.assertNotIn("fetchSkills()", aux[: aux.index("}")])

    def test_panel_has_an_empty_state(self) -> None:
        self.assertIn('id="skillsList"', self.html)
        self.assertIn("no skill installed", self.html)

    def test_panel_shows_the_pruning_summary(self) -> None:
        """The header counts the rows it lists and totals the zero-use tail."""
        self.assertIn('id="skillsRange"', self.html)
        self.assertIn("`${rows.length} of ${all.length} skills`", self.html)
        self.assertIn('id="skillsSum"', self.html)
        self.assertIn('$("skillsSum").dataset.tip=', self.html)
        self.assertIn("`${(meta.installed||0)-(meta.called||0)} with 0 calls`", self.html)
        # a manual-only skill must say so: the model cannot pick it
        self.assertIn(">manual only</span>", self.html)
        self.assertIn("it cannot select this skill", self.html)

    def test_calls_column_sorts_both_ways(self) -> None:
        """Default is highest-first; the reader can flip it to surface the silent ones."""
        self.assertIn('let skillsData=null, skillsFilter="pi", skillsSortDesc=true;', self.html)
        self.assertIn('const d=(a.n||0)-(b.n||0);', self.html)
        self.assertIn('(d||a.name.localeCompare(b.name))*(skillsSortDesc?-1:1)', self.html)
        self.assertIn('id="skillsSort"', self.html)
        self.assertIn('skillsSortDesc=!skillsSortDesc;', self.html)
        self.assertIn('data-calls="${n}"', self.html)
        # the 30-day shape is plotted from the row's own series
        self.assertIn("const series=bars(s);", self.html)
        # bars are scoped to the tab, like every other number on the row
        self.assertIn("const bars=s=>(s.series||{})[skillsFilter]||[];", self.html)
        # the floor keeps a single call visible without faking a taller bar
        self.assertIn("Math.max(9,(Math.sqrt(v)/Math.sqrt(dayPeak))*100)", self.html)
        # ...on one scale shared by the tab, or a 1-call row looks as tall as a burst
        self.assertIn("const dayPeak=Math.max(1,...rows.map(s=>Math.max(0,...bars(s))));", self.html)
        # the date on a tab is that harness's own last call, not the latest anywhere
        self.assertIn("const last=n?((s.lastUsedByHarness||{})[skillsFilter]||\"\"):\"\";", self.html)
        # the phone layout hides the shape (col 2) and the date (col 6), not calls
        self.assertIn("table.sk th:nth-child(6),table.sk td:nth-child(6){display:none}", self.html)
        self.assertIn("Math.sqrt(v)/Math.sqrt(dayPeak)", self.html)
        # the reader must be told which end is today, and how alive it is now
        self.assertIn('class="ax"><span>30d ago</span><span class="now">today →</span>', self.html)
        self.assertIn('title="calls in the last 7 days">7d</th>', self.html)
        self.assertIn("const week=series.slice(-7).reduce((a,b)=>a+b,0);", self.html)

    def test_panel_states_its_window_and_data_source(self) -> None:
        """A call count without its range is unreadable, so the panel says it in
        plain text — not in a tooltip — and names what it was counted from."""
        self.assertIn('id="skillsSummary"', self.html)
        self.assertIn("Last 30 days · ", self.html)
        self.assertIn("installed", self.html)
        self.assertIn("${d.sessionsScanned||0} session files", self.html)
        # it must be written before the rows render, which owns the empty state
        block = self.html[self.html.index("function renderSkills(d){"):]
        block = block[:block.index("\n}\n")]
        self.assertLess(block.index('$("skillsSummary").textContent'),
                        block.index("renderSkillRows();"))

    def test_the_block_is_grouped_by_harness_and_has_no_merged_view(self) -> None:
        """A tab is what that harness HAS installed; the row number is what it called."""
        self.assertIn('id="skillsChips"', self.html)
        self.assertIn('const SKILL_TABS=[["pi","pi"],["codex","codex"],["claude","claude code"]]', self.html)
        self.assertIn('data-skill-tab="${key}"', self.html)
        # membership, not activity: a skill installed for pi shows up even at 0 calls
        self.assertIn('(s.harnesses||[]).includes(skillsFilter)', self.html)
        # the tab count is the installed count, and the row number is that harness's calls
        self.assertIn("${esc(label)} · ${installed(key)} skills", self.html)
        self.assertIn("(s.byHarness||{})[skillsFilter]||0", self.html)
        self.assertIn("(b.n-a.n)||(a.calls-b.calls)||(b.cost-a.cost)||a.name.localeCompare(b.name)", self.html)
        # the union view is gone on purpose: it hides which harness owns what
        self.assertNotIn('["all",', self.html)
        self.assertIn('skillsFilter="pi"', self.html)
        # the pill must describe the filtered list, not the whole inventory
        self.assertIn("`${rows.length} of ${all.length} skills`", self.html)
        self.assertIn('aria-pressed="${key===skillsFilter}"', self.html)
        # the chip explains where its number comes from (pi 98, not the 91 personal dirs)
        self.assertIn("data-tip=\"${escAttr(tip)}\"", self.html)
        self.assertIn(".tip::after{content:attr(data-tip)", self.html)
        # hidden tooltips must not take layout, or they add a scrollbar
        self.assertIn("display:none;pointer-events:none;z-index:30", self.html)
        self.assertIn('class="tot tip tip-right"', self.html)
        self.assertIn("@media (max-width:660px)", self.html)
        self.assertIn('data-tip="${escAttr(where)}"', self.html)
        self.assertIn("Object.entries((per[k]||{}).roots||{})", self.html)
        # the chip explains the manual/automatic split too
        self.assertIn("the model loaded itself, ", self.html)
        self.assertIn("${meta.manual||0} forced by a typed command", self.html)
        # codex's automatic path is a shell read, which leaves no record: the chip
        # must not print a 0 it cannot know
        self.assertIn("forced by a typed command; automatic loads are not visible", self.html)
        # every row states both numbers and the rate behind them
        self.assertIn("${label} ${auto} · manual ${manual}", self.html)
        # a manual-only skill's non-forced calls are file reads, not the model choosing it
        self.assertIn('const label=s.disabled?"read":"auto";', self.html)
        self.assertIn('${rate}% automatic — the model loaded it', self.html)
        # codex's automatic path leaves no record: say "not measurable", not 0
        self.assertIn("manual ${manual} · auto not measurable", self.html)
        # the tooltip points at the copy this harness reads, not another's
        self.assertIn("const mine=(s.copies||{})[skillsFilter]||{source:s.source, path:s.path};", self.html)
        self.assertIn("no skill installed for ${esc(skillsFilter)}", self.html)
        self.assertIn('no skill installed</div>', self.html)

    def test_the_dead_tail_is_the_list_itself(self) -> None:
        """No extra filter: every installed skill is listed, the 0-call ones last,
        and the header total already says how many there are."""
        self.assertNotIn("data-skill-dead", self.html)
        self.assertNotIn("skillsDeadOnly", self.html)
        self.assertIn("const keep=rows.filter(s=>(s.harnesses||[]).includes(skillsFilter));", self.html)
        # a harness tab must not print a global "last" date on a row it never loaded
        self.assertNotIn('s.n&&s.lastUsed?esc(fmtWhen(s.lastUsed))', self.html)
        # the silent rows stay in the table and are marked as a block
        self.assertIn('firstZero.classList.add("zfirst")', self.html)
        # ...and nothing may filter them out of skillRows() again
        self.assertNotIn("filter(s=>s.n", self.html)
        self.assertNotIn("filter(r=>r.n", self.html)

    def test_summary_reports_installed_and_called_per_harness(self) -> None:
        """The block's job: how much each harness has, and how much of it it uses."""
        self.assertIn('${label} ${(per[k]||{}).installed||0} installed', self.html)
        self.assertIn('${(per[k]||{}).called||0} called', self.html)
        self.assertIn('d.perHarness', self.html)
        self.assertIn("no skill installed for ${esc(skillsFilter)}", self.html)
        self.assertIn('no skill installed</div>', self.html)

    def test_each_block_states_its_own_refresh_cadence(self) -> None:
        """One "auto-refresh 60s" hint would misrepresent the hourly skills scan."""
        self.assertIn('id="skillsCad"', self.html)
        self.assertIn('$("skillsCad").textContent="skills "+fmtEvery(SKILLS_MS)', self.html)


if __name__ == "__main__":
    unittest.main()
