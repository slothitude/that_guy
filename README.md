# That Guy

That Guy is the guy that tells you what to do.

You bring the goal. He decides the single next most important thing, tells you,
and waits. You do it (or you don't), you tell him, and he hands you the next one.
Over and over until the goal is done — or you're blocked and he says so.

## Run it

    python that_guy.py "ship the demo by friday"

He tells you one action. Then:

    python that_guy.py            # next action (run bare to resume, loops interactively)
    python that_guy.py done       # you did it (or: done 3 for an older one)
    python that_guy.py skip       # you didn't
    python that_guy.py add "book the venue"   # feed his queue
    python that_guy.py block "no GPU time"    # you're stuck
    python that_guy.py status     # where things stand

State lives in `state.json` next to the script — he remembers what he told you
between runs. Starting a new goal archives the old one (`--new` forces it).

## The brains

The decision backend is pluggable:

- `llm` — any OpenAI-compatible endpoint. Default: the LAN llama-swap (qwen4).
  Point elsewhere with `THAT_GUY_LLM_URL` / `THAT_GUY_LLM_MODEL` /
  `THAT_GUY_LLM_KEY`.
- `rules` — deterministic priority engine. No network, no excuses.
- `auto` (default) — LLM when it answers, rules when it doesn't.

Drop a `backends/whatever.py` defining `decide(ctx) -> dict` and it shows up:

    python that_guy.py --backend whatever

A decision is just:

    {"action": "...", "why": "...", "done": false, "blocked": false}

That's it. He's small on purpose. The point isn't the tool — it's that somebody
always tells you the next thing, so you never stand there deciding what to decide.
