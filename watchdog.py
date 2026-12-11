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
  gate     d1 scores the worker's output: progressed/stalled, done/not-done
           (closed enum, native confidence). Gate lane down -> treated as
           progressed, honestly noted — a router outage never wedges the
           loop.
  re-prod  stalled -> nudge the same action (THAT_GUY_WATCHDOG_NUDGES),
           then re-decide. Rounds cap -> BLOCKED, surfaced, loop exits.

State stays in that_guy's state.json — the watchdog and the CLI are the
same foreman's two hands.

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


def prod(action: str) -> str:
    """Run the action through the worker; return the output tail d1 will
    judge. No worker configured -> the owner is the worker."""
    tmpl = worker_cmd()
    if not tmpl:
        say(f"  PROD: {action}")
        try:
            note = input("  [you are the worker] Enter when done, "
                         "or type what happened: ").strip()
        except EOFError:
            note = ""
        return note or "(owner reports no output)"
    cmd = tmpl.replace("{action}", action.replace('"', "'"))
    mutter(f"  prod -> {cmd[:100]}")
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=WORKER_TIMEOUT)
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        code = r.returncode
    except subprocess.TimeoutExpired:
        return "WORKER TIMEOUT — the prod ran past its deadline with no output"
    tail = out[-2000:] if out else "(no output)"
    return f"exit={code}\n{tail}"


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


def mark(st: dict, action: str, outcome: str, note: str) -> None:
    st["history"].append({"n": len(st["history"]) + 1, "action": action[:120],
                          "why": note[:200], "source": "watchdog",
                          "outcome": outcome, "at": tg.now()})
    tg.save_state(st)


def main() -> None:
    ap = argparse.ArgumentParser(prog="watchdog")
    ap.add_argument("goal", nargs="?", default=None)
    ap.add_argument("--rounds", type=int, default=ROUNDS)
    ap.add_argument("--nudges", type=int, default=NUDGES)
    ap.add_argument("--backend", default=os.environ.get("THAT_GUY_BACKEND", "auto"))
    args = ap.parse_args()

    st = tg.load_state()
    if args.goal and args.goal != st.get("goal"):
        if st.get("goal"):
            st["archive"].append({"goal": st["goal"], "status": st.get("status"),
                                  "created": st.get("created"), "updated": tg.now()})
        st["goal"], st["status"], st["created"] = args.goal, "active", tg.now()
        st["queue"], st["history"] = [], []
        tg.save_state(st)
    st = tg.load_state()
    tg.require_goal(st)
    say(f"watchdog on: {st['goal']}")
    say(f"worker: {worker_cmd() or 'YOU (no THAT_GUY_WORKER_CMD set)'} — "
        f"rounds {args.rounds}, nudges {args.nudges}")

    for rnd in range(1, args.rounds + 1):
        say(f"\n— round {rnd}/{args.rounds} —")
        d = tg.one_decision(st, args.backend)
        if d.get("done") or st.get("status") == "done":
            say("GOAL DONE. the watchdog goes back to sleep.")
            return
        if d.get("blocked") or st.get("status") == "blocked":
            say("BLOCKED. that_guy says fix the blocker first; "
                "re-run the watchdog after.")
            return
        action = d["action"]

        for nudge in range(args.nudges + 1):
            prod_action = action if nudge == 0 else \
                f"CONTINUE (previous attempt stalled): {action}"
            out = prod(prod_action)
            v = gate(st["goal"], action, out)
            mutter(f"  gate: {v['verdict']} done={v['done']} "
                   f"progressed={v['progressed']} conf={v.get('conf')} "
                   f"{v.get('note') or ''}")
            if v["done"] and v["verdict"] == "PROVED":
                mark(st, action, tg.DONE,
                     f"watchdog round {rnd}: VERIFIED done (gate PROVED)")
                say("GOAL DONE (verified completion — the gate, not the "
                    "worker's word).")
                return
            if v["verdict"] == "INSUFFICIENT":
                # GSCL v2 law: unknown is not failed and not progress.
                mark(st, action, "unknown",
                     f"watchdog round {rnd}: gate INSUFFICIENT — no advancement")
                if nudge < args.nudges:
                    mutter("  gate insufficient — re-prodding for evidence")
                    continue
                mutter("  insufficient past the nudge budget — re-deciding")
                break
            if v["progressed"]:
                # M7.1: progress is NOT completion — its own outcome
                mark(st, action, "progressed",
                     f"watchdog round {rnd}: progressed (partial, unverified "
                     f"as complete)")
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
