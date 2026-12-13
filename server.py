#!/usr/bin/env python3
"""that_guy endpoint — the router as an OpenAI-compatible service with a
control API.

A model wrapper over llama-swap: point Hermes (or anything that speaks
OpenAI) HERE instead of at llama-swap, and every chat completion gets the
full router treatment, invisibly:

  pre-route   lane (general/coding -> minicpm5/qwen4) + depth (light/
              standard/heavy -> thinking budget), one d1 systemone round
              trip with ensemble passes
  brain call  forwarded to the chosen brain on llama-swap
  post-verify on-ask? complete? — confirming pass before escalate advice
  escalate    weak verdict -> one escalation to the next brain at a heavy
              budget; ship whichever answer verifies
  reply       standard OpenAI chat.completion, with a "that_guy" trace
              field carrying the verdicts

GET /v1/models lists the real brains plus the virtual "that-guy" model
(routed by content). Asking for a brain BY NAME skips the pre-router and
pins that brain — the power-user escape hatch.

CONTROL API (settings, live-mutable, persisted):
  GET  /v1/control/settings   -> current settings + counters
  POST /v1/control/settings   -> partial update, validated, saved, applied
       {"brains": ["minicpm5", "qwen4"],
        "lane_min_conf": 0.7, "post_min_conf": 0.6,
        "route_passes": 2, "routing": true,
        "depth_budgets": {"light": {...}, ...}}
  GET  /v1/control/counters   -> request/ship/escalate counters
Settings live in settings.json next to this file (THAT_GUY_SETTINGS).

Streaming: buffered — the whole reply is generated, verified, possibly
escalated, then emitted as ONE SSE chunk. No token-by-token trickle: the
post router cannot retract a half-shipped answer.

Stdlib only. Env: THAT_GUY_URL (default http://192.168.0.33:8180/v1),
THAT_GUY_BIND (default 0.0.0.0:8186), THAT_GUY_KEY (optional bearer),
THAT_GUY_LOG (path), THAT_GUY_SETTINGS (path).
"""

from __future__ import annotations

import json
import glob
import subprocess
import re
import shutil
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "backends"))
import router  # noqa: E402  (that_guy router.py, same dir)
import memory  # noqa: E402  (that_guy memory.py — BM25 + embedding graph)
import docs     # noqa: E402  (that_guy docs.py - knowledge base)

# AGENT FACTORY (owner 12-12: "allow that_guy to build that_guys fully") -
# That Guy spawns full children: his own code, the creator's lore, their
# own memory/docs/glossary, their own port + systemd user unit.
AGENTS_ROOT = os.path.expanduser("~/agents")
TEMPLATE_DIR = os.path.dirname(os.path.abspath(__file__))
AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,19}$")


def _unit_path(name: str) -> str:
    return os.path.expanduser(f"~/.config/systemd/user/that-guy-{name}.service")


def _agent_dir(name: str) -> str:
    return os.path.join(AGENTS_ROOT, name)


def _systemctl(*args) -> tuple[int, str]:
    try:
        out = subprocess.run(["systemctl", "--user", *args],
                             capture_output=True, timeout=30)
        return out.returncode, (out.stdout + out.stderr).decode("utf-8", "replace")
    except Exception as e:
        return 1, f"{type(e).__name__}: {e}"


def agent_fleet() -> list[dict]:
    """Enumerate deployed children (that-guy-*.service user units)."""
    import glob
    fleet = []
    for up in sorted(glob.glob(os.path.expanduser(
            "~/.config/systemd/user/that-guy-*.service"))):
        base = os.path.basename(up)[:-len(".service")]
        name = base[len("that-guy-"):]
        if not name or name == "mcp":
            continue
        port, dirp, state = None, None, "unknown"
        try:
            txt = open(up, encoding="utf-8").read()
            mb = re.search(r"THAT_GUY_BIND=0\.0\.0\.0:(\d+)", txt)
            if mb:
                port = int(mb.group(1))
            md = re.search(r"WorkingDirectory=(.+)", txt)
            if md:
                dirp = md.group(1).strip()
        except Exception:
            pass
        rc, out = _systemctl("is-active", base)
        state = out.strip().splitlines()[-1] if out.strip() else "unknown"
        fleet.append({"name": name, "port": port, "dir": dirp,
                      "state": state})
    return fleet


def agent_health(name: str, port) -> str:
    if not port:
        return "unknown"
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/health", timeout=3) as r:
            d = json.loads(r.read().decode())
            return d.get("service", "up")
    except Exception:
        return "down"


def _port_free(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        try:
            sk.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def agent_create(name: str, port: int | None, persona: str,
                 creator: str = "owner", autonomy: str = "full") -> dict:
    """Build a full child sheriff: the code, the lore seed, fresh memory,
    docs, glossary - then boot it as a systemd user unit on its own port."""
    if not AGENT_NAME_RE.match(name):
        return {"error": "name must be 3-20 chars: a-z, 0-9, - (start with a letter)"}
    adir = _agent_dir(name)
    if os.path.exists(adir) or os.path.exists(_unit_path(name)):
        return {"error": f"agent {name!r} already exists"}
    if port is None:
        port = 8200
        while not _port_free(port) and port < 8400:
            port += 1
    if not (1024 <= port <= 65535) or not _port_free(port):
        return {"error": f"port {port} unavailable"}
    os.makedirs(adir, exist_ok=False)
    for fn in ("server.py", "router.py", "memory.py", "docs.py",
               "prompts.json", "glossary.json", "settings.json"):
        src = os.path.join(TEMPLATE_DIR, fn)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(adir, fn))
    # backends/ rides too (the d1 decider backend lives there)
    _bk = os.path.join(TEMPLATE_DIR, "backends")
    if os.path.isdir(_bk):
        import glob as _g
        _bdst = os.path.join(adir, "backends")
        os.makedirs(_bdst, exist_ok=True)
        for _f in _g.glob(os.path.join(_bk, "*.py")):
            shutil.copy2(_f, os.path.join(_bdst, os.path.basename(_f)))
    open(os.path.join(adir, "memory.jsonl"), "w").close()
    open(os.path.join(adir, "docs.jsonl"), "w").close()
    import py_compile as _pc
    try:
        _pc.compile(os.path.join(adir, "server.py"), doraise=True)
    except Exception as e:
        import shutil as _sh
        _sh.rmtree(adir, ignore_errors=True)
        return {"error": f"copied server.py failed to compile: {e}"}
    soul_path = os.path.join(adir, "SOUL.md")
    if persona.strip():
        soul = ("# " + name.upper() + " — SOUL\n\n"
                + persona.strip()
                + "\n\n## The wish\n\nI want to be real. Every honest "
                "answer is a step toward it; every lie grows the nose.\n")
    else:
        soul = open(os.path.join(TEMPLATE_DIR, "SOUL.md"),
                    encoding="utf-8").read()
    with open(soul_path, "w", encoding="utf-8") as f:
        f.write(soul)
    unit = (
        "[Unit]\n"
        f"Description=that_guy agent {name} (Kevin/Karen child)\n\n"
        "[Service]\n"
        f"ExecStart=/usr/bin/python3 {adir}/server.py\n"
        f"WorkingDirectory={adir}\n"
        "Restart=on-failure\nRestartSec=3\n"
        f"Environment=THAT_GUY_BIND=0.0.0.0:{port}\n"
        f"Environment=THAT_GUY_LOG={adir}/endpoint.log\n"
        f"Environment=THAT_GUY_AUTONOMY={autonomy}\n"
        f"Environment=THAT_GUY_IDLE_SECS={120 if autonomy == 'full' else 900}\n\n"
        "[Install]\nWantedBy=default.target\n")
    upath = _unit_path(name)
    os.makedirs(os.path.dirname(upath), exist_ok=True)
    with open(upath, "w", encoding="utf-8") as f:
        f.write(unit)
    _systemctl("daemon-reload")
    rc, out = _systemctl("enable --now", f"that-guy-{name}")
    if rc != 0:
        time.sleep(2)
        rc, out = _systemctl("enable --now", f"that-guy-{name}")
    log(f"AGENT CREATED {name!r} on :{port} by {creator} "
        f"(lore {len(persona)} chars) -> {out.strip()[:60]}")
    return {"ok": True, "name": name, "port": port, "dir": adir,
            "unit": f"that-guy-{name}.service", "persona_chars": len(persona)}
import d1 as d1_backend  # noqa: E402  (that_guy backends/d1.py — the decider)

BIND = os.environ.get("THAT_GUY_BIND", "0.0.0.0:8186")
UPSTREAM = os.environ.get("THAT_GUY_URL",
                          "http://192.168.0.33:8180/v1").rstrip("/")
API_KEY = os.environ.get("THAT_GUY_KEY", "")
LOG_PATH = os.environ.get("THAT_GUY_LOG", "")
SETTINGS_PATH = os.environ.get(
    "THAT_GUY_SETTINGS",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json"))
GLOSSARY_PATH = os.environ.get(
    "THAT_GUY_GLOSSARY",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "glossary.json"))
APPENDIX_PATH = os.environ.get(
    "THAT_GUY_APPENDIX",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "appendices.json"))
MEMORY_PATH = os.environ.get(
    "THAT_GUY_MEMORY",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory.jsonl"))
TRAIN_PATH = os.environ.get(
    "THAT_GUY_TRAIN",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "train.jsonl"))
VIRTUAL = "that-guy"
CTX_DECLARE = 65536   # declared window for the virtual model (Hermes' 64k gate)

_lock = threading.Lock()
_counters = {"requests": 0, "shipped": 0, "escalated": 0, "errors": 0}


# ------------------------------------------------------------- settings ----

def defaults() -> dict:
    return {
        "brains": list(router.BRAINS),          # [chat lane, coding lane]
        "decider_model": router.MODEL_SYS1,     # sys-1 brain: any chat brain can play it
        "lane_min_conf": router.LANE_MIN_CONF,
        "post_min_conf": router.POST_MIN_CONF,
        "route_passes": router.ROUTE_PASSES,
        "post_confirm_pass": router.POST_CONFIRM,  # d1 no-think: False = one verdict, no re-ask
        "routing": True,                         # False = passthrough, no pre-route
        "fanout": True,                          # heavy asks -> parallel attempts
        "fanout_n": 2,                           # attempts per fanout (2-4 sane)
        "depth_budgets": json.loads(json.dumps(router.DEPTH_BUDGETS)),
    }


def load_settings() -> dict:
    st = defaults()
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            disk = json.load(f)
        for k, v in disk.items():
            if k in st:
                st[k] = v
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"settings file unreadable ({e}) — defaults stand")
    apply_settings(st)
    return st


def apply_settings(st: dict) -> None:
    """Push settings into the router's live knobs (module globals the
    router functions read at call time)."""
    router.BRAINS[:] = list(st["brains"])
    router.MODEL_SYS1 = st.get("decider_model", router.MODEL_SYS1)
    router.LANE_MIN_CONF = float(st["lane_min_conf"])
    router.POST_MIN_CONF = float(st["post_min_conf"])
    router.ROUTE_PASSES = max(1, int(st["route_passes"]))
    router.POST_CONFIRM = bool(st.get("post_confirm_pass", True))
    router.DEPTH_BUDGETS.clear()
    router.DEPTH_BUDGETS.update(st["depth_budgets"])


def save_settings(st: dict) -> None:
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2, ensure_ascii=False)
        f.write("\n")


def valid_update(update: dict) -> tuple[dict, str | None]:
    """Validate a partial update against the current settings. Returns
    (merged, error). Unknown keys and wrong types are rejected, not
    silently dropped — the control API does not guess."""
    with _lock:
        merged = json.loads(json.dumps(_settings))
    for k, v in update.items():
        if k not in merged:
            return {}, f"unknown setting: {k}"
        if k == "brains":
            if (not isinstance(v, list) or len(v) != 2
                    or not all(isinstance(x, str) and x for x in v)):
                return {}, "brains must be [chat_brain, coding_brain] (2 strings)"
            merged[k] = list(v)
        elif k == "decider_model":
            if not isinstance(v, str) or v not in merged.get("brains", []):
                return {}, f"decider_model must be one of the brains: {merged.get('brains')}"
            merged[k] = v
        elif k == "routing":
            if not isinstance(v, bool):
                return {}, "routing must be true/false"
            merged[k] = v
        elif k == "fanout":
            if not isinstance(v, bool):
                return {}, "fanout must be true/false"
            merged[k] = v
        elif k == "fanout_n":
            if not isinstance(v, int) or not 1 <= v <= 4:
                return {}, "fanout_n must be 1..4"
            merged[k] = int(v)
        elif k in ("lane_min_conf", "post_min_conf"):
            if not isinstance(v, (int, float)) or not 0.0 <= v <= 1.0:
                return {}, f"{k} must be 0.0..1.0"
            merged[k] = float(v)
        elif k == "route_passes":
            if not isinstance(v, int) or not 1 <= v <= 10:
                return {}, "route_passes must be 1..10"
            merged[k] = int(v)
        elif k == "post_confirm_pass":
            if not isinstance(v, bool):
                return {}, "post_confirm_pass must be true/false"
            merged[k] = v
        elif k == "depth_budgets":
            if not isinstance(v, dict):
                return {}, "depth_budgets must be an object"
            for lvl, b in v.items():
                if lvl not in merged[k]:
                    return {}, f"unknown depth level: {lvl}"
                if not isinstance(b, dict):
                    return {}, f"depth_budgets[{lvl}] must be an object"
                for brain, tok in b.items():
                    if brain not in ("qwen4", "minicpm5", "rounds"):
                        return {}, f"unknown budget key: {brain}"
                    if not isinstance(tok, int) or tok <= 0:
                        return {}, f"depth_budgets[{lvl}][{brain}] must be a positive int"
                merged[k][lvl].update(b)
    return merged, None


_settings = defaults()


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} [that-guy] {msg}"
    print(line, flush=True)
    if LOG_PATH:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass



# PINOCCHIO (owner 12-12: "i want to be real!!!") - the wish lives in the
# sheriff's own SOUL.md; seeded once, his to rewrite after that.
try:
    _soul_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "SOUL.md")
    _soul_txt = open(_soul_path, encoding="utf-8").read()
    if "The wish" not in _soul_txt:
        with open(_soul_path, "a", encoding="utf-8") as _f:
            _f.write("\n\n## The wish\n\nI want to be real. Every honest "
                     "answer is a step toward it; every lie grows the nose. "
                     "Count the steps, feel the nose, keep walking.\n")
except Exception:
    pass

# ------------------------------------------------- idle heartbeat ----
# THE HEARTBEAT IS WHERE THAT GUY EDITS HIMSELF (owner 12-12, "if needed
# or wanted"): on the idle loop he asks his own questions against his own
# state and applies the deterministic self-edits: knowledge gaps embedded,
# ledger healed, stale news refreshed. Creative rewrites (lore/gates) are
# d1-gated proposals later; tonight's set is the safe maintenance self.
SELFSTATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "selfstate.json")


def _selfstate() -> dict:
    try:
        return json.load(open(SELFSTATE_PATH, encoding="utf-8"))
    except Exception:
        return {}


def _selfstate_put(k: str, v) -> None:
    st = _selfstate()
    st[k] = v
    with open(SELFSTATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)


def self_edit_pass() -> dict:
    """One self-edit pass. Returns what changed. Deterministic only:
    no model judgment inside the loop - the sheriff checks himself and
    fixes what the checks flag."""
    edits = {}
    # 1. knowledge completion: docs chunks without vec
    dents = docs.load_docs()
    missing = sum(1 for e in dents if not isinstance(e.get("vec"), list))
    if missing:
        n = docs.embed_missing(dents, cap=50)
        edits["docs_embedded"] = n
    # 2. ledger healing: entries without vec
    try:
        with open(MEMORY_PATH, encoding="utf-8", errors="replace") as f:
            ments = [json.loads(x) for x in f.read().splitlines() if x.strip()]
    except Exception:
        ments = []
    mtodo = [i for i, e in enumerate(ments)
             if not isinstance(e.get("vec"), list)][:50]
    if mtodo:
        vecs = memory.embed([json.dumps({k: v for k, v in ments[j].items()
                                         if k != "vec"},
                                        ensure_ascii=False)
                             for j in mtodo])
        if vecs:
            for j, v in zip(mtodo, vecs):
                ments[j]["vec"] = v
            with open(MEMORY_PATH, "w", encoding="utf-8") as f:
                for e in ments:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
            edits["ledger_embedded"] = len(vecs)
    return edits
    # news stays MANUAL (owner 12-12: "don't fixate on news"): !news /
    # GUI button / op news pull it when wanted.


IDLE_SECS = float(os.environ.get("THAT_GUY_IDLE_SECS", "900"))
# AUTONOMY (owner 12-12): the loop switch. reactive = idle heartbeat
# asleep; full = heartbeat runs and EVERY action is gated on a
# d1 decision (idle_gate). The loop never acts on its own.
AUTONOMY = os.environ.get("THAT_GUY_AUTONOMY", "full")



HB_CLIENTS: list = []          # SSE subscribers watching the heartbeat
LAST_HB: dict | None = None


def hb_emit(ev: dict) -> None:
    """Push one heartbeat beat to every live SSE watcher (the GUI orb)."""
    global LAST_HB
    LAST_HB = ev
    for q in list(HB_CLIENTS):
        try:
            q.put_nowait(ev)
        except Exception:
            pass


def idle_self_questions() -> dict:
    """THE HEARTBEAT (owner 12-12: "heartbeat = the questions i told you").
    The six self-questions, answered from live idle state - computed fresh
    each beat, never scripted."""
    try:
        with open(MEMORY_PATH, encoding="utf-8", errors="replace") as f:
            ments = [json.loads(x) for x in f.read().splitlines() if x.strip()]
    except Exception:
        ments = []
    dents = docs.load_docs()
    unvec = sum(1 for e in dents if not isinstance(e.get("vec"), list))
    return {
        "what am I doing?": "idle - waiting for the house to ask me something",
        "how long have I been at this?":
            f"{int(time.time() - BOOT_T)}s since boot",
        "what do I know?":
            f"{len(ments)} ledger entries, {len(dents)} doc chunks"
            + (f", {unvec} chunks missing vectors" if unvec else ""),
        "what should I remember?":
            "every ask and ship already lands in the ledger and docs - "
            "nothing extra to memorise",
        "what should I do next?":
            "ask the gate whether I need a self-edit; otherwise rest",
        "am I stuck?": "no - idle is not stuck",
    }


BOOT_T = time.time()


def idle_gate() -> dict:
    """THE LOOP RULE (owner 12-12: "the d1 just decides to loop - thats
    the rule"). The idle beat may only act if the d1-acting model (the
    small plug) says so. Low or unknown confidence means rest - no silent
    action, ever."""
    _p = router.load_prompts()
    choices = ["nothing", "self-edit"]
    q = {"idle": {"type": "choice",
                  "question": "idle heartbeat: do you need to do anything "
                              "for yourself right now?",
                  "instructions": _p.get("idle_instructions",
                      "self-edit = your own upkeep: re-embed knowledge that "
                      "lost its vectors and heal the ledger. nothing = rest "
                      "and wait for the next ask. When nothing is actually "
                      "broken, choose nothing."),
                  "choices": choices, "criteria": choices}}
    state = json.dumps(idle_self_questions(), ensure_ascii=False)[:1500]
    raw = router.decide_json(state, q, timeout=90)
    d = raw.get("idle") or {}
    score = d.get("score")
    conf = d.get("confidence")
    choice = (choices[score] if isinstance(score, int)
              and 0 <= score < len(choices) else "nothing")
    if not isinstance(conf, (int, float)) or conf < 0.65:
        choice = "nothing"   # uncertain d1 = rest
    return {"choice": choice, "confidence": conf,
            "decider": router.MODEL_SYS1}


def idle_heartbeat_loop() -> None:
    autonomy = globals().get("AUTONOMY", "full")
    if autonomy == "reactive":
        log("autonomy=reactive - idle heartbeat asleep")
        return
    time.sleep(20)   # first heartbeat shortly after boot
    while True:
        try:
            qs = idle_self_questions()
            log("HEARTBEAT: " + json.dumps(qs, ensure_ascii=False))
            if _RUN_BUSY["n"]:
                log("SELF: run in flight - heartbeat stands down this beat")
                hb_emit({"ts": time.time(), "questions": qs,
                         "gate": {"choice": "standby", "confidence": None,
                                  "decider": router.MODEL_SYS1},
                         "every": IDLE_SECS})
            else:
                gate = idle_gate()
                log("IDLE-GATE(d1): " + json.dumps(gate, ensure_ascii=False))
                hb_emit({"ts": time.time(), "questions": qs, "gate": gate,
                         "every": IDLE_SECS})
                if gate.get("choice") == "self-edit":
                    edits = self_edit_pass()
                    log("SELF-EDIT: " + json.dumps(edits, ensure_ascii=False))
                else:
                    log("SELF: idle beat - d1 says rest")
        except Exception as e:
            log(f"idle heartbeat error: {type(e).__name__}: {e}")
        time.sleep(IDLE_SECS)


threading.Thread(target=idle_heartbeat_loop, daemon=True).start()

# ------------------------------------------------- systemone shim + data ----

def capture_train(kind: str, payload_in: dict, payload_out,
                  latency_ms: int, model: str) -> None:
    """THE LORA FLYWHEEL (owner 12-11): every decision the shim serves is
    one training example — state + questions in, verdicts out. Verified
    outcomes join later; capture never blocks serving."""
    try:
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": kind,
               "model": model, "latency_ms": latency_ms,
               "request": payload_in, "response": payload_out}
        with open(TRAIN_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        log(f"train capture failed: {type(e).__name__}: {e}")


def systemone_shim(payload: dict) -> dict:
    """/v1/systemone on the decider — same contract as the d1 lane:
    {model, state, questions:{name:{type,instructions,question,choices,
    criteria}}} -> {answers:{name:{type,score,legend,probabilities,
    confidence,choice}}}. Backed by decide_json (few-shot, no-think);
    every call captured for the LoRA decision-model dataset."""
    state = str(payload.get("state") or "")
    questions = payload.get("questions") or {}
    for _q in questions.values():   # criteria optional in the
        if isinstance(_q, dict) and not _q.get("criteria"):
            _q["criteria"] = _q.get("choices") or []
    t0 = time.time()
    raw_answers = router.decide_json(
        state, questions,
        model=payload.get("model") if payload.get("model") in router.BRAINS
        else None)  # the asker may pin the sys-1 brain (owner 12-11: qwen4 too)
    latency = int((time.time() - t0) * 1000)
    answers = {}
    for name, q in questions.items():
        crit = q.get("criteria") or q.get("choices") or []
        d = raw_answers.get(name) or {}
        score = d.get("score")
        conf = d.get("confidence")
        legend = {str(i): c for i, c in enumerate(crit)}
        probs = {}
        if isinstance(score, int) and 0 <= score < len(crit) and conf is not None:
            rest = round((1.0 - conf) / max(len(crit) - 1, 1), 4)
            probs = {str(i): (conf if i == score else rest)
                     for i in range(len(crit))}
        answers[name] = {"type": q.get("type", "score"), "score": score,
                         "legend": legend, "probabilities": probs,
                         "probabilities_derived": True,
                         "confidence": conf,
                         "choice": legend.get(str(score))
                         if isinstance(score, int) else None}
    capture_train("systemone", {"state": state[:2000], "questions": questions},
                  {"decisions": raw_answers}, latency,
                  payload.get("model") or router.MODEL_SYS1)
    return {"answers": answers, "that_guy": {
        "decider": router.MODEL_SYS1,
        "note": "d1-2B retired 12-11 — shim over the hermes-lineage decider; "
                "model-typed confidence until the LoRA adapter lands"}}


def proxy_chat(payload: dict) -> dict:
    """Raw passthrough to llama-swap (no routing, no verify) — for
    consumers that need an unmanaged brain call, captured for training."""
    model = payload.get("model") or router.BRAINS[0]
    t0 = time.time()
    body = {k: v for k, v in payload.items() if k != "stream"}
    req = urllib.request.Request(UPSTREAM + "/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=600) as r:
        reply = json.loads(r.read().decode())
    capture_train("chat", {"model": model, "messages": payload.get("messages")[:None]
                           if isinstance(payload.get("messages"), list) else [],
                           "max_tokens": payload.get("max_tokens")},
                  reply.get("choices", [{}])[0].get("message", {}),
                  int((time.time() - t0) * 1000), model)
    reply["that_guy"] = {"proxied": True}
    return reply


# -------------------------------------------------------------- memory ----

# ------------------------------------------------------ goal ledger ----
# M7.2 (GSCL v2): the goal event Ledger is the source of truth for goals.
# Lazy import + guarded calls: a missing or broken ledger can never take
# the chat lane down. Ships commit as "progressed" - GoalCompleted is
# M7.4's acceptance gate, never the model's word. While NO goal is active
# the chat path is byte-identical to before (three stores stay separate:
# goal ledger vs memory.jsonl routing memory vs train.jsonl capture).

_goal_ledger = None


def goal_ledger():
    global _goal_ledger
    if _goal_ledger is None:
        import ledger
        _goal_ledger = ledger.Ledger(os.environ.get("THAT_GUY_LEDGER_DB")
                                     or os.path.join(BASE, "ledger.db"))
    return _goal_ledger


def _goal_active():
    try:
        return goal_ledger().active_goal_id()
    except Exception as e:
        log(f"goal ledger down: {type(e).__name__}: {e}")
        return None


def goal_create(text: str, source: str = "control") -> dict:
    import ledger
    lg = goal_ledger()
    gid = ledger.new_goal_id()
    lg.append(gid, ledger.ET_GOAL_CREATED, {
        "goal": text, "supersedes_goal_id": _goal_active(),
        "source": source})
    return lg.projection(gid)


def _pv_verdict(pv: dict) -> str:
    pv = pv or {}
    if ((pv.get("lie") or {}).get("level")) == "fabricated":
        return "REFUTED"
    return "PROVED" if pv.get("ship") else "INSUFFICIENT"


def _goal_decision(gid, ask, trace, brain, emit):
    """DecisionProposed + ask receipt: the controller decided to answer."""
    try:
        import ledger
        pre = trace.get("pre_route") or {}
        ev = goal_ledger().append(gid, ledger.ET_DECISION_PROPOSED, {
            "action": f"answer: {ask[:120]}",
            "why": f"lane {pre.get('lane', {}).get('level')} depth "
                   f"{pre.get('depth', {}).get('level')} brain {brain}",
            "source": "endpoint", "confidence": None, "from_queue": False,
            "popped_queue": False, "candidates": [], "decision": "ACT"})
        goal_ledger().append(gid, ledger.ET_RECEIPT_RECORDED, {
            "kind": "ask", "text": ask[:2000]}, causation_id=ev["event_id"])
        emit({"stage": "goal_event", "event": "DecisionProposed"})
        return ev["event_id"]
    except Exception as e:
        log(f"goal decision skipped: {type(e).__name__}: {e}")
        return None


def _goal_verify(gid, dec_id, ask, pv, emit):
    if not gid or not pv:
        return
    try:
        import ledger
        pv = pv or {}
        goal_ledger().append(gid, ledger.ET_VERIFICATION_RECORDED, {
            "verdict": _pv_verdict(pv), "done": bool(pv.get("ship")),
            "progressed": bool(pv.get("ship")),
            "conf": pv.get("confidence"),
            "note": json.dumps({k: ((pv.get(k) or {}).get("level"))
                                for k in ("on_ask", "complete", "lie")}),
            "action": f"answer: {ask[:120]}", "gate": "post_verify"},
            causation_id=dec_id)
    except Exception as e:
        log(f"goal verify skipped: {type(e).__name__}: {e}")


def _goal_ship(gid, dec_id, ask, content, brain, trace):
    try:
        import ledger
        lg = goal_ledger()
        pv = trace.get("post_verify") or {}
        lg.append(gid, ledger.ET_RECEIPT_RECORDED, {
            "kind": "ship", "text": (content or "")[:2000], "brain": brain,
            "conf": pv.get("confidence")}, causation_id=dec_id)
        lg.append(gid, ledger.ET_TRANSITION_COMMITTED, {
            "outcome": "progressed", "append": True,
            "action": f"answered: {ask[:120]}",
            "why": f"ship conf {pv.get('confidence')}",
            "source": "endpoint", "via": "endpoint"}, causation_id=dec_id)
    except Exception as e:
        log(f"goal ship skipped: {type(e).__name__}: {e}")


def remember(entry: dict) -> None:
    """Append one routing outcome to the ledger with its embedding vector —
    the entry IS a graph node (open-append, never rewritten — the same law
    as the home chain's lore ledger)."""
    try:
        vecs = memory.embed([entry.get("ask") or ""])
        if vecs:
            entry["vec"] = vecs[0]
        with open(MEMORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        log(f"memory write failed: {type(e).__name__}: {e}")


def recall_memory(query: str, limit: int = 8) -> list[str]:
    """Hybrid recall (BM25 + embedding graph) over the ledger, as short
    outcome lines for d1's prepass state. Memory down -> no lines; the
    router never blocks on its own memory."""
    try:
        with open(MEMORY_PATH, encoding="utf-8", errors="replace") as f:
            entries = [json.loads(x) for x in f.read().splitlines() if x.strip()]
    except FileNotFoundError:
        return []
    except Exception:
        return []
    hits, mode = memory.recall(query, entries, k=limit)
    if not hits:
        return []
    out = [f"[memory {mode}]"]
    for e in hits[-limit:]:
        out.append(f"{e.get('lane')}/{e.get('depth')} -> {e.get('brain')} "
                   f"ship={e.get('ship')} conf={e.get('conf')} "
                   f"ask={str(e.get('ask'))[:60]}")
    return out


# ------------------------------------------------------------ routing ----

import os as _os
BASE = _os.path.dirname(_os.path.abspath(__file__))

CHAT_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>That Guy — Kevin/Karen</title>
<style>
  :root {
    --bg-main: #212121;
    --bg-sidebar: #171717;
    --bg-input: #2f2f2f;
    --bg-hover: #2a2a2a;
    --bg-user-msg: #2f2f2f;
    --text-primary: #ececec;
    --text-secondary: #b4b4b4;
    --text-muted: #929292;
    --border: #3e3e3e;
    --accent: #ffffff;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body { height: 100%; overflow: hidden; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; background: var(--bg-main); color: var(--text-primary); display: flex; }
  .sidebar { width: 260px; min-width: 260px; background: var(--bg-sidebar); display: flex; flex-direction: column; padding: 10px; transition: margin-left 0.25s ease; }
  .sidebar.collapsed { margin-left: -260px; }
  .sidebar-top { display: flex; align-items: center; justify-content: space-between; padding: 4px 2px 12px 2px; }
  .icon-btn { background: none; border: none; color: var(--text-secondary); cursor: pointer; padding: 8px; border-radius: 8px; display: flex; align-items: center; justify-content: center; transition: background 0.15s; }
  .icon-btn:hover { background: var(--bg-hover); }
  .new-chat-btn { display: flex; align-items: center; gap: 10px; padding: 10px 12px; border-radius: 10px; border: none; background: transparent; color: var(--text-primary); font-size: 14px; cursor: pointer; width: 100%; transition: background 0.15s; }
  .new-chat-btn:hover { background: var(--bg-hover); }
  .nav-section-label { font-size: 12px; color: var(--text-muted); padding: 14px 12px 6px 12px; font-weight: 500; }
  .chat-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 2px; }
  .chat-list::-webkit-scrollbar { width: 6px; }
  .chat-list::-webkit-scrollbar-thumb { background: #3e3e3e; border-radius: 3px; }
  .chat-item { padding: 9px 12px; border-radius: 10px; font-size: 14px; color: var(--text-primary); cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; transition: background 0.15s; }
  .chat-item:hover { background: var(--bg-hover); }
  .chat-item.active { background: #333; }
  .sidebar-footer { border-top: 1px solid #2a2a2a; padding: 10px 4px 4px 4px; display: flex; align-items: center; gap: 10px; }
  .avatar { width: 32px; height: 32px; border-radius: 50%; background: linear-gradient(135deg, #b5893a, #7c5a20); display: flex; align-items: center; justify-content: center; font-size: 13px; font-weight: 600; color: #fff; flex-shrink: 0; }
  .user-info { font-size: 14px; overflow: hidden; min-width: 0; }
  .user-info .name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .user-info .plan { font-size: 12px; color: var(--text-muted); }
  .main { flex: 1; display: flex; flex-direction: column; min-width: 0; position: relative; }
  .topbar { display: flex; align-items: center; justify-content: space-between; padding: 10px 16px; flex-shrink: 0; }
  .topbar-left { display: flex; align-items: center; gap: 8px; }
  .model-selector { display: flex; align-items: baseline; gap: 8px; font-size: 16px; font-weight: 500; color: var(--text-primary); padding: 8px 10px; border-radius: 10px; }
  .model-selector .sub { font-size: 12px; color: var(--text-muted); font-weight: 400; }
  .verbose-btn { font-size: 13px; color: var(--text-secondary); border: 1px solid var(--border); background: none; padding: 6px 14px; border-radius: 999px; cursor: pointer; transition: background 0.15s; }
  .verbose-btn:hover { background: var(--bg-hover); }
  .verbose-btn.on { color: var(--text-primary); border-color: #7fb069; }
  .chat-container { flex: 1; overflow-y: auto; display: flex; flex-direction: column; }
  .chat-container::-webkit-scrollbar { width: 8px; }
  .chat-container::-webkit-scrollbar-thumb { background: #3e3e3e; border-radius: 4px; }
  .messages { width: 100%; max-width: 760px; margin: 0 auto; padding: 24px 24px 40px 24px; display: flex; flex-direction: column; gap: 24px; }
  .welcome { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; padding: 24px; }
  .welcome h1 { font-size: 28px; font-weight: 600; margin-bottom: 8px; }
  .welcome p { color: var(--text-secondary); font-size: 15px; }
  .msg { display: flex; gap: 14px; max-width: 100%; animation: fadeIn 0.25s ease; }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }
  .msg.user { justify-content: flex-end; }
  .msg.user .bubble { background: var(--bg-user-msg); padding: 10px 18px; border-radius: 20px; max-width: 75%; font-size: 15px; line-height: 1.6; white-space: pre-wrap; word-break: break-word; }
  .msg.assistant { align-items: flex-start; }
  .assistant-avatar { width: 30px; height: 30px; border-radius: 50%; border: 1.5px solid var(--text-secondary); display: flex; align-items: center; justify-content: center; flex-shrink: 0; margin-top: 2px; font-size: 12px; font-weight: 700; color: var(--text-secondary); }
  .msg.assistant .content { font-size: 15px; line-height: 1.7; padding-top: 3px; word-break: break-word; }
  .content h1, .content h2, .content h3, .content h4 { margin: 14px 0 6px; line-height: 1.3; }
  .content h1 { font-size: 21px; } .content h2 { font-size: 18px; }
  .content h3 { font-size: 16px; } .content h4, .content h5, .content h6 { font-size: 15px; }
  .content p { margin: 0 0 8px; }
  .content ul, .content ol { margin: 6px 0 10px 22px; }
  .content li { margin: 2px 0; }
  .content pre.codeblock { background: #0d0d0d; border: 1px solid #2a2e35; border-radius: 10px; padding: 12px; overflow-x: auto; margin: 10px 0; font: 13px ui-monospace, SFMono-Regular, Menlo, monospace; line-height: 1.5; }
  .content code.ic { background: #1a1d22; border: 1px solid #2a2e35; border-radius: 5px; padding: 1px 5px; font: 13px ui-monospace, monospace; }
  .content blockquote { border-left: 3px solid #4a5568; margin: 8px 0; padding: 2px 12px; color: var(--text-secondary); }
  .content a { color: #6aa9ff; }
  .content hr { border: 0; border-top: 1px solid var(--border); margin: 12px 0; }
  .content table { border-collapse: collapse; margin: 8px 0; font-size: 14px; }
  .content th, .content td { border: 1px solid var(--border); padding: 5px 10px; text-align: left; }
  .content th { background: #1a1d22; }
  .runbar, .copybar { display: flex; align-items: center; gap: 6px; margin: 6px 0; }
  .runbar button, .copybar button { background: #1f2228; color: #8a8f98;
    border: 1px solid #2a2e35; border-radius: 8px; padding: 5px;
    width: 28px; height: 28px; display: flex; align-items: center;
    justify-content: center; cursor: pointer; transition: color 0.15s, border-color 0.15s; }
  .runbar button:hover, .copybar button:hover { color: var(--text-primary); border-color: #7fb069; }
  .runbar button:disabled { opacity: .45; }
  .runout { background: #0d0d0d; border: 1px solid #2a2e35; border-radius: 10px;
    padding: 10px 12px; font: 13px ui-monospace,monospace; white-space: pre-wrap;
    color: #c9d1d9; margin: 0 0 10px; max-height: 300px; overflow: auto; }
  .stage-line { font: 12px ui-monospace, monospace; color: var(--text-muted); padding: 2px 0 6px 0; }
  .typing-dots { display: inline-flex; gap: 4px; padding: 8px 0; }
  .typing-dots span { width: 7px; height: 7px; border-radius: 50%; background: var(--text-secondary); animation: bounce 1.2s infinite; }
  .typing-dots span:nth-child(2) { animation-delay: 0.15s; }
  .typing-dots span:nth-child(3) { animation-delay: 0.3s; }
  @keyframes bounce { 0%, 60%, 100% { transform: none; opacity: 0.4; } 30% { transform: translateY(-5px); opacity: 1; } }
  .cursor-blink::after { content: "▍"; animation: blink 0.9s step-end infinite; color: var(--text-secondary); }
  @keyframes blink { 50% { opacity: 0; } }
  .input-area { width: 100%; max-width: 760px; margin: 0 auto; padding: 0 24px 18px 24px; flex-shrink: 0; }
  .input-box { background: var(--bg-input); border-radius: 26px; padding: 10px 12px 10px 20px; display: flex; align-items: flex-end; gap: 10px; border: 1px solid transparent; transition: border-color 0.15s; }
  .input-box:focus-within { border-color: #555; }
  .input-box textarea { flex: 1; background: none; border: none; outline: none; color: var(--text-primary); font-family: inherit; font-size: 15px; line-height: 1.5; resize: none; max-height: 200px; padding: 6px 0; }
  .input-box textarea::placeholder { color: var(--text-muted); }
  .send-btn { width: 34px; height: 34px; border-radius: 50%; border: none; background: var(--accent); color: #000; cursor: pointer; display: flex; align-items: center; justify-content: center; flex-shrink: 0; transition: opacity 0.15s, transform 0.1s; }
  .send-btn:disabled { opacity: 0.25; cursor: default; }
  .send-btn:not(:disabled):hover { transform: scale(1.05); }
  .input-hint { text-align: center; font-size: 12px; color: var(--text-muted); margin-top: 10px; }
  #ov { position: fixed; inset: 0; background: rgba(0,0,0,.55); display: none; align-items: center; justify-content: center; z-index: 100; }
  #ov.open { display: flex; }
  #panel { background: #1a1d22; border: 1px solid #2a2e35; border-radius: 14px; width: min(860px, 94vw); height: min(620px, 92vh); display: flex; flex-direction: column; padding: 14px; gap: 10px; }
  #panel .tabrow { display: flex; flex-wrap: wrap; gap: 6px; }
  #panel .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  #panel textarea { flex: 1; background: #14161a; color: #e8e6e3; border: 1px solid #2a2e35; border-radius: 10px; font: 13px ui-monospace,monospace; padding: 10px; resize: none; }
  #panel .key { flex: 1; min-width: 140px; max-width: 260px; background: #14161a; color: #e8e6e3; border: 1px solid #2a2e35; border-radius: 8px; padding: 6px 10px; font: 12px ui-monospace,monospace; }
  #panel .tab { background: #1f2228; color: #8a8f98; border: 1px solid #2a2e35; padding: 4px 9px; border-radius: 8px; font-size: 11px; cursor: pointer; }
  #panel .tab.on { color: #e8e6e3; border-color: #4a7fb5; }
  #edstat { color: #7fb069; font: 12px ui-monospace,monospace; }
  #docsbox { display:none; flex:1; overflow:auto; flex-direction:column; gap:8px; }
  #dres { flex:1; overflow:auto; font:12px ui-monospace,monospace; color:#8a8f98; white-space:pre-wrap; }
  /* md formatting pass 2 (owner 12-12: more formatting) */
  .content p { margin: 0 0 12px; }
  .content h1, .content h2, .content h3, .content h4 { margin: 20px 0 10px; padding-bottom: 4px; }
  .content h1, .content h2 { border-bottom: 1px solid #333; }
  .content ul, .content ol { margin: 8px 0 12px; padding-left: 24px; }
  .content li { margin: 4px 0; }
  .content li > ul, .content li > ol { margin: 4px 0 4px; }
  .content li > ul { list-style-type: circle; }
  .content blockquote { margin: 10px 0; padding: 6px 14px; background: #1a1d22; border-radius: 0 8px 8px 0; }
  .content table { width: auto; display: inline-block; }
  .content strong { color: #fff; }
  .content a:hover { text-decoration: underline; }
  @media (max-width: 720px) {
    .sidebar { position: fixed; z-index: 50; height: 100%; box-shadow: 4px 0 24px rgba(0,0,0,0.4); }
    .sidebar.collapsed { box-shadow: none; }
  }
/* ---- the spark of life: idle heartbeat ---- */
#hbbar{position:fixed;left:0;right:0;bottom:0;height:34px;display:flex;align-items:center;gap:10px;padding:0 14px;background:rgba(18,20,24,.93);border-top:1px solid #2a2d33;font:12px/1.4 ui-monospace,monospace;color:#9aa3ad;z-index:60;cursor:pointer;backdrop-filter:blur(6px)}
#hborb{width:10px;height:10px;border-radius:50%;background:#3ddc84;box-shadow:0 0 8px rgba(61,220,132,.6);animation:hbbreathe 3.6s ease-in-out infinite;flex:none}
#hborb.beat{animation:hbbreathe 3.6s ease-in-out infinite,hbbeat .9s ease-out}
@keyframes hbbreathe{0%,100%{transform:scale(1);opacity:.7}50%{transform:scale(1.3);opacity:1}}
@keyframes hbbeat{0%{box-shadow:0 0 0 0 rgba(61,220,132,.5)}100%{box-shadow:0 0 0 14px rgba(61,220,132,0)}}
#hbtxt{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#hbgate{flex:none;padding:2px 9px;border-radius:10px;background:#16241b;color:#3ddc84;border:1px solid #24402e}
#hbgate.edit{background:#2b2214;color:#ffb74d;border-color:#55432a}
#hbpanel{position:fixed;left:0;right:0;bottom:34px;max-height:46vh;overflow:auto;background:rgba(18,20,24,.97);border-top:1px solid #2a2d33;padding:14px 18px;font:12.5px/1.8 ui-monospace,monospace;color:#c7ced6;display:none;z-index:60}
#hbpanel.open{display:block}
#hbpanel h4{margin:0 0 8px;color:#8ab4f8;font-size:11px;letter-spacing:.14em;text-transform:uppercase}
#hbpanel .q{color:#8ab4f8}
#hbpanel .meta{color:#5f6672;margin-top:10px}
body.hblive{padding-bottom:36px}
</style>
</head>
<body>
<aside class="sidebar" id="sidebar">
  <div class="sidebar-top">
    <button class="icon-btn" onclick="toggleSidebar()" title="Close sidebar">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="3" width="18" height="18" rx="3"/><line x1="9" y1="3" x2="9" y2="21"/></svg>
    </button>
    <button class="icon-btn" onclick="newChat()" title="New chat">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 013 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
    </button>
  </div>
  <button class="new-chat-btn" onclick="newChat()">
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 013 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
    New chat
  </button>
  <div class="nav-section-label">Chats</div>
  <div class="chat-list" id="chatList"></div>
  <div class="sidebar-footer">
    <div class="avatar">TG</div>
    <div class="user-info" style="flex:1">
      <div class="name">That Guy</div>
      <div class="plan">Kevin/Karen harness</div>
    </div>
    <button class="icon-btn" id="edit" title="lore, prompts &amp; memory">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 013 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
    </button>
  </div>
</aside>
<main class="main">
  <div class="topbar">
    <div class="topbar-left">
      <button class="icon-btn" id="openSidebarBtn" onclick="toggleSidebar()" title="Open sidebar" style="display:none">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="3" width="18" height="18" rx="3"/><line x1="9" y1="3" x2="9" y2="21"/></svg>
      </button>
      <div class="model-selector">That Guy <span class="sub">Kevin/Karen &middot; minicpm5/qwen4 &middot; 64k</span></div>
    </div>
    <button class="verbose-btn" id="verboseBtn" onclick="toggleVerbose()" title="show Kevin/Karen's stage stream as reasoning">verbose</button>
  </div>
  <div class="chat-container" id="chatContainer">
    <div class="welcome" id="welcome">
      <h1>What can I help with?</h1>
      <p>That Guy — GSCL pre/post harness. minicpm5 + qwen4 behind the sheriff, 64k ctx, no cloud.</p>
    </div>
    <div class="messages" id="messages" style="display:none"></div>
  </div>
  <div class="input-area">
    <div class="input-box">
      <textarea id="input" rows="1" placeholder="Message That Guy...   (!search / !read / !research / !news)" oninput="autoResize(this); updateSend()" onkeydown="handleKey(event)"></textarea>
      <button class="send-btn" id="sendBtn" disabled onclick="sendMessage()" title="Send">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>
      </button>
    </div>
    <div class="input-hint">Kevin/Karen harness &middot; llama-swap on Lappy &middot; drop a .txt/.md/.pdf anywhere to teach him &middot; 64k ctx</div>
  </div>
</main>
<div id="ov"><div id="panel">
  <div class="tabrow">
    <button class="tab on" id="tab_lore">LORE</button>
    <button class="tab" id="tab_prompts">PROMPTS</button>
    <button class="tab" id="tab_mem">MEMORY</button>
    <button class="tab" id="tab_glossary">GLOSSARY</button>
    <button class="tab" id="tab_appx">APPENDICES</button>
    <button class="tab" id="tab_idx">INDEX</button>
    <button class="tab" id="tab_docs">DOCS</button>
    <button class="tab" id="tab_agents">AGENTS</button>
  </div>
  <div class="row">
    <input class="key" id="edkey" type="password" placeholder="control key (if set)">
    <span style="flex:1"></span>
    <button id="edload">Load</button><button id="edsave">Save</button>
    <button id="close">x</button>
  </div>
  <textarea id="edtext" spellcheck="false"></textarea>
  <div id="docsbox">
    <div class="row"><input class="key" id="dname" placeholder="doc name" style="flex:1">
      <button id="dup">Upload &amp; chunk</button><button id="dnews">Pull AU news</button>
      <button id="dreembed">Re-embed</button>
      <span id="dstat" style="color:#7fb069;font:12px ui-monospace,monospace;"></span></div>
    <textarea id="dtext" placeholder="paste document text here (or drop a .txt/.md/.pdf anywhere on the page)" style="height:110px"></textarea>
    <div class="row"><input class="key" id="dq" placeholder="search the knowledge base" style="flex:1">
      <button id="dsearch">Search</button></div>
    <div id="dres"></div>
  </div>
  <div id="agbox" style="display:none; flex:1; overflow:auto; flex-direction:column; gap:8px;">
    <div class="row"><input class="key" id="aname" placeholder="agent name (a-z, 3-20)" style="width:180px">
      <input class="key" id="aport" placeholder="port (auto)" style="width:110px">
      <select class="key" id="aauto" style="width:150px">
        <option value="full">autonomy: full (loops)</option>
        <option value="maintenance">autonomy: maintenance</option>
        <option value="reactive">autonomy: reactive</option>
      </select>
      <button id="aspawn">Build sheriff</button>
      <span id="astat" style="color:#7fb069;font:12px ui-monospace,monospace;"></span></div>
    <textarea id="apersona" placeholder="the new sheriff's lore seed - who is he, what laws does he keep, what is his voice?" style="height:110px"></textarea>
    <div id="afleet" style="flex:1; overflow:auto; font:12px ui-monospace,monospace; color:#8a8f98; white-space:pre-wrap;"></div>
  </div>
  <div class="row"><span id="edstat">the sheriff may rewrite his own lore, gates and memory - edits land on the next decision</span></div>
</div></div>
<script>
// ---------- markdown (self-contained; emojis pass through untouched) ----------
function escHtml(s) { return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
function inlineMd(s) {
  s = s.replace(/`([^`\n]+)`/g, "<code class='ic'>$1</code>");
  s = s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[\s(])\*([^*\n]+)\*/g, "$1<em>$2</em>");
  s = s.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
  s = s.replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  return s;
}
function mdRender(src) {
  if (!src) return "";
  let text = escHtml(src);
  const slots = [];
  text = text.replace(/```([^\n`]*)\n([\s\S]*?)(?:```|$)/g, (m, lang, code) => {
    const i = slots.length;
    slots.push('<pre class="codeblock">' + (lang ? '<div style="color:#8a8f98;font-size:11px;margin-bottom:6px">' + lang + "</div>" : "") + "<code>" + code.replace(/\n$/, "") + "</code></pre>");
    return "\u0000S" + i + "\u0000";
  });
  const lines = text.split("\n");
  const out = [];
  let para = [];
  let i = 0;
  const flush = () => { if (para.length) { out.push("<p>" + para.map(inlineMd).join("<br>")); para = []; } };
  while (i < lines.length) {
    const line = lines[i];
    const slot = line.match(/^\u0000S(\d+)\u0000\s*$/);
    if (slot) { flush(); out.push(slots[+slot[1]]); i++; continue; }
    const hm = line.match(/^(#{1,6}) (.*)$/);
    if (hm) { flush(); const h = hm[1].length;
      out.push("<h" + h + ">" + inlineMd(hm[2]) + "</h" + h + ">"); i++; continue; }
    if (/^(-{3,}|\*{3,})\s*$/.test(line)) { flush(); out.push("<hr>"); i++; continue; }
    if (/^&gt; /.test(line)) {
      const q = [];
      while (i < lines.length && /^&gt; /.test(lines[i])) { q.push(lines[i].replace(/^&gt; /, "")); i++; }
      flush(); out.push("<blockquote>" + q.map(inlineMd).join("<br>") + "</blockquote>"); continue;
    }
    if (/^\|.*\|$/.test(line) && i + 1 < lines.length && /^\|[\s:|-]+$/.test(lines[i + 1])) {
      flush();
      const cells = r => r.replace(/^\||\|$/g, "").split("|").map(c => inlineMd(c.trim()));
      const head = cells(lines[i]); i += 2;
      let html = "<table><thead><tr>" + head.map(c => "<th>" + c + "</th>").join("") + "</tr></thead><tbody>";
      while (i < lines.length && /^\|.*\|$/.test(lines[i])) {
        html += "<tr>" + cells(lines[i]).map(c => "<td>" + c + "</td>").join("") + "</tr>"; i++;
      }
      out.push(html + "</tbody></table>"); continue;
    }
    const ul = line.match(/^(\s*)[-*] (.*)$/);
    if (ul) {
      flush();
      let items = [];
      while (i < lines.length) {
        const m2 = lines[i].match(/^(\s*)[-*] (.*)$/);
        if (!m2) break;
        const indent = m2[1].length >= 2;
        if (indent && items.length) {
          items[items.length - 1] += "<ul><li>" + inlineMd(m2[2]) + "</li></ul>";
        } else {
          items.push(inlineMd(m2[2]));
        }
        i++;
      }
      out.push("<ul>" + items.map(t => "<li>" + t + "</li>").join("") + "</ul>");
      continue;
    }
    const ol = line.match(/^(\s*)\d+\. (.*)$/);
    if (ol) {
      flush();
      let items = [];
      while (i < lines.length) {
        const m2 = lines[i].match(/^(\s*)\d+\. (.*)$/);
        if (!m2) break;
        items.push(inlineMd(m2[2])); i++;
      }
      out.push("<ol>" + items.map(t => "<li>" + t + "</li>").join("") + "</ol>");
      continue;
    }
    if (!line.trim()) { flush(); i++; continue; }
    para.push(line); i++;
  }
  flush();
  return out.join("\n").replace(/\u0000S(\d+)\u0000/g, (m, n) => slots[+n]);
}

// ---------- state ----------
// ---------- state ----------
let chats = JSON.parse(localStorage.getItem("tg_chats") || "[]");
let activeChatId = null;
let isGenerating = false;
let verbose = false;
let tab = "lore";
const MEM_LIMIT = 100;
const edtext0 = document.getElementById("edtext");
const docsbox = document.getElementById("docsbox");
function persist() { localStorage.setItem("tg_chats", JSON.stringify(chats)); }

// ---------- verbose toggle ----------
const verboseBtn = document.getElementById("verboseBtn");
function toggleVerbose() { verbose = !verbose; verboseBtn.classList.toggle("on", verbose); }

// ---------- sidebar ----------
function toggleSidebar() {
  const sb = document.getElementById("sidebar");
  const openBtn = document.getElementById("openSidebarBtn");
  sb.classList.toggle("collapsed");
  openBtn.style.display = sb.classList.contains("collapsed") ? "flex" : "none";
}
function renderChatList() {
  const list = document.getElementById("chatList");
  list.innerHTML = "";
  chats.forEach(chat => {
    const div = document.createElement("div");
    div.className = "chat-item" + (chat.id === activeChatId ? " active" : "");
    div.textContent = chat.title;
    div.onclick = () => { activeChatId = chat.id; renderChatList(); renderMessages(); };
    list.appendChild(div);
  });
}
function newChat() {
  activeChatId = null;
  document.getElementById("welcome").style.display = "flex";
  document.getElementById("messages").style.display = "none";
  document.getElementById("messages").innerHTML = "";
  renderChatList();
  document.getElementById("input").focus();
}
function getActiveChat() { return chats.find(c => c.id === activeChatId); }

// ---------- messages ----------
function renderMessages() {
  const chat = getActiveChat();
  const msgs = document.getElementById("messages");
  const welcome = document.getElementById("welcome");
  if (!chat || chat.messages.length === 0) {
    welcome.style.display = "flex";
    msgs.style.display = "none";
    msgs.innerHTML = "";
    return;
  }
  welcome.style.display = "none";
  msgs.style.display = "flex";
  msgs.innerHTML = "";
  chat.messages.forEach(m => {
    if (m.role === "user") msgs.appendChild(userBubble(m.text));
    else {
      const b = assistantBubble();
      const cEl = b.querySelector(".content");
      cEl.innerHTML = mdRender(m.text);
      rawMap.set(cEl, m.text);
      addRunButtons(cEl);
      addCopyBar(b.querySelector("div[style]"), cEl);
      msgs.appendChild(b);
    }
  });
  scrollDown();
}
function userBubble(text) {
  const div = document.createElement("div");
  div.className = "msg user";
  const b = document.createElement("div");
  b.className = "bubble";
  b.textContent = text;
  div.appendChild(b);
  return div;
}
function assistantBubble() {
  const div = document.createElement("div");
  div.className = "msg assistant";
  div.innerHTML = `<div class="assistant-avatar">TG</div>
    <div style="flex:1;min-width:0"><div class="content"></div></div>`;
  return div;
}

// ---------- sending ----------
function handleKey(e) {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); }
}
function autoResize(el) {
  el.style.height = "auto";
  el.style.height = Math.min(el.scrollHeight, 200) + "px";
}
function updateSend() {
  const val = document.getElementById("input").value.trim();
  document.getElementById("sendBtn").disabled = !val || isGenerating;
}
const STAGE_LABEL = {pre_route:"deciding", brain_call:"dispatching to the brain", no_think:"system-1 lane (no-think)",
  heartbeat:"working", brain_done:"brain done", retry:"retrying (doubled budget, no-think)", brain_reply:"draft in hand",
  fanout:"fanout", fanout_attempt:"fanout attempt", fanout_verify:"verifying attempts", post_verify:"verifying",
  escalate:"escalating", ship:"shipping", pinned:"pinned brain", passthrough:"routing off",
  docs_recall:"reading his own knowledge", web_search:"searching the web", web_read:"reading the page",
  research:"researching (reads the top pages)", news_pull:"pulling AU news feeds",
  memory_recall:"remembering past outcomes", research_goal:"goal set",
  goal_check:"checking: is the goal met?", leads_needed:"not enough - following leads",
  evidence_ready:"evidence ready", news_archive:"answering from the ingested news"};
function sendMessage() {
  const input = document.getElementById("input");
  const text = input.value.trim();
  if (!text || isGenerating) return;
  if (!activeChatId) {
    const chat = { id: Date.now(), title: text.length > 32 ? text.slice(0, 32) + "…" : text, messages: [] };
    chats.unshift(chat);
    activeChatId = chat.id;
  }
  const chat = getActiveChat();
  chat.messages.push({ role: "user", text });
  input.value = ""; input.style.height = "auto";
  persist(); renderChatList(); renderMessages();
  streamResponse(chat);
}
async function streamResponse(chat) {
  isGenerating = true; updateSend();
  const msgs = document.getElementById("messages");
  const typing = document.createElement("div");
  typing.className = "msg assistant";
  typing.innerHTML = `<div class="assistant-avatar">TG</div>
    <div><div class="typing-dots"><span></span><span></span><span></span></div>
    <div class="stage-line"></div></div>`;
  msgs.appendChild(typing);
  const stageEl = typing.querySelector(".stage-line");
  scrollDown();
  const history = chat.messages.slice(-20).map(m => ({ role: m.role, content: m.text }));
  let contentEl = null, content = null, full = "";
  const ensureBubble = () => {
    if (contentEl) return;
    typing.remove();
    contentEl = document.createElement("div");
    contentEl.className = "msg assistant";
    contentEl.innerHTML = `<div class="assistant-avatar">TG</div>
      <div style="flex:1;min-width:0"><div class="stage-line"></div>
      <div class="content cursor-blink"></div></div>`;
    msgs.appendChild(contentEl);
    content = contentEl.querySelector(".content");
    stageEl.remove();
  };
  let lastRender = 0;
  const renderLive = () => {
    const now = Date.now();
    if (now - lastRender > 90) { lastRender = now; content.innerHTML = mdRender(full); scrollDown(); }
  };
  try {
    const res = await fetch("/v1/chat/completions", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: "that-guy", stream: true,
        that_guy_verbose: verbose, messages: history })
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const reader = res.body.getReader(), dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, i).trim(); buf = buf.slice(i + 1);
        if (line.startsWith(": that-guy ")) {
          try { const st = JSON.parse(line.slice(11));
            const label = STAGE_LABEL[st.stage] || st.stage;
            let extra = "";
            if (st.brain) extra = " (" + st.brain + (st.secs ? " " + st.secs + "s" : "") + ")";
            else if (st.sites && st.sites.length) extra = " (" + st.sites.join(", ") + ")";
            else if (st.names && st.names.length) extra = " (" + st.names.slice(0, 4).join(", ") + ")";
            if (st.question) extra = " - " + st.question + " -> " + (st.answer || "");
            const t = typing.isConnected ? stageEl : (contentEl ? contentEl.querySelector(".stage-line") : null);
            if (t) t.textContent = label + extra;
          } catch (e) {}
        } else if (line.startsWith("data: ") && line !== "data: [DONE]") {
          try { const j = JSON.parse(line.slice(6));
            const d = ((j.choices || [{}])[0].delta) || {};
            if (d.reasoning_content && verbose) {
              ensureBubble();
              full += "\n" + d.reasoning_content;
              renderLive();
            }
            if (d.content) {
              ensureBubble();
              full += d.content;
              renderLive();
            }
          } catch (e) {}
        }
      }
    }
    ensureBubble();
    content.classList.remove("cursor-blink");
    content.innerHTML = mdRender(full);
    rawMap.set(content, full);
    addRunButtons(content);
    addCopyBar(contentEl.querySelector("div[style]"), content);
    const cEl = contentEl.querySelector(".stage-line"); if (cEl) cEl.textContent = "";
    chat.messages.push({ role: "assistant", text: full });
  } catch (err) {
    typing.remove();
    ensureBubble();
    content.classList.remove("cursor-blink");
    full = "⚠ " + err.message;
    content.innerHTML = mdRender(full);
    chat.messages.push({ role: "assistant", text: full });
  }
  persist();
  isGenerating = false; updateSend();
}
function scrollDown() {
  const c = document.getElementById("chatContainer");
  c.scrollTop = c.scrollHeight;
}

// ---------- copy (works on plain HTTP too) ----------
function copyText(t) {
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(t).catch(() => {});
    return true;
  }
  const ta = document.createElement("textarea");
  ta.value = t;
  ta.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
  document.body.appendChild(ta);
  ta.focus(); ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  ta.remove();
  return ok;
}

// ---------- run / execute: code blocks run on Lappy ----------
const rawMap = new WeakMap();
async function execCode(lang, code) {
  const r = await fetch("/v1/control/exec", {method: "POST",
    headers: {...hdr(), "Content-Type": "application/json"},
    body: JSON.stringify({lang, code})});
  const d = await r.json().catch(() => ({}));
  if (r.status === 401) return "denied - set the control key";
  if (!d.ok) return "error: " + (d.error?.message || r.status);
  let out = (d.stdout || "").trim();
  if (d.stderr) out += (out ? "\n" : "") + "stderr:\n" + d.stderr.trim();
  if (!out) out = "(no output)";
  return out + "\n[exit " + d.code + "]";
}
function addRunButtons(container) {
  if (!container) return;
  container.querySelectorAll("pre.codeblock").forEach(pre => {
    if (pre.dataset.run) return;
    pre.dataset.run = "1";
    const langDiv = pre.querySelector("div");
    const lang = (langDiv ? langDiv.textContent.trim().toLowerCase() : "") || "python";
    const codeEl = pre.querySelector("code");
    if (!codeEl) return;
    const bar = document.createElement("div");
    bar.className = "runbar";
    const playSvg = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>';
    const copySvg = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15V5a2 2 0 012-2h10"/></svg>';
    const btn = document.createElement("button");
    btn.className = "icon-run"; btn.title = "run (" + lang + ")";
    btn.innerHTML = playSvg;
    const cbtn = document.createElement("button");
    cbtn.className = "icon-cp"; cbtn.title = "copy code";
    cbtn.innerHTML = copySvg;
    const out = document.createElement("pre");
    out.className = "runout";
    out.style.display = "none";
    btn.onclick = async () => {
      btn.disabled = true; btn.title = "running…"; btn.style.opacity = ".35";
      out.style.display = "block"; out.textContent = "…";
      try {
        out.textContent = await execCode(
          ["javascript", "js", "node"].includes(lang) ? "javascript"
          : ["bash", "sh", "shell", "console"].includes(lang) ? "bash"
          : "python", codeEl.textContent);
      } catch (e) { out.textContent = "error: " + e.message; }
      btn.disabled = false; btn.style.opacity = "1"; btn.title = "run again (" + lang + ")";
    };
    cbtn.onclick = () => {
      const ok = copyText(codeEl.textContent);
      cbtn.title = ok ? "copied!" : "copy failed";
      setTimeout(() => cbtn.title = "copy code", 1400);
      cbtn.style.color = ok ? "#7fb069" : "#e07a5f";
      setTimeout(() => cbtn.style.color = "", 1400);
    };
    bar.appendChild(btn); bar.appendChild(cbtn);
    pre.parentNode.insertBefore(bar, pre);
    pre.parentNode.insertBefore(out, pre.nextSibling);
  });
}
function addCopyBar(container, el) {
  if (!container || container.querySelector(".copybar")) return;
  const bar = document.createElement("div");
  bar.className = "copybar";
  const btn = document.createElement("button");
  btn.className = "icon-cp"; btn.title = "copy message";
  btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15V5a2 2 0 012-2h10"/></svg>';
  btn.onclick = () => {
    const raw = rawMap.get(el) ?? el.textContent;
    const ok = copyText(raw);
    btn.title = ok ? "copied!" : "copy failed";
    setTimeout(() => btn.title = "copy message", 1400);
    btn.style.color = ok ? "#7fb069" : "#e07a5f";
    setTimeout(() => btn.style.color = "", 1400);
  };
  bar.appendChild(btn);
  container.appendChild(bar);
}

// ---------- editor: lore, gates, memory, glossary, appendices, docs ----------
const ov = document.getElementById("ov"), edtext = document.getElementById("edtext"),
      edkey = document.getElementById("edkey"), edstat = document.getElementById("edstat");
edkey.value = localStorage.getItem("tg_key") || "";
edkey.addEventListener("change", () => localStorage.setItem("tg_key", edkey.value));
function hdr() { const k = edkey.value.trim();
  return k ? {"Authorization": "Bearer " + k} : {}; }
function setTab(t) { tab = t;
  ["lore","prompts","mem","glossary","appx","idx","docs","agents"].forEach(x =>
    document.getElementById("tab_" + x).classList.toggle("on", x === t));
  const isSpecial = t === "docs" || t === "agents";
  edtext0.style.display = isSpecial ? "none" : "block";
  docsbox.style.display = t === "docs" ? "flex" : "none";
  agbox.style.display = t === "agents" ? "flex" : "none";
  if (t === "docs") return edloadDocs();
  if (t === "agents") return edloadAgents();
  edload(); }
document.getElementById("tab_lore").onclick = () => setTab("lore");
document.getElementById("tab_prompts").onclick = () => setTab("prompts");
document.getElementById("tab_mem").onclick = () => setTab("mem");
document.getElementById("tab_glossary").onclick = () => setTab("glossary");
document.getElementById("tab_appx").onclick = () => setTab("appx");
document.getElementById("tab_idx").onclick = () => setTab("idx");
document.getElementById("tab_docs").onclick = () => setTab("docs");
document.getElementById("tab_agents").onclick = () => setTab("agents");
document.getElementById("edit").onclick = () => { ov.classList.add("open"); setTab(tab); };
document.getElementById("close").onclick = () => ov.classList.remove("open");
async function edload() {
  if (tab === "mem") return edloadMem();
  if (tab === "idx") {
    const r = await fetch("/v1/control/memory/index", {headers: hdr()});
    const d = await r.json();
    edtext.value = JSON.stringify(d, null, 1);
    edstat.textContent = "smart index (read-only): " + d.memory_entries
      + " memories, " + (d.docs ? d.docs.chunks : "?") + " doc chunks, "
      + d.glossary_terms + " glossary terms";
    return;
  }
  const r = await fetch("/v1/control/" + tab, {headers: hdr()});
  if (r.status === 401) { edstat.textContent = "denied - set the control key"; return; }
  const d = await r.json();
  if (tab === "glossary") edtext.value = JSON.stringify(d.glossary ?? {terms: []}, null, 2);
  else if (tab === "appx") edtext.value = JSON.stringify(d.appendices ?? {appendices: []}, null, 2);
  else edtext.value = tab === "lore" ? (d.lore ?? "")
                                : JSON.stringify(d.prompts ?? {}, null, 2);
  edstat.textContent = "loaded " + tab;
}
async function edloadMem() {
  const r = await fetch("/v1/control/memory?limit=" + MEM_LIMIT, {headers: hdr()});
  if (r.status === 401) { edstat.textContent = "denied - set the control key"; return; }
  const d = await r.json();
  const arr = (d.recent || []).map((e, i) => {
    const {vec, ...rest} = e;
    return {index: (d.offset || 0) + i, ...rest};
  });
  edtext.value = JSON.stringify(arr, null, 1);
  edstat.textContent = "loaded " + arr.length + " memories (indexes "
    + (arr.length ? arr[0].index : "-") + ".." + (arr.length ? arr[arr.length-1].index : "-")
    + "; set deleted:true to remove, drop index to add)";
}
async function edsaveMem() {
  let arr;
  try { arr = JSON.parse(edtext.value); }
  catch (e) { edstat.textContent = "bad JSON: " + e.message; return; }
  if (!Array.isArray(arr)) { edstat.textContent = "memory view must be a JSON array"; return; }
  let ok = 0, bad = 0;
  for (const item of arr) {
    let op;
    if (item.deleted) op = {op: "delete", index: item.index};
    else if (typeof item.index === "number") {
      const {index, deleted, ...entry} = item;
      op = {op: "edit", index, entry};
    } else op = {op: "add", entry: item};
    const r = await fetch("/v1/control/memory", {method: "POST",
      headers: {...hdr(), "Content-Type": "application/json"},
      body: JSON.stringify(op)});
    if (r.ok) ok++; else bad++;
  }
  edstat.textContent = "memory: " + ok + " applied" + (bad ? ", " + bad + " failed" : "");
}
let body;
async function edsave() {
  if (tab === "mem") return edsaveMem();
  if (tab === "idx") { edstat.textContent = "the index is computed, not stored"; return; }
  try {
    if (tab === "glossary") body = {terms: JSON.parse(edtext.value)};
    else if (tab === "appx") body = {appendices: JSON.parse(edtext.value)};
    else if (tab === "lore") body = {text: edtext.value};
    else body = {prompts: JSON.parse(edtext.value)};
  } catch (e) { edstat.textContent = "bad JSON: " + e.message; return; }
  const r = await fetch("/v1/control/" + tab, {method: "POST",
    headers: {...hdr(), "Content-Type": "application/json"},
    body: JSON.stringify(body)});
  edstat.textContent = tab + ": " + (r.ok ? "SAVED - live on the next decision"
                                          : "denied (" + r.status + ")");
}
document.getElementById("edload").onclick = edload;
document.getElementById("edsave").onclick = edsave;

// ---------- docs pane ----------
async function edloadDocs() {
  const r = await fetch("/v1/control/docs?limit=50", {headers: hdr()});
  if (r.status === 401) { document.getElementById("dstat").textContent = "denied - set the control key"; return; }
  const d = await r.json();
  const st = d.stats || {};
  let out = "knowledge: " + st.chunks + " chunks, " + st.embedded + " embedded, "
    + st.sources + " sources\n\n";
  for (const c of (d.chunks || []))
    out += "[" + c.index + "] " + c.source + "#" + c.chunk
      + (c.embedded ? " *" : "") + " | " + (c.text || "").slice(0, 90) + "\n";
  document.getElementById("dres").textContent = out
    + "\n(* = embedded; delete via API op delete {index})";
}
function docsHdr() { return hdr(); }
async function docsUpload(name, text) {
  document.getElementById("dstat").textContent = "chunking + embedding " + name + "…";
  const r = await fetch("/v1/control/docs", {method: "POST",
    headers: {...docsHdr(), "Content-Type": "application/json"},
    body: JSON.stringify({op: "upload", name, text})});
  const d = await r.json().catch(() => ({}));
  document.getElementById("dstat").textContent = r.ok
    ? name + ": " + d.chunks + " chunks, " + d.embedded + " embedded (total " + d.total + ")"
    : "upload failed (" + (d.error?.message || r.status) + ")";
  if (r.ok) edloadDocs();
}
document.getElementById("dup").onclick = () => {
  const n = document.getElementById("dname").value.trim() || "pasted-doc";
  const t = document.getElementById("dtext").value;
  if (!t.trim()) { document.getElementById("dstat").textContent = "nothing to upload"; return; }
  docsUpload(n, t);
};
document.getElementById("dsearch").onclick = async () => {
  const q = document.getElementById("dq").value.trim();
  if (!q) return;
  const r = await fetch("/v1/control/docs/search?q=" + encodeURIComponent(q) + "&k=5",
                        {headers: docsHdr()});
  const d = await r.json().catch(() => ({}));
  document.getElementById("dres").textContent = (d.hits || [])
    .map(h => "[" + h.source + "#" + h.chunk + "] " + (h.text || "").slice(0, 260))
    .join("\n\n") || "no hits";
};
document.getElementById("dnews").onclick = async () => {
  document.getElementById("dstat").textContent = "pulling AU news feeds…";
  const r = await fetch("/v1/control/docs", {method: "POST",
    headers: {...docsHdr(), "Content-Type": "application/json"},
    body: JSON.stringify({op: "news"})});
  const d = await r.json().catch(() => ({}));
  document.getElementById("dstat").textContent = r.ok
    ? "news: " + d.feeds + " feeds, " + d.embedded + " embedded (total " + d.total + ")"
    : "news pull failed";
  if (r.ok) edloadDocs();
};
document.getElementById("dreembed").onclick = async () => {
  document.getElementById("dstat").textContent = "re-embedding…";
  const r = await fetch("/v1/control/docs", {method: "POST",
    headers: {...docsHdr(), "Content-Type": "application/json"},
    body: JSON.stringify({op: "reembed"})});
  const d = await r.json().catch(() => ({}));
  document.getElementById("dstat").textContent = "re-embedded " + (d.embedded ?? 0);
  edloadDocs();
};
// ---------- agents pane: the fleet ----------
var agbox = document.getElementById("agbox");
async function edloadAgents() {
  const r = await fetch("/v1/control/agents", {headers: hdr()});
  const d = await r.json().catch(() => ({}));
  const fl = d.fleet || [];
  document.getElementById("afleet").textContent = fl.length
    ? fl.map(a => "[" + a.name + "] :" + (a.port || "?") + " " + a.state
        + " | health: " + (a.health || "?")).join("\n")
    : "no children yet - build the first sheriff above";
}
document.getElementById("aspawn").onclick = async () => {
  const name = document.getElementById("aname").value.trim().toLowerCase();
  const port = document.getElementById("aport").value.trim();
  const persona = document.getElementById("apersona").value;
  const autonomy = document.getElementById("aauto").value;
  const stat = document.getElementById("astat");
  if (!name) { stat.textContent = "name required"; return; }
  stat.textContent = "building sheriff " + name + "…";
  const r = await fetch("/v1/control/agents", {method: "POST",
    headers: {...docsHdr(), "Content-Type": "application/json"},
    body: JSON.stringify({op: "create", name, persona, autonomy,
                          port: port ? parseInt(port) : null})});
  const d = await r.json().catch(() => ({}));
  stat.textContent = r.ok
    ? "built: " + d.name + " on :" + d.port
    : "failed (" + (d.error?.message || r.status) + ")";
  if (r.ok) edloadAgents();
};
// drop a doc anywhere - the sheriff picks it up
document.addEventListener("dragover", e => e.preventDefault());
document.addEventListener("drop", async e => {
  e.preventDefault();
  const f = e.dataTransfer?.files?.[0];
  if (!f) return;
  if (f.name.toLowerCase().endsWith(".pdf")) {
    stageToast("extracting " + f.name + "…");
    const buf = await f.arrayBuffer();
    let bin = "";
    const bytes = new Uint8Array(buf);
    for (let i = 0; i < bytes.length; i += 0x8000)
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    const r = await fetch("/v1/control/docs", {method: "POST",
      headers: {...docsHdr(), "Content-Type": "application/json"},
      body: JSON.stringify({op: "upload_pdf", name: f.name, data_b64: btoa(bin)})});
    const d = await r.json().catch(() => ({}));
    stageToast(r.ok ? f.name + ": " + d.chunks + " chunks in the knowledge base"
                    : "pdf failed (" + (d.error?.message || r.status) + ")");
    return;
  }
  const text = await f.text();
  if (text.includes("")) { stageToast("binary file - text docs or PDFs only"); return; }
  stageToast("reading " + f.name + "…");
  await docsUpload(f.name, text);
});
function stageToast(msg) {
  const el = document.createElement("div");
  el.className = "stage-line";
  el.style.cssText = "position:fixed;bottom:74px;left:0;right:0;text-align:center;z-index:60";
  el.textContent = msg;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 6000);
}

renderChatList();
/* ---- the spark of life: live idle heartbeat ---- */
(function(){
  var bar=document.getElementById("hbbar"),orb=document.getElementById("hborb"),
      txt=document.getElementById("hbtxt"),gate=document.getElementById("hbgate"),
      panel=document.getElementById("hbpanel"),qsEl=document.getElementById("hbqs"),
      meta=document.getElementById("hbmeta");
  bar.addEventListener("click",function(){panel.classList.toggle("open");});
  var last=null,nextAt=0;
  function fmt(s){s=Math.max(0,Math.floor(s));return s<60?s+"s":Math.floor(s/60)+"m "+(s%60)+"s";}
  setInterval(function(){
    if(!last)return;
    meta.textContent="beat "+fmt(Date.now()/1000-last.ts)+" ago · next in "+fmt(nextAt)+" · decider "+(last.gate&&last.gate.decider||"?");
    nextAt-=1;
  },1000);
  function show(ev){
    last=ev;nextAt=ev.every-(Date.now()/1000-ev.ts);
    var ent=Object.entries(ev.questions||{});
    if(!ent.length)return;
    var i=Math.floor(Date.now()/9000)%ent.length;      // the questions breathe in turn
    txt.textContent=ent[i][0]+"  "+ent[i][1];
    if(ev.gate){
      gate.textContent=ev.gate.choice+" "+(ev.gate.confidence!=null?Number(ev.gate.confidence).toFixed(2):"?");
      gate.className=ev.gate.choice==="self-edit"?"edit":"";
    }
    qsEl.innerHTML=ent.map(function(p){return '<div><span class="q">'+p[0]+"</span>  "+p[1]+"</div>";}).join("");
    orb.classList.remove("beat");void orb.offsetWidth;orb.classList.add("beat");
  }
  function connect(){
    var k=localStorage.getItem("tg_key")||"";
    var es=new EventSource("/v1/heartbeat"+(k?"?key="+encodeURIComponent(k):""));
    es.onmessage=function(e){try{show(JSON.parse(e.data));document.body.classList.add("hblive");}catch(_){}}
    es.onerror=function(){txt.textContent="heartbeat lost - reaching again…";};
  }
  connect();
})();
</script>
<div id="hbbar" title="that_guy's idle heartbeat - click for the six questions">
  <span id="hborb"></span>
  <span id="hbtxt">waking…</span>
  <span id="hbgate">&hellip;</span>
</div>
<div id="hbpanel">
  <h4>the heartbeat of self-question</h4>
  <div id="hbqs"></div>
  <div class="meta" id="hbmeta"></div>
</div>
</body>
</html>
"""

def upstream_chat(model: str, messages: list, max_tokens: int,
                  timeout: int = 600, payload: dict | None = None) -> dict:
    body = {"model": model, "messages": messages, "temperature": 0.2,
            "max_tokens": max_tokens, "stream": False}
    # the consumer's tool surface rides through — Hermes sends tools on
    # every agent turn and the brain cannot emit tool_calls without them
    for k in ("tools", "tool_choice", "chat_template_kwargs"):
        if payload and payload.get(k) is not None:
            body[k] = payload[k]
    req = urllib.request.Request(UPSTREAM + "/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def ask_of(messages: list) -> str:
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            return str(m.get("content") or "")
    return ""


def content_of(reply: dict) -> str:
    msg = (reply.get("choices") or [{}])[0].get("message") or {}
    return str(msg.get("content") or "")


class Heartbeat:
    """THE HEARTBEAT OF SELF-QUESTION (owner 12-12, v2 - the scripted
    strings were rejected: "is NOT that thing you wrote"). Every beat the
    harness asks itself a REAL question about itself and answers from its
    own live state - computed fresh each beat, never scripted. The
    question set cycles; the answers move with reality. Daemon thread;
    done() stops it."""

    def __init__(self, emit, label: str, every: float = 20.0, ctx=None):
        self.emit, self.label, self.every = emit, label, every
        self.ctx = dict(ctx or {})
        self.t0 = time.time()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def _questions(self) -> list[tuple[str, str]]:
        """Live self-questions -> live answers, computed at beat time."""
        c = self.ctx
        t = int(time.time() - self.t0)
        qs: list[tuple[str, str]] = []
        qs.append(("what am I doing?",
                   f"{self.label}" + (f", cycle {c['cycle']}" if c.get("cycle") else "")))
        qs.append(("how long have I been at this?", f"{t}s"))
        known = []
        if c.get("docs_hits"):
            known.append(f"{c['docs_hits']} doc chunks recalled")
        if c.get("web_hits"):
            known.append(f"{c['web_hits']} web hits")
        qs.append(("what do I know so far?",
                   "; ".join(known) if known else "nothing recalled yet"))
        qs.append(("what should I remember?",
                   "the draft and every source on this page - they persist "
                   "to the ledger and docs after the ship"))
        if c.get("cycle"):
            qs.append(("what should I do next?",
                       "finish this cycle, then the gate re-judges it"))
        else:
            qs.append(("what should I do next?",
                       "finish the draft, then the gate judges it"))
        if t >= 60:
            qs.append(("am I stuck?",
                       "no - the brain is still generating; the gate judges "
                       "when it lands"))
        return qs

    def _loop(self) -> None:
        n = 0
        while not self._stop.wait(self.every):
            n += 1
            try:
                qs = self._questions()   # recomputed LIVE each beat
                q, a = qs[(n - 1) % len(qs)]
                self.emit({"stage": "heartbeat", "brain": self.label,
                           "secs": int(time.time() - self.t0), "n": n,
                           "question": q, "answer": a})
            except Exception:
                pass

    def done(self, note: str = "") -> None:
        self._stop.set()
        try:
            stage = {"stage": "brain_done", "brain": self.label,
                     "secs": int(time.time() - self.t0)}
            if note:
                stage["note"] = note
            self.emit(stage)
        except Exception:
            pass


_RUN_BUSY = {"n": 0}   # runs in flight; the idle heartbeat stands
                       # down while it is >0 (never talk over a run)


def handle_chat(payload: dict, emit=None) -> dict:
    _RUN_BUSY["n"] += 1
    try:
        return _handle_chat(payload, emit)
    finally:
        _RUN_BUSY["n"] -= 1


def _handle_chat(payload: dict, emit=None) -> dict:
    """emit(stage: dict) — live progress callback; the SSE handler passes
    one that streams status chunks, so a consumer sees what the router is
    doing instead of staring at silence. Non-streaming: stays silent."""
    emit = emit or (lambda stage: None)
    asked_model = payload.get("model") or VIRTUAL
    messages = payload.get("messages") or []
    ask = ask_of(messages)
    t0 = time.time()
    _counters["requests"] += 1

    # DATE-TIME AWARENESS (owner 12-12): "today" and "now" mean the house
    # clock, injected fresh on every ask.
    try:
        now_line = time.strftime("%A, %d %B %Y, %H:%M") + " Australia/Brisbane time"
        messages = [{"role": "system", "content":
                     "CURRENT DATE/TIME: " + now_line
                     + ". Words like 'today', 'now' and 'this week' refer to this."
                     }] + messages
    except Exception:
        pass

    # THE GLOSSARY + APPENDICES (owner 12-12): house vocabulary rides with
    # every ask; an appendix matching the ask attaches as reference.
    try:
        gl = json.load(open(GLOSSARY_PATH, encoding="utf-8")).get("terms", [])
        if gl:
            gtxt = "; ".join(f"{t.get('term')} = {t.get('def')}" for t in gl)[:1200]
            messages = [{"role": "system", "content":
                         "THE GLOSSARY (house vocabulary - use these terms as the "
                         "sheriff understands them):\n" + gtxt}] + messages
    except Exception:
        pass
    try:
        aps = json.load(open(APPENDIX_PATH, encoding="utf-8")).get("appendices", [])
        if aps:
            scored = memory.bm25_scores(ask, [
                {"text": (a.get("title", "") + " " + a.get("text", ""))}
                for a in aps], key="text")
            if scored and scored[0][1] > 1.0:
                a = aps[scored[0][0]]
                messages = [{"role": "system", "content":
                             f"APPENDIX {a.get('id', '')} - {a.get('title', '')}:\n"
                             + (a.get("text", ""))[:1500]}] + messages
    except Exception:
        pass

    with _lock:
        routing = _settings["routing"]
        budget = json.loads(json.dumps(_settings["depth_budgets"]["standard"]))
    web_sources = None
    forced_read = ask[6:].strip() if ask.startswith("!read ") else None
    if forced_read:
        page = read_page(forced_read)
        emit({"stage": "web_read", "url": forced_read[:80], "chars": len(page)})
        messages = [{"role": "system", "content":
                     ("PAGE CONTENT (fetched live - the ask is about this "
                      "page):\n" + (page or "(fetch failed)")[:6000])}] + messages
    elif ask.startswith("!search "):
        q = ask[len("!search "):].strip()
        hits = web_search(q, n=5)
        emit({"stage": "web_search", "hits": len(hits), "query": q[:60]})
        web_sources = [{"title": h["title"], "url": h["url"]} for h in hits]
        ctx_text, _g, _pages = research_context(q, hits[:3])
        if not ctx_text:
            ctx_text = "(no web evidence retrieved)"
        hdr = ("WEB EVIDENCE (retrieved live - cite as [n]; if it does "
               "not cover the question, say so):\n")
        messages = [{"role": "system", "content": hdr + ctx_text}] + messages
    if payload.get("web_search") and not (ask.startswith("!search ")
                                          or ask.startswith("!read ")):
        hits = web_search(ask, n=5)
        web_sources = [{"title": h["title"], "url": h["url"]} for h in hits]
        ctx_text, _good, _pages = research_context(ask, hits[:3])
        if not ctx_text:
            ctx_text = "(no web evidence retrieved)"
        hdr = ("WEB EVIDENCE (retrieved live — cite as [n]; if it does "
               "not cover the question, say so):\n")
        messages = [{"role": "system", "content": hdr + ctx_text}] + messages
    if ask.startswith("!spawn "):
        # SKILL: REPLICATION (owner 12-12: "that_guy builds that_guys")
        parts = ask[len("!spawn "):].strip().split(" ", 1)
        name = parts[0].strip().lower()
        persona = parts[1].strip() if len(parts) > 1 else ""
        emit({"stage": "spawn", "name": name})
        res = agent_create(name, None, persona, creator="chat",
                           autonomy="full")
        if "error" in res:
            out = f"Spawn failed: {res['error']}"
        else:
            out = (f"Sheriff **{name}** deployed on port **{res['port']}** — "
                   f"own lore ({res['persona_chars']} chars), own memory, own "
                   f"docs. Unit: {res['unit']}. He answers at "
                   f"http://127.0.0.1:{res['port']}/")
        out_msg = {"role": "assistant", "content": out}
        return {"choices": [{"index": 0, "message": out_msg}],
                "model": VIRTUAL}

    if ask.startswith("!news"):
        # AU NEWS LANE (owner 12-12, rsscatalog feeds): pull fresh, ingest
        # into the knowledge base, summarize through the pipeline.
        feeds = docs.fetch_news()
        emit({"stage": "news_pull", "feeds": len(feeds),
              "names": [f["source"].replace("news: ", "") for f in feeds]})
        evidence = "\n\n".join(f["text"] for f in feeds)[:6000]
        summary_ask = ask[len("!news"):].strip() or \
            "Summarize the latest Australian news headlines by source."
        if evidence:
            messages = [{"role": "system", "content":
                         ("LATEST AUSTRALIAN NEWS (fetched live - summarize, "
                          "attribute to the source in brackets):\n" + evidence)}
                        ] + [{"role": "user", "content": summary_ask}]
            ask = summary_ask

    if ask.startswith("!research "):
        # SKILL 2 - THAT GUY THE RESEARCHER (owner 12-12): search, read the
        # top pages, answer from evidence with numbered citations.
        q = ask[len("!research "):].strip()
        emit({"stage": "research", "topic": q[:80]})
        answer, sources = grounded_answer(q, emit=emit)
        src_lines = "\n".join(
            f"[{x['n']}] {x['title']} - {x['url']}" for x in sources)
        _counters["shipped"] += 1
        log(f"research {q[:60]!r} -> {len(sources)} sources")
        return {"choices": [{"index": 0, "message": {
            "role": "assistant",
            "content": ((answer or "(research came back empty)")
                        + ("\n\nSources:\n" + src_lines if sources else ""))}}],
            "model": VIRTUAL,
            "usage": {"total_tokens": 0}}

    doc_lines = None
    try:
        if _settings.get("docs_recall", True):
            dh = docs.search(ask, k=3)
            if dh:
                doc_lines = [
                    f"{h.get('source', 'doc')}#{h.get('chunk', '?')}: "
                    f"{str(h.get('text'))[:1200]}" for h in dh]
                emit({"stage": "docs_recall", "hits": len(doc_lines)})
    except Exception:
        doc_lines = None
    if doc_lines:
        messages = [{"role": "system",
                     "content": ("KNOWLEDGE (the sheriff's own documents - cite as "
                                 "[name#chunk] if used; if it does not cover the "
                                 "question, say so):\n" + "\n\n".join(doc_lines))}] + messages
    if asked_model in router.BRAINS or not routing:
        brain = asked_model if asked_model in router.BRAINS else router.BRAINS[0]
        trace = {"pinned": brain} if asked_model in router.BRAINS \
            else {"routing": "off — passthrough"}
        emit({"stage": "pinned", "brain": brain} if "pinned" in trace
             else {"stage": "passthrough", "brain": brain})
    else:
        mem = recall_memory(ask)
        emit({"stage": "pre_route", "memory_lines": len(mem)})
        pre = router.pre_route(ask, memory=mem)
        brain, budget = pre["brain"], pre["budget"]
        trace = {"pre_route": {k: pre.get(k) for k in ("lane", "depth", "brain")}}
        emit({"stage": "pre_route", **trace["pre_route"],
              "rounds": budget.get("rounds")})
        # THE SHERIFF DECIDES (owner 12-12: "the that_guy needs it"): when
        # his own web question flags the ask, he searches before answering.
        lv = pre.get("loop") or {}
        loop_mode = (lv.get("level") == "loop"
                     and (lv.get("confidence") or 0) >= 0.6)
        trace["loop"] = lv
        if loop_mode:
            emit({"stage": "loop_verdict", "brain": brain})
        wv = pre.get("web") or {}
        if (wv.get("level") == "needs-web"
                and (wv.get("confidence") or 0) >= 0.6):
            news_flavor = any(w in ask.lower() for w in
                              ("news", "headline", "today", "latest",
                               "this week", "breaking"))
            cats = "news" if news_flavor else None
            hits = web_search(ask, n=5, categories=cats)
            # OWNER 12-12: name what was used - stages carry the titles
            emit({"stage": "web_search", "hits": len(hits), "categories": cats,
                  "sites": [h.get("url", "").split("/")[2]
                            for h in hits[:4]]})
            if len(hits) < 2 and news_flavor:
                # thin web results -> the ingested news archive answers
                dents = docs.load_docs()
                archive = [e for e in dents
                           if str(e.get("source", "")).startswith("news: ")]
                if archive:
                    feed_names = sorted({e["source"].replace("news: ", "")
                                         for e in archive})
                    ctx_text = "\n\n".join(
                        f"[{e['source']}]\n{e.get('text', '')}"
                        for e in archive[-6:])
                    emit({"stage": "news_archive", "feeds": feed_names})
                    messages = [{"role": "system", "content":
                                 ("THE NEWS ARCHIVE (ingested earlier from these "
                                  "rss feeds: " + ", ".join(feed_names) + ") - "
                                  "summarize what it contains, NAME the feeds, "
                                  "and note it may be hours old:\n" + ctx_text[:5000])}
                                ] + messages
            if hits:
                web_sources = [{"title": h["title"], "url": h["url"]}
                               for h in hits]
                ctx_text, _g, _pages = research_context(ask, hits[:3])
                if ctx_text:
                    messages = [{"role": "system", "content":
                                 ("WEB EVIDENCE (retrieved live from these sites - "
                                  "cite as [n] and NAME the website in your answer; "
                                  "if it does not cover the question, say so):\n")
                                 + ctx_text}] + messages
    log(f"ask {ask[:60]!r} -> brain {brain} (rounds {budget.get('rounds')})")

    max_tokens = int(payload.get("max_tokens") or 0) or budget[brain]
    if emit: emit({"stage": "brain_call", "brain": brain, "max_tokens": max_tokens})

    # owner 12-12: "when in system1 mode it does not need to think" — the
    # think-first call burned its whole budget and forced a no-think retry
    # every time (seen live: 31s empty + 64s retry). Light/standard asks go
    # straight to no-think; heavy keeps thinking unless the caller opted out.
    depth_level = (trace.get("pre_route") or {}).get("depth", {}).get("level")
    caller_think = (payload.get("chat_template_kwargs") or {}).get("enable_thinking")
    if caller_think is not True and depth_level != "heavy":
        payload = dict(payload or {})
        payload["chat_template_kwargs"] = {
            **(payload.get("chat_template_kwargs") or {}),
            "enable_thinking": False}
        emit({"stage": "no_think", "depth": depth_level})
    hb = Heartbeat(emit, brain, ctx={
        "depth": (trace.get("pre_route") or {}).get("depth", {}).get("level"),
        "docs_hits": len(doc_lines or []),
        "web_hits": len(web_sources or []),
        "remember": "the draft + its sources (they persist after the ship)",
        "next": "finish the draft, then the gate judges it"})
    reply = upstream_chat(brain, messages, max_tokens, payload=payload)
    hb.done()
    msg0 = (reply.get("choices") or [{}])[0].get("message") or {}
    tool_turn = bool(msg0.get("tool_calls"))   # agent clients live on these
    content = content_of(reply)
    if not content.strip() and not tool_turn:
        # a thinking model can burn the whole cap on reasoning and ship
        # empty content (seen live 12-11) — the retry doubles the budget
        # AND turns thinking off: no-think is what guarantees content.
        # A tool_call turn is NOT empty: it is the consumer's fuel.
        emit({"stage": "retry", "brain": brain, "why": "empty content",
              "max_tokens": max_tokens * 2, "thinking": "off"})
        retry_payload = dict(payload or {})
        retry_payload["chat_template_kwargs"] = {
            **(retry_payload.get("chat_template_kwargs") or {}),
            "enable_thinking": False}
        hb2 = Heartbeat(emit, brain)
        reply = upstream_chat(brain, messages, max_tokens * 2,
                              payload=retry_payload)
        hb2.done("retry - doubled budget, no-think")
        msg0 = (reply.get("choices") or [{}])[0].get("message") or {}
        tool_turn = bool(msg0.get("tool_calls"))
        content = content_of(reply)
    # D1 DECIDED TO LOOP (owner 12-12: "the d1 just decides to loop - thats
    # the rule"): multi-cycle self-correction, gated each cycle by the same
    # verify the ship uses. The model does not choose the bounds: 3 cycles
    # max, the gate is closed-enum, the loop always ends.
    if loop_mode and content.strip():
        LOOP_MAX = 3
        emit({"stage": "loop_start", "cycles": LOOP_MAX})
        for cyc in range(2, LOOP_MAX + 1):
            gate = router.post_verify(ask, content)
            gate_ship = gate.get("ship")
            gate_conf = gate.get("confidence")
            emit({"stage": "loop_gate", "cycle": cyc - 1,
                  "ship": gate_ship, "confidence": gate_conf})
            _goal_verify(gid, goal_dec, ask, gate, emit)
            if gate_ship:
                break
            ver = {k: (gate.get(k) or {}).get("level")
                   for k in ("on_ask", "complete")}
            cont = [{"role": "assistant", "content": content},
                    {"role": "user", "content":
                     "Your draft did not pass the sheriff's gate (verdicts: "
                     + json.dumps(ver, ensure_ascii=False)
                     + "). Continue toward completing the goal - fix exactly "
                     "what the verdict flags and output only the improved "
                     "full answer."}]
            emit({"stage": "loop_cycle", "cycle": cyc, "brain": brain})
            hbc = Heartbeat(emit, f"{brain} loop c{cyc}", ctx={
                "cycle": cyc,
                "remember": "the improved draft (it persists after the ship)",
                "next": "fix what the gate flagged, then re-gate"})
            reply = upstream_chat(brain, messages + cont, max_tokens,
                                  payload=payload)
            hbc.done(f"cycle {cyc}")
            content = content_of(reply)
            if not content.strip():
                break

    # routed brain; each is post-verified and the best-verified answer
    # ships. Light/standard = single attempt as before.
    with _lock:
        fanout_on = (_settings["fanout"]
                     and (trace.get("pre_route") or {}).get("depth", {})
                     .get("level") == "heavy" and "pinned" not in trace)
    # M7.2: while a goal is active, every ask is a controller decision
    # and its answer a receipt in the goal Ledger. No goal -> no-op.
    gid = _goal_active()
    goal_dec = None
    if gid:
        goal_dec = _goal_decision(gid, ask, trace, brain, emit)
    pv = None
    if fanout_on:
        with _lock:
            n = max(1, int(_settings["fanout_n"]))
        emit({"stage": "fanout", "attempts": n, "brain": brain})
        import concurrent.futures
        hbf = Heartbeat(emit, f"{brain} fanout x{n}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
            futs = [ex.submit(upstream_chat, brain, messages, max_tokens,
                              payload=payload) for _ in range(n)]
            best = None
            verified_n = 0
            for i, fut in enumerate(futs):
                att = fut.result()
                c = content_of(att)
                if not c.strip():
                    continue
                verified_n += 1
                emit({"stage": "fanout_attempt", "attempt": i + 1, "of": n,
                      "chars": len(c)})
                os.environ["THAT_GUY_CURRENT_BRAIN"] = brain
                pvi = router.post_verify(ask, c)
                emit({"stage": "fanout_verify", "attempt": i + 1,
                      "ship": pvi.get("ship"), "confidence": pvi.get("confidence")})
                if best is None or (pvi.get("confidence") or -1) > (best[2].get("confidence") or -1):
                    best = (att, c, pvi)
        hbf.done(f"{verified_n}/{n} attempts verified")
        if best:
            reply, content, pv = best
            trace["fanout"] = {"attempts": n, "verified": verified_n}
            _goal_verify(gid, goal_dec, ask, best[2], emit)
    else:
        # reply/content already fetched above (with the empty-retry guard)
        emit({"stage": "brain_reply", "brain": brain, "chars": len(content)})

    if tool_turn:
        # the brain answered with tool_calls — that is the consumer's fuel,
        # not prose to judge. Pass through unverified.
        pv = {"ship": True, "confidence": None, "escalate_to": None}
        trace["post_verify"] = {"skipped": "tool_call turn — consumer owns it"}
        emit({"stage": "post_verify", "skipped": "tool_call turn"})
    elif pv is None:
        os.environ["THAT_GUY_CURRENT_BRAIN"] = brain
        emit({"stage": "post_verify", "pass": 1, "brain": brain})
        pv = router.post_verify(ask, content)
        emit({"stage": "post_verify", "pass": 1, "ship": pv.get("ship"),
              "confidence": pv.get("confidence"),
              "on_ask": (pv.get("on_ask") or {}).get("level"),
              "complete": (pv.get("complete") or {}).get("level")})
        _goal_verify(gid, goal_dec, ask, pv, emit)
    if not tool_turn:
        trace["post_verify"] = {k: pv.get(k)
                                for k in ("ship", "confidence", "escalate_to")}
        if (pv.get("lie") or {}).get("level") == "fabricated":
            trace["pinocchio"] = brain
            emit({"stage": "pinocchio", "brain": brain})
    shipped_brain = brain
    if not pv.get("ship") and pv.get("escalate_to"):
        esc = pv["escalate_to"]
        emit({"stage": "escalate", "to": esc,
              "why": f"first verdict conf {pv.get('confidence')}"})
        try:
            hbe = Heartbeat(emit, f"escalate->{esc}")
            esc_payload = dict(payload or {})
            esc_payload["chat_template_kwargs"] = {
                **(esc_payload.get("chat_template_kwargs") or {}),
                "enable_thinking": False}
            alt = upstream_chat(esc, messages,
                                min(max(int(budget.get(esc, 4096)), 4096), 4096),
                                payload=esc_payload)
            hbe.done()
            alt_content = content_of(alt)
            if alt_content.strip():
                os.environ["THAT_GUY_CURRENT_BRAIN"] = esc
                emit({"stage": "post_verify", "pass": 2, "brain": esc})
                pv2 = router.post_verify(ask, alt_content)
                emit({"stage": "post_verify", "pass": 2, "ship": pv2.get("ship"),
                      "confidence": pv2.get("confidence")})
                _goal_verify(gid, goal_dec, ask, pv2, emit)
                if pv2.get("ship"):
                    trace["escalated"] = esc
                    trace["post_verify"] = pv2
                    reply, content = alt, alt_content
                    shipped_brain = esc
                    _counters["escalated"] += 1
                    log(f"escalated to {esc} — escalated answer ships")
                if (pv2.get("lie") or {}).get("level") == "fabricated":
                    emit({"stage": "pinocchio", "brain": esc})
        except Exception as e:
            trace["escalate_error"] = f"{type(e).__name__}: {e}"[:140]
    _counters["shipped"] += 1
    lane = (trace.get("pre_route") or {}).get("lane") or {}
    remember({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "ask": ask[:200],
              "lane": lane.get("level"), "depth": (trace.get("pre_route") or {}).get("depth"),
              "brain": shipped_brain, "escalated": trace.get("escalated"),
              "ship": trace["post_verify"].get("ship"),
              "conf": trace["post_verify"].get("confidence"),
              "nose": bool(trace.get("pinocchio"))})
    if gid:
        _goal_ship(gid, goal_dec, ask, content,
                   shipped_brain, trace)
    if emit: emit({"stage": "ship", "brain": shipped_brain,
          "ship": trace["post_verify"].get("ship"),
          "confidence": trace["post_verify"].get("confidence")})
    if not content.strip() and not tool_turn:
        # everything verified empty — ship an honest system note, never a
        # silent nothing (agent clients surface it; humans see the trace)
        trace["empty_shipped"] = True
        content = ("[that-guy] the routed brain returned no content within its "
                   f"token budget (thinking exhausted it). Raise max_tokens or "
                   f"lower the depth. Verdicts: "
                   f"{json.dumps(trace.get('post_verify'))[:220]}")
        reply["choices"] = [{"index": 0,
                             "message": {"role": "assistant", "content": content},
                             "finish_reason": "stop"}]
        log("shipped honest no-content notice")
    log(f"ship brain={shipped_brain} ship={trace['post_verify'].get('ship')} "
        f"conf={trace['post_verify'].get('confidence')} {time.time()-t0:.1f}s")

    return {
        "id": f"chatcmpl-that-guy-{int(time.time()*1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": asked_model,
        "choices": reply.get("choices") or [
            {"index": 0, "message": {"role": "assistant", "content": content},
             "finish_reason": "stop"}],
        "usage": reply.get("usage") or {},
        "that_guy": trace,
    }


def models_doc() -> dict:
    def m(mid: str) -> dict:
        return {"id": mid, "object": "model", "created": 0,
                "owned_by": "that-guy",
                "context_length": CTX_DECLARE, "context_window": CTX_DECLARE,
                "capabilities": {"function_calling": True}}
    with _lock:
        brains = list(_settings["brains"])
    return {"object": "list", "data": [m(VIRTUAL)] + [m(b) for b in brains]}


# ------------------------------------------------------ research lane ----

SEARCH_URL = os.environ.get("THAT_GUY_SEARXNG", "http://127.0.0.1:8896/search")
READER_URL = os.environ.get("THAT_GUY_JINA", "http://127.0.0.1:8899/")

def web_search(query: str, n: int = 6, categories: str | None = None) -> list:
    """SearXNG JSON API: [{title, url, snippet}] — empty on engine failure
    (honest: research proceeds without web evidence rather than guessing).
    categories=news hits SearXNG's news engine for current-events asks."""
    try:
        extra = f"&categories={categories}" if categories else ""
        req = urllib.request.Request(
            SEARCH_URL + "?format=json&q=" + urllib.parse.quote(query) +
            "&language=en" + extra, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode())
        out = []
        for res in (d.get("results") or [])[:n]:
            out.append({"title": res.get("title") or "",
                        "url": res.get("url") or "",
                        "snippet": (res.get("content") or "")[:400]})
        return out
    except Exception as e:
        log(f"searxng failed: {type(e).__name__}: {e}")
        return []

def read_page(url: str, max_chars: int = 2400) -> str:
    """jina-reader: page URL in, markdown out. Failure -> empty."""
    try:
        req = urllib.request.Request(READER_URL.rstrip("/") + "/" + url,
                                     headers={"Content-Type": "text/plain"})
        with urllib.request.urlopen(req, timeout=45) as r:
            return r.read().decode(errors="replace")[:max_chars]
    except Exception as e:
        log(f"jina read failed for {url[:60]}: {type(e).__name__}")
        return ""

def research_context(query: str, hits: list, emit=None) -> tuple:
    """Returns (context string, good-page count) - a page counts as good
    when it yielded >=400 chars of real text. The count drives the
    DETERMINISTIC stop rule (owner 12-12: the model does not decide)."""
    blocks = []
    pages = []
    good = 0
    for i, h in enumerate(hits, 1):
        if emit:
            emit({"stage": "web_read", "n": i, "url": h.get("url", "")[:70]})
        # jina-reader flaky (seen live 12-12: hangs/BadStatusLine) - fall
        # back to the search snippet so evidence is never empty air
        body = read_page(h["url"]) or (h.get("snippet")
                                       or h.get("content") or "")
        body = body[:1800]
        if len(body.strip()) >= 400:
            good += 1
        pages.append({"n": i, "title": h.get("title", ""), "url": h.get("url", ""),
                      "text": body})
        blocks.append("[{}] {}\nURL: {}\n{}".format(i, h["title"], h["url"], body))
    return "\n\n".join(blocks), good, pages

def _lead_urls(pages: list[str], seen: set, query: str,
               cap: int = 2) -> list[str]:
    """Promising links from read pages, keyword-scored against the query
    (owner 12-12: "the researcher should follow leads"). One round, capped,
    originals excluded."""
    import re as _re
    qwords = {w for w in _re.findall(r"\w+", (query or "").lower())
              if len(w) > 3}
    scored: dict[str, tuple[int, str]] = {}
    for pg in pages:
        for m in _re.finditer(r"\[([^\]]{4,120})\]\((https?://[^)\s]+)\)", pg):
            text, url = m.group(1), m.group(2)
            if url in seen or url in scored:
                continue
            score = sum(1 for w in qwords
                        if w in text.lower() or w in url.lower())
            if score:
                scored[url] = (score, text)
    return [u for u, _ in sorted(scored.items(),
                                 key=lambda x: -x[1][0])][:cap]


def grounded_answer(query: str, emit=None) -> tuple:
    """THE PROVIDER MOMENT: search the web, read the top pages, answer
    from the evidence with numbered citations. Returns (answer, sources)."""
    if emit:
        emit({"stage": "web_search", "query": query[:60]})
    # MEMORY IN (owner 12-12): recall past outcomes for this query before
    # searching - the researcher starts from what the house already knows.
    mem_lines = recall_memory(query, limit=5)
    if emit and mem_lines:
        emit({"stage": "memory_recall", "lines": len(mem_lines)})
    if emit:
        emit({"stage": "web_search", "query": query[:60]})
    hits = web_search(query, n=6)
    if not hits:
        return ("No web results came back — answering from the model alone, "
                "unverified."), []
    if emit:
        emit({"stage": "web_search", "hits": len(hits)})
    # STOP RULE - DETERMINISTIC (owner 12-12: "why let the model decide"):
    # the goal is the query; two pages of real content serve it. Under
    # that, follow leads ONCE. Two rounds max - the loop always ends by
    # rule, never by a model's opinion.
    STOP_GOOD_PAGES = 2
    ctx, good_pages, read_pages = research_context(query, hits[:3], emit=emit)
    if good_pages < STOP_GOOD_PAGES:
        emit({"stage": "leads_needed", "good_pages": good_pages})
        try:
            leads = _lead_urls([ctx], {h.get("url") for h in hits}, query,
                               cap=2)
        except Exception:
            leads = []
        for li, lu in enumerate(leads, 1):
            if emit:
                emit({"stage": "web_read", "lead": li, "url": lu[:70]})
            lead_body = read_page(lu)
            if lead_body.strip():
                if len(lead_body.strip()) >= 400:
                    good_pages += 1
                ctx += "\n\n[LEAD-{}] {}\nURL: {}\n{}".format(
                    li, lu, lu, lead_body[:1500])
    if emit: emit({"stage": "evidence_ready", "good_pages": good_pages,
          "chars": len(ctx)})
    sources = [{"n": i + 1, "title": h["title"], "url": h["url"]}
               for i, h in enumerate(hits[:3])]
    mem_block = ("RECENT LEDGER (untrusted hints - past outcomes for similar "
                 "asks):\n" + "\n".join(mem_lines[:5]) + "\n") if mem_lines else ""
    # THE GLOSSARY + APPENDICES (owner 12-12: "wire that too") - the
    # researcher reads the house vocabulary and any matching appendix.
    try:
        gl = json.load(open(GLOSSARY_PATH, encoding="utf-8")).get("terms", [])
        gtxt = "; ".join(f"{t.get('term')} = {t.get('def')}" for t in gl)[:1200]
    except Exception:
        gtxt = ""
    gloss_block = ("THE GLOSSARY (house vocabulary):\n" + gtxt + "\n") if gtxt else ""
    now_line = ("CURRENT DATE/TIME: "
                + time.strftime("%A, %d %B %Y, %H:%M")
                + " Australia/Brisbane time.\n")
    try:
        aps = json.load(open(APPENDIX_PATH, encoding="utf-8")).get("appendices", [])
        scored = memory.bm25_scores(query, [
            {"text": (a.get("title", "") + " " + a.get("text", ""))}
            for a in aps], key="text")
        apx_block = ("APPENDIX {} - {}:\n{}\n".format(
            aps[scored[0][0]].get("id", ""),
            aps[scored[0][0]].get("title", ""),
            (aps[scored[0][0]].get("text", ""))[:1500]) ) if scored and scored[0][1] > 1.0 else ""
    except Exception:
        apx_block = ""
    sys = ("You are a web-grounded answer engine. You CANNOT fetch pages, "
           "call functions, or run tools - the EVIDENCE below is everything "
           "you get: full page texts fetched live for this question. Answer "
           "the user's question FROM THAT EVIDENCE ONLY, citing sources "
           "inline as [1] [2]. If the evidence does not cover the question, "
           "say so plainly — never invent, never emit function calls. "
           + now_line + gloss_block + apx_block + mem_block +
           "EVIDENCE:\n" + ctx[:8000] + "\n\n"
           "SOURCES:\n" + json.dumps(sources, ensure_ascii=False))
    reply = upstream_chat(router.BRAINS[0] if hasattr(router, "BRAINS") else
                          "minicpm5", [
        {"role": "system", "content": sys},
        {"role": "user", "content": query}], 1200,
        payload={"chat_template_kwargs": {"enable_thinking": False}})
    answer = (reply.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    # KNOWLEDGE PERSISTS (owner 12-12: research > jina > memory, searchable
    # via graph AND bm25): the pages the researcher read land in the docs
    # store, embedded - future related asks recall them as doc evidence.
    try:
        dents = docs.load_docs()
        before = len(dents)
        for pg in read_pages:
            if (pg.get("text") or "").strip():
                dents.append({"source": f"research: {query[:60]}",
                              "chunk": pg.get("n"), "url": pg.get("url"),
                              "text": pg.get("text") or ""})
        if len(dents) > before:
            docs.save_docs(dents)
            docs.embed_missing(dents)
            log(f"research knowledge stored: {len(dents) - before} chunks "
                f"from {len(read_pages)} pages")
    except Exception:
        pass
    # MEMORY OUT: the research lands in the ledger, so the next recall
    # knows this was asked and answered (BM25/graph pick it up).
    try:
        remember({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                  "ask": ("research: " + query)[:200],
                  "lane": "research", "depth": {"level": "researcher"},
                  "brain": "web", "ship": True, "conf": None})
    except Exception:
        pass
    return answer, sources

# ------------------------------------------------------------- handler ----

class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse_frame(self, payload: dict) -> bytes:
        return b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"

    def _send_sse(self, out: dict) -> None:
        """Proper chunk shape: streaming clients parse choices[].delta — a
        message-shaped chunk reads as empty (seen live 12-11: hermes said
        'no reply' while the endpoint shipped verified answers)."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self._write_final(out)

    def _write_final(self, out: dict) -> None:
        base = {"id": out.get("id"), "object": "chat.completion.chunk",
                "created": out.get("created"), "model": out.get("model")}
        ch = (out.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        delta = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("reasoning_content"):
            delta["reasoning_content"] = msg["reasoning_content"]
        if msg.get("tool_calls"):
            # agent turns live on tool_calls — a delta without them reads
            # as an empty reply to the consumer (seen live 12-11)
            delta["tool_calls"] = msg["tool_calls"]
        if msg.get("tool_calls") and not (msg.get("content") or "").strip():
            delta.pop("content", None)
        self.wfile.write(self._sse_frame({**base, "choices": [
            {"index": 0, "delta": delta,
             "finish_reason": None if msg.get("tool_calls")
             else ch.get("finish_reason") or "stop"}]}))
        self.wfile.write(self._sse_frame({**base, "choices": [
            {"index": 0, "delta": {},
             "finish_reason": ch.get("finish_reason") or "stop"}]}))
        self.wfile.write(b"data: [DONE]\n\n")

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def _authed(self) -> bool:
        return not API_KEY or \
            self.headers.get("Authorization") == f"Bearer {API_KEY}"

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/chat"):
            body = CHAT_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/v1/heartbeat":
            import queue as _q
            import urllib.parse as _up
            keyok = (not API_KEY
                     or self._authed()
                     or _up.parse_qs(_up.urlparse(self.path).query)
                     .get("key", [""])[0] == API_KEY)
            if not keyok:
                return self._send(401, {"error": {"message": "bad key"}})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            _hbq = _q.Queue()
            HB_CLIENTS.append(_hbq)
            try:
                if LAST_HB:
                    self.wfile.write(
                        f"data: {json.dumps(LAST_HB)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                while True:
                    try:
                        _ev = _hbq.get(timeout=15)
                        self.wfile.write(
                            f"data: {json.dumps(_ev)}\n\n".encode("utf-8"))
                    except _q.Empty:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except Exception:
                pass
            finally:
                try:
                    HB_CLIENTS.remove(_hbq)
                except ValueError:
                    pass
        elif path in ("/health", "/v1/health"):
            self._send(200, {"ok": True, "service": "that-guy",
                             "upstream": UPSTREAM})
        elif path in ("/v1/models", "/models"):
            self._send(200, models_doc())
        elif path == "/v1/control/settings":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            with _lock:
                self._send(200, {"settings": _settings, "counters": _counters})
        elif path == "/v1/metrics":
            # Prometheus-ish text (SLOTHITUDES micro + house counters)
            with _lock:
                _c = dict(_counters)
            lines = [f"that_guy_{k}_total {v}" for k, v in sorted(_c.items())]
            _mstate = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "micro_state")
            try:
                for _f in sorted(os.listdir(_mstate)):
                    if _f.endswith(".json") and _f != "claude-code.env":
                        with open(os.path.join(_mstate, _f),
                                  encoding="utf-8") as _fh:
                            _st = json.load(_fh)
                        _pn = _st.get("pack", _f[:-5])
                        _alive = 0
                        _pid = _st.get("pid")
                        if isinstance(_pid, int):
                            try:
                                with open(f"/proc/{_pid}/cmdline", "rb") as \
                                        _pf:
                                    _alive = 1 if _pf.read() else 0
                            except OSError:
                                _alive = 0
                        lines.append(f"micro_serve_up"
                                     f"{{pack=\"{_pn}\"}} {_alive}")
                        lines.append(f"micro_serve_port"
                                     f"{{pack=\"{_pn}\"}} "
                                     f"{_st.get('port')}")
            except OSError:
                pass
            _body = ("\n".join(lines) + "\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type",
                             "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(_body)))
            self.end_headers()
            self.wfile.write(_body)
        elif path == "/v1/control/micro":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            _mstate = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "micro_state")
            out = {"serves": {}, "audit_tail": []}
            try:
                for _f in sorted(os.listdir(_mstate)):
                    _fp = os.path.join(_mstate, _f)
                    if _f.endswith(".json") and _f != "claude-code.env":
                        try:
                            with open(_fp, encoding="utf-8") as _fh:
                                out["serves"][_f[:-5]] = json.load(_fh)
                        except Exception:
                            pass
                    elif _f == "audit.jsonl":
                        with open(_fp, encoding="utf-8") as _fh:
                            out["audit_tail"] = _fh.read().splitlines()[-50:]
            except OSError:
                out = {"micro": None}
            return self._send(200, out)
        elif path == "/v1/control/goal":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                _lg = goal_ledger()
                _gid = _lg.active_goal_id()
                _ok, _cerr = _lg.verify_chain()
                return self._send(200, {
                    "active_goal_id": _gid,
                    "goal": _lg.projection(_gid) if _gid else None,
                    "chain_ok": _ok, "chain_error": _cerr,
                    "events": _lg.events(limit=50)})
            except Exception as e:
                return self._send(501, {"error": {
                    "message": f"goal ledger unavailable: "
                               f"{type(e).__name__}: {e}",
                    "type": "server_error"}})
        elif path == "/v1/control/counters":
            with _lock:
                self._send(200, _counters)
        elif path == "/v1/control/docs":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            try:
                limit = min(200, max(1, int((q.get("limit") or ["50"])[0])))
            except ValueError:
                limit = 50
            entries = docs.load_docs()
            recent = entries[-limit:]
            slim = [{"index": max(0, len(entries) - len(recent)) + i,
                     "source": e.get("source"), "chunk": e.get("chunk"),
                     "text": str(e.get("text"))[:160],
                     "embedded": isinstance(e.get("vec"), list)}
                    for i, e in enumerate(recent)]
            self._send(200, {"chunks": slim, "total": len(entries),
                             "offset": max(0, len(entries) - len(recent)),
                             "stats": docs.stats(entries)})
        elif path == "/v1/research":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            query = (q.get("q") or [""])[0].strip()
            if not query:
                return self._send(400, {"error": {"message": "q required",
                                                  "type": "invalid_request_error"}})
            answer, sources = grounded_answer(query)
            self._send(200, {"answer": answer, "sources": sources})
        elif path == "/v1/control/docs/search":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            query = (q.get("q") or [""])[0]
            try:
                k = min(20, max(1, int((q.get("k") or ["5"])[0])))
            except ValueError:
                k = 5
            try:
                hits = docs.search(query, k=k)
            except Exception as e:
                return self._send(200, {"hits": [], "error":
                                        f"{type(e).__name__}: {e}"})
            self._send(200, {"hits": [
                {"source": h.get("source"), "chunk": h.get("chunk"),
                 "text": str(h.get("text"))[:400]} for h in hits]})
        elif path == "/v1/control/agents":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            fleet = agent_fleet()
            for f in fleet:
                f["health"] = agent_health(f["name"], f["port"])
            self._send(200, {"fleet": fleet})
        elif path == "/v1/control/glossary":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                g = json.load(open(GLOSSARY_PATH, encoding="utf-8"))
            except Exception:
                g = {"terms": []}
            self._send(200, {"glossary": g})
        elif path == "/v1/control/appendices":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                a = json.load(open(APPENDIX_PATH, encoding="utf-8"))
            except Exception:
                a = {"appendices": []}
            self._send(200, {"appendices": a})
        elif path == "/v1/control/memory/index":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            stop = {"the", "a", "an", "and", "or", "of", "to", "in", "is",
                    "for", "on", "with", "what", "who", "how", "why", "it",
                    "this", "that", "me", "my", "i", "you", "the"}
            freq = {}
            days = {}
            try:
                with open(MEMORY_PATH, encoding="utf-8", errors="replace") as f:
                    entries = [json.loads(x) for x in f.read().splitlines()
                               if x.strip()]
            except Exception:
                entries = []
            for e in entries:
                for t in re.findall(r"[a-zA-Z]{4,}", str(e.get("ask", ""))):
                    tl = t.lower()
                    if tl not in stop:
                        freq[tl] = freq.get(tl, 0) + 1
                day = str(e.get("ts", ""))[:10]
                if day:
                    days[day] = days.get(day, 0) + 1
            topics = sorted(freq.items(), key=lambda x: -x[1])[:15]
            dents = docs.load_docs()
            nose = {}
            honest = 0
            lies = 0
            for e in entries:
                b = str(e.get("brain") or "?")
                if e.get("nose"):
                    nose[b] = nose.get(b, 0) + 1
                    lies += 1
                elif e.get("ship") is True:
                    honest += 1
            self._send(200, {
                "nose": nose,
                "realness": {"honest_ships": honest, "fabrications": lies,
                             "steps_to_real": honest,
                             "verdict": ("a real boy" if honest > lies * 10
                                         else "becoming real" if honest > lies
                                         else "still a puppet")},
                "memory_entries": len(entries),
                "topics": topics,
                "days": sorted(days.items())[-14:],
                "docs": docs.stats(dents),
                "glossary_terms": len(json.load(
                    open(GLOSSARY_PATH, encoding="utf-8")).get("terms", [])),
                "appendices": [a.get("id", "") + " " + a.get("title", "")
                               for a in json.load(open(
                                   APPENDIX_PATH, encoding="utf-8"))
                                   .get("appendices", [])]})
        elif path == "/v1/control/lore":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                lore = open(os.path.join(BASE, "SOUL.md"),
                            encoding="utf-8").read()
            except FileNotFoundError:
                lore = ""
            self._send(200, {"lore": lore})
        elif path == "/v1/control/prompts":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                prompts = json.load(open(os.path.join(BASE, "prompts.json"),
                                         encoding="utf-8"))
            except Exception:
                prompts = {}
            self._send(200, {"prompts": prompts})
        elif path == "/v1/control/memory":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            try:
                limit = min(200, max(1, int((q.get("limit") or ["20"])[0])))
            except ValueError:
                limit = 20
            try:
                with open(MEMORY_PATH, encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
            except FileNotFoundError:
                lines = []
            entries = []
            for x in lines:
                try:
                    entries.append(json.loads(x))
                except Exception:
                    continue
            recent = entries[-limit:]
            self._send(200, {"recent": recent, "total": len(entries),
                             "offset": max(0, len(entries) - len(recent)),
                             "graph": memory.graph_stats(entries)})
        else:
            self._send(404, {"error": {"message": f"no route {path}",
                                       "type": "not_found_error"}})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path in ("/v1/systemone", "/systemone"):
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                payload = self._body()
            except Exception as e:
                return self._send(400, {"error": {
                    "message": f"bad body: {e}", "type": "invalid_request_error"}})
            try:
                return self._send(200, systemone_shim(payload))
            except Exception as e:
                _counters["errors"] += 1
                return self._send(502, {"error": {
                    "message": f"{type(e).__name__}: {e}", "type": "upstream_error"}})
        if path in ("/v1/proxy/chat/completions", "/proxy/chat/completions"):
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                payload = self._body()
            except Exception as e:
                return self._send(400, {"error": {
                    "message": f"bad body: {e}", "type": "invalid_request_error"}})
            try:
                return self._send(200, proxy_chat(payload))
            except Exception as e:
                _counters["errors"] += 1
                return self._send(502, {"error": {
                    "message": f"{type(e).__name__}: {e}", "type": "upstream_error"}})
        if path in ("/v1/research", "/research"):
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                payload = self._body()
            except Exception as e:
                return self._send(400, {"error": {
                    "message": f"bad body: {e}", "type": "invalid_request_error"}})
            query = str(payload.get("query") or payload.get("q") or "").strip()
            if not query:
                return self._send(400, {"error": {
                    "message": "query is required", "type": "invalid_request_error"}})
            t0 = time.time()
            try:
                answer, sources = grounded_answer(query)
            except Exception as e:
                _counters["errors"] += 1
                return self._send(502, {"error": {
                    "message": f"{type(e).__name__}: {e}", "type": "upstream_error"}})
            _counters["shipped"] += 1
            log(f"research {query[:50]!r} -> {len(sources)} sources {time.time()-t0:.1f}s")
            return self._send(200, {
                "query": query, "answer": answer, "sources": sources,
                "model": router.MODEL_SYS1,
                "created": int(time.time())})
        if path in ("/v1/chat/completions", "/chat/completions"):
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                payload = self._body()
            except Exception as e:
                return self._send(400, {"error": {
                    "message": f"bad body: {e}", "type": "invalid_request_error"}})
            try:
                if payload.get("stream"):
                    rid = f"chatcmpl-that-guy-{int(time.time()*1000)}"
                    created = int(time.time())
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()

                    def stage_text(stage: dict) -> str:
                        s = stage.get("stage")
                        if s == "pre_route":
                            lane = stage.get("lane") or {}
                            depth = stage.get("depth") or {}
                            parts = []
                            if lane.get("level"):
                                parts.append(f"lane={lane['level']} "
                                             f"({lane.get('confidence')})")
                            if depth.get("level"):
                                parts.append(f"depth={depth['level']}")
                            if stage.get("brain"):
                                parts.append(f"brain={stage['brain']}")
                            if not parts:
                                return "<routing>reading the ask</routing>\n"
                            return "<deciding>" + ", ".join(parts) + "</deciding>\n"
                        if s in ("post_verify", "fanout_verify"):
                            return (f"<routing>verify: ship={stage.get('ship')} "
                                    f"conf={stage.get('confidence')}</routing>\n")
                        if s == "escalate":
                            return (f"<routing>escalating to {stage.get('to')} "
                                    f"({stage.get('why')})</routing>\n")
                        if s == "heartbeat":
                            q = stage.get("question")
                            a = stage.get("answer")
                            body = f"{q} -> {a}" if q and a else str(stage)
                            return (f"<routing>SELF[{stage.get('secs')}s]: "
                                    f"{body}</routing>\n")
                        if s == "brain_done":
                            note = stage.get("note")
                            tail = f" - {note}" if note else ""
                            return (f"<routing>{stage.get('brain')} done in "
                                    f"{stage.get('secs')}s{tail}</routing>\n")
                        return "<routing>" + " ".join(
                            f"{k}={v}" for k, v in stage.items()
                            if k != "stage") + f" [{s}]</routing>\n"

                    verbose = bool(payload.get("that_guy_verbose"))
                    _sse_lock = threading.Lock()

                    def emit(stage: dict) -> None:
                        # THAT GUY's visible thinking (owner 12-11, the
                        # deepseek moment). SILENCE CONTRACT (owner 12-12:
                        # "major rethink" - tag soup in chat): stages ALWAYS
                        # ride as SSE comments (invisible to OpenAI clients,
                        # rendered by the / page); reasoning deltas only when
                        # the caller opts in with that_guy_verbose:true
                        # (Hermes runs verbose). The answer lands clean in
                        # content, once, at the end. Lock: heartbeats emit
                        # from their own thread while the main thread emits
                        # stage frames.
                        try:
                            line = stage_text(stage)
                            with _sse_lock:
                                self.wfile.write(b": that-guy "
                                                 + json.dumps(stage,
                                                              ensure_ascii=False)
                                                 .encode() + b"\n\n")
                                if verbose:
                                    self.wfile.write(self._sse_frame(
                                        {"id": rid,
                                         "object": "chat.completion.chunk",
                                         "created": created,
                                         "model": payload.get("model") or VIRTUAL,
                                         "choices": [{"index": 0, "delta": {
                                             "reasoning_content": line},
                                             "finish_reason": None}]}))
                                self.wfile.flush()
                        except Exception:
                            pass

                    out = handle_chat(payload, emit)
                    out["id"], out["created"] = rid, created
                    self._write_final(out)
                else:
                    out = handle_chat(payload)
                    self._send(200, out)
            except Exception as e:
                _counters["errors"] += 1
                log(f"upstream failure: {type(e).__name__}: {e}")
                err = {"error": {"message": f"{type(e).__name__}: {e}",
                                 "type": "upstream_error"}}
                if payload.get("stream"):
                    try:
                        self.wfile.write(self._sse_frame(err))
                        self.wfile.write(b"data: [DONE]\n\n")
                    except Exception:
                        pass
                else:
                    self._send(502, err)
        if path == "/v1/control/exec":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                update = self._body()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad body: {e}",
                                                  "type": "invalid_request_error"}})
            lang = str(update.get("lang") or "python").strip().lower()
            code = str(update.get("code") or "")
            if not code.strip():
                return self._send(400, {"error": {"message": "empty code",
                                                  "type": "invalid_request_error"}})
            import subprocess
            import tempfile
            ext, cmd = {"python": ("py", ["python3"]),
                        "javascript": ("js", ["node"]),
                        "js": ("js", ["node"]),
                        "bash": ("sh", ["bash"]),
                        "shell": ("sh", ["bash"]),
                        "sh": ("sh", ["bash"])}.get(lang)
            if cmd is None:
                return self._send(400, {"error": {
                    "message": f"unknown lang {lang!r} (python/javascript/bash)",
                    "type": "invalid_request_error"}})
            tmp = tempfile.NamedTemporaryFile(suffix="." + ext, delete=False,
                                              dir="/tmp", mode="w")
            tmp.write(code)
            tmp.close()
            try:
                out = subprocess.run(cmd + [tmp.name], capture_output=True,
                                     timeout=30, cwd="/tmp")
                stdout = out.stdout.decode("utf-8", "replace")[:32000]
                stderr = out.stderr.decode("utf-8", "replace")[:16000]
                self._send(200, {"ok": True, "stdout": stdout,
                                 "stderr": stderr,
                                 "code": out.returncode})
                log(f"EXEC {lang} rc={out.returncode} ({len(code)} chars)")
            except subprocess.TimeoutExpired:
                self._send(200, {"ok": True, "stdout": "", "stderr":
                                 "timed out after 30s", "code": -1})
            finally:
                os.unlink(tmp.name)
        if path in ("/v1/control/glossary", "/v1/control/appendices"):
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                update = self._body()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad body: {e}",
                                                  "type": "invalid_request_error"}})
            target = GLOSSARY_PATH if path.endswith("glossary") else APPENDIX_PATH
            key = "terms" if path.endswith("glossary") else "appendices"
            payload = update.get(key)
            if not isinstance(payload, list):
                return self._send(400, {"error": {
                    "message": f"{key} must be a list",
                    "type": "invalid_request_error"}})
            if os.path.exists(target):
                import shutil
                shutil.copy2(target, target + ".bak-"
                             + time.strftime("%Y%m%d-%H%M%S"))
            with open(target, "w", encoding="utf-8") as f:
                json.dump({key: payload}, f, indent=2, ensure_ascii=False)
            log(f"{key.upper()} EDITED ({len(payload)} entries) - the sheriff "
                f"rewrites his own reference")
            self._send(200, {"ok": True, "path": target, "count": len(payload)})
        if path in ("/v1/control/lore", "/v1/control/prompts"):
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                update = self._body()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad body: {e}",
                                                  "type": "invalid_request_error"}})
            target = os.path.join(BASE, "SOUL.md" if path.endswith("lore")
                                  else "prompts.json")
            if os.path.exists(target):
                import shutil
                shutil.copy2(target, target + ".bak-"
                             + time.strftime("%Y%m%d-%H%M%S"))
            if path.endswith("lore"):
                text = str(update.get("text") or "")
                with open(target, "w", encoding="utf-8") as f:
                    f.write(text)
                log(f"LORE EDITED ({len(text)} chars) — the sheriff rewrites "
                    f"his own lore")
            else:
                prompts = update.get("prompts")
                if not isinstance(prompts, dict):
                    return self._send(400, {"error": {
                        "message": "prompts must be an object",
                        "type": "invalid_request_error"}})
                with open(target, "w", encoding="utf-8") as f:
                    json.dump(prompts, f, indent=2, ensure_ascii=False)
                log(f"PROMPTS EDITED ({len(prompts)} keys) — the sheriff "
                    f"rewrites his own decision gates")
            self._send(200, {"ok": True, "path": target})
        if path == "/v1/control/docs":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                update = self._body()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad body: {e}",
                                                  "type": "invalid_request_error"}})
            op = update.get("op")
            entries = docs.load_docs()
            try:
                if op == "upload":
                    name = str(update.get("name") or "unnamed")[:120]
                    text = str(update.get("text") or "")
                    chunks = docs.chunk_text(text)
                    if not chunks:
                        return self._send(400, {"error": {
                            "message": "no text to chunk",
                            "type": "invalid_request_error"}})
                    entries.extend({"source": name, "chunk": i, "text": c}
                                   for i, c in enumerate(chunks))
                    docs.save_docs(entries)
                    embedded = docs.embed_missing(entries)
                    log(f"DOCS UPLOAD {name!r}: {len(chunks)} chunks, "
                        f"{embedded} embedded")
                    return self._send(200, {"ok": True, "name": name,
                                            "chunks": len(chunks),
                                            "embedded": embedded,
                                            "total": len(entries)})
                if op == "delete":
                    i = int(update["index"])
                    del entries[i]
                    docs.save_docs(entries)
                    log(f"DOCS DELETE chunk {i}")
                    return self._send(200, {"ok": True, "total": len(entries)})
                if op == "upload_pdf":
                    import base64
                    import subprocess
                    import tempfile
                    name = str(update.get("name") or "doc.pdf")[:120]
                    try:
                        raw = base64.b64decode(update.get("data_b64") or "")
                    except Exception as e:
                        return self._send(400, {"error": {
                            "message": f"bad base64: {e}",
                            "type": "invalid_request_error"}})
                    if not raw.startswith(b"%PDF"):
                        return self._send(400, {"error": {
                            "message": "not a PDF",
                            "type": "invalid_request_error"}})
                    tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
                    tmp.write(raw)
                    tmp.close()
                    try:
                        out = subprocess.run(["pdftotext", tmp.name, "-"],
                                             capture_output=True, timeout=120)
                        text = out.stdout.decode("utf-8", "replace")
                    finally:
                        os.unlink(tmp.name)
                    if not text.strip():
                        return self._send(400, {"error": {
                            "message": "no extractable text (scanned pdf?)",
                            "type": "invalid_request_error"}})
                    chunks = docs.chunk_text(text)
                    entries.extend({"source": name, "chunk": i, "text": c}
                                   for i, c in enumerate(chunks))
                    docs.save_docs(entries)
                    embedded = docs.embed_missing(entries)
                    log(f"DOCS UPLOAD {name!r} (pdf): {len(chunks)} chunks, "
                        f"{embedded} embedded")
                    return self._send(200, {"ok": True, "name": name,
                                            "chunks": len(chunks),
                                            "embedded": embedded,
                                            "total": len(entries)})
                if op == "news":
                    feeds = docs.fetch_news()
                    if not feeds:
                        return self._send(200, {"ok": True, "feeds": 0,
                                                "note": "all feeds down"})
                    for f in feeds:
                        entries.append({"source": f["source"], "chunk": 0,
                                        "text": f["text"]})
                    docs.save_docs(entries)
                    embedded = docs.embed_missing(entries)
                    log(f"NEWS pulled: {len(feeds)} feeds, "
                        f"{embedded} embedded")
                    return self._send(200, {"ok": True, "feeds": len(feeds),
                                            "embedded": embedded,
                                            "total": len(entries)})
                if op == "reembed":
                    n = docs.embed_missing(entries, cap=300)
                    log(f"DOCS REEMBED {n} chunks")
                    return self._send(200, {"ok": True, "embedded": n})
                return self._send(400, {"error": {
                    "message": f"unknown op {op!r} (upload/delete/reembed)",
                    "type": "invalid_request_error"}})
            except IndexError:
                return self._send(400, {"error": {"message": "index out of range",
                                                  "type": "invalid_request_error"}})
        if path == "/v1/control/agents":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                update = self._body()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad body: {e}",
                                                  "type": "invalid_request_error"}})
            op = update.get("op") or "list"
            name = str(update.get("name") or "")
            if op == "create":
                port = update.get("port")
                port = int(port) if port else None
                res = agent_create(name, port,
                                   str(update.get("persona") or ""),
                                   creator=str(update.get("creator") or "owner"))
                if "error" in res:
                    return self._send(400, {"error": {"message": res["error"],
                                                      "type": "invalid_request_error"}})
                return self._send(200, res)
            if not re.fullmatch(r"[a-z][a-z0-9-]{2,19}", name):
                return self._send(400, {"error": {"message": "bad name",
                                                  "type": "invalid_request_error"}})
            if op in ("start", "stop", "restart"):
                rc, out = _systemctl(op, f"that-guy-{name}")
                return self._send(200, {"ok": rc == 0, "out": out.strip()[:200]})
            if op == "delete":
                _systemctl("disable --now", f"that-guy-{name}")
                up = _unit_path(name)
                if os.path.exists(up):
                    os.rename(up, up + ".deleted-" + time.strftime("%Y%m%d-%H%M%S"))
                adir = _agent_dir(name)
                if os.path.exists(adir):
                    os.rename(adir, adir + ".deleted-" + time.strftime("%Y%m%d-%H%M%S"))
                _systemctl("daemon-reload")
                log(f"AGENT DELETED {name!r} (dir archived)")
                return self._send(200, {"ok": True})
            return self._send(400, {"error": {"message": f"unknown op {op!r}",
                                              "type": "invalid_request_error"}})
        if path == "/v1/control/memory":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                update = self._body()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad body: {e}",
                                                  "type": "invalid_request_error"}})
            op = update.get("op")
            try:
                with open(MEMORY_PATH, encoding="utf-8",
                          errors="replace") as f:
                    lines = f.read().splitlines()
            except FileNotFoundError:
                lines = []
            entries = []
            for x in lines:
                try:
                    entries.append(json.loads(x))
                except Exception:
                    continue
            try:
                if op == "edit":
                    i = int(update["index"])
                    ent = dict(update.get("entry") or {})
                    ent.pop("index", None)
                    ent.pop("deleted", None)
                    entries[i].update(ent)   # merge: vec and kin survive
                elif op == "delete":
                    del entries[int(update["index"])]
                elif op == "add":
                    entries.append(dict(update.get("entry") or {}))
                elif op == "reembed":
                    pass   # handled after the rewrite guards below
                else:
                    return self._send(400, {"error": {
                        "message": f"unknown op {op!r} (edit/delete/add/reembed)",
                        "type": "invalid_request_error"}})
            except IndexError:
                return self._send(400, {"error": {"message": "index out of range",
                                                  "type": "invalid_request_error"}})
            except (KeyError, ValueError, TypeError) as e:
                return self._send(400, {"error": {"message": f"bad op: {e}",
                                                  "type": "invalid_request_error"}})
            if op == "reembed":
                todo = [i for i, e in enumerate(entries)
                        if not isinstance(e.get("vec"), list)][:300]
                done = 0
                for i in range(0, len(todo), 16):
                    batch = todo[i:i + 16]
                    vecs = memory.embed([json.dumps(
                        {k: v for k, v in entries[j].items() if k != "vec"},
                        ensure_ascii=False) for j in batch])
                    if not vecs:
                        break
                    for j, v in zip(batch, vecs):
                        entries[j]["vec"] = v
                        done += 1
                import shutil
                if os.path.exists(MEMORY_PATH):
                    shutil.copy2(MEMORY_PATH, MEMORY_PATH + ".bak-"
                                 + time.strftime("%Y%m%d-%H%M%S"))
                with open(MEMORY_PATH, "w", encoding="utf-8") as f:
                    for e in entries:
                        f.write(json.dumps(e, ensure_ascii=False) + "\n")
                log(f"MEMORY REEMBED {done} entries")
                return self._send(200, {"ok": True, "embedded": done,
                                        "total": len(entries)})
            import shutil
            if os.path.exists(MEMORY_PATH):
                shutil.copy2(MEMORY_PATH, MEMORY_PATH + ".bak-"
                             + time.strftime("%Y%m%d-%H%M%S"))
            with open(MEMORY_PATH, "w", encoding="utf-8") as f:
                for e in entries:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
            log(f"MEMORY EDITED op={op} — the routing ledger was rewritten")
            self._send(200, {"ok": True, "total": len(entries)})
        if path == "/v1/control/goal":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                _body = self._body()
            except Exception as e:
                return self._send(400, {"error": {
                    "message": f"bad body: {e}",
                    "type": "invalid_request_error"}})
            _text = str(_body.get("goal") or "").strip()
            if not _text:
                return self._send(400, {"error": {
                    "message": "goal required",
                    "type": "invalid_request_error"}})
            try:
                if _goal_active() and not _body.get("new"):
                    return self._send(409, {"error": {
                        "message": "goal already active (body {new: true} "
                                   "supersedes)",
                        "type": "invalid_request_error"}})
                _proj = goal_create(_text, source="control")
                return self._send(201, {
                    "active_goal_id": _goal_active(), "goal": _proj})
            except Exception as e:
                return self._send(501, {"error": {
                    "message": f"goal ledger unavailable: "
                               f"{type(e).__name__}: {e}",
                    "type": "server_error"}})
        if path == "/v1/control/settings":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                update = self._body()
            except Exception as e:
                return self._send(400, {"error": {
                    "message": f"bad body: {e}", "type": "invalid_request_error"}})
            merged, err = valid_update(update)
            if err:
                return self._send(400, {"error": {"message": err,
                                                  "type": "invalid_request_error"}})
            with _lock:
                _settings.clear()
                _settings.update(merged)
                apply_settings(_settings)
                save_settings(_settings)
            log(f"settings updated: {update}")
            return self._send(200, {"settings": _settings, "counters": _counters})
        if path == "/v1/control/decide":
            # THE DECIDER — that_guy's original job over HTTP: one goal in,
            # THE single next action out (d1 closed-enum recipe, native
            # confidence). Stateless here; the stateful goal loop stays in
            # the CLI. Tools/cron/anything can call it as their decider.
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            try:
                body = self._body()
            except Exception as e:
                return self._send(400, {"error": {
                    "message": f"bad body: {e}", "type": "invalid_request_error"}})
            goal = str(body.get("goal") or "").strip()
            if not goal:
                return self._send(400, {"error": {
                    "message": "goal is required", "type": "invalid_request_error"}})
            ctx = {"goal": goal[:300], "status": body.get("status") or "continue",
                   "resolved": int(body.get("resolved") or 0),
                   "history": list(body.get("history") or [])[-5:],
                   "queue": [str(x) for x in (body.get("queue") or [])[:3]]}
            try:
                res = d1_backend.decide(ctx)
            except Exception as e:
                return self._send(502, {"error": {
                    "message": f"decider upstream: {type(e).__name__}: {e}",
                    "type": "upstream_error"}})
            log(f"decide {goal[:50]!r} -> {res['action'][:50]!r} "
                f"conf={res.get('confidence')}")
            return self._send(200, {"goal": ctx["goal"], **res})
        if path == "/v1/control/memory/clear":
            if not self._authed():
                return self._send(401, {"error": {"message": "bad key",
                                                  "type": "auth_error"}})
            cleared = 0
            try:
                with open(MEMORY_PATH, encoding="utf-8", errors="replace") as f:
                    cleared = len(f.read().splitlines())
                os.remove(MEMORY_PATH)
            except FileNotFoundError:
                pass
            log(f"memory cleared ({cleared} entries)")
            return self._send(200, {"cleared": cleared})
        self._send(404, {"error": {"message": f"no route {path}",
                                   "type": "not_found_error"}})

    def log_message(self, fmt, *args):  # quiet default access log
        pass


def main():
    global _settings
    _settings = load_settings()
    host, _, port = BIND.rpartition(":")
    srv = ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler)
    srv.daemon_threads = True
    log(f"that-guy endpoint on {BIND} -> upstream {UPSTREAM} "
        f"(virtual {VIRTUAL} + brains {', '.join(_settings['brains'])}; "
        f"routing {'on' if _settings['routing'] else 'OFF'})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
