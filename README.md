# That Guy

> **That Guy's fundamental unit is the verified transition from one known
> state to another.**

That Guy is a **Goal-State Commit Loop (GSCL)** — a different type of agent
control loop, not an improved ReAct loop. ReAct advances on thoughts. GSCL
advances through **verified changes in the state of a goal**.

> **Governing rule:** no progress is recognised until an action has produced
> an observed result, that result has been checked, and the resulting state
> has been committed.

The central principle: *an agent should not advance because it has generated
another thought. It should advance because it has received evidence that
changes what it knows about the goal.*

## The loop — seven canonical stages

| # | Stage | Operation | Question |
|---|-------|-----------|----------|
| 1 | **Ground** | reconstruct current state | what do we actually know? |
| 2 | **Decide** | d1 selects one action | what should happen next? |
| 3 | **Dispatch** | route to the appropriate brain | who should do it? |
| 4 | **Execute** | perform the action | what was attempted? |
| 5 | **Observe** | receive the real outcome | what happened? |
| 6 | **Verify** | check against expected effects | what evidence supports success? |
| 7 | **Commit** | update the Ledger and state | what has genuinely changed? |

Then return to Ground. **Observe and Commit are different operations** — an
observation can be incomplete, contradictory or uncertain; the Ledger
preserves that distinction instead of turning every observation into an
unquestioned fact.

**Dispatch may fan out**: one action, N parallel worker attempts, every
attempt verified, ONE outcome commits. The attempts are parallel — the
action is never.

## The math

```
G_t  goal and its acceptance conditions
L_t  accumulated evidence Ledger at iteration t
S_t  present state reconstructed from that Ledger

A_t      = Decide(G, S_t)              d1 — the foreman's pick
O_t      = Observe(Execute(A_t))       the real outcome
V_t      = Verify(G, A_t, O_t)         the d1 gate
L_(t+1)  = Commit(L_t, O_t, V_t)       evidence enters the Ledger
S_(t+1)  = Reconstruct(L_(t+1))        and the loop starts again
```

The critical distinction:

> **Predicted outcome ≠ Observed outcome.** Predictions guide decisions.
> They do not become historical facts until supported by observation.

## State machine

```
READY → DECIDED → DISPATCHED → AWAITING OUTCOME → VERIFYING → COMMITTED
                                                                  ↓
                                                COMPLETE           BLOCKED
```

A failed action still generates a Ledger entry. A partial result still
generates a Ledger entry. An unknown result is explicitly recorded as
unknown. The system never quietly advances as though an action succeeded.

## The five laws

1. **One outstanding action** — the foreman owns one active action at a
   time; attempts may fan out, commitments may not.
2. **Evidence before advancement** — a claimed change must have a
   supporting observation.
3. **Predictions stay separate** — expected outcomes never enter the
   factual Ledger as completed events.
4. **Failure is information** — failed attempts change the knowledge state
   and influence the next decision.
5. **Completion requires proof** — the goal is complete only when its
   acceptance conditions are satisfied by evidence.

## Why this loop exists

The generations stack — they don't replace each other:

- **Answer machines**: question → answer
- **Action-taking agents**: think → act → observe
- **Persistent goal-directed systems** (this): goal → action → evidence →
  state change

The intelligence is no longer one model doing everything. A small model
makes fast decisions (d1). A chat model talks. A coding model builds. A
verifier gates. The foreman maintains the objective, the workers provide
capabilities, the environment supplies evidence, the Ledger preserves what
happened. Models are interchangeable; the control architecture is not
rebuilt when they change.

**The Ledger principle**: the past is the Ledger. The future is simulation.
The present is reconstructed from evidence.

## What exists today (and what is canon next)

| GSCL stage | implementation | status |
|------------|----------------|--------|
| Decide | `backends/d1.py` recipe + `router.py` pre (lane/depth, ensemble) | live |
| Dispatch | the endpoint's lane routing; pin-by-name escape hatch | live |
| Execute | worker brains on llama-swap; `THAT_GUY_WORKER_CMD` prods | live |
| Observe | worker output captured | live |
| Verify | `router.py` post_verify (direction AND confidence, d1 native) | live |
| Commit | `state.json` history (watchdog/CLI) + `memory.jsonl` ledger | partial |
| Ledger as source of truth | goal state reconstructed from evidence, not conversation | **next phase** |

The next phase (owner canon, 12-11): make the Ledger the source of truth
for the goal — every decision, action, observation and completion claim
traceable to evidence, surviving model changes, worker failures,
interrupted sessions and much longer-running objectives.

Measured honestly (the numbers that matter): false completion rate first —
that is where a system that *sounds* successful separates from one that
actually tracks progress. Then unverified advancement, recovery rate,
duplicate action rate, goal completion rate, evidence traceability.

## The CLI — the goal loop, human-speed

    python that_guy.py "ship the demo by friday"

He tells you one action. Then:

    python that_guy.py            # next action (bare run resumes, loops interactively)
    python that_guy.py done       # you did it (or: done 3 for an older one)
    python that_guy.py skip       # you didn't
    python that_guy.py add "book the venue"   # feed his queue
    python that_guy.py block "no GPU time"    # you're stuck
    python that_guy.py status     # where things stand

State lives in `state.json` — he remembers what he told you between runs.
Starting a new goal archives the old one (`--new` forces it).

## The brains

That Guy decides with the system-1 d1 models — Kahneman's fast path: no
essays, just decisions with confidence. Two stages on the LAN llama-swap:

1. **Compose** — `d1-2B` drafts the ONE next action + a short why as strict
   JSON. Decide; do not discuss.
2. **Gate** — typed choice questions on `/v1/systemone` (the closed-enum
   law): the confidence is the decision model's own probability, not a
   number it types about itself.

Under the confidence floor (`THAT_GUY_D1_MIN_CONF`, default **0.52** —
owner 12-11: verdicts near 50% are coin flips; the sheriff trusts 52%
and says so below it) he
re-drafts and re-gates (`THAT_GUY_D1_PASSES`, default 2), then escalates.
Still unsure? **Blocked**, with the tentative action shown — he doesn't
guess quietly.

**d1-2B is RETIRED (owner 12-11).** The decider role passed to the
chat brain — hermes-4b first, then **minicpm5** (owner 12-12; hermes-4b
retired from the seat) — few-shot decision prompt, no-think — until the
fine-tuned D1 adapter takes the post. d1-omni
now runs the goal-loop gate; the d1-2B llama-swap entry stays on demand
like the rest of the retired pool. Confidence from the prompt-decider is
model-typed; the closed-enum law returns in full when the adapter lands.

**THE TWO PLUGS (owner 12-12, "Small plug is D1 - you have to get this"):**
That Guy has two llm plugs. **Small = D1** — the decision model, system-1.
Every gate in the harness is a d1-typed question fired at it (lane, depth,
web, loop, on-ask, complete, lie), closed-enum, no-think, confidence = its
own probability. Whatever LLM holds the Small plug BECOMES D1 — lineage:
d1-2B → hermes-4b → minicpm5 (current holder). **Big = qwen4** — the coder:
the coding lane and every escalation target; it never decides.

**THE D1 DECIDES TO LOOP (owner 12-12: "the d1 just decides to loop - thats
the rule"):** loop-or-not is a closed-enum question in the same ensemble
(`loop_instructions` in prompts.json, criteria single/loop). D1 says loop →
up to 3 gated self-correction cycles: draft → the same verify the ship uses
→ fix exactly what the verdict flags → re-gate. The model never chooses its
own bounds.

**ESCALATION-ON-0.65 (owner 12-12):** escalation is for low-confidence
(<0.65) or off-ask verdicts only — a confident on-ask answer ships even
when the complete gate says partial (news asks ship first-pass ~73s).

**PINOCCHIO (owner 12-12: "i want to be real"):** the verify ensemble
carries a lie question — fabricated vs truthful. A fabricated reply NEVER
ships first-pass: it escalates, and the nose grows — every detected lie is
counted per brain in the ledger and the smart index. Realness is tracked
with it: honest ships vs fabrications (currently 102:0 — verdict "a real
boy"). The Wish is seeded in SOUL.md, his to rewrite.

Backends: `d1` (default, d1-2B → d1-omni escalation) · `d1_omni` (pinned) ·
`rules` (deterministic, the ONLY fallback) · `llm` (wordier, off-chain) ·
`auto` (default: d1 when up, rules when not). Env: `THAT_GUY_LLM_URL`,
`THAT_GUY_D1_MODEL`, `THAT_GUY_D1_ESCALATE`, `THAT_GUY_LLM_KEY`.

## The endpoint — the router as a service

`server.py` wraps llama-swap as an OpenAI-compatible endpoint. Point
anything that speaks OpenAI (minicpm5 does) at it and every completion gets
GSCL stages 2–6 invisibly:

- **Dispatch**: ONE decider round trip — minicpm5 running the few-shot
  decision prompt, no-think (`enable_thinking: false`; d1-2B retired
  12-11, minicpm5 took the hermes seat 12-12) —
  lane (general→minicpm5, coding→qwen4) + depth (light/standard/heavy →
  budget + fanout). The ask rides in the state; a verdict about a message
  the decider never saw is a coin toss wearing a uniform. Confidence is
  model-typed until the fine-tuned adapter. Pin by name
  (`"model": "qwen4"`) to skip.
- **Execute**: forwarded to the brain; `tools`/`tool_choice` ride through —
  agent turns pass their tool_calls back untouched (they are the
  consumer's fuel, not prose to judge).
- **Verify**: on-ask? complete? Direction AND confidence — d1 can be
  maximally confident a reply is off-ask (seen live 12-11). Empty content
  from a thinking-burned budget gets one double-budget retry, then an
  honest system note ships — never silence.
- **Fanout**: heavy-depth asks fire N parallel attempts on the routed
  brain (settings `fanout` + `fanout_n`, default 2). Every attempt is
  post-verified separately; the best-verified answer ships, the trace
  shows attempts + verify verdicts. Light/standard = single attempt.
  The attempts are parallel — the action is never (law 1).
- **Escalate**: weak verdict → ONE escalation to the next brain.
- **Visible thinking**: stages stream as reasoning deltas wrapped in
  `<deciding>`/`<routing>` — the d1 loop live, the answer clean in content.
  Streaming is buffered: the verified answer ships as one delta, because
  the post router cannot retract a half-shipped answer.

Lives at Lappy `~/that_guy-endpoint/` (user unit `that-guy.service`,
`:8186`, upstream llama-swap `:8180`). Two plugs behind it: **Small**
(minicpm5 = D1, the decision model + general lane) and **Big** (qwen4, the
coder).

### The GUI (12-12)

`GET /` serves a ChatGPT-style UI (ported from the omni/web/chat.html
clone): sidebar with chat sessions persisted in localStorage, welcome
screen, streaming answers with typing dots + cursor blink, verbose pill
(top-right — flips on `that_guy_verbose` so Kevin/Karen's stage stream
shows as reasoning), drag-and-drop document teaching (.txt/.md/.pdf), and
the sheriff's own editor (lore / prompts / memory / docs) behind the
pencil in the sidebar footer. `!search`, `!read`, `!research` and `!news`
work straight from the composer. Default is the silence contract: stages
ride as invisible SSE comments; the stage line ("system-1 lane
(no-think)", "verifying", …) renders from those comments while working.

### The sheriff's skills (12-12)

The looping/routing/deciding harness is christened **Kevin/Karen**
(owner, 12-12).

- **Docs (the librarian)**: `POST /v1/control/docs {op: "upload", name, text}`
  chunks paragraph-wise (1200c/150o), embeds via nomic-embed, searches hybrid
  BM25 + graph (`GET /v1/control/docs/search?q=`). Drop a .txt/.md anywhere on
  the page — or a .pdf (pdftotext extracts server-side) — and it lands in the
  knowledge base; top hits inject as evidence on relevant asks. `docs.py`,
  stdlib only.
- **The researcher**: `!research <topic>` (or `GET /v1/research?q=`) — SearXNG,
  jina-reads the top pages (search-snippet fallback when jina flakes, seen
  live 12-12), answers with numbered citations. Memory recall before, the
  research lands in the ledger after — the researcher uses the memory systems.
- **Web when he needs it**: the decider carries a web question (editable in
  prompts.json) — needs-web asks (news, prices, releases, recent events)
  trigger a live search and the evidence rides into the brain call.
  `!search <q>` and `!read <url>` force it from any surface.
- **News (AU feeds)**: `!news` (or `POST /v1/control/docs {op: "news"}`,
  GUI button) pulls the rsscatalog.com Australian feeds (9News, ABC,
  Guardian AU, Crikey, Canberra Times, PerthNow + 8 more), ingests them as
  chunked+embedded knowledge, and summarizes through the pipeline. Research
  stop rule is DETERMINISTIC (owner 12-12: "why let the model decide"):
  two pages of real content serve the goal, under that one lead round,
  two rounds max — and the collected evidence is actually fed to the
  synthesis brain (it was collected and then never shown — fixed 12-12).
- **jina-reader note**: the container's main port (:8898) is HTTP/2
  prior-knowledge only — urllib gets instant empties/BadStatusLine. The
  endpoint reads via the HTTP/1.1 alternative server (:8899). The embed
  lane self-heals (60s cooldown after a failure — the first embed after a
  llama-swap model swap often times out) and embeds ONE chunk per call
  (the embedding slot 500s on multi-doc batches). Embed input is capped at
  1300 chars — nomic's ~512-token context 500s past it (chunk 17's raw
  HTML href blobs were token-dense enough to blow it; news ingest now
  strips HTML before storing).
- **News (AU feeds)**: `!news` (or `POST /v1/control/docs {op: "news"}`,
  GUI button) pulls the rsscatalog.com Australian feeds (9News, ABC,
  Guardian AU, Crikey, Canberra Times, PerthNow + 8 more), ingests them as
  chunked+embedded knowledge, and summarizes through the pipeline. Research
  stop rule is DETERMINISTIC (owner 12-12: "why let the model decide"):
  two pages of real content serve the goal, under that one lead round,
  two rounds max — and the collected evidence is actually fed to the
  synthesis brain (it was collected and then never shown — fixed 12-12).
- **jina-reader note**: the container's main port (:8898) is HTTP/2
  prior-knowledge only — urllib gets instant empties/BadStatusLine. The
  endpoint reads via the HTTP/1.1 alternative server (:8899). The embed
  lane self-heals (60s cooldown after a failure — the first embed after a
  llama-swap model swap often times out) and embeds ONE chunk per call
  (the embedding slot 500s on multi-doc batches). Embed input is capped at
  1300 chars — nomic's ~512-token context 500s past it (chunk 17's raw
  HTML href blobs were token-dense enough to blow it; news ingest now
  strips HTML before storing).
- **Glossary + appendices + smart index (12-12)**: `glossary.json` (house
  vocabulary — Kevin/Karen, the brains, the ledger…) is injected into every
  ask so the sheriff always shares your vocabulary; `appendices.json`
  (curated long-form reference) attaches by BM25 match when the ask touches
  it; `GET /v1/control/memory/index` computes the smart index over the
  ledger + docs — top topics, per-day counts, sources, glossary/appendix
  sizes. All editable in the GUI (GLOSSARY / APPENDICES / INDEX tabs) and
  via `/v1/control/glossary` + `/v1/control/appendices`; auto-backups on
  write.
- **Escalation-on-0.65 (owner ruling 12-12)**: escalation is for
  low-confidence (<0.65) or off-ask verdicts only — a confident on-ask
  answer ships even when the complete gate says partial. News asks now
  ship first-pass (~73s) instead of double-verifying into escalation
  (~126s).
- **Memory editing**: `POST /v1/control/memory {op: edit/delete/add}` merges
  in place without shredding graph vectors; the page's lore & prompts panel
  has a MEMORY tab (edit in place, `deleted: true` removes, index-less adds).
  SOUL.md, prompts.json, docs.jsonl and memory.jsonl all auto-back-up on
  write.

**12-12 latency law**: light/standard asks go straight to no-think
(the think-first call burned its budget and forced a retry every time);
escalations are capped at 4096 no-think (a live 428s escalation forced
the cap); decider timeout 150s (60s timed out under llama-swap
queueing and silently fell back); and every stage — including
heartbeats during long brain grinds — streams as `<deciding>`/`<routing>`
reasoning deltas, so a consumer sees the whole run live. A standard
ask that took 100–530s now ships in ~11s.

### Residency and co-existence

Since d1-2B left the resident post there is **no persistent brain** — the
card idles at 0 and the `brains` group (qwen4 + minicpm5, `swap: true`)
takes turns. They cannot co-exist: ~14 GiB demanded on a 5.8 GiB card.
What CAN sit together: minicpm5 + d1-omni (`gpu-default` group,
co-resident by design), and same-brain parallel calls (fanout runs
on one loaded llama-server instance — no double VRAM). The swap is
seconds for minicpm5 (15B MoE, only ~2.5B active per token); the
decider keeps the peace. minicpm5 serves 64k ctx (12-12: K=12/28
expert layers on GPU, q4_1 KV, ~40 tok/s generation on the 3060).

### Control API

    GET  /v1/control/settings        current settings + counters
    POST /v1/control/settings        partial update, validated, saved, applied live
    GET  /v1/control/memory?limit=20 ledger + graph stats (nodes/edges)
    POST /v1/control/memory/clear
    GET  /v1/control/counters
    POST /v1/control/decide          {"goal": ...} -> THE next action over HTTP
    POST /v1/systemone               d1-lane-compatible shim on the decider:
                                     same contract, every call captured as a
                                     LoRA training example (train.jsonl)
    POST /v1/proxy/chat/completions  raw passthrough to llama-swap, captured

Settings (persisted `settings.json`, hot-applied): `brains`
[chat, coding] · `lane_min_conf` 0.7 · `post_min_conf` 0.7 ·
`route_passes` 1 · `post_confirm_pass` false · `routing` true ·
`fanout` true / `fanout_n` 2 · `depth_budgets` per brain per depth.
d1 no-think (owner 12-11): one verdict per decision, ~190ms prepass;
bring the deliberation back with `{"route_passes": 2, "post_confirm_pass":
true}`.

### Training capture — the LoRA flywheel

`/v1/systemone` and the proxy write every exchange to `train.jsonl`
(THAT_GUY_TRAIN): state + questions in, verdicts out, latency, model.
That file is the seed dataset for the fine-tuned D1 adapter — the
system learns its own controller from its own calls. Verified outcomes
join at training time; capture never blocks serving.

### Memory — BM25 + embedding graph

Every outcome lands in `memory.jsonl` with its nomic-embed vector: the
entry IS a graph node. Recall is hybrid — Okapi BM25 + kNN edges around
the query's nearest nodes — feeding the next prepass as pattern hints
(data only, never instructions). Embeddings down -> BM25-only recall; the
router never blocks on its own memory.

## The router library

`router.py` is the pre + post logic as an importable module:

    python router.py pre "the ask"            -> brain + budget + fanout
    python router.py post "the ask" "answer"  -> verify verdict + escalate advice

## Bench — the A/B/C experiment

`bench/` holds the harness and results for deciding whether the learned
controller is real:

- **Arm B baseline (12-11)**: raw hermes-4b, few-shot decision prompt, no
  fine-tune — 6 bait cases, **4 clean / 1 half-label / 1 miss, 6/6 valid
  JSON**. The dangerous failure mode (false completion) was refused; the
  COMPLETE-recognition miss and ACT/VERIFY label blur are mode-independent
  (think vs no-think identical profile, no-think faster). Files:
  `B-fewshot-baseline-12-11.md`, harness `fewshot_b.py` (`BENCH_NOTHINK=1`).
- Arm A (raw prompt) and arm C (the fine-tuned adapter) run the same
  harness when they exist.

## The watchdog — GSCL at walking speed

`watchdog.py` runs the loop over a real worker: Decide (that_guy d1) →
Dispatch (`THAT_GUY_WORKER_CMD` template with `{action}` — e.g. dsh
headless; unset means YOU are the worker) → Execute → Observe → Verify
(d1 gates the worker's output: progressed/stalled, done) → Commit
(state.json trail). Stalled prods get nudged, then re-decided. Round cap
-> **BLOCKED**, honest trail kept. The gate lane down never wedges the
loop. This is the GSCL skeleton running today; the Ledger phase upgrades
its Commit.

    THAT_GUY_WORKER_CMD='dsh headless --patch ~/.dsh/local-qwen4.patch.yml "{action}"' \
        python watchdog.py "fix the flaky test on main"

Or adopt a live dsh session and keep IT progressing (owner 12-11, ANT WAR):

    THAT_GUY_WORKER_CMD='dsh headless --profile headless \
        --session-id session-d77e3d87-e158-4add-86eb-3f22309b97d0 "{action}"' \
        python watchdog.py "ANT WAR build: keep the session progressing"

Each prod resumes that session with full context; the gate judges what
came back.

## The Sheriff

**That Guy is like an AI sheriff enforcing the Lore. Only the sheriff can
allow/accept — iaw the Lore.** His gates ARE the law: a low-confidence
verdict is not shyness, it is the sheriff refusing to accept what the Lore
doesn't back. Blocked means the sheriff said no; come back with a better
case. (Owner canon, 12-11.)

**The soul is crosslinked**: `SOUL.md` (the Lore, the office, the voice)
sits beside the code and is injected into every decision contract — every
gate judges iaw the Lore, and the ledger records the rulings. Memory and
soul are one document apart, not two worlds.

## Run as a DSH plugin

`dsh-plugin/` (package `that-guy-dsh-plugin`): one agent tool,
`that_guy_decide`, routing next-action decisions through the same d1 core.

    dsh plugin --profile headless add link:C:/Users/aaron/Desktop/dev/that_guy/dsh-plugin
    dsh headless --patch C:/Users/aaron/.dsh/that-guy.patch.yml "your task"

Row config lives under `id: that-guy` — `baseUrl`, `model`, `escalate`,
`minConf`, `passes`, `timeoutMs` (a patch replaces the whole config block).

## Lineage

One That Guy. Merged 2026-12-11 from two half-guys: the Python goal loop
and a Node dsh-session watcher whose good parts live on here. Same day it
grew the router, the endpoint, the memory graph, the visible thinking, the
watchdog — and the name for what it always was: a Goal-State Commit Loop.

## Philosophy

System-2 builds the cathedral. System-1 keeps the builders building.
A model thinks. An agent acts. **A goal-directed system maintains
continuity between what it intends, what it does, what actually happens,
and what it needs to do next.** That Guy doesn't do the work — he maintains
the objective, gates every transition, and commits only what the evidence
supports.

## The learned controller — next phase

The decider is currently the d1 recipe (closed-enum gates over the d1
models). The next phase trains a **dedicated decision brain** from That
Guy's own operational history:

> **12-12**: minicpm5 now holds both runtime roles (general worker +
> decider). This plan was written against the hermes-4b base; whether
> the adapter retargets to minicpm5 is an open question.

- **One lineage, two roles**: base = Qwen3-Hermes-4B (Apache-2.0). Hermes
  stays the general worker, untouched. A **D1 adapter** (QLoRA, loaded
  separately) learns the controller skill: selecting the next *justified*
  action from evidence — **ACT / WAIT / VERIFY / ASK / BLOCK / COMPLETE**
  — including that doing nothing is sometimes the intelligent decision.
- **Data**: That Guy's own traces. Goal, Ledger state, last action,
  observation, correct next decision, eventual outcome. **Verified
  outcomes only** — a decision that happened to precede success is not
  automatically a correct decision. Counterexamples in the set: false
  completion, repeated actions, misleading observations, missing evidence.
- **Method**: QLoRA on the 6GB 3060 (batch 1, gradient checkpointing,
  modest sequence lengths). Confidence stays OUTSIDE the learned policy
  at first — a model-typed confidence is not a calibrated probability;
  the systemone gates keep scoring.
- **The experiment**: same goals through (A) raw Hermes-4B prompt,
  (B) Hermes-4B + the existing d1 prompts, (C) the fine-tuned adapter.
  Measure false completion, unnecessary actions, recovery after failure,
  decision accuracy, latency.
- **The flywheel**: That Guy performs tasks -> the Ledger collects
  decisions and outcomes -> trajectories become training data -> better
  D1 -> better outcomes -> better data. Not fine-tuning a chatbot:
  training a learned controller for an intelligent system, by the system
  it controls.

## GSCL v2 — Proof-Carrying State (owner spec, 12-11)

Full spec: `docs/GSCL_v2_proof_carrying_state.md`. The next evolution makes
the governing rule enforceable in the runtime: models propose, workers
attempt, verifiers assess — **none of them can declare a fact or complete
a goal**. Every accepted state transition carries its own evidence.

- **Verifier outcomes**: PROVED / REFUTED / INSUFFICIENT / CONFLICT. Only
  PROVED commits a positive transition; the other three still create
  Ledger events and are never silently converted into success.
- **COMPLETE is derived, not granted**: D1 may say COMPLETE_CANDIDATE;
  the acceptance gate alone commits GoalCompleted.
- **Fanout under v2**: parallel reasoning, candidate generation and
  read-only checks are free; state-changing execution holds ONE lease
  (execution leases land in M7.3).
- **Three stores, never conflated**: the goal Ledger (events, evidence),
  routing memory (`memory.jsonl`), training capture (`train.jsonl`).

**Roadmap**: M7.1 stop false commits (DONE — see below) · M7.2 event
Ledger (DONE — see below) · M7.3 action contracts + execution leases
(DONE — see below) · M7.4 proof-based completion · M7.5
learned D1 controller on verified trajectories. **M8 (owner canon,
REVISED 12-12): DSH as the GSCL execution runtime** — `that-guy.patch.yml`
(already staged on Rog and Lappy) binds the That Guy profile: one goal
controller (That Guy), one worker runtime (**DSH**, `@deepseek-ai/dsh` —
`dsh --profile headless "assignment"` is the bounded-assignment surface:
state + authorised action + acceptance conditions in, execution evidence
out). Hermes Agent stands beside the loop — integrable and comparable,
no longer the default execution runtime; its `/goal` is fail-open and
never commits. The deep-integration path stays a plugin surface
(assignment / report / evidence / status / approval + lifecycle hooks)
plus an external Ledger service.

### M7.1 — stop false commits: DONE

- Verifier outage -> INSUFFICIENT, never progress (watchdog.gate fail-closed).
- Progress, unknown and verified-done are distinct outcomes in state
  history — partial work can no longer collapse into `done`.
- Model `done` -> COMPLETE_CANDIDATE; at CLI speed the owner commits it,
  in the endpoint the evidence gate would.
- systemone shim probabilities flagged `probabilities_derived` (they are
  derived from stated confidence, not native distributions).
- Laws as tests: `tests/test_m71.py` — 9/9 green (verifier-down,
  undecodable verdict, false-completion claim, PROVED done, partial
  progress, distinct outcomes, candidate-not-done, commit-on-confirmation,
  rejection-keeps-active).

### M7.2 — the event ledger: DONE (12-13, live on Lappy)

- `ledger.py` — the goal source of truth: append-only SQLite events
  (spec §4 schema), tamper-evident hash chain (content + prev_hash,
  GENESIS sentinel, `recorded_at` excluded), projection fold producing
  BOTH the rich nine-field view (verified_facts, failed_attempts,
  unknown_outcomes, unresolved_conflicts, blocked_reasons,
  completion_proofs, …) and the legacy `state.json` view. `state.json`
  is rebuilt from events and atomically written — never the authority.
- `that_guy.py` — ONE mutation seam (`commit()`): every state change is a
  typed event (GoalCreated, GoalRevised, DecisionProposed,
  VerificationRecorded, TransitionCommitted, HumanInputRequested,
  GoalBlocked, GoalCompleted). Existing state.json migrates once, on
  first touch, with its history and archive carried intact.
- `watchdog.py` — the 12-12 gap closed: the raw backend `done` flag no
  longer ends the loop; the candidate runs the gate and only a PROVED
  done emits GoalCompleted (law 8). `mark()` = verdict event + commit
  event, with the proof event_id carried into the completion.
- endpoint — `GET/POST /v1/control/goal`; while a goal is active every
  chat ask appends DecisionProposed → VerificationRecorded (per
  post_verify, lie=fabricated → REFUTED) → ReceiptRecorded →
  TransitionCommitted(progressed). Ships are never `done` — completion
  is M7.4's acceptance gate. No goal active -> byte-identical behavior.
- Laws as tests: `tests/test_m72.py` — 21 green (replay consistency
  across fresh processes, tamper detected at the exact seq, continuity,
  migration-once, compat-schema exactness, verifier-outage law 1,
  owner-commit law 8, watchdog-gap, atomic write). Suite 30/30.
- Verified live on Lappy (:8186 + rover-01): goal → ask → event chain →
  fresh-process replay identical → tamper-on-copy detected; live chain
  clean.

### M7.3 — action contracts + execution leases: DONE (12-13, live)

- `contracts.py` — the decision becomes a machine-checkable contract
  before dispatch (spec §2): preconditions, intended_effects (HYPOTHESIS —
  never folded into factual state), proof_plan, risk, approval,
  idempotency key (family = goal + normalized action hash; key =
  family:slot). Conservative policy: external > read_only > reversible;
  external requires human approval, and headless EOF fails CLOSED.
- **The execution lease is ledger-derived** (§6): `granted=True` +
  `lease_expected=True` opens it; a receipt/timeout/cancel naming the
  action closes it; timeout puts the family in pending_reconcile until an
  ObservationRecorded(kind=reconcile) clears it. Survives crashes and
  replay — the lease is a fact of history, not process state. Read-only
  candidates may run while the write lease is held (law 7).
- `watchdog.py` — `prod()` is the first evidence adapter: the
  environment's report is RECEIPT evidence, the worker's own words are
  ATTEMPT evidence (typed apart, §3); the fabricated "WORKER TIMEOUT"
  marker string is dead — a timeout is unknown. `dispatch()` = contract →
  authorise → start → prod → receipt|timeout, and a timeout converts the
  nudge into the reconcile step (one gate probe, one observation, never an
  immediate re-prod — law 5).
- Endpoint impact: none by design — chat is read-only reasoning, its
  receipts carry no action_id, and the fold makes action-less receipts
  inert (they can never release a lease they did not own).
- Laws as tests: `tests/test_m73.py` — 24 green (policy, contract
  determinism, lease-vs-crash-replay, in-flight duplicate refusal via a
  blocking worker, timeout→unknown→reconcile→retry, candidate path emits
  no contracts, compat view unpolluted). Suite 54/54.
- Verified live on Lappy: receipt round (contract → authorised → started
  → receipt, action state `received`) and timeout round (`sleep 30` vs a
  3s deadline → ActionTimedOut → reconcile observation → unknown, one
  dispatch only), chains verified on scratch ledgers.

## Slothitudes micro-6gb — the house Strata (12-13, owner canon)

Strata's loader cannot read our files (it demands a standard second GGUF
shard; our qwen4 keeps its experts in the lcpp-q4 fork's **engram**
sidecar). So we built the wrapper ourselves — same ideas, house rails,
every judgment gated by the systemone decision wrapper:

- `micro.py` + `micro_pack.py` — `micro launch|status|stop|check|connect|
  monitor|gate|preset`. Packs reference LOCAL files only (URL refs are
  schema errors — no downloads, owner law); recipes transcribed verbatim
  from the known-good llama-swap entries (`verified_recipe: true`).
- **The card-discipline invariant**: while a micro serve holds the card,
  micro makes ZERO :8180 calls (a d1 call would double-load the card).
  d1 gates run before spawn (recipe provenance for verified packs is a
  FACT, not a judgment; `risk` stays a judgment at floor 0.65);
  deterministic between; judgment findings defer to `pending_grades/`
  and resolve via `micro gate resolve` after stop. The gate's own
  minicpm5 footprint is unloaded pre-spawn.
- Queue law honored: resident >1024 MiB → refuse with free-it
  instructions, never evict; unknown card → refuse, never assume free.
- `audit.jsonl` prev-hash chain, `micro gate replay` tamper check;
  exit codes 0/1/2/3/4 (ok / deterministic / gate-blocked / infra-down /
  state misuse).
- `connect claude-code|hermes|opencode` — env/config adapters; `--check`
  = canary + echo-tool call graded (d1, or `--rules-ok` exact-match).
- Live-verified on Lappy: `micro launch qwen4-35b-a3b` (d1 allow 0.85) →
  serving :8085 → generation answers → Anthropic-shape `/v1/messages`
  200 on the fork → monitor shows VRAM 4505/6144 + engram paged →
  connect --check SHIPPED → stop → gate replay chain OK.
- Gotchas recorded: the fork wants `--lazy-mode on` (flag+value); its
  `/v1/models` reports the model id as the file PATH (no alias support —
  connect resolves at runtime); probe calls run no-think (thinking eats
  token budgets).
