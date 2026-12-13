"""contracts.py — ACTION CONTRACTS + EXECUTION LEASES (GSCL v2 M7.3,
owner spec docs/GSCL_v2_proof_carrying_state.md sections 2, 3, 6).

Before dispatch, the decision becomes a machine-checkable contract. The
worker is given the contract, not unrestricted authority. The intended
effect is a HYPOTHESIS: nothing in this module ever writes it into the
factual present state.

The execution lease is LEDGER-DERIVED, not in-memory: an action holds the
write lease iff an ActionAuthorised event with granted=True and
lease_expected=True exists for its action_id and no later event of that
action_id closes it (ReceiptRecorded / ActionTimedOut / ActionCancelled).
This survives crashes and replays — the lease is a fact of history, not
a process variable.

Evidence is typed (spec section 3): the worker's own words are ATTEMPT
evidence; the environment's exit code/output are RECEIPT evidence; what
a source actually shows on inspection is OBSERVATION. "Finished
successfully" is an attempt, never proof.

stdlib only. This module NEVER appends to the ledger itself — every API
returns an event recipe (event_type, payload, kwargs) and the caller
appends through the one mutation seam (tg.commit). No that_guy import:
no cycle.
"""

import hashlib
import json
import re

import ledger

# ------------------------------------------------------------ enums ----
RISK_READ_ONLY = "read_only"
RISK_REVERSIBLE = "reversible"
RISK_EXTERNAL = "external"

APPROVAL_AUTOMATIC = "automatic_under_policy"
APPROVAL_HUMAN = "requires_human"
APPROVAL_HUMAN_GIVEN = "human_granted"

VERIFICATION_PROVED = "PROVED"
VERIFICATION_REFUTED = "REFUTED"
VERIFICATION_INSUFFICIENT = "INSUFFICIENT"
VERIFICATION_CONFLICT = "CONFLICT"
VERIFICATION_OUTCOMES = (VERIFICATION_PROVED, VERIFICATION_REFUTED,
                         VERIFICATION_INSUFFICIENT, VERIFICATION_CONFLICT)

# events that close an outstanding lease for their action_id
LEASE_TERMINALS = (ledger.ET_RECEIPT_RECORDED, ledger.ET_ACTION_TIMED_OUT,
                   ledger.ET_ACTION_CANCELLED)

# --------------------------------------------------- risk policy -------
# Conservative keyword rules (spec section 6: technical ability is not
# permission). EXTERNAL is checked FIRST so it wins over read-only
# phrasing ("read the key and post it to the webhook" is external).
_EXTERNAL_RE = re.compile(
    r"\b(email|send|post to|deploy|publish|push|purchase|pay|tweet|sms|"
    r"notify|webhook|message)\b|curl\s+https?://|https?://.*\b(api[- ]?key|"
    r"token)\b", re.I)
_READONLY_RE = re.compile(
    r"^(read|list|check|show|status|inspect|look|grep|search|summarise|"
    r"summarize|report|how|what|verify|count|find)\b", re.I)

RISK_APPROVAL = {
    RISK_READ_ONLY: APPROVAL_AUTOMATIC,
    RISK_REVERSIBLE: APPROVAL_AUTOMATIC,   # the approved workspace IS this
    #                                        machine in M7.3; the workspace
    #                                        check is a documented M7.4 hook
    RISK_EXTERNAL: APPROVAL_HUMAN,
}


def classify_risk(action: str) -> dict:
    """Conservative keyword classifier: external > read_only > reversible."""
    if _EXTERNAL_RE.search(action or ""):
        risk = RISK_EXTERNAL
    elif _READONLY_RE.match(action or ""):
        risk = RISK_READ_ONLY
    else:
        risk = RISK_REVERSIBLE
    return {"risk": risk, "approval": RISK_APPROVAL[risk]}


def normalize_action(text: str) -> str:
    return " ".join((text or "").lower().split())


def key_family(goal_id: str, action: str) -> str:
    """The LOGICAL action — stable across nudges and retries. Two
    decisions with the same normalized action in one goal share the
    family; that is intended (law 6: duplicate dispatch is the same
    logical action)."""
    return f"{goal_id}:{hashlib.sha256(normalize_action(action).encode()).hexdigest()[:12]}"


# --------------------------------------------------------- contracts ---
CONTRACT_FIELDS = ("goal_id", "action_id", "decision", "action",
                   "decision_event_id", "preconditions", "intended_effects",
                   "proof_plan", "risk", "approval", "idempotency_key",
                   "idempotency_family", "deadline_s", "completion_signal")


def build_contract(goal_id: str, decision_event: dict, *, action: str,
                   slot: str = "0", queue: list | None = None,
                   status: str | None = None, worker: str | None = None,
                   deadline_s: int = 600) -> dict:
    """Pure + deterministic given its inputs (replay-safe). The contract
    is the payload of ActionContractCreated."""
    pol = classify_risk(action)
    fam = key_family(goal_id, action)
    c = {
        "goal_id": goal_id,
        "action_id": f"a-{decision_event['seq']:04d}",
        "decision": decision_event["payload"].get("decision", "ACT"),
        "action": action,
        "decision_event_id": decision_event["event_id"],
        "preconditions": [
            f"goal status is '{status or 'active'}'",
            "no outstanding execution lease for the idempotency family",
            f"worker runtime reachable ({worker or 'owner'})",
        ],
        # HYPOTHESIS ONLY - the fold never reads this into factual state
        "intended_effects": [f"intended (hypothesis): {normalize_action(action)[:160]}"],
        "proof_plan": ["capture exit status",
                       "inspect worker output for the intended effect"],
        "risk": pol["risk"],
        "approval": pol["approval"],
        "idempotency_key": f"{fam}:{slot}",
        "idempotency_family": fam,
        "deadline_s": int(deadline_s),
        "completion_signal": "worker process returns (exit-code receipt) "
                             "or deadline elapses",
    }
    if queue:
        c["preconditions"].insert(0, f"queue head matches decision "
                                     f"({queue[0][:60]})")
    return c


def contract_for_decision(decision_event: dict, st: dict, *, slot: str = "0",
                          worker: str | None = None,
                          deadline_s: int = 600) -> dict:
    """Watchdog-facing wrapper: action text + queue/status from the
    legacy state dict."""
    return build_contract(
        decision_event["goal_id"], decision_event,
        action=decision_event["payload"].get("action", ""),
        slot=slot, queue=st.get("queue") or [], status=st.get("status"),
        worker=worker, deadline_s=deadline_s)


def validate_contract(c: dict) -> list[str]:
    """Spec section 2 minimum fields; [] when valid."""
    errs = []
    for f in CONTRACT_FIELDS:
        if f not in c:
            errs.append(f"missing field: {f}")
    if c.get("risk") not in (RISK_READ_ONLY, RISK_REVERSIBLE, RISK_EXTERNAL):
        errs.append("risk not in enum")
    if c.get("approval") not in (APPROVAL_AUTOMATIC, APPROVAL_HUMAN,
                                 APPROVAL_HUMAN_GIVEN):
        errs.append("approval not in enum")
    for f in ("intended_effects", "proof_plan", "idempotency_key"):
        if not c.get(f):
            errs.append(f"empty field: {f}")
    return errs


# ------------------------------------------------------------- lease ---
def lease_scan(events: list[dict]) -> dict:
    """One deterministic pass in (goal_id, seq) order. The lease is a
    fact of history:
      - ActionAuthorised with granted=True AND lease_expected=True opens
        the lease for that action_id/family (granted must be EXPLICITLY
        True - refusals never hold a lease);
      - a LEASE_TERMINAL event whose action_id matches closes it;
      - ActionTimedOut puts the family in pending_reconcile;
      - an ObservationRecorded (kind=reconcile) naming the timed-out
        action_id clears it.
    ActionStarted/ActionHeartbeat annotate but never change lease state.
    """
    outstanding = None
    pending: dict = {}
    timed_out: dict = {}
    for ev in sorted(events, key=lambda e: (e["goal_id"], e["seq"])):
        t, pl, aid = ev["event_type"], ev["payload"], ev.get("action_id")
        if t == ledger.ET_ACTION_AUTHORISED:
            if pl.get("granted") is True and pl.get("lease_expected"):
                outstanding = {"action_id": aid,
                               "family": pl.get("idempotency_family"),
                               "event_id": ev["event_id"],
                               "since": ev["occurred_at"]}
        elif t in LEASE_TERMINALS:
            if outstanding and aid == outstanding.get("action_id"):
                outstanding = None
            if t == ledger.ET_ACTION_TIMED_OUT:
                fam = pl.get("idempotency_family")
                if fam:
                    timed_out[aid] = fam
                    pending[fam] = aid
        elif t == ledger.ET_OBSERVATION_RECORDED:
            if pl.get("kind") == "reconcile" and pl.get("action_id") in \
                    timed_out:
                pending.pop(timed_out.pop(pl["action_id"]), None)
    return {"outstanding": outstanding, "pending_reconcile": pending}


def check_authorisation(lg, goal_id: str, contract: dict) -> dict:
    """Pure read of the ledger. Order: human approval first; then the
    lease rules — which bind only write-capable contracts. Read-only
    candidates may run while the write lease is held (law 7)."""
    evs = lg.events(goal_id)
    lease = lease_scan(evs)
    if contract["approval"] == APPROVAL_HUMAN:
        return {"granted": False,
                "reason": f"requires_human:risk={contract['risk']}",
                "ask": True, "lease": lease}
    if contract["risk"] != RISK_READ_ONLY:
        if lease["outstanding"]:
            o = lease["outstanding"]
            return {"granted": False,
                    "reason": f"lease_outstanding:{o['family']} "
                              f"(held by {o['action_id']})",
                    "ask": False, "lease": lease}
        fam = contract["idempotency_family"]
        if fam in lease["pending_reconcile"]:
            return {"granted": False,
                    "reason": f"pending_reconcile:{fam}",
                    "ask": False, "lease": lease}
    return {"granted": True, "reason": None, "ask": False, "lease": lease}


def retry_allowed(lg, goal_id: str, family: str) -> dict:
    """Law 5/6 gate before any re-prod of a family."""
    lease = lease_scan(lg.events(goal_id))
    if lease["outstanding"]:
        o = lease["outstanding"]
        return {"allowed": False,
                "reason": f"lease_outstanding:{o['family']}"}
    if family in lease["pending_reconcile"]:
        return {"allowed": False,
                "reason": f"pending_reconcile:{family}"}
    return {"allowed": True, "reason": None}


def outstanding_lease(lg, goal_id: str) -> dict | None:
    return lease_scan(lg.events(goal_id))["outstanding"]


def reclaim_expired(lg, goal_id: str, now_s: float) -> list[dict]:
    """The wedge escape hatch: a worker that dies HARD (SIGKILL, power
    loss) leaves neither receipt nor timeout — the lease would sit
    outstanding forever. This converts leases past their deadline into
    ActionTimedOut event RECIPES (the caller commits them through the
    seam), which is event-derived and replay-safe. NOT automated at
    query time: an age-based expiry inside lease_scan would break replay
    determinism (documented M7.4 item)."""
    out = []
    lease = lease_scan(lg.events(goal_id))
    o = lease["outstanding"]
    if not o:
        return out
    for ev in lg.events(goal_id):
        if ev["event_id"] == o["event_id"] and \
                ev["event_type"] == ledger.ET_ACTION_STARTED:
            started = ev["payload"].get("started_at_epoch")
            deadline = ev["payload"].get("deadline_s")
            if isinstance(started, (int, float)) and \
                    now_s - started > (deadline or 0):
                out.append(timeout_event(
                    {"action_id": o["action_id"],
                     "idempotency_family": o["family"],
                     "idempotency_key": ev["payload"].get("idempotency_key")},
                    started_event_id=ev["event_id"],
                    deadline_s=deadline,
                    partial_output="",
                    note="reclaimed: lease past deadline with no terminal "
                         "event (worker died hard)"))
    return out


# ------------------------------------------------------ event recipes --
# Every function returns (event_type, payload, kwargs). The caller
# appends via tg.commit(st, event_type, payload, **kwargs).

def contract_created_event(c: dict) -> tuple:
    return (ledger.ET_ACTION_CONTRACT_CREATED, dict(c),
            {"action_id": c["action_id"],
             "causation_id": c["decision_event_id"]})


def authorisation_event(c: dict, check: dict, *,
                        human_event_id: str | None = None) -> tuple:
    approval = c["approval"]
    if check["granted"] and human_event_id:
        approval = APPROVAL_HUMAN_GIVEN      # provenance: the owner said yes
    payload = {"action_id": c["action_id"],
               "idempotency_key": c["idempotency_key"],
               "idempotency_family": c["idempotency_family"],
               "risk": c["risk"], "approval": approval,
               "granted": bool(check["granted"]),
               "refusal_reason": check.get("reason"),
               # read-only contracts never hold the write lease
               "lease_expected": c["risk"] != RISK_READ_ONLY,
               "decision_event_id": c["decision_event_id"]}
    kw = {"action_id": c["action_id"],
          "causation_id": human_event_id or c["decision_event_id"]}
    return (ledger.ET_ACTION_AUTHORISED, payload, kw)


def started_event(c: dict, *, worker: str | None = None,
                  deadline_s: int | None = None,
                  started_at_epoch: float | None = None,
                  started_at: str | None = None) -> tuple:
    payload = {"action_id": c["action_id"],
               "idempotency_key": c["idempotency_key"],
               "idempotency_family": c["idempotency_family"],
               "worker": worker, "deadline_s": deadline_s,
               "started_at": started_at,
               "started_at_epoch": started_at_epoch}
    return (ledger.ET_ACTION_STARTED, payload, {"action_id": c["action_id"]})


def receipt_event(c: dict, result: dict, *,
                  started_event_id: str | None = None) -> tuple:
    payload = {"kind": result.get("worker") or "subprocess",
               "action_id": c["action_id"],
               "idempotency_key": c["idempotency_key"],
               "idempotency_family": c["idempotency_family"],
               "exit_code": result.get("exit_code"),
               "output_tail": (result.get("out") or "")[:2000],
               "attempt_text": (result.get("attempt_text") or "")[:2000],
               "timed_out": False,
               "worker": result.get("worker")}
    evidence = [{"kind": "receipt", "exit_code": result.get("exit_code"),
                 "output_tail": (result.get("out") or "")[:2000]}]
    if result.get("attempt_text"):
        evidence.append({"kind": "attempt",
                         "text": result["attempt_text"][:2000]})
    return (ledger.ET_RECEIPT_RECORDED, payload,
            {"action_id": c["action_id"],
             "causation_id": started_event_id, "evidence": evidence})


def timeout_event(c: dict, *, started_event_id: str | None = None,
                  deadline_s: int | None = None,
                  partial_output: str = "", note: str = "") -> tuple:
    payload = {"action_id": c["action_id"],
               "idempotency_key": c.get("idempotency_key"),
               "idempotency_family": c.get("idempotency_family"),
               "outcome": "unknown",        # unknown is not failed (§6)
               "deadline_s": deadline_s,
               "partial_output": (partial_output or "")[:1000],
               "note": note}
    return (ledger.ET_ACTION_TIMED_OUT, payload,
            {"action_id": c["action_id"],
             "causation_id": started_event_id})


def observation_payload(c: dict, text: str, *, source: str = "gate:d1",
                        verdict: str | None = None,
                        cause_event_id: str | None = None) -> tuple:
    payload = {"kind": "reconcile", "action_id": c["action_id"],
               "idempotency_family": c.get("idempotency_family"),
               "source": source, "text": (text or "")[:2000],
               "verdict": verdict}
    return (ledger.ET_OBSERVATION_RECORDED, payload,
            {"action_id": c["action_id"], "causation_id": cause_event_id,
             "evidence": [{"kind": "observation", "text": (text or "")[:2000]}]})


def cancel_event(c: dict, reason: str, *,
                 cause_event_id: str | None = None) -> tuple:
    payload = {"action_id": c["action_id"],
               "idempotency_key": c.get("idempotency_key"),
               "idempotency_family": c.get("idempotency_family"),
               "reason": reason}
    return (ledger.ET_ACTION_CANCELLED, payload,
            {"action_id": c["action_id"], "causation_id": cause_event_id})


def heartbeat_event(c: dict, note: str = "") -> tuple:
    payload = {"action_id": c["action_id"],
               "idempotency_key": c.get("idempotency_key"),
               "note": note}
    return (ledger.ET_ACTION_HEARTBEAT, payload,
            {"action_id": c["action_id"]})


def last_decision_event(lg, goal_id: str) -> dict | None:
    """The latest DecisionProposed of the goal (full event dict)."""
    evs = [e for e in lg.events(goal_id)
           if e["event_type"] == ledger.ET_DECISION_PROPOSED]
    return evs[-1] if evs else None


def dumps(c: dict) -> str:
    return json.dumps(c, ensure_ascii=False, sort_keys=True)
