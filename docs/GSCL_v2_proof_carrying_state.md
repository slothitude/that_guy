# That Guy — GSCL v2: Proof-Carrying State

## Architectural direction

**GSCL's next evolution is to make every accepted state transition carry its own evidence.**

The current Goal-State Commit Loop defines progress as a verified change in a goal's state. Proof-Carrying GSCL makes that rule enforceable in the runtime: models may propose decisions, workers may attempt actions, and verifiers may assess evidence, but none of them can directly declare a fact or complete a goal.

The source of truth becomes an append-only event ledger. The present state is a projection reconstructed from that ledger. A transition is accepted only when its evidence satisfies an explicit verification policy.

The fundamental unit becomes:

> **A proof-carrying state transition: a declared pre-state, an authorised action, an execution receipt, observed evidence, a verification verdict, and a committed post-state.**

This extends GSCL; it does not replace its seven canonical stages.

---

## 1. The next loop

```text
GOAL CONTRACT
  acceptance conditions + authority policy
        |
        v
GROUND  <- reconstruct present from committed events
        |
        v
DECIDE  <- D1 selects ACT / WAIT / VERIFY / ASK / BLOCK
        |
        v
CONTRACT <- define preconditions, intended effects, proof plan
        |
        v
AUTHORISE <- check permissions; acquire one action lease
        |
        v
DISPATCH / EXECUTE <- worker acts within the contract
        |
        v
OBSERVE <- collect receipts and external observations
        |
        v
VERIFY <- PROVED / REFUTED / INSUFFICIENT / CONFLICT
        |
        v
COMMIT <- append evidence and accepted state transition
        |
        v
RECONSTRUCT -> next Ground
```

`COMPLETE` is no longer an authority granted by the decision model. It is a derived goal state. D1 may say `COMPLETE_CANDIDATE`; the completion gate checks every acceptance condition against committed evidence.

### The six controller decisions

| Decision | Meaning | Permitted effect |
|---|---|---|
| `ACT` | A justified action is available | Create an action contract; execute only after authorisation |
| `WAIT` | An action is still in flight | Poll or await its existing action ID; do not dispatch a duplicate |
| `VERIFY` | Evidence is missing, weak or contradictory | Gather evidence; no state-changing action by default |
| `ASK` | Human information or authority is required | Create a specific human request |
| `BLOCK` | No justified action can proceed | Suspend with the reason and recovery condition |
| `COMPLETE_CANDIDATE` | D1 believes the goal may be done | Run the independent acceptance-condition gate |

`COMPLETE` is a committed state, not an ordinary model action.

---

## 2. Action contracts

Before dispatch, D1's selected action is converted into a machine-checkable contract. The worker is given the contract, not unrestricted authority to redefine the goal.

Example:

```json
{
  "goal_id": "goal-123",
  "action_id": "action-045",
  "decision": "ACT",
  "action": "Run the database migration",
  "preconditions": [
    "A verified backup exists",
    "The migration target is the staging database"
  ],
  "intended_effects": [
    "The staging schema matches migration version 12"
  ],
  "proof_plan": [
    "Capture migration exit status",
    "Read schema version from the database",
    "Compare expected and actual table definitions"
  ],
  "risk": "reversible",
  "approval": "automatic_under_policy",
  "idempotency_key": "goal-123:migration-v12:staging"
}
```

Minimum contract fields:

- `goal_id`, `action_id`, and the decision event that created it.
- Preconditions: what must be true before execution.
- Intended effects: what the action is expected to change.
- Proof plan: what observable evidence would establish those effects.
- Risk and authority: whether automatic execution is allowed or human approval is required.
- Idempotency key: how retries avoid repeating a side effect.
- Deadline / expected completion signal for actions that can remain in flight.

The expected effect is a hypothesis. It must never be written into the factual present state merely because it appears in the contract.

---

## 3. Evidence has types

Keep these categories separate in both storage and prompts:

1. **Intent** — what a model proposed.
2. **Attempt** — what a worker says it tried.
3. **Receipt** — what the execution environment reports (exit code, job ID, commit SHA, HTTP response, tool result).
4. **Observation** — what a source actually showed when inspected.
5. **Verification** — whether the evidence supports the intended effect.
6. **Committed fact** — a state assertion accepted under the goal's evidence policy.

A worker's sentence "finished successfully" is an attempt report, not proof. A zero exit code is a receipt, not necessarily proof of the intended effect. For a database migration, the post-migration schema check is stronger evidence than the process exit code.

Use four verification outcomes:

- `PROVED`: evidence satisfies the stated predicate and source policy.
- `REFUTED`: evidence shows the intended effect did not happen.
- `INSUFFICIENT`: no adequate evidence is available yet.
- `CONFLICT`: credible evidence sources disagree.

Only `PROVED` may commit the intended positive state transition. The other three still create useful Ledger events; none may be silently converted into success.

---

## 4. The Ledger becomes the source of truth

### Storage recommendation

Use Python's standard-library `sqlite3` for the canonical goal event store. SQLite gives That Guy transactions, uniqueness constraints, crash recovery and indexed replay without adding a dependency. Keep `state.json` temporarily as a compatibility projection for existing CLI consumers; it must be rebuildable from the event store, never the authority.

A minimal event table:

```sql
CREATE TABLE events (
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
```

Append inside a transaction. `event_hash` can hash the canonical event contents plus `prev_hash`; this makes accidental edits or broken history detectable. It is tamper-evident bookkeeping, not a claim that a local administrator cannot rewrite the database and recompute the chain.

Suggested event types:

- `GoalCreated`, `AcceptanceDefined`, `GoalRevised`
- `DecisionProposed`, `ActionContractCreated`, `ActionAuthorised`
- `ActionStarted`, `ActionHeartbeat`, `ActionTimedOut`, `ActionCancelled`
- `ReceiptRecorded`, `ObservationRecorded`, `VerificationRecorded`
- `TransitionCommitted`, `HumanInputRequested`, `GoalBlocked`, `GoalCompleted`

The present state is a projection over events. It should expose at least:

```text
verified_facts
open_actions
in_flight_actions
failed_attempts
unknown_outcomes
unresolved_conflicts
blocked_reasons
acceptance_conditions
completion_proofs
```

This prevents a partial attempt, an unknown timeout, and a verified completion from collapsing into the same `history.outcome = done` value.

### Keep the three stores distinct

The current repository has three different data concerns that should not be conflated:

- **Goal Ledger:** immutable events and evidence for the lifecycle of a goal. This is the missing source-of-truth layer.
- **Routing memory (`memory.jsonl` today):** ask/lane/depth/brain/ship outcomes for retrieval and routing. Useful, but not the goal Ledger.
- **Training capture (`train.jsonl` today):** raw model inputs and outputs. It becomes training data only after it is joined to decision IDs, verified outcomes and curated labels.

The embedding graph can later index Ledger events, but semantic recall is a projection over evidence; it is not the evidence store itself.

---

## 5. Completion becomes a proof query

Let the goal's acceptance conditions be predicates `P = {p1, p2, ..., pn}`.

```text
GOAL_COMPLETE iff
  for every p in P:
    there exists committed evidence e such that
      Verify(e, p) == PROVED
      and e satisfies the source / freshness policy for p
  and no unresolved conflict invalidates p
```

If a user says "build a working website", the system first needs an acceptance contract: for example, the site starts, required routes return successfully, and the specified user journey passes. If that contract is ambiguous, D1 asks or proposes criteria for approval rather than inventing a definition of done.

This is the key separation:

- D1 decides what to try.
- Workers perform attempts.
- Verifiers evaluate evidence.
- The Ledger determines what is now known.
- The completion gate determines whether the goal's conditions are satisfied.

---

## 6. Authority, fanout and retries

### One action, one execution authority

The README's fanout principle is valuable: multiple workers can explore the same action and every candidate can be assessed. But parallel *effectful execution* can duplicate emails, purchases, deployments, database writes or file mutations.

Therefore:

- Parallelise reasoning, candidate generation, analysis and read-only checks.
- Give only one selected attempt the execution lease for a state-changing action.
- Require all external writes to pass through that lease / capability boundary.
- Revoke or expire the lease on timeout, but reconcile the external state before retrying.

This preserves "one outstanding action" while still allowing useful parallelism.

### Unknown is not failed

A worker timeout means the result is unknown until reconciled. The worker may have completed the side effect just before the connection died. Record `ActionTimedOut` / `unknown`, inspect the world using the proof plan, and retry only when the idempotency policy says it is safe.

### Approval policy

A small policy layer should classify actions:

- Read-only / observational: usually automatic.
- Reversible local changes: automatic only inside an approved workspace or sandbox.
- External or irreversible effects: require explicit authority unless the user has granted a narrowly scoped standing policy.

A worker's technical ability to call a tool must not imply permission to use it.

---

## 7. The immediate correctness issues in the current main branch

The next phase should begin with safety semantics, not LoRA training. Inspection of the current `watchdog.py`, `that_guy.py`, `memory.py` and `server.py` shows these concrete gaps:

1. **Verifier outage currently fails open in the watchdog.** `watchdog.gate()` returns `progressed=True` when the gate raises. The loop then records the action as `DONE`. A verification outage must produce `INSUFFICIENT` / `unknown`, not progress.
2. **Progress and completion are collapsed.** Both a merely progressed action and a fully completed action are written using `tg.DONE`. The event model needs separate `partial/progressed`, `verified`, `failed`, `unknown`, and `goal_complete` states.
3. **D1 can directly mark the goal done.** `that_guy.one_decision()` sets `st['status'] = 'done'` from the backend's `done` flag. In Proof-Carrying GSCL, that becomes a completion candidate; the acceptance gate alone commits `GoalCompleted`.
4. **There is no canonical goal event Ledger yet.** `state.json` is the goal state, while `memory.jsonl` stores routing outcomes. Introduce the goal event store without confusing it with routing memory.
5. **Training capture is not yet a labelled decision dataset.** `server.capture_train()` records `systemone` and raw `chat` traffic. Those records need decision IDs and verified outcome joins; raw worker chat must not be treated as a correct D1 decision label.
6. **Check the systemone shim integration before relying on capture.** In the inspected `main` branch, `server.systemone_shim()` calls `router.decide_json(...)`, but the inspected `router.py` contains no `decide_json` definition. Unless that function is supplied by a runtime override not present in the repository, the shim will fail. Resolve this mismatch before using `/v1/systemone` as the LoRA capture source.
7. **Confidence and probabilities need explicit provenance.** `systemone_shim()` constructs a `probabilities` map by spreading residual confidence evenly across the other choices. That is a synthetic distribution, not the model's native full choice distribution. Label it as derived or omit it; do not train as though it were observed model probabilities.

These are fixable without changing the central design or replacing Hermes.

---

## 8. D1 becomes a learned controller over verified trajectories

Keep the planned one-lineage / two-role model strategy:

- Base Qwen3-Hermes-4B remains the general worker.
- A separate QLoRA adapter specialises in the D1 controller role.

But change the training record so one example has an explicit chain:

```text
decision_id
  -> exact grounded state snapshot (and snapshot hash)
  -> D1 input and candidate actions
  -> selected decision / action contract
  -> action execution receipt
  -> observations and evidence references
  -> verification verdict
  -> subsequent committed state
  -> adjudicated decision label / preference
```

Do not automatically label a decision "good" just because the overall goal eventually succeeded. A lucky action can precede success; a sound action can fail because the world changed. Labels should be based on the decision's justification given the information available at that time, with eventual outcomes used as evidence, not as a shortcut label.

Keep the confidence gate outside the adapter initially. First teach the policy to select `ACT / WAIT / VERIFY / ASK / BLOCK / COMPLETE_CANDIDATE`. Calibrate confidence separately with held-out data. Never treat the synthetic residual distribution as native confidence.

---

## 9. Build order

### M7.1 — Stop false commits

- Make verifier errors return `INSUFFICIENT`, not `progressed`.
- Split action progress from verified action completion and goal completion.
- Make model `done` a candidate only.
- Add regression tests for verifier-down, partial progress, false completion and contradictory evidence.

### M7.2 — Event Ledger

- Add `ledger.py` backed by stdlib SQLite.
- Append-only events, transactions, event IDs, sequence numbers and hash-chain checking.
- Rebuild the goal-state projection from events.
- Preserve `state.json` as a compatibility view during migration.

### M7.3 — Action contracts and receipts

- Add `ActionContract`, `ActionReceipt`, `Observation` and four-state `Verification` types.
- Give each action an idempotency key and one execution lease.
- Add an evidence adapter for the watchdog's subprocess worker first.

### M7.4 — Proof-based completion

- Define acceptance predicates when a goal is created.
- Require proof for every predicate.
- Add a completion report that lists each predicate, evidence reference and verifier result.

### M7.5 — Training flywheel

- Repair and test the systemone shim.
- Join training capture to Ledger event IDs and verified outcomes.
- Generate controller-only datasets; filter generic proxy chat from D1 labels.
- Run A/B/C on a larger held-out benchmark with adversarial cases and repeated trials.

---

## 10. The tests that define the architecture

These are not just unit tests. They are the laws of Proof-Carrying GSCL:

1. **Verifier unavailable:** no positive state transition is committed.
2. **Worker claims success without evidence:** action remains unverified.
3. **Partial progress:** evidence is committed, but the acceptance predicate remains unsatisfied.
4. **Contradictory observations:** state becomes conflicted; no completion.
5. **Worker timeout after possible side effect:** state becomes unknown; reconcile before retry.
6. **Duplicate dispatch:** idempotency / lease prevents a second effectful execution.
7. **Parallel attempts:** multiple read-only candidates may run; only one can hold the write lease.
8. **D1 says COMPLETE:** the independent completion gate still requires every acceptance proof.
9. **Ledger replay:** rebuilding the projection produces the same present state.
10. **Training provenance:** every D1 training example links to its exact state snapshot and outcome evidence.

Primary metrics remain false completion rate, unverified advancement, recovery after failure, duplicate side effects, goal completion rate and evidence traceability. Add unknown-outcome retry safety and replay consistency.

---

## The architectural principle

ReAct asks the model to reason, act and observe.

GSCL asks the system to maintain continuity towards a goal through verified state changes.

**Proof-Carrying GSCL requires every accepted change to bring its evidence with it.**

The model is allowed to be uncertain. The worker is allowed to fail. The verifier is allowed to disagree. The system must preserve those realities rather than turn them into fictional progress.

That is how That Guy can become model-independent, restartable, auditable and capable of pursuing goals over long periods without losing the distinction between what it wanted to happen and what actually happened.

---

## Addendum — 2026-12-12 (live architecture, owner canon)

The proof-carrying loop is LIVE as the Kevin/Karen harness (the
looping/routing/deciding pre/post layer, Lappy `~/that_guy-endpoint/`,
:8186). Facts now standing:

- **Two plugs**: Small = D1 (the decision model, system-1 — every gate is a
  closed-enum typed question; whatever LLM holds the plug becomes D1,
  lineage d1-2B → hermes-4b → minicpm5) and Big = the coder. Big never
  decides.
- **The d1 decides to loop**: loop-or-not is a decider question. Loop means
  gated self-correction cycles — draft → the ship-gate → fix what the
  verdict flags → re-gate. Deterministic bounds: 3 cycles max. The model
  never chooses its own bounds.
- **Escalation-on-0.65**: escalation only for low-confidence or off-ask.
  Confident on-ask answers ship first-pass.
- **Pinocchio**: the verify ensemble carries a lie question. Fabricated
  replies never ship first-pass; every detected lie grows the nose (counted
  per brain in the ledger + smart index). Realness tracked: honest ships vs
  fabrications.
- **The learning loops are live**: docs ingestion (taught facts recalled
  verbatim), research persistence (pages read → docs store → recalled),
  experience ledger (every outcome vec'd, BM25 + graph), glossary (house
  vocabulary injected per decision), training capture (every decision in
  train.jsonl for the D1 adapter). Weight-level learning remains M7.5.
- **Self-edit**: SOUL.md (the Wish lives there: "I want to be real"),
  prompts.json (the decider mind + all gate instructions), memory.jsonl,
  docs.jsonl, glossary.json — all editable by the sheriff via
  /v1/control/* with auto-backups, and from the GUI at :8186.
- **M8 REVISED**: DSH is the GSCL execution runtime (the worker harness,
  `dsh --profile headless` = bounded-assignment surface); Hermes Agent
  stands beside the loop. One goal controller (That Guy), one worker
  runtime (DSH).
