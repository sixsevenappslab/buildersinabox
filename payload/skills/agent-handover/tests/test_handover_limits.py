"""Cap, expiry and item ids of `handover.py save`.

Pins the rules that stop handovers from growing unboundedly: at most 10 open
items, an item cannot ride to a third automatic carry or past 14 days, ids
keep a reworded item from duplicating, and the only way out is evidence or a
destination, never deletion.

Run: python3 -B -m unittest discover -s payload/skills/agent-handover/tests -p 'test_*.py'
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "handover.py"
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPT.parent))
import handover  # noqa: E402

HEADINGS = (
    "Objective",
    "Completed",
    "Decisions",
    "Files changed",
    "Validation",
    "Blockers",
    "Pending",
    "Next step",
)


def payload(pending=(), blockers=(), completed=(), decisions=()) -> str:
    body = {
        "Objective": ["test limits"],
        "Completed": [f"- {c}" for c in completed],
        "Decisions": [f"- {d}" for d in decisions],
        "Blockers": [f"- {b}" for b in blockers],
        "Pending": [f"- {p}" for p in pending],
        "Next step": ["continue"],
    }
    parts = []
    for heading in HEADINGS:
        parts.append(f"## {heading}")
        parts.extend(body.get(heading, []))
    return "\n".join(parts) + "\n"


class HandoverLimitsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="handover-limits-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.env = os.environ | {
            "AGENT_HANDOVER_STATE_DIR": str(self.tmp / "state"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.n = 0

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args, "--cwd", str(self.work)],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def save(self, text):
        self.n += 1
        path = self.tmp / f"p{self.n}.md"
        path.write_text(text, encoding="utf-8")
        return self.run_cli("save", "--agent", "claude", "--input", str(path))

    def slot(self) -> Path:
        return Path(self.run_cli("path").stdout.strip()).parent

    def current(self) -> str:
        return (self.slot() / "current.md").read_text(encoding="utf-8")

    def ids(self) -> list[str]:
        return re.findall(r"\[(h-[0-9a-f]+)\]", self.current())

    # --- cap -------------------------------------------------------------

    def test_ten_items_pass_eleven_are_rejected_untouched(self):
        ok = self.save(payload(pending=[f"task {i}" for i in range(10)]))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        before = self.current()
        archived = sorted((self.slot() / "archive").iterdir())

        bad = self.save(payload(pending=[f"task {i}" for i in range(11)]))
        self.assertEqual(bad.returncode, handover.REJECTED_EXIT)
        self.assertIn("limit is 10", bad.stderr)
        self.assertIn("task 10", bad.stderr, "lists the items over the cap")
        self.assertEqual(self.current(), before, "a rejected save writes nothing")
        self.assertEqual(sorted((self.slot() / "archive").iterdir()), archived)

    def test_carried_items_count_towards_the_cap(self):
        self.save(payload(pending=[f"old {i}" for i in range(8)]))
        bad = self.save(payload(pending=["new 1", "new 2", "new 3"]))
        self.assertEqual(bad.returncode, handover.REJECTED_EXIT)
        self.assertIn("11 open items", bad.stderr)

    def test_deleting_items_does_not_pass_the_cap(self):
        self.save(payload(pending=[f"old {i}" for i in range(10)]))
        bad = self.save(payload(pending=["new"]))
        self.assertEqual(bad.returncode, handover.REJECTED_EXIT)
        restated = self.save(
            payload(pending=["new"], completed=[f"old {i}" for i in range(10)])
        )
        self.assertEqual(
            restated.returncode,
            handover.REJECTED_EXIT,
            "restating an item without evidence does not retire it",
        )

    def test_moving_items_with_destination_passes(self):
        self.save(payload(pending=[f"old {i}" for i in range(10)]))
        ids = self.ids()
        decisions = [
            f"[{ids[i]}] old {i}: moved to owner action item-{i}" for i in range(10)
        ]
        ok = self.save(payload(pending=["new"], decisions=decisions))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertNotIn("old 3\n", self.current().split("## Pending")[1])

    # --- expiry ----------------------------------------------------------

    def set_since(self, days):
        items = self.slot() / handover.ITEMS_FILE
        data = json.loads(items.read_text(encoding="utf-8"))
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
        for record in data["items"].values():
            record["since"] = old.isoformat()
        items.write_text(json.dumps(data), encoding="utf-8")

    def test_repeating_an_item_with_its_id_never_expires_it_by_count(self):
        self.save(payload(pending=["measure checkout funnel"]))
        item_id = self.ids()[0]
        for _ in range(5):
            again = self.save(
                payload(pending=[f"[{item_id}] measure checkout funnel"])
            )
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertNotIn("EXPIRES", self.run_cli("pending").stdout)
        self.assertEqual(handover.load_item_meta(self.slot())[item_id]["carries"], 0)

    def test_third_automatic_carry_is_rejected(self):
        self.save(payload(pending=["measure checkout funnel"]))
        for carries in (1, 2):
            self.assertEqual(self.save(payload()).returncode, 0)
            meta = handover.load_item_meta(self.slot())
            self.assertEqual([r["carries"] for r in meta.values()], [carries])
        before = self.current()
        third = self.save(payload())
        self.assertEqual(third.returncode, handover.REJECTED_EXIT)
        self.assertIn("Expired", third.stderr)
        self.assertIn("measure checkout funnel", third.stderr)
        self.assertEqual(self.current(), before)

    def test_repeating_keeps_earlier_carries_and_unblocks_the_save(self):
        self.save(payload(pending=["measure checkout funnel"]))
        self.save(payload())
        self.save(payload())
        item_id = self.ids()[0]
        self.assertEqual(self.save(payload()).returncode, handover.REJECTED_EXIT)
        ok = self.save(payload(pending=[f"[{item_id}] measure checkout funnel"]))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(handover.load_item_meta(self.slot())[item_id]["carries"], 2)

    def test_repeating_does_not_reset_the_14_days(self):
        self.save(payload(pending=["measure checkout funnel"]))
        item_id = self.ids()[0]
        self.set_since(13)
        repeat = payload(pending=[f"[{item_id}] measure checkout funnel"])
        self.assertEqual(self.save(repeat).returncode, 0)
        self.set_since(15)
        self.assertIn("EXPIRES on next save", self.run_cli("pending").stdout)
        self.assertEqual(self.save(repeat).returncode, handover.REJECTED_EXIT)

    def test_version_1_records_keep_since_and_restart_at_zero(self):
        self.save(payload(pending=["measure checkout funnel"]))
        item_id = self.ids()[0]
        since = (handover._now() - dt.timedelta(days=5)).isoformat()
        (self.slot() / handover.ITEMS_FILE).write_text(
            json.dumps(
                {"version": 1, "items": {item_id: {"since": since, "saves": 2}}}
            ),
            encoding="utf-8",
        )
        out = self.run_cli("pending").stdout
        self.assertIn(f"\u00b7 {item_id}: 5 d, 0 carry(ies)\n", out)
        ok = self.save(payload(pending=[f"[{item_id}] measure checkout funnel"]))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(
            handover.load_item_meta(self.slot())[item_id],
            {"since": since, "carries": 0},
        )

    def test_closing_by_id_with_evidence_clears_an_expired_item(self):
        self.save(payload(pending=["measure checkout funnel"]))
        self.save(payload())
        self.save(payload())
        item_id = self.ids()[0]
        bare = self.save(payload(completed=[f"[{item_id}] measure checkout funnel"]))
        self.assertEqual(bare.returncode, handover.REJECTED_EXIT)
        done = self.save(
            payload(completed=[f"[{item_id}] measured on 2026-12-19, conversion 3.1%"])
        )
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_items_older_than_14_days_are_rejected(self):
        self.save(payload(pending=["check search console"]))
        self.set_since(15)
        late = self.save(payload(pending=["another task"]))
        self.assertEqual(late.returncode, handover.REJECTED_EXIT)
        self.assertIn("check search console", late.stderr)

    def test_new_items_are_never_expired(self):
        now = handover._now()
        _, records = handover.register_items(payload(pending=["new"]), None, {}, now)
        self.assertEqual(records[0]["carries"], 0)
        self.assertEqual(handover.limit_problems(records, now), ([], []))

    # --- ids -------------------------------------------------------------

    def test_save_tags_ids_and_rewording_with_the_id_does_not_duplicate(self):
        self.save(payload(pending=["configure webmaster tools"]))
        item_id = self.ids()[0]
        self.set_since(3)
        since = handover.load_item_meta(self.slot())[item_id]["since"][:19]
        self.save(payload(pending=[f"[{item_id}] register domain in webmaster tools"]))
        text = self.current()
        self.assertEqual(text.count(item_id), 1)
        self.assertNotIn("configure webmaster tools", text)
        meta = handover.load_item_meta(self.slot())
        self.assertEqual(meta[item_id]["since"][:19], since, "age follows the id")

    def test_dropping_the_id_from_an_unchanged_item_keeps_its_age(self):
        self.save(payload(pending=["upload release video v3"]))
        item_id = self.ids()[0]
        self.set_since(3)
        since = handover.load_item_meta(self.slot())[item_id]["since"][:19]
        self.save(payload(pending=["upload release video v3"]))
        self.assertEqual(self.ids(), [item_id])
        meta = handover.load_item_meta(self.slot())
        self.assertEqual(meta[item_id]["since"][:19], since)

    def test_retry_after_rejection_assigns_the_same_ids(self):
        first = self.save(payload(pending=[f"task {i}" for i in range(11)]))
        listed = re.findall(r"\[(h-[0-9a-f]+)\] task 10", first.stderr)
        self.save(payload(pending=[f"task {i}" for i in range(10)]))
        self.assertNotIn(listed[0], self.ids())
        _, records = handover.register_items(
            payload(pending=["task 10"]), None, {}, handover._now()
        )
        self.assertEqual(records[0]["id"], listed[0])

    def test_an_invented_id_does_not_reset_the_age(self):
        self.save(payload(pending=["alpha task"]))
        self.set_since(15)
        third = self.save(payload(pending=["[h-000000] alpha task"]))
        self.assertEqual(third.returncode, handover.REJECTED_EXIT)

    def test_swapping_ids_on_unchanged_text_does_not_drop_other_or_reset_age(self):
        self.save(payload(pending=["alpha task", "beta task"]))
        alpha_id, beta_id = self.ids()
        items = self.slot() / handover.ITEMS_FILE
        data = json.loads(items.read_text(encoding="utf-8"))
        data["items"][alpha_id]["since"] = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=15)
        ).isoformat()
        items.write_text(json.dumps(data), encoding="utf-8")

        previous = self.current()
        swapped = payload(pending=[f"[{beta_id}] alpha task"])
        _, carried, _ = handover.carry_forward(swapped, previous)
        self.assertTrue(any("beta task" in item for item in carried))

        bad = self.save(swapped)
        self.assertEqual(bad.returncode, handover.REJECTED_EXIT)
        self.assertIn(alpha_id, bad.stderr)

    def test_midline_id_is_not_stripped_when_tagging(self):
        ok = self.save(payload(pending=["fix bug from [h-deadbe] notes"]))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        pending_part = self.current().split("## Pending")[1].split("## Next step")[0]
        self.assertIn("fix bug from [h-deadbe] notes", pending_part)

    def test_two_texts_cannot_share_one_id(self):
        many = [f"[h-000000] task {i}" for i in range(11)]
        bad = self.save(payload(pending=many))
        self.assertEqual(bad.returncode, handover.REJECTED_EXIT, "11 items, not 1")

    def test_a_reworded_copy_cannot_take_the_id_of_a_live_item(self):
        self.save(payload(pending=["old wording"]))
        old_id = self.ids()[0]
        self.set_since(3)
        since = handover.load_item_meta(self.slot())[old_id]["since"][:19]
        self.save(payload(pending=[f"[{old_id}] new wording", "old wording"]))
        text = self.current()
        self.assertEqual(text.count(old_id), 1, "one id, one item")
        self.assertRegex(text, rf"\[{old_id}\] old wording")
        meta = handover.load_item_meta(self.slot())
        self.assertEqual(len(meta), 2)
        self.assertEqual(
            meta[old_id]["since"][:19], since, "the unchanged item keeps its age"
        )

    def test_closing_by_id_needs_real_evidence(self):
        self.save(payload(pending=["upload release video"]))
        item_id = self.ids()[0]
        self.save(payload(completed=[f"[{item_id}] ok"]))
        self.assertIn("upload release video", self.current().split("## Pending")[1])

    def test_copied_status_lines_do_not_contaminate_items(self):
        self.save(payload(pending=["one"]))
        status = [
            line
            for line in self.run_cli("pending").stdout.splitlines()
            if line.startswith("\u00b7 ")
        ]
        path = self.tmp / "copy.md"
        path.write_text(
            payload(pending=["one"]).replace(
                "## Next step", "\n".join(status) + "\n## Next step"
            ),
            encoding="utf-8",
        )
        self.run_cli("save", "--agent", "claude", "--input", str(path))
        states = handover.item_states(self.current(), {}, handover._now())
        self.assertEqual([s["text"] for s in states], ["one"])

    # --- compatibility ---------------------------------------------------

    def legacy_slot(self, items, created):
        slot = self.slot()
        slot.mkdir(parents=True, exist_ok=True)
        body = payload(pending=items)
        (slot / "current.md").write_text(
            f"---\nschema_version: 1\ncreated_at: {created}\nsource_agent: codex\n"
            f"---\n\n{body}",
            encoding="utf-8",
        )

    def test_legacy_handover_without_ids_still_works(self):
        created = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2, hours=1)
        ).isoformat()
        self.legacy_slot([f"live {i}" for i in range(6)], created)
        pending = self.run_cli("pending")
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertIn("Item status (6/10)", pending.stdout)
        self.assertIn("2 d, 0 carry(ies)", pending.stdout)
        legacy_id = re.search(r"\[(h-[0-9a-f]+)\] live 0", pending.stdout).group(1)

        ok = self.save(
            payload(
                pending=[f"live {i}" for i in range(1, 6)],
                completed=[f"[{legacy_id}] done, PR #620 merged"],
            )
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertNotIn("live 0", self.current())
        open_part = self.current().split("## Blockers")[1].split("## Next step")[0]
        self.assertEqual(len(set(re.findall(r"\[(h-[0-9a-f]+)\]", open_part))), 5)
        meta = handover.load_item_meta(self.slot())
        self.assertTrue(all(r["carries"] == 0 for r in meta.values()))

    # --- pending and commit ----------------------------------------------

    def test_pending_flags_items_that_expire_if_carried_again(self):
        self.save(payload(pending=["one"]))
        self.save(payload())
        self.save(payload(pending=["two"]))
        out = self.run_cli("pending").stdout
        two, one = re.findall(r"\[(h-[0-9a-f]+)\] (?:one|two)", out)
        self.assertIn(f"\u00b7 {one}: 0 d, 2 carry(ies) -> EXPIRES if next save", out)
        self.assertIn(f"\u00b7 {two}: 0 d, 0 carry(ies)\n", out)

    def test_pending_counts_an_item_listed_twice_once(self):
        self.save(payload(pending=["one"], blockers=["one"]))
        self.assertIn("Item status (1/10)", self.run_cli("pending").stdout)

    def test_commit_archives_the_item_records(self):
        self.save(payload(pending=["one"]))
        self.assertTrue((self.slot() / handover.ITEMS_FILE).exists())
        self.assertEqual(self.run_cli("commit").returncode, 0)
        self.assertFalse((self.slot() / handover.ITEMS_FILE).exists())
        self.assertTrue(list((self.slot() / "archive").glob("*.items.json")))


if __name__ == "__main__":
    unittest.main()
