"""M7.1 regression tests — stop false commits (GSCL v2, owner spec 12-11).

Laws under test (spec section 10):
1. Verifier unavailable -> INSUFFICIENT; no positive advancement.
2. Worker claims success without evidence -> stays unverified.
3. Partial progress -> its own outcome, never DONE.
4. Model done -> COMPLETE_CANDIDATE; only the acceptance gate commits.

Stdlib only. No network: the router gate is stubbed at decide_json.
Run:  python -m unittest tests.test_m71 -v
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ledger  # noqa: E402  (M7.2: the goal event store)
import router  # noqa: E402
import watchdog  # noqa: E402
import that_guy as tg  # noqa: E402


def fresh_state():
    return {"version": 1, "goal": "test goal", "status": "active",
            "created": tg.now(), "updated": tg.now(), "queue": [],
            "history": [], "archive": []}


def tmp_ledger():
    """M7.2 patch-up: a throwaway ledger with the test goal already
    created, so tg.commit() has an active goal to append to."""
    lg = ledger.Ledger(os.path.join(tempfile.mkdtemp(), "ledger.db"))
    lg.append(ledger.new_goal_id(), ledger.ET_GOAL_CREATED,
              {"goal": "test goal", "created": tg.now()})
    return lg


class GateTests(unittest.TestCase):
    """Law 1: a verifier outage is INSUFFICIENT — never progress."""

    def test_verifier_down_is_insufficient(self):
        with patch.object(router, "decide_json",
                          side_effect=RuntimeError("lane down")):
            v = watchdog.gate("g", "do a thing", "worker says done")
        self.assertEqual(v["verdict"], "INSUFFICIENT")
        self.assertFalse(v["progressed"])
        self.assertFalse(v["done"])

    def test_undecodable_verdict_is_insufficient(self):
        with patch.object(router, "decide_json", return_value={}):
            v = watchdog.gate("g", "do a thing", "worker output")
        self.assertEqual(v["verdict"], "INSUFFICIENT")
        self.assertFalse(v["progressed"])
        self.assertFalse(v["done"])

    def test_false_completion_claim_is_not_done(self):
        """Law 2: 'finished successfully' without evidence stays unverified."""
        with patch.object(router, "decide_json", return_value={
                "progress": {"score": 1, "confidence": 0.8},
                "done": {"score": 0, "confidence": 0.9}}):
            v = watchdog.gate("g", "do a thing",
                              "finished successfully, trust me")
        self.assertFalse(v["done"])
        self.assertNotEqual(v["verdict"], "PROVED")

    def test_verified_done_is_proved(self):
        with patch.object(router, "decide_json", return_value={
                "progress": {"score": 1, "confidence": 0.95},
                "done": {"score": 1, "confidence": 0.93}}):
            v = watchdog.gate("g", "do a thing", "exit 0; tables verified")
        self.assertEqual(v["verdict"], "PROVED")
        self.assertTrue(v["done"])

    def test_partial_progress_is_progress_not_done(self):
        """Law 3: partial progress gets its own outcome, never DONE."""
        with patch.object(router, "decide_json", return_value={
                "progress": {"score": 1, "confidence": 0.7},
                "done": {"score": 0, "confidence": 0.85}}):
            v = watchdog.gate("g", "do a thing", "half of it works now")
        self.assertEqual(v["verdict"], "PROGRESS")
        self.assertTrue(v["progressed"])
        self.assertFalse(v["done"])

    def test_outcomes_are_distinct_in_state(self):
        """Progress and completion never collapse into one history value."""
        with patch.object(tg, "LEDGER", tmp_ledger()):
            st = fresh_state()
            watchdog.mark(st, "half done", "progressed", "partial")
            watchdog.mark(st, "all done", tg.DONE, "verified")
        # commit() refreshes st in place — the history IS the ledger fold
        outcomes = [h["outcome"] for h in st["history"]]
        self.assertEqual(outcomes, ["progressed", "done"])


class DeciderTests(unittest.TestCase):
    """Law 4: the model's done is a CANDIDATE — only the acceptance gate
    (here: the owner at CLI speed) commits GoalCompleted."""

    def test_model_done_becomes_candidate_not_done(self):
        st = fresh_state()
        with patch.object(tg, "decide_with", return_value=(
                "test", tg.valid({"action": "ship it", "why": "looks done",
                                  "confidence": 0.9, "done": True,
                                  "blocked": False}))), \
             patch.object(tg, "LEDGER", tmp_ledger()):
            tg.one_decision(st, "test")
        self.assertEqual(st["status"], "complete-candidate")
        self.assertNotEqual(st["status"], "done")

    def test_candidate_commits_only_on_owner_confirmation(self):
        st = fresh_state()
        d = tg.valid({"action": "ship it", "why": "looks done",
                      "confidence": 0.9, "done": True, "blocked": False})
        with patch.object(tg, "decide_with", return_value=("test", d)), \
             patch.object(tg, "LEDGER", tmp_ledger()), \
             patch("builtins.input", return_value=""):
            tg.run_loop(st, "test", once=True)
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["history"][-1]["outcome"], tg.DONE)

    def test_candidate_rejected_keeps_goal_active(self):
        st = fresh_state()
        done_d = tg.valid({"action": "ship it", "why": "looks done",
                           "confidence": 0.9, "done": True, "blocked": False})
        plain_d = tg.valid({"action": "keep going", "why": "",
                            "confidence": 0.5, "done": False, "blocked": False})
        with patch.object(tg, "decide_with",
                          side_effect=[("test", done_d), ("test", plain_d)]), \
             patch.object(tg, "LEDGER", tmp_ledger()), \
             patch("builtins.input", return_value="s"):
            tg.run_loop(st, "test", once=True)
        self.assertEqual(st["status"], "active")
        for h in st["history"]:
            self.assertNotEqual(h["outcome"], tg.DONE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
