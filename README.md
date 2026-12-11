# That Guy

**That Guy is the guy that tells you what to do.**

You bring the goal. He decides the single next most important thing, tells you,
and waits. You do it (or you don't), you tell him, and he hands you the next one.
Over and over until the goal is done — or you're blocked and he says so.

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
   JSON (`/v1/chat/completions`). Decide; do not discuss.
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
- `llm` — any OpenAI-compatible chat endpoint (default qwen4). For when you
  want him wordier. Not in the default chain.
- `auto` (default) — d1 when the server answers, rules when it doesn't.

Point elsewhere with `THAT_GUY_LLM_URL`, `THAT_GUY_D1_MODEL`,
`THAT_GUY_D1_ESCALATE`, `THAT_GUY_LLM_KEY`.

Drop a `backends/whatever.py` defining `decide(ctx) -> dict` and it shows up:

    python that_guy.py --backend whatever

A decision is just:

    {"action": "...", "why": "...", "confidence": 0.0-1.0,
     "done": false, "blocked": false}

## Run as a DSH plugin

That Guy also lives inside [DSH](https://github.com/deepseek-ai/deepseek-harness)
as a plugin (`dsh-plugin/`, package `that-guy-dsh-plugin`): one agent tool,
`that_guy_decide`, that any dsh profile can call to route a next-action
decision through the same d1 system-1 core (d1-2B primary, d1-omni escalation,
llama-swap `/v1/systemone` typed choices, native-probability confidence,
blocked-on-low-confidence).

    # install into a profile (link: to this repo; the plugin carries its own
    # dependency closure — run `pnpm install` inside dsh-plugin/ after cloning)
    dsh plugin --profile headless add link:C:/Users/aaron/Desktop/dev/that_guy/dsh-plugin

    # apply the wiring overlay (also restates every config field)
    dsh headless --patch C:/Users/aaron/.dsh/that-guy.patch.yml "your task"

Row config lives under `id: that-guy` — `baseUrl`, `model`, `escalate`,
`minConf`, `passes`, `timeoutMs` (a patch replaces the whole config block, so
restate every field you keep). Remove with
`dsh plugin --profile headless remove that-guy-dsh-plugin` (plus drop any
overlay rows you added by hand).

## Lineage

One That Guy. Merged 2026-12-11 from two half-guys: the Python goal loop
(that_guy) and a Node dsh-session watcher (that-guy) whose good parts live on
here — the multi-pass d1 ensemble, the closed-enum gating, the foreman
framing. Its GUI-prod lane (typing into the live dsh window) was not ported:
the house doesn't drive apps through the Windows GUI.

## Philosophy

System-2 builds the cathedral. System-1 keeps the builders building.
That Guy doesn't do the work — he tells you what to do, so you never stand
there deciding what to decide.

## The router (pre + post)

`router.py` is that_guy as a traffic cop for the home brain stack:

- **PRE** — one `/v1/systemone` round trip, two typed questions: lane
  (general/coding) picks the brain (hermes-4b chats, qwen4 codes — owner
  rule 12-11), depth (light/standard/heavy) sets the thinking budget and
  the round fanout. The ask rides in the state — a verdict about a
  message d1 never saw is a coin toss wearing a uniform.
- **POST** — `post_verify` scores a finished reply (on-ask? complete?).
  The direction must be right AND the confidence over floor: d1 can be
  maximally confident that a reply is off-ask (seen live 12-11). Weak
  verdict -> escalate advice (next brain in the chain); `dispatch` hands
  the winner to its sinks.

    python router.py pre "the ask"
    python router.py post "the ask" "the answer"

**North star (owner 12-11): the next ReAct loop.** Pre -> act -> post per
cycle, with fanout on heavy asks — parallel worker attempts, post-verified,
winner ships. The router is that loop's controller layer.
