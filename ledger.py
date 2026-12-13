"""ledger.py — THE EVENT LEDGER (GSCL v2 M7.2, owner spec
docs/GSCL_v2_proof_carrying_state.md section 4).

The source of truth for goals. Append-only, hash-chained SQLite events;
the present is a projection rebuilt from history; state.json is a
compatibility view regenerated from the projection, never the authority.

Chain rules (the module's own law):
  - canonical form = json.dumps(obj, sort_keys=True, separators=(",", ":"),
    ensure_ascii=False)
  - event_hash = sha256(canonical(event content) + "\\n" + prev_hash),
    where content is [goal_id, seq, event_id, event_type, action_id,
    causation_id, occurred_at, payload, evidence] and recorded_at is
    EXCLUDED (write metadata, not content).
  - prev_hash = previous event's event_hash within the same goal_id;
    the first event of a goal hashes against the literal "GENESIS".
  - This is tamper-EVIDENT bookkeeping: it detects accidental edits and
    broken history. It is not a claim that a local administrator cannot
    rewrite the database and recompute the chain.

The three stores stay distinct (spec section 4): this file is the GOAL
ledger only. Routing memory (memory.jsonl) and training capture
(train.jsonl) are different stores and must never be conflated with it.

stdlib only: sqlite3, hashlib, json, os, uuid, threading.
"""

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

GENESIS = "GENESIS"

# ------------------------------------------------------- event types ----
# Spec section 4 list. M7.2 wires the first nine; the rest are defined
# so M7.3/M7.4 can emit them without another schema change.
ET_GOAL_CREATED = "GoalCreated"
ET_ACCEPTANCE_DEFINED = "AcceptanceDefined"
ET_GOAL_REVISED = "GoalRevised"
ET_DECISION_PROPOSED = "DecisionProposed"
ET_ACTION_CONTRACT_CREATED = "ActionContractCreated"   # M7.3
ET_ACTION_AUTHORISED = "ActionAuthorised"              # M7.3
ET_ACTION_STARTED = "ActionStarted"                    # M7.3
ET_ACTION_HEARTBEAT = "ActionHeartbeat"                # M7.3
ET_ACTION_TIMED_OUT = "ActionTimedOut"                 # M7.3
ET_ACTION_CANCELLED = "ActionCancelled"                # M7.3
ET_RECEIPT_RECORDED = "ReceiptRecorded"
ET_OBSERVATION_RECORDED = "ObservationRecorded"        # M7.3 adapter
ET_VERIFICATION_RECORDED = "VerificationRecorded"
ET_TRANSITION_COMMITTED = "TransitionCommitted"
ET_HUMAN_INPUT_REQUESTED = "HumanInputRequested"
ET_GOAL_BLOCKED = "GoalBlocked"
ET_GOAL_COMPLETED = "GoalCompleted"

DDL = """
CREATE TABLE IF NOT EXISTS events (
    goal_id       TEXT NOT NULL,
    seq           INTEGER NOT NULL,
    event_id      TEXT NOT NULL UNIQUE,
    event_type    TEXT NOT NULL,
    action_id     TEXT,
    causation_id  TEXT,
    occurred_at   TEXT NOT NULL,
    recorded_at   TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    prev_hash     TEXT,
    event_hash    TEXT NOT NULL,
    PRIMARY KEY (goal_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_events_type ON events (event_type);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def event_hash(goal_id, seq, event_id, event_type, action_id, causation_id,
               occurred_at, payload, evidence, prev_hash) -> str:
    body = [goal_id, seq, event_id, event_type, action_id, causation_id,
            occurred_at, payload, evidence]          # recorded_at excluded
    prev = prev_hash if prev_hash else GENESIS
    return hashlib.sha256(
        (canonical(body) + "\n" + prev).encode("utf-8")).hexdigest()


def new_goal_id() -> str:
    return "g-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") \
        + "-" + uuid.uuid4().hex[:8]


def write_state_atomic(st: dict, path) -> None:
    """Crash-safe whole-file write: tmp + fsync + os.replace."""
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(st, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Ledger:
    """Append-only event store + projection. Lazy-connect: __init__ never
    creates the file (exists() checks the disk), so migration-once works."""

    def __init__(self, path=None):
        self.path = str(path or os.environ.get(
            "THAT_GUY_LEDGER_PATH",
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "ledger.db")))
        self._lock = threading.RLock()
        self._conn = None

    # ------------------------------------------------------------- core
    def exists(self) -> bool:
        return os.path.exists(self.path)

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(DDL)
            conn.commit()
            self._conn = conn
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def append(self, goal_id: str, event_type: str, payload: dict, *,
               causation_id: str | None = None, action_id: str | None = None,
               evidence: list | None = None) -> dict:
        evidence = evidence or []
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT mx, "
                    " (SELECT event_hash FROM events e2 WHERE e2.goal_id"
                    " = e.goal_id AND e2.seq = e.mx)"
                    " FROM (SELECT goal_id, MAX(seq) AS mx FROM events"
                    " WHERE goal_id = ? GROUP BY goal_id) e",
                    (goal_id,)).fetchone()
                seq = (row[0] + 1) if row else 1
                prev_hash = row[1] if row else None
                event_id = uuid.uuid4().hex
                occurred_at = now_iso()
                ehash = event_hash(goal_id, seq, event_id, event_type,
                                   action_id, causation_id, occurred_at,
                                   payload, evidence, prev_hash)
                conn.execute(
                    "INSERT INTO events (goal_id, seq, event_id, event_type,"
                    " action_id, causation_id, occurred_at, recorded_at,"
                    " payload_json, evidence_json, prev_hash, event_hash)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (goal_id, seq, event_id, event_type, action_id,
                     causation_id, occurred_at, now_iso(),
                     canonical(payload), canonical(evidence), prev_hash,
                     ehash))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return {"goal_id": goal_id, "seq": seq, "event_id": event_id,
                    "occurred_at": occurred_at, "event_hash": ehash}

    def events(self, goal_id: str | None = None,
               limit: int | None = None) -> list[dict]:
        with self._lock:
            conn = self._connect()
            q = ("SELECT goal_id, seq, event_id, event_type, action_id,"
                 " causation_id, occurred_at, recorded_at, payload_json,"
                 " evidence_json, prev_hash, event_hash FROM events")
            args: list = []
            if goal_id:
                q += " WHERE goal_id = ?"
                args.append(goal_id)
            q += " ORDER BY goal_id, seq"
            if limit:
                q += " LIMIT ?"
                args.append(int(limit))
            out = []
            for r in conn.execute(q, args):
                out.append({"goal_id": r[0], "seq": r[1], "event_id": r[2],
                            "event_type": r[3], "action_id": r[4],
                            "causation_id": r[5], "occurred_at": r[6],
                            "recorded_at": r[7],
                            "payload": json.loads(r[8]),
                            "evidence": json.loads(r[9]),
                            "prev_hash": r[10], "event_hash": r[11]})
            return out

    def goal_ids(self) -> list[str]:
        with self._lock:
            conn = self._connect()
            return [r[0] for r in conn.execute(
                "SELECT goal_id FROM events GROUP BY goal_id "
                "ORDER BY MIN(occurred_at), MIN(rowid)")]

    def active_goal_id(self) -> str | None:
        """The goal_id of the latest GoalCreated. Deterministic: a new
        GoalCreated always supersedes; done/blocked goals stay active until
        a new one is created (matches the old state.json semantics)."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT goal_id FROM events WHERE event_type = ? "
                "ORDER BY occurred_at DESC, rowid DESC LIMIT 1",
                (ET_GOAL_CREATED,)).fetchone()
            return row[0] if row else None

    def verify_chain(self, goal_id: str | None = None) -> tuple[bool,
                                                               str | None]:
        """Recompute every hash; check linkage + seq continuity 1..N."""
        with self._lock:
            conn = self._connect()
            q = ("SELECT goal_id, seq, event_id, event_type, action_id,"
                 " causation_id, occurred_at, payload_json, evidence_json,"
                 " prev_hash, event_hash FROM events")
            args: list = []
            if goal_id:
                q += " WHERE goal_id = ?"
                args.append(goal_id)
            q += " ORDER BY goal_id, seq"
            want_seq: dict = {}
            prev: dict = {}
            for r in conn.execute(q, args):
                gid, seq = r[0], r[1]
                want_seq[gid] = want_seq.get(gid, 0) + 1
                if seq != want_seq[gid]:
                    return False, f"{gid} seq {seq}: continuity break " \
                                  f"(expected {want_seq[gid]})"
                expect_prev = prev.get(gid)
                if (r[9] or None) != expect_prev:
                    return False, f"{gid} seq {seq}: prev_hash mismatch"
                h = event_hash(gid, seq, r[2], r[3], r[4], r[5], r[6],
                               json.loads(r[7]), json.loads(r[8]), r[9])
                if h != r[10]:
                    return False, f"{gid} seq {seq}: event_hash mismatch"
                prev[gid] = r[10]
            return True, None

    # ------------------------------------------------------- projection
    def projection(self, goal_id: str | None = None) -> dict:
        gid = goal_id or self.active_goal_id()
        p = {"goal_id": gid, "goal": None, "status": None, "created": None,
             "verified_facts": [], "open_actions": [], "in_flight_actions": [],
             "failed_attempts": [], "unknown_outcomes": [],
             "unresolved_conflicts": [], "blocked_reasons": [],
             "acceptance_conditions": [], "completion_proofs": [],
             "progressed": [], "receipts": [], "attempts": [],
             "observations": [], "decisions": 0,
             "queue": [], "history": []}
        if not gid:
            return p
        dec_row: dict = {}   # DecisionProposed event_id -> history n
        act: dict = {}       # action_id -> registry entry (insertion order)
        for ev in self.events(gid):
            t, pl, at = ev["event_type"], ev["payload"], ev["occurred_at"]

            def _row(outcome, action, why, source, conf=None, ato=None):
                return {"n": len(p["history"]) + 1, "action": action,
                        "why": why, "source": source, "outcome": outcome,
                        "confidence": conf, "at": ato or at}

            if t == ET_GOAL_CREATED:
                p["goal"] = pl.get("goal")
                p["status"] = "active"
                p["created"] = pl.get("created") or at
            elif t == ET_GOAL_REVISED:
                if "queue" in pl:
                    p["queue"] = list(pl["queue"])
                if "status" in pl:
                    p["status"] = pl["status"]
            elif t == ET_DECISION_PROPOSED:
                row = _row("told", pl.get("action", ""), pl.get("why", ""),
                           pl.get("source", "?"), pl.get("confidence"),
                           pl.get("at"))
                p["history"].append(row)
                dec_row[ev["event_id"]] = row["n"]
                p["decisions"] += 1
                if pl.get("popped_queue") and p["queue"]:
                    p["queue"].pop(0)
                if pl.get("decision") == "COMPLETE_CANDIDATE":
                    p["status"] = "complete-candidate"
                elif pl.get("decision") == "BLOCK":
                    p["status"] = "blocked"
            elif t == ET_VERIFICATION_RECORDED:
                entry = {"at": at, "event_id": ev["event_id"],
                         "verdict": pl.get("verdict"),
                         "conf": pl.get("conf"), "note": pl.get("note"),
                         "action": pl.get("action"), "gate": pl.get("gate")}
                v = pl.get("verdict")
                if v == "PROVED" and pl.get("done"):
                    p["completion_proofs"].append(entry)
                elif v == "PROVED":
                    p["verified_facts"].append(entry)
                elif v == "PROGRESS":
                    p["progressed"].append(entry)
                elif v == "INSUFFICIENT":
                    p["unknown_outcomes"].append(entry)
                elif v == "STALLED":
                    p["failed_attempts"].append(entry)
                elif v in ("REFUTED", "CONFLICT"):
                    p["unresolved_conflicts"].append(entry)
            elif t == ET_TRANSITION_COMMITTED:
                outcome = pl.get("outcome", "told")
                if pl.get("append"):
                    row = _row(outcome, pl.get("action", ""),
                               pl.get("why", ""), pl.get("source", "?"),
                               None, pl.get("at"))
                    p["history"].append(row)
                else:
                    row = None
                    tgt = pl.get("target_event_id")
                    if tgt and tgt in dec_row:
                        n = dec_row[tgt]
                        row = next((h for h in p["history"]
                                    if h["n"] == n), None)
                    elif pl.get("n"):
                        row = next((h for h in p["history"]
                                    if h["n"] == pl["n"]), None)
                    if row is None and p["history"]:
                        row = p["history"][-1]
                    if row is not None:
                        row["outcome"] = outcome
                        suffix = pl.get("why_suffix")
                        if suffix:
                            row["why"] = (row.get("why", "") + " "
                                          + suffix).strip()
                if outcome == "done":
                    p["verified_facts"].append(
                        {"at": at, "event_id": ev["event_id"], "via":
                         pl.get("via"), "n": row["n"] if row else None})
                elif outcome == "progressed":
                    p["progressed"].append({"at": at,
                                            "event_id": ev["event_id"]})
                elif outcome == "unknown":
                    p["unknown_outcomes"].append({"at": at,
                                                  "event_id": ev["event_id"]})
                elif outcome == "skipped":
                    p["failed_attempts"].append({"at": at,
                                                 "event_id": ev["event_id"]})
            elif t == ET_GOAL_BLOCKED:
                p["status"] = "blocked"
                p["blocked_reasons"].append({"at": at,
                                             "event_id": ev["event_id"],
                                             "reason": pl.get("reason")})
            elif t == ET_GOAL_COMPLETED:
                p["status"] = "done"
                p["completion_proofs"].append(
                    {"at": at, "event_id": ev["event_id"],
                     "via": pl.get("via"),
                     "proof_event_ids": pl.get("proof_event_ids") or []})
            elif t == ET_RECEIPT_RECORDED:
                r = {"at": at, "kind": pl.get("kind"),
                     "text": (pl.get("text") or "")[:400]}
                # action receipts carry extras; endpoint receipts stay
                # byte-identical in shape (they carry neither field)
                if pl.get("exit_code") is not None:
                    r["exit_code"] = pl["exit_code"]
                if pl.get("action_id"):
                    r["action_id"] = pl["action_id"]
                p["receipts"].append(r)
                # the worker's own words = ATTEMPT evidence, typed apart
                if pl.get("attempt_text"):
                    p["attempts"].append({
                        "at": at, "event_id": ev["event_id"],
                        "action_id": pl.get("action_id"),
                        "kind": pl.get("kind"),
                        "attempt_text": pl["attempt_text"][:400]})
                # a receipt CLOSES the action it names; an endpoint
                # receipt (no action_id) is inert — it can never release
                # a lease it did not own (spec section 6)
                entry = act.get(pl.get("action_id"))
                if entry is not None:
                    entry["state"] = "received"
            elif t == ET_ACCEPTANCE_DEFINED:
                p["acceptance_conditions"] = list(pl.get("conditions") or [])
            elif t == ET_OBSERVATION_RECORDED:
                p["observations"].append({
                    "at": at, "event_id": ev["event_id"],
                    "kind": pl.get("kind"),
                    "action_id": pl.get("action_id"),
                    "source": pl.get("source"),
                    "text": (pl.get("text") or "")[:400],
                    "verdict": pl.get("verdict")})
            else:
                # action contract/lease types (M7.3): the per-goal action
                # registry. intended_effects/proof_plan stay in the event
                # payloads only — they are hypotheses, never facts.
                entry = act.get(pl.get("action_id"))
                if t == ET_ACTION_CONTRACT_CREATED:
                    act[pl["action_id"]] = {
                        "action_id": pl["action_id"],
                        "state": "awaiting_authorisation",
                        "risk": pl.get("risk"),
                        "approval": pl.get("approval"),
                        "idempotency_key": pl.get("idempotency_key"),
                        "idempotency_family": pl.get("idempotency_family"),
                        "decision_event_id": pl.get("decision_event_id"),
                        "contract_event_id": ev["event_id"],
                        "action": (pl.get("action") or "")[:120],
                        "at": at, "event_id": ev["event_id"]}
                elif t == ET_ACTION_AUTHORISED and entry is not None:
                    if pl.get("granted") is True:
                        entry["state"] = "authorised"
                    else:
                        entry["state"] = "refused"
                        entry["refusal_reason"] = pl.get("refusal_reason")
                elif t == ET_ACTION_STARTED and entry is not None:
                    entry["state"] = "running"
                    entry["started_at"] = at
                elif t == ET_ACTION_HEARTBEAT and entry is not None:
                    entry["last_heartbeat"] = at
                elif t == ET_ACTION_TIMED_OUT and entry is not None:
                    # law 5: timeout -> unknown, never failed
                    entry["state"] = "timed_out"
                    p["unknown_outcomes"].append({
                        "at": at, "event_id": ev["event_id"],
                        "via": "action_timeout",
                        "action_id": pl.get("action_id"),
                        "idempotency_family": pl.get("idempotency_family"),
                        "note": pl.get("note")})
                elif t == ET_ACTION_CANCELLED and entry is not None:
                    entry["state"] = "cancelled"
                    entry["cancel_reason"] = pl.get("reason")
        p["open_actions"] = list(act.values())
        p["in_flight_actions"] = [a for a in act.values()
                                  if a["state"] == "running"]
        return p

    def legacy_state(self, goal_id: str | None = None) -> dict:
        """The state.json compatibility view. Rebuildable, never the
        authority. History rows carry exactly the legacy keys."""
        gid = goal_id or self.active_goal_id()
        p = self.projection(gid)
        st = {"version": 1, "goal": p["goal"], "status": p["status"],
              "created": p["created"], "updated": now_iso(),
              "queue": list(p["queue"]), "history": list(p["history"]),
              "archive": []}
        migrated = None
        if gid:
            for ev in self.events(gid):
                if ev["event_type"] == ET_GOAL_CREATED and \
                        ev["payload"].get("archived_summary"):
                    migrated = ev["payload"]["archived_summary"]
                    break
        if migrated:
            st["archive"].extend(migrated)
        for other in self.goal_ids():
            if other == gid:
                continue
            op = self.projection(other)
            if op["goal"] is None and not op["history"]:
                continue
            evs = self.events(other)
            st["archive"].append({"goal": op["goal"], "status": op["status"],
                                  "created": op["created"],
                                  "updated": evs[-1]["occurred_at"]
                                  if evs else None,
                                  "history": list(op["history"])})
        return st


_default: Ledger | None = None
_default_lock = threading.Lock()


def ledger() -> Ledger:
    """Process singleton on the default path (tests reset ledger._default)."""
    global _default
    with _default_lock:
        if _default is None:
            _default = Ledger()
        return _default
