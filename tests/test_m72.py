"""M7.2 tests — the Event Ledger (GSCL v2, owner spec 12-11).

Laws under test (spec section 10):
1. Verifier unavailable -> INSUFFICIENT recorded, no done commit.
3. Partial progress -> evidence commits, predicate stays unsatisfied.
8. D1 says COMPLETE -> the gate (owner or d1) still decides.
9. Ledger replay: rebuilding the projection produces the same present.

Stdlib only. No network: router.decide_json is stubbed where the gate
runs. Run:  python -m unittest tests.test_m72 -v
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ledger  # noqa: E402
import router  # noqa: E402
import watchdog  # noqa: E402
import that_guy as tg  # noqa: E402


class M72Base(unittest.TestCase):
    """Every test gets a throwaway ledger + state.json path."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.tmp = tmp
        self.addCleanup(tmp.cleanup)          # LIFO: runs LAST
        self.state_path = Path(os.path.join(tmp.name, "state.json"))
        self.lg = ledger.Ledger(os.path.join(tmp.name, "ledger.db"))
        self.addCleanup(self.lg.close)        # runs FIRST: free the file
        for p in (patch.object(tg, "STATE_PATH", self.state_path),
                  patch.object(tg, "LEDGER", self.lg)):
            p.start()
            self.addCleanup(p.stop)

    def mkgoal(self, text: str = "test goal") -> str:
        return self.lg.append(ledger.new_goal_id(),
                              ledger.ET_GOAL_CREATED,
                              {"goal": text, "created": tg.now()})["goal_id"]

    def events_of(self, etype: str, gid: str | None = None) -> list:
        return [e for e in self.lg.events(gid)
                if e["event_type"] == etype]

    def load(self) -> dict:
        return tg.load_state()


class LedgerCoreTests(M72Base):
    def test_seq_increments_per_goal(self):
        g = self.mkgoal()                       # GoalCreated = seq 1
        a = self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["x"]})
        b = self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["x", "y"]})
        self.assertEqual((a["seq"], b["seq"]), (2, 3))

    def test_duplicate_event_id_raises(self):
        g = self.mkgoal()
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": []})
        conn = sqlite3.connect(self.lg.path)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO events (goal_id, seq, event_id, event_type,"
                " occurred_at, recorded_at, payload_json, evidence_json,"
                " prev_hash, event_hash)"
                " VALUES (?, 9, (SELECT event_id FROM events LIMIT 1),"
                " 'X', 't', 't', '{}', '[]', NULL, 'h')", (g,))
        conn.close()

    def test_fresh_instance_sees_events(self):
        g = self.mkgoal()
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["a"]})
        again = ledger.Ledger(self.lg.path)
        self.addCleanup(again.close)
        self.assertEqual(len(again.events(g)), 2)
        self.assertEqual(again.active_goal_id(), g)


class HashChainTests(M72Base):
    def test_chain_verifies_and_genesis(self):
        g = self.mkgoal()
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["a"]})
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["b"]})
        evs = self.lg.events(g)
        self.assertIsNone(evs[0]["prev_hash"])
        h = ledger.event_hash(g, 1, evs[0]["event_id"], evs[0]["event_type"],
                              None, None, evs[0]["occurred_at"],
                              evs[0]["payload"], evs[0]["evidence"], None)
        self.assertEqual(h, evs[0]["event_hash"])
        ok, err = self.lg.verify_chain()
        self.assertTrue(ok, err)

    def test_tamper_detected_at_exact_seq(self):
        g = self.mkgoal()
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["a"]})
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["b"]})
        conn = sqlite3.connect(self.lg.path)
        conn.execute("UPDATE events SET payload_json = ? WHERE seq = 2",
                     (ledger.canonical({"queue": ["hacked"]}),))
        conn.commit()
        conn.close()
        ok, err = self.lg.verify_chain()
        self.assertFalse(ok)
        self.assertIn("seq 2", err)

    def test_deleted_row_breaks_continuity(self):
        g = self.mkgoal()
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["a"]})
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["b"]})
        conn = sqlite3.connect(self.lg.path)
        conn.execute("DELETE FROM events WHERE seq = 1")
        conn.commit()
        conn.close()
        ok, err = self.lg.verify_chain()
        self.assertFalse(ok)
        self.assertIn("continuity", err)


class ReplayTests(M72Base):
    """Law 9: the projection is a pure function of the events — a fresh
    process (new Ledger instance) rebuilds the identical present."""

    def test_scripted_goal_replays_identically(self):
        st = self.load()
        self.mkgoal()
        st = self.load()
        tg.commit(st, ledger.ET_GOAL_REVISED, {"queue": ["q1"]})
        tg.commit(st, ledger.ET_DECISION_PROPOSED, {
            "action": "a1", "why": "w1", "source": "rules",
            "confidence": 0.9, "from_queue": True, "popped_queue": True,
            "candidates": [["a1", "w1"]], "decision": "ACT"})
        tg.commit(st, ledger.ET_DECISION_PROPOSED, {
            "action": "a2", "why": "w2", "source": "d1", "confidence": 0.8,
            "from_queue": False, "popped_queue": False, "candidates": [],
            "decision": "ACT"})
        tg.commit(st, ledger.ET_TRANSITION_COMMITTED, {
            "outcome": "done", "n": 1, "via": "cli"})
        tg.commit(st, ledger.ET_VERIFICATION_RECORDED, {
            "verdict": "PROGRESS", "done": False, "progressed": True,
            "conf": 0.7, "note": "half", "action": "a2", "gate": "d1"})
        tg.commit(st, ledger.ET_TRANSITION_COMMITTED, {
            "outcome": "progressed", "append": True, "action": "a2",
            "why": "progress row", "source": "watchdog", "via": "watchdog"})
        tg.commit(st, ledger.ET_GOAL_BLOCKED, {"reason": "stuck"})

        first = self.lg.legacy_state()
        proj_first = self.lg.projection()
        # a "restart": brand-new Ledger over the same file
        again = ledger.Ledger(self.lg.path)
        self.addCleanup(again.close)
        second = again.legacy_state()
        proj_second = again.projection()
        strip = lambda d: {k: v for k, v in d.items() if k != "updated"}
        self.assertEqual(strip(first), strip(second))
        self.assertEqual(proj_first, proj_second)
        # the fold says what it must say
        self.assertEqual([h["outcome"] for h in second["history"]],
                         ["done", "told", "progressed"])
        self.assertEqual(second["queue"], [])            # popped
        self.assertEqual(second["status"], "blocked")
        p = proj_second
        self.assertEqual(len(p["verified_facts"]), 1)    # the done commit
        self.assertEqual(len(p["progressed"]), 2)        # verdict + commit
        self.assertEqual(len(p["unknown_outcomes"]), 0)
        self.assertEqual(len(p["failed_attempts"]), 0)
        self.assertEqual(len(p["blocked_reasons"]), 1)
        self.assertEqual(p["decisions"], 2)


class FoldTests(M72Base):
    def test_decision_pops_queue_only_when_flagged(self):
        g = self.mkgoal()
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["q1", "q2"]})
        self.lg.append(g, ledger.ET_DECISION_PROPOSED, {
            "action": "a", "why": "", "source": "rules", "confidence": None,
            "from_queue": True, "popped_queue": True, "candidates": [],
            "decision": "ACT"})
        self.lg.append(g, ledger.ET_DECISION_PROPOSED, {
            "action": "b", "why": "", "source": "rules", "confidence": None,
            "from_queue": False, "popped_queue": False, "candidates": [],
            "decision": "ACT"})
        p = self.lg.projection(g)
        self.assertEqual(p["queue"], ["q2"])
        self.assertEqual([h["n"] for h in p["history"]], [1, 2])

    def test_commit_resolves_by_target_then_n_then_last(self):
        g = self.mkgoal()
        d1 = self.lg.append(g, ledger.ET_DECISION_PROPOSED, {
            "action": "a1", "why": "", "source": "rules", "confidence": None,
            "from_queue": False, "popped_queue": False, "candidates": [],
            "decision": "ACT"})
        self.lg.append(g, ledger.ET_DECISION_PROPOSED, {
            "action": "a2", "why": "", "source": "rules", "confidence": None,
            "from_queue": False, "popped_queue": False, "candidates": [],
            "decision": "ACT"})
        self.lg.append(g, ledger.ET_TRANSITION_COMMITTED, {
            "outcome": "done", "target_event_id": d1["event_id"],
            "via": "cli"})
        self.lg.append(g, ledger.ET_TRANSITION_COMMITTED, {
            "outcome": "skipped", "n": 2, "via": "cli"})
        hist = self.lg.projection(g)["history"]
        self.assertEqual([h["outcome"] for h in hist], ["done", "skipped"])

    def test_commit_appends_watchdog_row_and_suffix(self):
        g = self.mkgoal()
        self.lg.append(g, ledger.ET_DECISION_PROPOSED, {
            "action": "a", "why": "why0", "source": "rules",
            "confidence": None, "from_queue": False, "popped_queue": False,
            "candidates": [], "decision": "ACT"})
        self.lg.append(g, ledger.ET_TRANSITION_COMMITTED, {
            "outcome": "progressed", "append": True, "action": "w-row",
            "why": "partial", "source": "watchdog", "via": "watchdog"})
        self.lg.append(g, ledger.ET_TRANSITION_COMMITTED, {
            "outcome": "done", "n": 1, "via": "owner",
            "why_suffix": "[owner committed COMPLETE_CANDIDATE]"})
        p = self.lg.projection(g)
        self.assertEqual(p["history"][1]["action"], "w-row")
        self.assertIn("[owner committed", p["history"][0]["why"])
        self.assertEqual(p["history"][0]["outcome"], "done")

    def test_verification_never_touches_history_or_status(self):
        g = self.mkgoal()
        for v, done in (("PROVED", True), ("PROVED", False),
                        ("PROGRESS", False), ("INSUFFICIENT", False),
                        ("STALLED", False), ("REFUTED", False),
                        ("CONFLICT", False)):
            self.lg.append(g, ledger.ET_VERIFICATION_RECORDED, {
                "verdict": v, "done": done, "progressed": False,
                "conf": 0.9, "note": "n", "action": "a", "gate": "d1"})
        p = self.lg.projection(g)
        self.assertEqual(p["history"], [])
        self.assertEqual(p["status"], "active")
        self.assertEqual(len(p["completion_proofs"]), 1)   # PROVED+done
        self.assertEqual(len(p["verified_facts"]), 1)      # PROVED no-done
        self.assertEqual(len(p["progressed"]), 1)
        self.assertEqual(len(p["unknown_outcomes"]), 1)
        self.assertEqual(len(p["failed_attempts"]), 1)
        self.assertEqual(len(p["unresolved_conflicts"]), 2)


class MigrationTests(M72Base):
    def test_legacy_state_migrates_once(self):
        legacy = {"version": 1, "goal": "old goal", "status": "active",
                  "created": tg.now(), "updated": tg.now(),
                  "queue": ["q1"], "archive": [{"goal": "older"}],
                  "history": [
                      {"n": 1, "action": "a1", "why": "w1", "source": "d1",
                       "outcome": "told", "confidence": 0.5, "at": tg.now()},
                      {"n": 2, "action": "a2", "why": "w2", "source": "d1",
                       "outcome": "done", "confidence": 0.9, "at": tg.now()}]}
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(legacy, f)
        st = self.load()                       # triggers migration
        self.assertEqual(st["goal"], "old goal")
        self.assertEqual(st["queue"], ["q1"])
        self.assertEqual([h["outcome"] for h in st["history"]],
                         ["told", "done"])
        self.assertEqual(st["archive"], [{"goal": "older"}])
        gids = self.lg.goal_ids()
        self.assertEqual(len(self.events_of(ledger.ET_GOAL_CREATED)), 1)
        st2 = self.load()                      # second load: no re-migrate
        self.assertEqual(len(self.events_of(ledger.ET_GOAL_CREATED)), 1)
        self.assertEqual(len(self.lg.goal_ids()), len(gids))
        self.assertEqual(st2["goal"], "old goal")


class CompatViewTests(M72Base):
    def test_legacy_view_has_exactly_the_old_schema(self):
        g = self.mkgoal()
        self.lg.append(g, ledger.ET_GOAL_REVISED, {"queue": ["q"]})
        self.lg.append(g, ledger.ET_DECISION_PROPOSED, {
            "action": "a", "why": "w", "source": "d1", "confidence": 0.9,
            "from_queue": False, "popped_queue": False, "candidates": [],
            "decision": "ACT"})
        st = self.lg.legacy_state()
        self.assertEqual(
            sorted(st.keys()),
            sorted(["version", "goal", "status", "created", "updated",
                    "queue", "history", "archive"]))
        for h in st["history"]:
            self.assertEqual(
                sorted(h.keys()),
                sorted(["n", "action", "why", "source", "outcome",
                        "confidence", "at"]))
        self.assertEqual(st["version"], 1)

    def test_restart_load_matches(self):
        self.mkgoal()
        st1 = strip_updated(self.load())
        self.lg.close()
        fresh = ledger.Ledger(self.lg.path)
        self.addCleanup(fresh.close)
        with patch.object(tg, "LEDGER", fresh):
            st2 = strip_updated(self.load())
        self.assertEqual(st1, st2)


def strip_updated(st):
    return {k: v for k, v in st.items() if k != "updated"}


class VerifierOutageTests(M72Base):
    """Law 1: the gate is down -> INSUFFICIENT recorded, no done commit."""

    def run_watchdog_one_round(self):
        self.mkgoal()
        done_d = tg.valid({"action": "claim done", "why": "looks done",
                           "confidence": 0.9, "done": True, "blocked": False})
        with patch.object(sys, "argv", ["watchdog", "--rounds", "1"]), \
             patch.object(tg, "decide_with", return_value=("test", done_d)), \
             patch.object(router, "decide_json",
                          side_effect=RuntimeError("gate lane down")), \
             patch("builtins.input", return_value=""):
            watchdog.main()

    def test_outage_commits_insufficient_never_done(self):
        self.run_watchdog_one_round()
        verdicts = [e["payload"]["verdict"]
                    for e in self.events_of(ledger.ET_VERIFICATION_RECORDED)]
        self.assertIn("INSUFFICIENT", verdicts)
        done_commits = [e for e in self.events_of(ledger.ET_TRANSITION_COMMITTED)
                        if e["payload"].get("outcome") == "done"]
        self.assertEqual(done_commits, [])
        self.assertEqual(self.events_of(ledger.ET_GOAL_COMPLETED), [])
        st = self.load()
        self.assertNotEqual(st["status"], "done")


class OwnerCommitTests(M72Base):
    """Law 8: COMPLETE_CANDIDATE commits only through the owner gate."""

    def run_loop_once(self, answer):
        self.mkgoal()
        done_d = tg.valid({"action": "ship it", "why": "looks done",
                           "confidence": 0.9, "done": True, "blocked": False})
        st = self.load()
        seen = []

        def guarded_input(prompt=""):
            seen.append(str(answer))
            if len(seen) > 3:
                raise KeyboardInterrupt(f"loop guard: {seen}")
            return answer

        with patch.object(tg, "decide_with", return_value=("test", done_d)), \
             patch("builtins.input", side_effect=guarded_input):
            tg.run_loop(st, "test", once=True)
        return st

    def test_confirm_commits_goal_completed(self):
        st = self.run_loop_once("")
        self.assertEqual(st["status"], "done")
        self.assertEqual(len(self.events_of(ledger.ET_HUMAN_INPUT_REQUESTED)),
                         1)
        self.assertEqual(len(self.events_of(ledger.ET_GOAL_COMPLETED)), 1)
        gc = self.events_of(ledger.ET_GOAL_COMPLETED)[0]["payload"]
        self.assertEqual(gc["via"], "owner")
        self.assertTrue(gc["proof_event_ids"])

    def test_decline_keeps_active(self):
        st = self.run_loop_once("s")
        self.assertEqual(st["status"], "active")
        self.assertEqual(self.events_of(ledger.ET_GOAL_COMPLETED), [])


class WatchdogGapTests(M72Base):
    """The 12-12 gap fix: the watchdog never trusts the raw done flag."""

    def watchdog_candidate_round(self, gate_answers):
        self.mkgoal()
        done_d = tg.valid({"action": "claim done", "why": "looks done",
                           "confidence": 0.9, "done": True, "blocked": False})
        with patch.object(sys, "argv", ["watchdog", "--rounds", "1"]), \
             patch.object(tg, "decide_with", return_value=("test", done_d)), \
             patch.object(router, "decide_json", return_value=gate_answers), \
             patch("builtins.input", return_value=""):
            watchdog.main()

    def test_proved_candidate_completes_via_gate(self):
        self.watchdog_candidate_round({
            "progress": {"score": 1, "confidence": 0.95},
            "done": {"score": 1, "confidence": 0.95}})
        gc = self.events_of(ledger.ET_GOAL_COMPLETED)
        self.assertEqual(len(gc), 1)
        self.assertEqual(gc[0]["payload"]["via"], "gate")
        self.assertEqual(self.load()["status"], "done")

    def test_insufficient_candidate_stays_active(self):
        self.watchdog_candidate_round({
            "progress": {"score": 0, "confidence": 0.5},
            "done": {"score": 0, "confidence": 0.5}})
        self.assertEqual(self.events_of(ledger.ET_GOAL_COMPLETED), [])
        st = self.load()
        self.assertEqual(st["status"], "active")
        revised = [e for e in self.events_of(ledger.ET_GOAL_REVISED)
                   if "not confirmed" in (e["payload"].get("reason") or "")]
        self.assertEqual(len(revised), 1)


class AtomicWriteTests(M72Base):
    def test_commit_writes_state_json_atomically(self):
        self.mkgoal()
        st = self.load()
        tg.commit(st, ledger.ET_GOAL_REVISED, {"queue": ["x"]})
        with open(self.state_path, encoding="utf-8") as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk["queue"], ["x"])
        self.assertIn("updated", on_disk)
        self.assertFalse(os.path.exists(str(self.state_path) + ".tmp"))

    def test_crash_mid_write_leaves_old_file(self):
        self.mkgoal()
        st = self.load()
        tg.commit(st, ledger.ET_GOAL_REVISED, {"queue": ["x"]})
        with open(self.state_path, encoding="utf-8") as f:
            good = f.read()
        real_replace = os.replace

        def boom(a, b):
            raise RuntimeError("crash mid-write")

        with patch.object(os, "replace", boom):
            with self.assertRaises(RuntimeError):
                ledger.write_state_atomic({"goal": "half-written"},
                                          self.state_path)
        with open(self.state_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), good)
        os.replace = real_replace  # defensive; patch context already undid it


if __name__ == "__main__":
    unittest.main(verbosity=2)
