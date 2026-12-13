#!/usr/bin/env python3
"""watchdog — that_guy's prod loop (the Ralph Wiggum technique).

Stupid persistence, house-grade. THAT GUY decides THE next action, a
worker gets prodded with it, d1 gates the outcome, and the loop re-prods
until the goal is done or honestly blocked. No clever planning beyond one
action at a time — the loop IS the intelligence.

  decide   that_guy (d1 backends) — the one next action
  prod     a worker runs the action:
             THAT_GUY_WORKER_CMD set   -> a command template with {action}
                                          (e.g. 'dsh headless "{action}"')
             unset                     -> YOU are the worker; the loop
                                          prints the action and waits
  gate     d1 scores the worker's output: PROVED / PROGRESS / STALLED /
           INSUFFICIENT (closed enum, native confidence). Gate lane down
           -> INSUFFICIENT, fail-closed: no advancement without a verdict.
  re-prod  stalled -> nudge the same action (THAT_GUY_WATCHDOG_NUDGES),
           then re-decide. Rounds cap -> BLOCKED, surfaced, loop exits.

State lives in that_guy's event ledger (ledger.db, M7.2) — the watchdog
and the CLI are the same foreman's two hands; state.json is a rebuilt
compatibility view.

Env: THAT_GUY_WORKER_CMD (template, {action} placeholder),
THAT_GUY_WATCHDOG_ROUNDS (8), THAT_GUY_WATCHDOG_NUDGES (2),
THAT_GUY_WORKER_TIMEOUT (600 s), THAT_GUY_BACKEND (auto).

CLI:
  python watchdog.py "the goal"    # start (archives any old goal)
  python watchdog.py               # resume the active goal
      --rounds N --nudges N --backend d1|auto|rules
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import contracts as ct  # noqa: E402
import ledger  # noqa: E402
import that_guy as tg  # noqa: E402
import router  # noqa: E402

BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"

ROUNDS = int(os.environ.get("THAT_GUY_WATCHDOG_ROUNDS", "8"))
NUDGES = int(os.environ.get("THAT_GUY_WATCHDOG_NUDGES", "2"))
WORKER_TIMEOUT = int(os.environ.get("THAT_GUY_WORKER_TIMEOUT", "600"))


def say(text: str) -> None:
    print(f"{BOLD}{text}{RESET}" if sys.stdout.isatty() else text)


def mutter(text: str) -> None:
    print(f"{DIM}{text}{RESET}" if sys.stdout.isatty() else text)


def worker_cmd() -> str | None:
    return os.environ.get("THAT_GUY_WORKER_CMD") or None


def prod(action: str) -> dict:
    """M7.3 evidence adapter: the environment's report (exit code, output)
    is RECEIPT evidence; the worker's own words are ATTEMPT evidence —
    typed apart per spec section 3. A timeout is never a fabricated
    marker string: it is unknown, and the loop must reconcile (law 5).
    (This is the M7.3 version of the M7.1 fail-closed lesson.)"""
    tmpl = worker_cmd()
    if not tmpl:
        say(f"  PROD: {action}")
        try:
            note = input("  [you are the worker] Enter when done, "
                         "or type what happened: ").strip()
        except EOFError:
            note = ""
        return {"out": note or "(owner reports no output)",
                "exit_code": None, "timed_out": False, "worker": "owner",
                "attempt_text": note}
    cmd = tmpl.replace("{action}", action.replace('"', "'"))
    mutter(f"  prod -> {cmd[:100]}")
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=WORKER_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        partial = getattr(e, "stdout", "") or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", "replace")
        # Windows kills cmd.exe but may orphan grandchildren — the side
        # effect may have landed after the deadline. That is exactly why
        # the timeout path reconciles before any retry.
        return {"out": (partial or "")[-1000:], "exit_code": None,
                "timed_out": True,
                "worker": tmpl.split()[0] if tmpl.split() else "subprocess",
                "attempt_text": ""}
    out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    return {"out": out[-2000:] if out else "(no output)",
            "exit_code": r.returncode, "timed_out": False,
            "worker": tmpl.split()[0] if tmpl.split() else "subprocess",
            "attempt_text": (r.stdout or "")[:2000]}


def dispatch(st: dict, decision_event: dict, action_text: str, slot: str,
             prod_fn=None, worker_text: str | None = None) -> dict:
    """M7.3: contract -> authorise -> start -> prod -> receipt | timeout.
    Every step lands in the ledger through the one seam. The contract's
    idempotency family rides the LOGICAL action (stable across nudges);
    worker_text is only what the worker is told. Returns
    {"contract","authorised","refusal","started_event_id",
     "timeout_event_id","receipt_event_id","out","timed_out"}."""
    lg = tg._get_ledger()
    gid = lg.active_goal_id()
    c = ct.contract_for_decision(decision_event, st, slot=slot,
                                 worker=(worker_cmd() or "owner"),
                                 deadline_s=WORKER_TIMEOUT)
    ev_t, pay, kw = ct.contract_created_event(c)
    tg.commit(st, ev_t, pay, **kw)
    check = ct.check_authorisation(lg, gid, c)
    ev_t, pay, kw = ct.authorisation_event(c, check)
    tg.commit(st, ev_t, pay, **kw)
    if check["ask"]:
        # external/irreversible: the owner decides (spec section 6).
        # Headless EOF fails CLOSED - never approval, never a hang.
        human = tg.commit(st, ledger.ET_HUMAN_INPUT_REQUESTED, {
            "request": f"approve external action: {action_text[:120]}",
            "options": ["approve", "cancel"],
            "contract_action_id": c["action_id"],
            "reason": check["reason"]})
        say(f"EXTERNAL ACTION (risk={c['risk']}): {action_text}")
        try:
            ans = input("  approve? [y]=approve  anything else=cancel: "
                        ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans = ""
        if ans == "y":
            ok = {"granted": True, "reason": None, "ask": False}
            ev_t, pay, kw = ct.authorisation_event(
                c, ok, human_event_id=human["event_id"])
            tg.commit(st, ev_t, pay, **kw)
        else:
            ev_t, pay, kw = ct.cancel_event(c, "human declined",
                                            cause_event_id=human["event_id"])
            tg.commit(st, ev_t, pay, **kw)
            return {"contract": c, "authorised": False,
                    "refusal": "human declined", "started_event_id": None,
                    "timeout_event_id": None, "receipt_event_id": None,
                    "out": None, "timed_out": False}
    elif not check["granted"]:
        return {"contract": c, "authorised": False,
                "refusal": check["reason"], "started_event_id": None,
                "timeout_event_id": None, "receipt_event_id": None,
                "out": None, "timed_out": False}
    ev_t, pay, kw = ct.started_event(c, worker=(worker_cmd() or "owner"),
                                     deadline_s=WORKER_TIMEOUT,
                                     started_at_epoch=time.time(),
                                     started_at=tg.now())
    started = tg.commit(st, ev_t, pay, **kw)
    res = (prod_fn or prod)(worker_text or action_text)
    if res["timed_out"]:
        ev_t, pay, kw = ct.timeout_event(
            c, started_event_id=started["event_id"],
            deadline_s=WORKER_TIMEOUT, partial_output=res.get("out") or "",
            note="worker past its deadline - outcome unknown")
        to_ev = tg.commit(st, ev_t, pay, **kw)
        return {"contract": c, "authorised": True, "refusal": None,
                "started_event_id": started["event_id"],
                "timeout_event_id": to_ev["event_id"],
                "receipt_event_id": None, "out": res.get("out") or "",
                "timed_out": True}
    ev_t, pay, kw = ct.receipt_event(c, res,
                                     started_event_id=started["event_id"])
    rc_ev = tg.commit(st, ev_t, pay, **kw)
    return {"contract": c, "authorised": True, "refusal": None,
            "started_event_id": started["event_id"],
            "timeout_event_id": None, "receipt_event_id": rc_ev["event_id"],
            "out": res["out"], "timed_out": False}


def gate(goal: str, action: str, output: str) -> dict:
    """The sheriff's gate: d1 judges the worker's output iaw the Lore.
    M7.1 (GSCL v2): verification outcomes are PROVED / INSUFFICIENT —
    a verifier outage is INSUFFICIENT, never progress. The loop must
    not quietly advance on an unavailable gate. Only a PROVED done
    commits; progress and completion are different outcomes."""
    state = (f"GOAL: {str(goal)[:250]}\nACTION GIVEN TO THE WORKER: "
             f"{str(action)[:250]}\nWORKER OUTPUT:\n{str(output)[:1200]}")
    try:
        ans = router.systemone(state, {
            "progress": {
                "instructions": "Did this worker output move the action "
                                "forward, or is it stalled (no output, errors, "
                                "circling, asking questions it should answer)?",
                "type": "score", "criteria": ["stalled", "progressed"]},
            "done": {
                "instructions": "Does this output show the ACTION fully done "
                                "with supporting evidence (not just a claim)?",
                "type": "score", "criteria": ["not-done", "done"]}})
        progress = router._verdict(ans.get("progress") or {},
                                   ["stalled", "progressed"])
        done = router._verdict(ans.get("done") or {}, ["not-done", "done"])
    except Exception as e:
        return {"verdict": "INSUFFICIENT", "progressed": False, "done": False,
                "conf": None,
                "note": f"gate unreachable ({type(e).__name__}) — "
                        f"INSUFFICIENT: no advancement without a verdict"}
    if progress["level"] == "unknown" or done["level"] == "unknown":
        return {"verdict": "INSUFFICIENT", "progressed": False, "done": False,
                "conf": None, "note": "verdict undecodable — INSUFFICIENT"}
    progressed = progress["level"] == "progressed"
    done_v = done["level"] == "done"
    confs = [x["confidence"] for x in (progress, done)
             if x["confidence"] is not None]
    return {"verdict": "PROVED" if done_v else
            ("PROGRESS" if progressed else "STALLED"),
            "progressed": progressed, "done": done_v,
            "conf": min(confs) if confs else None, "note": None}


def mark(st: dict, action: str, outcome: str, note: str,
         verdict: dict | None = None) -> str | None:
    """M7.2: two events — the verdict (evidence) first, then the commit.
    Returns the VerificationRecorded event_id (the proof reference)."""
    vid = None
    if verdict is not None:
        vid = tg.commit(st, ledger.ET_VERIFICATION_RECORDED, {
            "verdict": verdict.get("verdict"),
            "done": bool(verdict.get("done")),
            "progressed": bool(verdict.get("progressed")),
            "conf": verdict.get("conf"), "note": verdict.get("note"),
            "action": action[:120], "gate": "d1"},
            evidence=[{"kind": "worker_output", "text": str(note)[:2000]}]
        )["event_id"]
    tg.commit(st, ledger.ET_TRANSITION_COMMITTED, {
        "outcome": outcome, "append": True, "action": action[:120],
        "why": note[:200], "source": "watchdog", "via": "watchdog"})
    return vid


def main() -> None:
    ap = argparse.ArgumentParser(prog="watchdog")
    ap.add_argument("goal", nargs="?", default=None)
    ap.add_argument("--rounds", type=int, default=ROUNDS)
    ap.add_argument("--nudges", type=int, default=NUDGES)
    ap.add_argument("--backend", default=os.environ.get("THAT_GUY_BACKEND", "auto"))
    args = ap.parse_args()

    st = tg.load_state()
    if args.goal and args.goal != st.get("goal"):
        tg.commit(st, ledger.ET_GOAL_CREATED, {
            "goal": args.goal,
            "supersedes_goal_id": tg._get_ledger().active_goal_id()})
    st = tg.load_state()
    tg.require_goal(st)
    say(f"watchdog on: {st['goal']}")
    say(f"worker: {worker_cmd() or 'YOU (no THAT_GUY_WORKER_CMD set)'} — "
        f"rounds {args.rounds}, nudges {args.nudges}")

    for rnd in range(1, args.rounds + 1):
        say(f"\n— round {rnd}/{args.rounds} —")
        d = tg.one_decision(st, args.backend)
        if st.get("status") == "done":
            say("GOAL DONE. the watchdog goes back to sleep.")
            return
        if d.get("done") or st.get("status") == "complete-candidate":
            # M7.2 / spec law 8: the model's word is not completion —
            # the gate must confirm with evidence before GoalCompleted.
            claim = d.get("action") or "(model claims the goal is met)"
            say("COMPLETE_CANDIDATE — gating the claim (belief is not "
                "evidence).")
            v = gate(st["goal"], claim,
                     "d1 declared the goal complete; gate must confirm "
                     "with evidence. claim: " + (d.get("why") or "(none)"))
            mutter(f"  gate: {v['verdict']} done={v['done']} "
                   f"conf={v.get('conf')} {v.get('note') or ''}")
            if v["verdict"] == "PROVED" and v["done"]:
                vid = mark(st, claim, tg.DONE,
                           f"watchdog round {rnd}: candidate VERIFIED "
                           f"(gate PROVED)", verdict=v)
                tg.commit(st, ledger.ET_GOAL_COMPLETED, {
                    "via": "gate",
                    "proof_event_ids": [vid] if vid else []})
                say("GOAL DONE (verified completion — the gate, not the "
                    "model's word).")
                return
            # law 1: the unconfirmed candidate's verdict is still evidence
            tg.commit(st, ledger.ET_VERIFICATION_RECORDED, {
                "verdict": v["verdict"], "done": bool(v["done"]),
                "progressed": bool(v["progressed"]), "conf": v.get("conf"),
                "note": v.get("note"), "action": claim[:120], "gate": "d1"},
                evidence=[{"kind": "candidate_claim",
                           "text": (d.get("why") or "")[:2000]}])
            tg.commit(st, ledger.ET_GOAL_REVISED, {
                "status": "active",
                "reason": f"candidate not confirmed: {v['verdict']}"})
            mutter(f"  candidate not confirmed ({v['verdict']}) — "
                   f"the goal stays active")
            continue
        if d.get("blocked") or st.get("status") == "blocked":
            say("BLOCKED. that_guy says fix the blocker first; "
                "re-run the watchdog after.")
            return
        action = d["action"]
        dec_ev = ct.last_decision_event(tg._get_ledger(),
                                        tg._get_ledger().active_goal_id())
        res = None

        for nudge in range(args.nudges + 1):
            if res is not None and res.get("timed_out"):
                # law 5: unknown is not failed and not progress —
                # RECONCILE via the proof plan; never an immediate re-prod.
                v = gate(st["goal"], action,
                         res["out"] or "(no output; deadline passed)")
                mutter(f"  reconcile gate: {v['verdict']} done={v['done']} "
                       f"conf={v.get('conf')} {v.get('note') or ''}")
                ev_t, pay, kw = ct.observation_payload(
                    res["contract"],
                    f"reconcile after timeout: gate {v['verdict']} "
                    f"done={v['done']}",
                    source="gate:d1", verdict=v["verdict"],
                    cause_event_id=res["timeout_event_id"])
                tg.commit(st, ev_t, pay, **kw)
                if v["verdict"] == "PROVED" and v["done"]:
                    vid = mark(st, action, tg.DONE,
                               f"watchdog round {rnd}: timeout reconciled "
                               f"to verified done", verdict=v)
                    tg.commit(st, ledger.ET_GOAL_COMPLETED, {
                        "via": "gate",
                        "proof_event_ids": [vid] if vid else []})
                    say("GOAL DONE (timeout reconciled to verified "
                        "completion — the proof plan, not the worker's "
                        "word).")
                    return
                if v["progressed"]:
                    mark(st, action, "progressed",
                         f"watchdog round {rnd}: timed out, reconcile says "
                         f"progressed", verdict=v)
                else:
                    mark(st, action, "unknown",
                         f"watchdog round {rnd}: timeout + reconcile "
                         f"{v['verdict']} — outcome stays unknown",
                         verdict=v)
                break        # the nudge became the reconcile step
            text = action if nudge == 0 else \
                f"CONTINUE (previous attempt stalled): {action}"
            res = dispatch(st, dec_ev, action, slot=f"{rnd}-{nudge}",
                           worker_text=text)
            if not res["authorised"]:
                mutter(f"  dispatch refused: {res['refusal']} — "
                       f"re-deciding")
                break
            out = res["out"]
            v = gate(st["goal"], action, out)
            mutter(f"  gate: {v['verdict']} done={v['done']} "
                   f"progressed={v['progressed']} conf={v.get('conf')} "
                   f"{v.get('note') or ''}")
            if v["done"] and v["verdict"] == "PROVED":
                vid = mark(st, action, tg.DONE,
                           f"watchdog round {rnd}: VERIFIED done (gate "
                           f"PROVED)", verdict=v)
                tg.commit(st, ledger.ET_GOAL_COMPLETED, {
                    "via": "gate",
                    "proof_event_ids": [vid] if vid else []})
                say("GOAL DONE (verified completion — the gate, not the "
                    "worker's word).")
                return
            if v["verdict"] == "INSUFFICIENT":
                # GSCL v2 law: unknown is not failed and not progress.
                mark(st, action, "unknown",
                     f"watchdog round {rnd}: gate INSUFFICIENT — no "
                     f"advancement", verdict=v)
                if nudge < args.nudges:
                    mutter("  gate insufficient — re-prodding for evidence")
                    continue
                mutter("  insufficient past the nudge budget — re-deciding")
                break
            if v["progressed"]:
                # M7.1: progress is NOT completion — its own outcome
                mark(st, action, "progressed",
                     f"watchdog round {rnd}: progressed (partial, unverified "
                     f"as complete)", verdict=v)
                break
            if nudge < args.nudges:
                mutter("  stalled — nudging the worker")
            else:
                mutter("  stalled past the nudge budget — re-deciding")

    mark(st, "watchdog round cap reached", tg.TOLD,
         f"{args.rounds} rounds without done — surfacing BLOCKED")
    say("\nBLOCKED: round cap hit. The goal needs you; "
        "that_guy kept the honest trail in state.json.")


if __name__ == "__main__":
    main()
