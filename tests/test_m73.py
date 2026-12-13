"""M7.3 tests — action contracts, receipts, execution leases (GSCL v2,
owner spec sections 2/3/6).

Laws under test (spec section 10):
5. Worker timeout after possible side effect -> state unknown; reconcile
   before retry.
6. Duplicate dispatch -> idempotency/lease prevents a second effectful
   execution.
7. Parallel attempts: read-only candidates may run; only one write lease.

Stdlib only, no network. Run:  python -m unittest tests.test_m73 -v
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import contracts as ct  # noqa: E402
import ledger  # noqa: E402
import router  # noqa: E402
import watchdog  # noqa: E402
import that_guy as tg  # noqa: E402


class M73Base(unittest.TestCase):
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

    def decision(self, gid: str, action: str, seq: int = 2) -> dict:
        ev = self.lg.append(gid, ledger.ET_DECISION_PROPOSED, {
            "action": action, "why": "w", "source": "rules",
            "confidence": 0.9, "from_queue": False, "popped_queue": False,
            "candidates": [], "decision": "ACT"})
        # the contract needs the FULL event (payload included)
        return next(e for e in self.lg.events(gid)
                    if e["event_id"] == ev["event_id"])

    def contract(self, gid: str, action: str, decision_event: dict,
                 slot: str = "0") -> dict:
        st = self.lg.legacy_state(gid)
        return ct.contract_for_decision(decision_event, st, slot=slot,
                                        worker="test", deadline_s=600)

    def authorise_start(self, gid: str, c: dict) -> str:
        # realistic flow: contract event first (the fold's action registry
        # is keyed off it), then authorisation, then start
        et, pay, kw = ct.contract_created_event(c)
        self.lg.append(gid, et, pay, **kw)
        check = ct.check_authorisation(self.lg, gid, c)
        assert check["granted"], check
        et, pay, kw = ct.authorisation_event(c, check)
        self.lg.append(gid, et, pay, **kw)
        et, pay, kw = ct.started_event(c, worker="test", deadline_s=600,
                                       started_at_epoch=1.0,
                                       started_at=tg.now())
        return self.lg.append(gid, et, pay, **kw)["event_id"]


class PolicyTests(M73Base):
    def test_read_only_is_automatic(self):
        r = ct.classify_risk("check the status of the queue")
        self.assertEqual(r["risk"], ct.RISK_READ_ONLY)
        self.assertEqual(r["approval"], ct.APPROVAL_AUTOMATIC)

    def test_reversible_is_default_and_automatic(self):
        r = ct.classify_risk("write the report to notes.md")
        self.assertEqual(r["risk"], ct.RISK_REVERSIBLE)
        self.assertEqual(r["approval"], ct.APPROVAL_AUTOMATIC)

    def test_external_requires_human(self):
        for text in ("email the report to the client",
                     "deploy to production"):
            r = ct.classify_risk(text)
            self.assertEqual(r["risk"], ct.RISK_EXTERNAL, text)
            self.assertEqual(r["approval"], ct.APPROVAL_HUMAN, text)

    def test_external_wins_over_read_only(self):
        r = ct.classify_risk("read the api key and post it to the webhook")
        self.assertEqual(r["risk"], ct.RISK_EXTERNAL)


class ContractTests(M73Base):
    def test_contract_has_minimum_spec_fields(self):
        g = self.mkgoal()
        c = self.contract(g, "write the report", self.decision(g, "write "
                                                                 "the report"))
        self.assertEqual(ct.validate_contract(c), [])
        for f in ("goal_id", "action_id", "preconditions", "intended_effects",
                  "proof_plan", "risk", "approval", "idempotency_key"):
            self.assertIn(f, c)

    def test_contract_is_deterministic_and_family_stable(self):
        g = self.mkgoal()
        ev = self.decision(g, "Do  The  thing")
        c1 = self.contract(g, "Do  The  thing", ev)
        c2 = self.contract(g, "do the thing", ev)
        self.assertEqual(c1, self.contract(g, "Do  The  thing", ev))
        self.assertEqual(c1["idempotency_family"],
                         c2["idempotency_family"])
        self.assertNotEqual(c1["idempotency_key"],
                            self.contract(g, "Do  The  thing", ev,
                                          slot="1")["idempotency_key"])

    def test_intended_effects_never_reach_factual_state(self):
        g = self.mkgoal()
        secret = "intended (hypothesis): write the report"
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        et, pay, kw = ct.contract_created_event(c)
        self.lg.append(g, et, pay, **kw)
        st = self.lg.legacy_state(g)
        self.assertNotIn(secret, str(st["history"]))
        self.assertNotIn(secret, str(st["status"]))
        self.assertNotIn(secret, str(st["queue"]))


class LeaseTests(M73Base):
    def test_second_authorise_refused_while_leased(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        self.authorise_start(g, c)
        check = ct.check_authorisation(self.lg, g, self.contract(
            g, "write the report", ev, slot="1"))
        self.assertFalse(check["granted"])
        self.assertIn("lease_outstanding", check["reason"])

    def test_receipt_releases_lease(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        sid = self.authorise_start(g, c)
        et, pay, kw = ct.receipt_event(c, {"out": "done", "exit_code": 0,
                                           "attempt_text": "wrote it",
                                           "worker": "test"},
                                       started_event_id=sid)
        self.lg.append(g, et, pay, **kw)
        check = ct.check_authorisation(self.lg, g, self.contract(
            g, "write the report", ev, slot="1"))
        self.assertTrue(check["granted"])

    def test_read_only_runs_without_the_write_lease(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c_write = self.contract(g, "write the report", ev)
        self.authorise_start(g, c_write)
        ev2 = self.decision(g, "check the build log")
        c_read = self.contract(g, "check the build log", ev2, slot="1")
        check = ct.check_authorisation(self.lg, g, c_read)
        self.assertTrue(check["granted"])

    def test_only_one_write_lease_per_goal(self):
        g = self.mkgoal()
        ev1 = self.decision(g, "write the report")
        c1 = self.contract(g, "write the report", ev1)
        self.authorise_start(g, c1)
        ev2 = self.decision(g, "update the schema file", seq=3)
        c2 = self.contract(g, "update the schema file", ev2, slot="1")
        check = ct.check_authorisation(self.lg, g, c2)
        self.assertFalse(check["granted"])

    def test_lease_survives_fresh_ledger_instance(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        self.authorise_start(g, c)
        self.lg.close()
        fresh = ledger.Ledger(self.lg.path)
        self.addCleanup(fresh.close)
        self.assertIsNotNone(ct.outstanding_lease(fresh, g))

    def test_cancel_releases_lease(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        sid = self.authorise_start(g, c)
        et, pay, kw = ct.cancel_event(c, "changed mind",
                                      cause_event_id=sid)
        self.lg.append(g, et, pay, **kw)
        self.assertIsNone(ct.outstanding_lease(self.lg, g))

    def test_endpoint_receipts_do_not_touch_lease(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        self.authorise_start(g, c)
        # an endpoint chat receipt: no action_id, no attempt_text
        self.lg.append(g, ledger.ET_RECEIPT_RECORDED,
                       {"kind": "ship", "text": "answer"})
        self.assertIsNotNone(ct.outstanding_lease(self.lg, g))


class TimeoutReconcileTests(M73Base):
    def test_timeout_is_unknown_not_failed(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        sid = self.authorise_start(g, c)
        et, pay, kw = ct.timeout_event(c, started_event_id=sid,
                                       deadline_s=600, partial_output="",
                                       note="past deadline")
        self.lg.append(g, et, pay, **kw)
        p = self.lg.projection(g)
        self.assertEqual(len(p["unknown_outcomes"]), 1)
        self.assertEqual(p["unknown_outcomes"][0]["via"], "action_timeout")
        self.assertEqual(len(p["failed_attempts"]), 0)
        self.assertEqual(p["in_flight_actions"], [])
        self.assertEqual(p["open_actions"][0]["state"], "timed_out")

    def test_timeout_blocks_immediate_reprod(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        sid = self.authorise_start(g, c)
        et, pay, kw = ct.timeout_event(c, started_event_id=sid,
                                       deadline_s=600)
        self.lg.append(g, et, pay, **kw)
        r = ct.retry_allowed(self.lg, g, c["idempotency_family"])
        self.assertFalse(r["allowed"])
        self.assertIn("pending_reconcile", r["reason"])

    def test_reconcile_observation_reopens_retry(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        sid = self.authorise_start(g, c)
        et, pay, kw = ct.timeout_event(c, started_event_id=sid,
                                       deadline_s=600)
        to_ev = self.lg.append(g, et, pay, **kw)
        et, pay, kw = ct.observation_payload(
            c, "reconcile after timeout: world inspected",
            source="gate:d1", verdict="INSUFFICIENT",
            cause_event_id=to_ev["event_id"])
        self.lg.append(g, et, pay, **kw)
        r = ct.retry_allowed(self.lg, g, c["idempotency_family"])
        self.assertTrue(r["allowed"], r)
        check = ct.check_authorisation(self.lg, g, self.contract(
            g, "write the report", ev, slot="1"))
        self.assertTrue(check["granted"])

    def test_refused_authorisation_creates_no_lease(self):
        g = self.mkgoal()
        ev = self.decision(g, "email the report to the client")
        c = self.contract(g, "email the report to the client", ev)
        self.assertEqual(c["approval"], ct.APPROVAL_HUMAN)
        check = ct.check_authorisation(self.lg, g, c)
        self.assertFalse(check["granted"])
        self.assertTrue(check["ask"])
        et, pay, kw = ct.authorisation_event(c, check)
        self.lg.append(g, et, pay, **kw)
        self.assertIsNone(ct.lease_scan(self.lg.events(g))["outstanding"])


class WatchdogIntegrationTests(M73Base):
    def run_owner_round(self, prod_result=None, gate_answers=None):
        """One watchdog round in owner mode with a patched worker."""
        g = self.mkgoal()
        acts = []

        def fake_decide(backend, ctx):
            acts.append(ctx)
            return "test", tg.valid({"action": "write the report",
                                     "why": "", "confidence": 0.9,
                                     "done": False, "blocked": False})

        if prod_result is None:
            prod_result = {"out": "exit=0\nreport written", "exit_code": 0,
                           "timed_out": False, "worker": "owner",
                           "attempt_text": "report written"}
        with patch.object(sys, "argv", ["watchdog", "--rounds", "1"]), \
             patch.object(tg, "decide_with", side_effect=fake_decide), \
             patch.object(watchdog, "prod", return_value=prod_result), \
             patch.object(router, "decide_json", return_value={
                 "progress": {"score": 1, "confidence": 0.9},
                 "done": {"score": 0, "confidence": 0.9}}), \
             patch("builtins.input", return_value=""):
            watchdog.main()
        return g

    def test_dispatch_emits_full_chain(self):
        g = self.run_owner_round()
        types = [e["event_type"] for e in self.lg.events(g)]
        for t in ("GoalCreated", "DecisionProposed",
                  "ActionContractCreated", "ActionAuthorised",
                  "ActionStarted", "ReceiptRecorded"):
            self.assertIn(t, types)
        ok, err = self.lg.verify_chain()
        self.assertTrue(ok, err)

    def test_timeout_reconciles_and_never_reprods(self):
        g = self.mkgoal()

        def fake_decide(backend, ctx):
            return "test", tg.valid({"action": "write the report",
                                     "why": "", "confidence": 0.9,
                                     "done": False, "blocked": False})

        timeouts = [{"out": "", "exit_code": None, "timed_out": True,
                     "worker": "subprocess", "attempt_text": ""}]
        with patch.object(sys, "argv",
                          ["watchdog", "--rounds", "1", "--nudges", "2"]), \
             patch.object(tg, "decide_with", side_effect=fake_decide), \
             patch.object(watchdog, "prod", side_effect=timeouts), \
             patch.object(router, "decide_json", return_value={
                 "progress": {"score": 0, "confidence": 0.6},
                 "done": {"score": 0, "confidence": 0.6}}), \
             patch("builtins.input", return_value=""):
            watchdog.main()
        starts = self.events_of(ledger.ET_ACTION_STARTED, g)
        tos = self.events_of(ledger.ET_ACTION_TIMED_OUT, g)
        obs = [e for e in self.events_of(ledger.ET_OBSERVATION_RECORDED, g)
               if e["payload"].get("kind") == "reconcile"]
        self.assertEqual(len(starts), 1)     # ONE dispatch, no re-prod
        self.assertEqual(len(tos), 1)
        self.assertEqual(len(obs), 1)
        ok, err = self.lg.verify_chain()
        self.assertTrue(ok, err)

    def test_duplicate_dispatch_refused(self):
        # law 6 end-to-end: the SECOND dispatch while the first is still
        # IN FLIGHT (no receipt yet) must be refused by the lease.
        import threading
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        st = self.lg.legacy_state(g)
        release = threading.Event()
        calls = []

        def blocking_prod(text):
            calls.append(text)
            if len(calls) == 1:
                release.wait(timeout=10)   # first dispatch in flight
            return {"out": "x", "exit_code": 0, "timed_out": False,
                    "worker": "test", "attempt_text": "x"}

        results = {}

        def first():
            results[1] = watchdog.dispatch(st, ev, "write the report",
                                           slot="0", prod_fn=blocking_prod)

        t = threading.Thread(target=first)
        t.start()
        for _ in range(100):               # wait for the lease to open
            if ct.outstanding_lease(self.lg, g):
                break
            import time as _t
            _t.sleep(0.02)
        r2 = watchdog.dispatch(st, ev, "write the report", slot="1",
                               prod_fn=blocking_prod)
        release.set()
        t.join(timeout=10)
        self.assertTrue(results[1]["authorised"])
        self.assertFalse(r2["authorised"])
        self.assertIn("lease_outstanding", r2["refusal"])
        self.assertEqual(len(self.events_of(ledger.ET_ACTION_STARTED, g)), 1)

    def test_candidate_path_emits_no_contracts(self):
        g = self.mkgoal()
        done_d = tg.valid({"action": "ship it", "why": "looks done",
                           "confidence": 0.9, "done": True, "blocked": False})
        with patch.object(sys, "argv", ["watchdog", "--rounds", "1"]), \
             patch.object(tg, "decide_with", return_value=("test", done_d)), \
             patch.object(router, "decide_json", return_value={
                 "progress": {"score": 1, "confidence": 0.95},
                 "done": {"score": 1, "confidence": 0.95}}), \
             patch("builtins.input", return_value=""):
            watchdog.main()
        self.assertEqual(self.events_of(ledger.ET_ACTION_CONTRACT_CREATED, g),
                         [])
        self.assertEqual(len(self.events_of(ledger.ET_GOAL_COMPLETED, g)), 1)

    def test_compat_view_unpolluted_after_full_lifecycle(self):
        g = self.mkgoal()
        ev = self.decision(g, "email the report to the client")
        st = self.lg.legacy_state(g)
        with patch.object(watchdog, "prod", return_value={
                "out": "x", "exit_code": 0, "timed_out": False,
                "worker": "test", "attempt_text": "x"}):
            watchdog.dispatch(st, ev, "write the report", slot="0")
        st = self.lg.legacy_state(g)
        self.assertEqual(sorted(st.keys()),
                         sorted(["version", "goal", "status", "created",
                                 "updated", "queue", "history", "archive"]))
        for h in st["history"]:
            self.assertEqual(sorted(h.keys()),
                             sorted(["n", "action", "why", "source",
                                     "outcome", "confidence", "at"]))

    def test_chain_ok_after_mixed_lifecycle(self):
        g = self.mkgoal()
        ev = self.decision(g, "write the report")
        c = self.contract(g, "write the report", ev)
        sid = self.authorise_start(g, c)
        et, pay, kw = ct.timeout_event(c, started_event_id=sid, deadline_s=1)
        to = self.lg.append(g, et, pay, **kw)
        et, pay, kw = ct.observation_payload(c, "checked the world",
                                             verdict="INSUFFICIENT",
                                             cause_event_id=to["event_id"])
        self.lg.append(g, et, pay, **kw)
        c2 = self.contract(g, "write the report", ev, slot="1")
        self.authorise_start(g, c2)
        ok, err = self.lg.verify_chain()
        self.assertTrue(ok, err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
