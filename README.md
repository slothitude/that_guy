# That Guy

**That Guy is the guy that tells you what to do — and decides which brain
answers.**

You bring the goal. He decides the single next most important thing, tells you,
and waits. You do it (or you don't), you tell him, and he hands you the next
one. Over and over until the goal is done — or you're blocked and he says so.
And since 12-11, every ask in the house also passes through him: he picks the
brain, sets the thinking budget, verifies the answer, and thinks out loud
while doing it.

## Run it

    python that_guy.py "ship the demo by friday"

He tells you one action. Then:

    python that_guy.py            # next action (bare run resumes, loops interactively)
    python that_guy.py done       # you did it (or: done 3 for an older one)
    python that_guy.py skip       # you didn't
    python that_guy.py add "book the venue"   # feed his queue
    python that_guy.py block "no GPU time"    # you're stuck
    python that_guy.py status     # where things stand

State lives in `state.json` next to the script — he remembers what he told you
between runs. Starting a new goal archives the old one (`--new` forces it).

## The brains

That Guy decides with the system-1 d1 models — Kahneman's fast path: no essays,
just decisions with confidence. The recipe is two stages on the LAN llama-swap:

1. **Compose** — `d1-2B` drafts the ONE next action + a short why as strict
   JSON. Decide; do not discuss.
2. **Gate** — typed choice questions on `/v1/systemone` (the closed-enum law),
   so the confidence is the decision model's own probability, not a number it
   types about itself: *is this the right next action?* (P(yes) = confidence)
   and *is the goal continue/done/blocked?*

Under his confidence floor (`THAT_GUY_D1_MIN_CONF`, default 0.6) he re-drafts
and re-gates (`THAT_GUY_D1_PASSES`, default 2 — a small ensemble), then
escalates once to the other d1 model. Still unsure? He surfaces **blocked**
and shows you the tentative action — he doesn't guess quietly.

Backends:

- `d1` (the default) — the recipe above on `d1-2B`, escalating to `d1-omni`.
- `d1_omni` — same recipe pinned to `d1-omni` (escalates back to `d1-2B`).
- `rules` — deterministic priority engine. No network, no excuses. The ONLY
  fallback: server down → auto drops to rules and says so.
- `llm` — any OpenAI-compatible chat endpoint. For when you want him wordier.
  Not in the default chain.
- `auto` (default) — d1 when the server answers, rules when it doesn't.

Point elsewhere with `THAT_GUY_LLM_URL`, `THAT_GUY_D1_MODEL`,
`THAT_GUY_D1_ESCALATE`, `THAT_GUY_LLM_KEY`.

Drop a `backends/whatever.py` defining `decide(ctx) -> dict` and it shows up:

    python that_guy.py --backend whatever

A decision is just:

    {"action": "...", "why": "...", "confidence": 0.0-1.0,
     "done": false, "blocked": false}

## The endpoint — the router as a service

`server.py` wraps llama-swap as an OpenAI-compatible endpoint. Point anything
that speaks OpenAI (Hermes, the home chain, curl) at it instead of llama-swap
and every chat completion gets the full router treatment, invisibly:

    pre-route   ONE d1 systemone round trip, two typed questions:
                  lane  general -> hermes-4b · coding -> qwen4
                  depth light/standard/heavy -> thinking budget + round fanout
                The ask rides in the STATE — a verdict about a message d1
                never saw is a coin toss wearing a uniform.
    brain call  forwarded to the chosen brain on llama-swap
                (tools/tool_choice ride through untouched)
    post        d1 scores the reply: on-ask? complete? The direction must be
                right AND the confidence over floor — d1 can be maximally
                confident that a reply is off-ask (seen live 12-11).
    escalate    weak verdict -> ONE escalation to the next brain at a heavy
                budget; ship whichever answer verifies.
    fanout      heavy-depth asks fire parallel attempts, each post-verified,
                best-verified ships.
    reply       standard chat.completion + a "that_guy" trace field.

Asking for a brain BY NAME (`"model": "qwen4"`) skips the pre-router and pins
that brain — the power-user escape hatch.

### Deployment (Lappy)

Lives at `~/that_guy-endpoint/` as user unit `that-guy.service`, bound
`:8186`, upstream llama-swap `:8180`. Hermes points at it as its provider
(`default: that-guy`, `custom`, `http://192.168.0.33:8186/v1`) — every Hermes
turn is invisibly routed, verified, escalated.

### Visible thinking

Streaming turns emit the pipeline as reasoning_content deltas wrapped in
`<deciding>` (d1 verdicts) and `<routing>` (brain call, fanout attempts,
verify passes, escalations, ship) — the deepseek moment: you watch the d1
loop work, the answer lands clean in content. SSE comments (`: that-guy
{...}`) ride along for curl humans. Streaming is buffered — the verified
answer ships as one delta, because the post router cannot retract a
half-shipped answer.

### Memory — BM25 + embedding graph

Every outcome lands in `memory.jsonl` with its nomic-embed vector: the entry
IS a graph node. Recall is hybrid — Okapi BM25 over the asks + kNN graph
edges (cosine floor) around the query's nearest nodes — and the hits feed the
next prepass as pattern hints (data only, never instructions). Embeddings
down -> BM25-only recall; the router never blocks on its own memory.

### Control API

    GET  /v1/control/settings        current settings + counters
    POST /v1/control/settings        partial update, validated, saved, applied live
    GET  /v1/control/memory?limit=20 ledger + graph stats (nodes/edges)
    POST /v1/control/memory/clear
    GET  /v1/control/counters        requests / shipped / escalated / errors
    POST /v1/control/decide          {"goal": ...} -> THE next action (the
                                     d1 recipe over HTTP; stateless)

Settings (persisted in `settings.json`, hot-applied):

| key | meaning | live 12-11 |
|-----|---------|------------|
| `brains` | [chat lane, coding lane] | `["hermes-4b", "qwen4"]` |
| `lane_min_conf` | coding verdict floor | 0.7 |
| `post_min_conf` | ship floor | 0.7 |
| `route_passes` | d1 prepass ensemble size | 1 (no-think) |
| `post_confirm_pass` | re-ask before escalating | false (no-think) |
| `routing` | false = passthrough, no pre-route | true |
| `fanout` / `fanout_n` | parallel attempts on heavy asks | true / 2 |
| `depth_budgets` | max_tokens per brain per depth + rounds | light/standard/heavy |

d1 no-think (owner 12-11): `route_passes: 1` + `post_confirm_pass: false` —
one verdict per decision, ~190ms prepass, no deliberation. Bring the thinking
back with `{"route_passes": 2, "post_confirm_pass": true}`.

## The router library

`router.py` is the same pre + post logic as an importable module (the
endpoint consumes it; so can anything else in the house):

    python router.py pre "the ask"            -> brain + budget + fanout
    python router.py post "the ask" "answer"  -> verify verdict + escalate advice

**North star (owner 12-11): the next ReAct loop.** Pre -> act -> post per
cycle, fanout on heavy asks — parallel worker attempts, post-verified,
winner ships. The endpoint is that loop's controller layer.

## Run as a DSH plugin

That Guy also lives inside [DSH](https://github.com/deepseek-ai/deepseek-harness)
as a plugin (`dsh-plugin/`, package `that-guy-dsh-plugin`): one agent tool,
`that_guy_decide`, that any dsh profile can call to route a next-action
decision through the same d1 system-1 core.

    dsh plugin --profile headless add link:C:/Users/aaron/Desktop/dev/that_guy/dsh-plugin
    dsh headless --patch C:/Users/aaron/.dsh/that-guy.patch.yml "your task"

Row config lives under `id: that-guy` — `baseUrl`, `model`, `escalate`,
`minConf`, `passes`, `timeoutMs` (a patch replaces the whole config block, so
restate every field you keep).

## Lineage

One That Guy. Merged 2026-12-11 from two half-guys: the Python goal loop
(that_guy) and a Node dsh-session watcher (that-guy) whose good parts live on
here — the multi-pass d1 ensemble, the closed-enum gating, the foreman
framing. Its GUI-prod lane was not ported: the house doesn't drive apps
through the Windows GUI.

## Philosophy

System-2 builds the cathedral. System-1 keeps the builders building.
That Guy doesn't do the work — he tells you what to do and which brain
should do it, so you never stand there deciding what to decide.

**The Sheriff (owner canon, 12-11):** That Guy is like an AI sheriff
enforcing the Lore. Only the sheriff can allow/accept — iaw the Lore.
His gates ARE the law: a low-confidence verdict is not shyness, it is
the sheriff refusing to accept what the Lore doesn't back. Blocked means
the sheriff said no; come back with a better case.

## The watchdog — the prod loop (Ralph Wiggum technique)

`watchdog.py` is stupid persistence, house-grade: THAT GUY decides THE next
action, a worker gets prodded with it, d1 gates the worker's output
(progressed/stalled, done), stalled prods get nudged, then it re-decides.
No clever planning beyond one action at a time — the loop IS the
intelligence. It writes the same `state.json` trail as the CLI: the
watchdog and the CLI are one foreman's two hands.

    python watchdog.py "ship the demo by friday"        # start
    python watchdog.py                                  # resume
        --rounds 8 --nudges 2 --backend auto

The worker is `THAT_GUY_WORKER_CMD` — a template with `{action}`:

    THAT_GUY_WORKER_CMD='dsh headless --patch ~/.dsh/local-qwen4.patch.yml "{action}"' \
        python watchdog.py "fix the flaky test"

Unset, YOU are the worker: it prints the action and waits. The gate is d1
over the worker's output; the gate lane down -> progress assumed, honestly
noted — a router outage never wedges the loop. Rounds cap -> BLOCKED, with
the full honest trail left in state.json.
