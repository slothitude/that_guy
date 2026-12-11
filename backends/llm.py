"""llm — That Guy's local-LLM brain. Any OpenAI-compatible /v1 endpoint.

Env:
  THAT_GUY_LLM_URL    base URL (default: http://192.168.0.33:8180/v1  = LAN llama-swap)
  THAT_GUY_LLM_MODEL  model id (default: qwen4)
  THAT_GUY_LLM_KEY    optional bearer token (llama-swap needs none)

Returns strict JSON decisions; raises on any failure so `auto` can fall back.
NOTE: never sends reasoning_effort — the qwen4 chat template rejects "medium".
"""

import json
import os
import urllib.request

SYSTEM = (
    "You are That Guy — the guy that tells the user what to do. "
    "Given the goal and history, decide the SINGLE next most important action. "
    'Answer with ONLY compact JSON, no markdown, no extra text: '
    '{"action": "<one imperative action, <=120 chars>", '
    '"why": "<reason, <=160 chars>", '
    '"done": <true only if the goal is achieved>, '
    '"blocked": <true only if genuinely blocked>}.'
)


def _post(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def decide(ctx: dict) -> dict:
    base = os.environ.get("THAT_GUY_LLM_URL",
                          "http://192.168.0.33:8180/v1").rstrip("/")
    model = os.environ.get("THAT_GUY_LLM_MODEL", "qwen4")
    headers = {}
    if os.environ.get("THAT_GUY_LLM_KEY"):
        headers["Authorization"] = f"Bearer {os.environ['THAT_GUY_LLM_KEY']}"

    lines = [f"GOAL: {ctx['goal']}", f"STATUS: {ctx['status']}",
             f"ACTIONS RESOLVED SO FAR: {ctx['resolved']}"]
    if ctx["queue"]:
        lines.append("USER QUEUE (serve topmost first, mark from_queue): "
                     + " | ".join(ctx["queue"]))
    if ctx["history"]:
        lines.append("RECENT HISTORY:")
        lines += [f"  #{h['n']} [{h['outcome']}] {h['action']}"
                  for h in ctx["history"][-10:]]
    lines.append("Decide the next action.")

    out = _post(base + "/chat/completions", {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": "\n".join(lines)}],
        "temperature": 0.3,
        "max_tokens": 400,
    }, headers, timeout=120)

    text = out["choices"][0]["message"]["content"] or ""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise RuntimeError(f"no JSON in reply: {text[:120]!r}")
    d = json.loads(text[start:end + 1])
    d["from_queue"] = (bool(ctx["queue"]) and d.get("action", "").strip()
                       == ctx["queue"][0].strip())
    return d
