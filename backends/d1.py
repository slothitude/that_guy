"""d1 — That Guy's system-1 brain: Liquid d1 decision models via llama-swap.

The d1 models on llama-swap are decision models WITHOUT text generation
(/v1/chat/completions answers 501; /v1/systemone is the only door). So the
house recipe is the closed-enum law, one round trip:

  CANDIDATES — built deterministically from the context: open queue items
  first, then the ladder rungs (done-condition, blockers, smallest step,
  do/verify, drift check). Never more than eight.

  ONE /v1/systemone CALL, two typed choice questions:
    next    "Which is THE single next most important action?" over the
            candidates -> confidence = the winner's native probability
    status  continue / done / blocked                  -> done/blocked flags

  Low confidence (< THAT_GUY_D1_MIN_CONF, default 0.6) -> re-ask up to
  THAT_GUY_D1_PASSES rounds (ensemble, confidence-weighted tally — ported
  from the Node watcher), then one escalation to the other d1 model
  (d1-2B <-> d1-omni). Still under the floor -> surface BLOCKED with the
  tentative action and the number. Any transport failure -> raise, and
  `auto` falls back to rules — the ONLY fallback.

Env: THAT_GUY_LLM_URL (default http://192.168.0.33:8180/v1), THAT_GUY_D1_MODEL
(default d1-2B), THAT_GUY_D1_ESCALATE (default d1-omni, empty disables),
THAT_GUY_D1_MIN_CONF (0.6), THAT_GUY_D1_PASSES (2), THAT_GUY_LLM_KEY.
"""

import json
import os
import urllib.request

TIMEOUT = 60

LADDER_START = [
    ("Write the goal as one done-condition you can check off.",
     "a checkable finish line comes first"),
    ("List every blocker and unknown as one-line notes.",
     "known obstacles beat vague dread"),
    ("Pick the smallest concrete step that shrinks the biggest blocker.",
     "small steps cannot be dodged"),
]
CYCLE = [
    ("Do the last step you were told. Report back honestly.",
     "plans are worthless until executed"),
    ("Verify the last completed step actually moved the goal.",
     "motion is not progress"),
    ("Cut the next smallest step against the biggest blocker.",
     "keep the chain unbroken"),
]
GUT_CHECK = ("Re-ask out loud: is this still the goal?",
             "drift check before more effort")


def _base() -> str:
    return os.environ.get("THAT_GUY_LLM_URL",
                          "http://192.168.0.33:8180/v1").rstrip("/")


def _headers() -> dict:
    h = {"Content-Type": "application/json"}
    if os.environ.get("THAT_GUY_LLM_KEY"):
        h["Authorization"] = f"Bearer {os.environ['THAT_GUY_LLM_KEY']}"
    return h


def _post(path: str, payload: dict) -> dict:
    req = urllib.request.Request(_base() + path,
                                 data=json.dumps(payload).encode(),
                                 headers=_headers())
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode())


def _context_state(ctx: dict) -> str:
    """d1-2B runs an 8k window — keep the state lean."""
    lines = [f"GOAL: {str(ctx['goal'])[:300]}",
             f"STATUS: {ctx['status']}",
             f"RESOLVED SO FAR: {ctx['resolved']}"]
    for h in ctx["history"][-5:]:
        lines.append(f"  #{h['n']} [{h['outcome']}] {h['action'][:80]}")
    return "\n".join(lines)


def _candidates(ctx: dict) -> list[tuple[str, str]]:
    """(full action, why) candidates: queue first, then the whole ladder.

    Always offer the full rung set — a one-item enum makes the decision
    (and its confidence) vacuous.
    """
    cands: list[tuple[str, str]] = [
        (q.strip(), "it is on your own queue") for q in ctx["queue"][:3]
        if q.strip()]
    resolved = ctx["resolved"]
    if resolved < len(LADDER_START):
        cands.extend(LADDER_START)
    else:
        cands.extend(CYCLE)
        if resolved % 8 == 7:
            cands.append(GUT_CHECK)
    seen, uniq = set(), []
    for a, w in cands:
        if a not in seen:
            seen.add(a)
            uniq.append((a, w))
    return uniq[:8]


def _round(model: str, ctx: dict) -> dict:
    cands = _candidates(ctx)
    enum = {a[:90]: (a, w) for a, w in cands}  # truncated keys, full values
    questions = {
        "next": {
            "type": "choice",
            "question": "Which is THE single next most important action?",
            "instructions": "pick exactly one; concrete beats vague",
            "choices": list(enum),
            "criteria": {k: w for k, (a, w) in enum.items()},
        },
        "status": {
            "type": "choice",
            "question": "What is the goal's state right now?",
            "instructions": "judge from the goal and the action history",
            "choices": ["continue", "done", "blocked"],
            "criteria": {"continue": "work remains and is doable",
                         "done": "the goal is achieved",
                         "blocked": "something stops progress"},
        },
    }
    res = _post("/systemone", {"model": model,
                               "state": _context_state(ctx),
                               "questions": questions})
    ans = res.get("answers") or {}
    nxt = ans.get("next") or {}
    key = nxt.get("choice")
    if key not in enum:
        raise RuntimeError(f"d1 chose outside the enum: {key!r}")
    action, why = enum[key]
    probs = nxt.get("probabilities") or {}
    conf = (max(0.0, min(1.0, float(probs[key])))
            if isinstance(probs.get(key), (int, float)) else None)
    status = (ans.get("status") or {}).get("choice") or "continue"
    note = f"d1 conf {conf:.2f}" if conf is not None else "d1 conf n/a"
    return {"action": action,
            "why": f"{why} - {note} over {len(enum)} candidates",
            "confidence": conf, "status": status}


def _better(a: dict | None, b: dict) -> dict:
    if a is None or (b.get("confidence") or -1) > (a.get("confidence") or -1):
        return b
    return a


def decide(ctx: dict, model: str | None = None,
           escalate: str | None = None) -> dict:
    # d1-2B RETIRED (owner 12-11): the goal-loop gate runs on d1-omni;
    # no escalation sibling while d1-2B is out of the pool.
    primary = model or os.environ.get("THAT_GUY_D1_MODEL", "d1-omni")
    alt = (escalate if escalate is not None
           else os.environ.get("THAT_GUY_D1_ESCALATE", ""))
    floor = float(os.environ.get("THAT_GUY_D1_MIN_CONF", "0.52"))  # owner 12-11: 50%+-2
    passes = max(1, int(os.environ.get("THAT_GUY_D1_PASSES", "2")))

    best = None
    for i in range(passes):  # ensemble rounds on low confidence
        try:
            r = _round(primary, ctx)
        except Exception:
            if i == 0:
                raise  # nothing usable -> auto falls back to rules
            break
        best = _better(best, r)
        if (best.get("confidence") or 0) >= floor:
            break

    if (best.get("confidence") or 0) < floor and alt and alt != primary:
        try:
            r = _round(alt, ctx)
            if _better(best, r) is r:
                r["escalated"] = True
                best = r
        except Exception:
            pass

    conf = best.get("confidence")
    out = {
        "action": best["action"],
        "why": best["why"],
        "confidence": conf,
        "done": best.get("status") == "done",
        "blocked": best.get("status") == "blocked",
        "escalated": bool(best.get("escalated")),
    }
    if conf is None or conf < floor:
        # owner recipe: retried, escalated, still unsure -> surface blocked
        out["blocked"] = True
        out["low_confidence"] = True
        shown = f"{conf:.2f}" if conf is not None else "n/a"
        out["why"] = (out["why"] + " "
                      f"[{shown} under floor {floor} — calling it blocked]").strip()
    if ctx["queue"] and out["action"] == ctx["queue"][0].strip():
        out["from_queue"] = True
    return out
