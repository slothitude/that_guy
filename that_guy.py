#!/usr/bin/env python3
"""That Guy — the guy that tells you what to do.

One goal in. One action out. Over and over until it's done or you're blocked.

Stdlib only. State lives in state.json next to this file.
Decision backends live in backends/ — drop in a .py defining decide(ctx), it
becomes a --backend choice.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state.json"
BACKENDS_DIR = ROOT / "backends"

TOLD, DONE, SKIPPED = "told", "done", "skipped"

BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def say(text: str) -> None:
    print(f"{BOLD}{text}{RESET}" if sys.stdout.isatty() else text)


def mutter(text: str) -> None:
    print(f"{DIM}{text}{RESET}" if sys.stdout.isatty() else text)


def die(msg: str) -> None:
    print(f"that_guy: {msg}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------- state ----

def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"version": 1, "goal": None, "status": None, "created": None,
            "updated": None, "queue": [], "history": [], "archive": []}


def save_state(st: dict) -> None:
    st["updated"] = now()
    STATE_PATH.write_text(json.dumps(st, indent=2, ensure_ascii=False) + "\n",
                          encoding="utf-8")


def require_goal(st: dict) -> None:
    if not st.get("goal"):
        die("No active goal. Start one:  python that_guy.py \"your goal here\"")


# -------------------------------------------------------------- backends ----

def load_backends() -> dict:
    """Every backends/*.py (not starting with _) defining decide(ctx) -> dict."""
    found = {}
    if BACKENDS_DIR.is_dir():
        if str(BACKENDS_DIR) not in sys.path:  # let backends import siblings
            sys.path.insert(0, str(BACKENDS_DIR))
        for path in sorted(BACKENDS_DIR.glob("*.py")):
            if path.name.startswith("_"):
                continue
            spec = importlib.util.spec_from_file_location(
                f"that_guy_backend_{path.stem}", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "decide"):
                found[path.stem] = mod
    return found


def llm_base_url() -> str:
    return os.environ.get("THAT_GUY_LLM_URL",
                          "http://192.168.0.33:8180/v1").rstrip("/")


def llm_up() -> bool:
    try:
        with urllib.request.urlopen(llm_base_url() + "/models", timeout=3):
            return True
    except Exception:
        return False


def valid(d: dict) -> dict:
    conf = d.get("confidence")
    return {
        "action": str(d.get("action") or "").strip()[:300],
        "why": str(d.get("why") or "").strip()[:400],
        "done": bool(d.get("done")),
        "blocked": bool(d.get("blocked")),
        "from_queue": bool(d.get("from_queue")),
        "confidence": (max(0.0, min(1.0, float(conf)))
                       if isinstance(conf, (int, float)) else None),
        "escalated": bool(d.get("escalated")),
        "low_confidence": bool(d.get("low_confidence")),
    }


def decide_with(backend_name: str, ctx: dict) -> tuple[str, dict]:
    backends = load_backends()
    if backend_name == "auto":
        # system-1 d1 first; deterministic rules are the only fallback
        order = ["d1", "rules"] if llm_up() else ["rules"]
    elif backend_name in backends:
        order = [backend_name]
    else:
        die(f"Unknown backend '{backend_name}'. "
            f"Have: {', '.join(backends) or '(none)'}")

    errors = []
    for name in order:
        try:
            return name, valid(backends[name].decide(ctx))
        except Exception as e:  # noqa: BLE001 — fall through to next backend
            errors.append(f"{name}: {e}")
    die("All backends failed:\n  " + "\n  ".join(errors))


# ------------------------------------------------------------------ loop ----

def context(st: dict) -> dict:
    return {
        "goal": st["goal"],
        "status": st["status"],
        "queue": list(st["queue"]),
        "history": st["history"][-20:],
        "resolved": sum(1 for h in st["history"]
                        if h["outcome"] in (DONE, SKIPPED)),
    }


def one_decision(st: dict, backend_name: str) -> dict:
    source, d = decide_with(backend_name, context(st))
    if not d["action"] and not d["done"] and not d["blocked"]:
        die(f"backend '{source}' returned an empty decision")
    if d["from_queue"] and st["queue"]:
        st["queue"].pop(0)
    st["history"].append({"n": len(st["history"]) + 1, "action": d["action"],
                          "why": d["why"], "source": source, "outcome": TOLD,
                          "confidence": d.get("confidence"), "at": now()})
    if d["done"]:
        # M7.1 (GSCL v2): the model's done is a COMPLETE_CANDIDATE, never a
        # commit. Only the acceptance gate commits GoalCompleted — at CLI
        # speed that gate is the owner; in the endpoint it is evidence.
        st["status"] = "complete-candidate"
    elif d["blocked"]:
        st["status"] = "blocked"
    save_state(st)
    say("THAT GUY says:")
    say(f"  -> {d['action']}")
    if d["why"]:
        mutter(f"     why: {d['why']}")
    conf = d.get("confidence")
    brain = f"brain: {source}" + (f" - conf {conf:.2f}" if conf is not None else "")
    if d.get("escalated"):
        mutter("     (escalated from a lower-confidence answer)")
    mutter(f"     [{brain}]  [Enter]=done  s=skip  b=blocked  q=quit")
    if d.get("low_confidence"):
        say(f"THAT GUY isn't sure ({conf:.2f} under his floor) - he's calling "
            f"it blocked. Narrow the goal or add notes (that_guy add \"...\").")
    return d


def verdict(st: dict) -> None:
    if st["status"] == "done":
        say(f"THAT GUY: It's done. Go be somebody else's problem.  ({st['goal']})")
    elif st["status"] == "blocked":
        say(f"THAT GUY: You're blocked. Fix the blocker, then come back.  ({st['goal']})")


def run_loop(st: dict, backend_name: str, once: bool) -> None:
    while st["status"] in ("active", "complete-candidate"):
        d = one_decision(st, backend_name)
        if st["status"] == "complete-candidate":
            # M7.1 (GSCL v2): COMPLETE_CANDIDATE — the acceptance gate is
            # the owner at CLI speed. Commit only on explicit confirmation.
            say("COMPLETE_CANDIDATE: that_guy believes the goal is met, "
                "but belief is not evidence. Commit it?")
            try:
                ans = input("  [Enter]=commit COMPLETE  s=keep working: "
                            ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                st["status"] = "active"
                mutter("Candidate left open — the goal stays active. "
                       "Come back:  python that_guy.py")
                save_state(st)
                return
            if ans in ("", "d", "done", "y"):
                st["status"] = "done"
                st["history"][-1]["outcome"] = DONE
                st["history"][-1]["why"] = (st["history"][-1].get("why", "")
                                            + " [owner committed "
                                            "COMPLETE_CANDIDATE]").strip()
                save_state(st)
                verdict(st)
                return
            st["status"] = "active"
            save_state(st)
            continue
        if d["done"] or d["blocked"]:
            verdict(st)
            return
        if once:
            return
        try:
            ans = input().strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            mutter("Paused. He remembers. Come back:  python that_guy.py")
            return
        if ans in ("", "d", "done"):
            st["history"][-1]["outcome"] = DONE
        elif ans in ("s", "skip"):
            st["history"][-1]["outcome"] = SKIPPED
        elif ans in ("b", "block"):
            st["history"][-1]["outcome"] = SKIPPED
            st["status"] = "blocked"
        elif ans in ("q", "quit"):
            mutter("Paused. He remembers. Come back:  python that_guy.py")
            save_state(st)
            return
        else:
            mutter("Enter = did it | s = skip | b = blocked | q = quit "
                   "(unrecognized input counted as skip)")
            st["history"][-1]["outcome"] = SKIPPED
        save_state(st)
    verdict(st)


# -------------------------------------------------------------- commands ----

def cmd_status(st: dict) -> None:
    require_goal(st)
    say(f"goal:    {st['goal']}")
    say(f"status:  {st['status']}")
    mutter(f"told {len(st['history'])} actions, "
           f"{sum(1 for h in st['history'] if h['outcome'] == DONE)} done, "
           f"queue {len(st['queue'])} open")
    for h in st["history"][-5:]:
        mutter(f"  #{h['n']} [{h['outcome']}] {h['action']}  ({h['source']})")


def resolve_last(st: dict, outcome: str, n: int | None) -> None:
    require_goal(st)
    if not st["history"]:
        die("Nothing told yet.")
    idx = len(st["history"]) - 1 if n is None else n - 1
    if not 0 <= idx < len(st["history"]):
        die(f"No action #{n}. History has {len(st['history'])} entries.")
    st["history"][idx]["outcome"] = outcome
    save_state(st)
    mutter(f"#{idx + 1} marked {outcome}.")


def main() -> None:
    p = argparse.ArgumentParser(
        prog="that_guy",
        description="That Guy is the guy that tells you what to do.")
    p.add_argument("goal", nargs="*", help="start this goal (quote it)")
    p.add_argument("--new", action="store_true",
                   help="abandon any active goal and start fresh")
    p.add_argument("--backend", default="auto",
                   help="auto | d1 | d1_omni | llm | rules | any backends/*.py stem "
                        "(default: auto = d1-2B, escalate d1-omni, fallback rules)")
    p.add_argument("--once", action="store_true",
                   help="one decision, then exit (no interactive loop)")
    args = p.parse_args()

    st = load_state()
    argv = sys.argv[1:]

    # word commands come first: done [N] / skip [N] / status / add ... / block ...
    word = argv[0] if argv and not argv[0].startswith("-") else None
    if word in ("done", "skip"):
        n = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else None
        resolve_last(st, DONE if word == "done" else SKIPPED, n)
        return
    if word == "status":
        cmd_status(st)
        return
    if word == "add" and len(argv) > 1:
        require_goal(st)
        st["queue"].append(" ".join(argv[1:]))
        save_state(st)
        mutter(f"queued ({len(st['queue'])} open).")
        return
    if word == "block" and len(argv) > 1:
        require_goal(st)
        if st["history"]:
            st["history"][-1]["outcome"] = SKIPPED
        st["status"] = "blocked"
        save_state(st)
        verdict(st)
        return

    goal_text = " ".join(args.goal).strip()
    if goal_text:
        if st["goal"] and st["status"] == "active" and not args.new:
            die(f"A goal is already active: \"{st['goal']}\"\n"
                f"finish it (done/block), or restart with --new.")
        if st["goal"]:
            st["archive"].append({"goal": st["goal"], "status": st["status"],
                                  "history": st["history"]})
        st.update({"goal": goal_text, "status": "active", "created": now(),
                   "queue": [], "history": []})
        save_state(st)
        mutter(f"New goal: {goal_text}")
    else:
        require_goal(st)

    run_loop(st, args.backend, args.once)


if __name__ == "__main__":
    main()
