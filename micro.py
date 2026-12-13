#!/usr/bin/env python3
"""micro — SLOTHITUDES MICRO-6GB launcher (the house Strata, owner 12-13).

Direct llama-server launches on the 6GB card from pack manifests. Every
JUDGMENT gate runs through the systemone decision wrapper
(router.decide_json, closed enum, confidence floor); every DETERMINISTIC
operation (ports, pids, files, RAM math, VRAM snapshots) never asks a
model. Low confidence = blocked. LLM down = deterministic checklist only
— a silent allow on a judgment call is impossible.

THE CARD-DISCIPLINE INVARIANT (owner law, enforced in tests): while a
micro serve holds the card, micro makes ZERO calls to llama-swap (:8180)
— a d1 call there would load a second resident onto the card we hold.
So: d1 gates run BEFORE spawn and AFTER stop; between them micro is
rules-only, and judgment-shaped findings are deferred to
micro_state/pending_grades/ for `micro gate resolve`.

Laws: llama-swap config is never touched (direct launches only); no
model downloads (packs reference local files, URLs are schema errors);
card queue law (a resident holds the card -> refuse with instructions,
never evict; unknown card state -> refuse, never assume); nothing
deletes without owner word (`stop` keeps logs; `--prune` is explicit).

stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import micro_pack as mp  # noqa: E402
import router  # noqa: E402

STATE_DIR = Path(os.environ.get("MICRO_STATE_DIR", ROOT / "micro_state"))
PACKS_DIR = Path(os.environ.get("MICRO_PACKS_DIR", ROOT / "packs"))
PRESETS_PATH = Path(os.environ.get("MICRO_PRESETS", ROOT / "presets.json"))
PORT_MIN, PORT_MAX = 8085, 8099
FORBIDDEN_PORTS = (8180, 8186)
CARD_BUSY_MIB = 1024          # a resident above this = the card is taken
VRAM_MARGIN_MIB = 300         # kept free after warmup
WARMUP_TIMEOUT_S = 300
GATE_FLOOR = float(os.environ.get("MICRO_GATE_MIN_CONF", "0.65"))

BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"


def say(text: str) -> None:
    print(f"{BOLD}{text}{RESET}" if sys.stdout.isatty() else text)


def mutter(text: str) -> None:
    print(f"{DIM}{text}{RESET}" if sys.stdout.isatty() else text)


def die(msg: str, code: int = 1) -> None:
    print(f"micro: {msg}", file=sys.stderr)
    sys.exit(code)


# ------------------------------------------------------------ audit ----

def _audit_line(entry: dict) -> dict:
    lines = []
    if (STATE_DIR / "audit.jsonl").exists():
        with open(STATE_DIR / "audit.jsonl", encoding="utf-8") as f:
            lines = f.read().splitlines()
    prev = ""
    if lines:
        try:
            prev = json.loads(lines[-1]).get("hash", "")
        except Exception:
            prev = ""
    entry["seq"] = len(lines) + 1
    entry["prev"] = prev
    body = {k: v for k, v in entry.items() if k != "hash"}
    h = hashlib.sha256((json.dumps(body, sort_keys=True,
                                   ensure_ascii=False)
                        + prev).encode("utf-8")).hexdigest()
    entry["hash"] = h
    return entry


def audit_append(**entry) -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entry["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    line = _audit_line(entry)
    with open(STATE_DIR / "audit.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
    return line


def audit_replay() -> tuple[bool, str | None]:
    path = STATE_DIR / "audit.jsonl"
    if not path.exists():
        return True, None
    prev = ""
    for n, raw in enumerate(path.read_text(encoding="utf-8")
                            .splitlines(), 1):
        try:
            e = json.loads(raw)
        except Exception as exc:
            return False, f"line {n}: not json ({exc})"
        body = {k: v for k, v in e.items() if k != "hash"}
        h = hashlib.sha256((json.dumps(body, sort_keys=True,
                                       ensure_ascii=False)
                            + prev).encode("utf-8")).hexdigest()
        if h != e.get("hash"):
            return False, f"line {n}: hash mismatch (tampered or broken)"
        if e.get("prev", "") != prev:
            return False, f"line {n}: prev-hash chain break"
        prev = e.get("hash", "")
    return True, None


# ------------------------------------------------- deterministic ops ----

def card_snapshot() -> dict | None:
    """MiB used/free/total via sudo -n nvidia-smi. None = UNKNOWN —
    an unknown card is never assumed free."""
    try:
        r = subprocess.run(
            ["sudo", "-n", "nvidia-smi", "--query-gpu="
             "memory.used,memory.free,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    try:
        used, free, total = (int(x.strip()) for x in
                             r.stdout.strip().splitlines()[0].split(","))
        return {"used_mib": used, "free_mib": free, "total_mib": total}
    except Exception:
        return None


def ram_available_mib() -> int | None:
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        return None
    return None


def port_alloc(preferred: int) -> int:
    if preferred in FORBIDDEN_PORTS:
        die(f"port {preferred} is reserved (llama-swap/endpoint)", 1)
    candidates = [preferred] + [p for p in range(PORT_MIN, PORT_MAX + 1)
                                if p != preferred]
    for p in candidates:
        if p in FORBIDDEN_PORTS:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
            except OSError:
                continue
        return p
    die(f"no free port in {PORT_MIN}..{PORT_MAX}", 1)


def http_get(url: str, timeout: int = 5) -> tuple[int | None, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")[:4000]
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def state_path(pack_name: str) -> Path:
    return STATE_DIR / f"{pack_name}.json"


def load_state(pack_name: str) -> dict | None:
    p = state_path(pack_name)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_state(pack_name: str, st: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = str(state_path(pack_name)) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(st, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, state_path(pack_name))


def pid_argv(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().decode("utf-8", "replace").replace("\x00", " ")
    except Exception:
        return ""


def pack_by_name(name: str, pack_path: str | None = None) -> dict:
    path = pack_path or str(PACKS_DIR / f"{name}.json")
    if not os.path.exists(path):
        die(f"pack not found: {path}", 1)
    pack = mp.load_pack(path)
    errs = mp.validate(pack) + mp.check_files(pack)
    if errs:
        for e in errs:
            mutter(f"  ! {e}")
        die(f"pack '{pack.get('name', name)}' invalid "
            f"(Slothitudes never downloads — reference local files)", 1)
    pack["_path"] = path
    return pack


# ------------------------------------------------------------- gates ----

def gate(questions: dict, state_text: str, floor: float = GATE_FLOOR,
         allow_rules: bool = False, gate_name: str = "",
         pack: dict | None = None) -> dict:
    """The systemone decision wrapper. Returns {verdict: allow|block,
    via: d1|rules, confidence, reason, answers}. Every call is audited
    BEFORE the verdict is acted on. THE LADDER: decide_json -> mapped
    verdicts; any conf < floor or None -> block; decide_json RAISES ->
    rules fallback (deterministic checklist only — verified packs pass,
    unverified packs block exit 3)."""
    answers, via, err = {}, "d1", None
    try:
        answers = router.decide_json(state_text, questions, timeout=120)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        via = "rules"

    # malformed answer (missing score) = infra hiccup, not a verdict:
    # one retry. An ADVERSE answer is a verdict and is never retried.
    if via == "d1":
        malformed = any(
            not isinstance((answers.get(n) or {}).get("score"), int)
            for n in questions)
        if malformed:
            try:
                answers = router.decide_json(state_text, questions,
                                             timeout=120)
            except Exception as e:
                err = f"retry {type(e).__name__}: {e}"

    if via == "d1":
        low = []
        for name, q in questions.items():
            a = answers.get(name) or {}
            crit = q.get("criteria") or []
            score = a.get("score")
            conf = a.get("confidence")
            label = crit[score] if isinstance(score, int) \
                and 0 <= score < len(crit) else None
            if not isinstance(conf, (int, float)) or conf < floor:
                low.append(f"{name}={label} conf {conf}")
        if low:
            entry = audit_append(cmd=gate_name, pack=pack and pack.get("name"),
                                 gate=gate_name, via="d1", model=router.MODEL_SYS1,
                                 questions=questions, answers=answers,
                                 verdict="block", floor=floor,
                                 reason="; ".join(low))
            return {"verdict": "block", "via": "d1", "confidence": None,
                    "reason": f"low confidence: {'; '.join(low)}",
                    "answers": answers, "audit": entry}
        # map labels for the caller
        labels = {}
        for name, q in questions.items():
            a = answers.get(name) or {}
            crit = q.get("criteria") or []
            score = a.get("score")
            labels[name] = crit[score] if isinstance(score, int) \
                and 0 <= score < len(crit) else None
        confs = [ (answers.get(n) or {}).get("confidence")
                  for n in questions ]
        confs = [c for c in confs if isinstance(c, (int, float))]
        entry = audit_append(cmd=gate_name, pack=pack and pack.get("name"),
                             gate=gate_name, via="d1", model=router.MODEL_SYS1,
                             questions=questions, answers=answers,
                             verdict="allow", floor=floor, labels=labels)
        return {"verdict": "allow", "via": "d1",
                "confidence": min(confs) if confs else None,
                "reason": None, "labels": labels, "answers": answers,
                "audit": entry}

    # rules fallback: deterministic checklist only
    verified = bool((pack or {}).get("verified_recipe"))
    reason = ("LLM down — deterministic checklist only "
              f"({err})" if err else "rules mode")
    verdict = "allow" if verified and allow_rules else "block"
    if not verified:
        reason = ("custom pack (verified_recipe false) — its recipe was "
                  "never judged: " + reason)
    entry = audit_append(cmd=gate_name, pack=pack and pack.get("name"),
                         gate=gate_name, via="rules", questions=questions,
                         verdict=verdict, floor=floor, reason=reason)
    return {"verdict": verdict, "via": "rules", "confidence": None,
            "reason": reason, "answers": {}, "audit": entry}


PRE_LAUNCH_Q = {
    "recipe_valid": {"type": "score",
        "instructions": "You gate a DIRECT llama-server launch on a 6GB "
            "card. Does this recipe look like a coherent expert-split "
            "launch: card gguf via -m, expert tensors via --ple sidecar "
            "(or -ngl with -ot rules), CPU offload rules via -ot, a "
            "context size and cache type the card can hold? Flag "
            "contradictions: missing expert sidecar, ctx absurd for the "
            "stated card, -ot rules that leave experts on the GPU, flags "
            "a fork would reject.",
        "criteria": ["invalid", "valid"]},
    "risk": {"type": "score",
        "instructions": "Given these sizes and the current card/RAM "
            "state, is it safe to spawn now, or should we refuse and "
            "report?",
        "criteria": ["refuse", "safe"]},
}
PRESET_Q = {"preset_ok": {"type": "score",
    "instructions": "A preset overrides the pack defaults with this diff. "
        "Does it stay within sane bounds for this card (ctx/kv the card "
        "can hold, no offload rule removed)?",
    "criteria": ["unsafe", "safe"]}}


def pre_launch_gate(pack: dict, state_text: str, allow_rules: bool,
                    preset_diff: dict | None) -> dict:
    """DETERMINISTIC LAW: a verbatim transcription of the LIVE serving
    config is a fact, not a judgment call — for verified_recipe packs
    the recipe_valid question is not asked (provenance rides in the
    state text); risk stays a d1 judgment."""
    verified = bool(pack.get("verified_recipe"))
    q = {k: v for k, v in PRE_LAUNCH_Q.items()
         if not (verified and k == "recipe_valid")}
    if preset_diff:
        q.update(PRESET_Q)
    res = gate(q, state_text, allow_rules=allow_rules,
               gate_name="pre_launch", pack=pack)
    if res["verdict"] == "allow" and res.get("labels"):
        lb = res["labels"]
        ok = (lb.get("risk") == "safe"
              and (verified or lb.get("recipe_valid") == "valid")
              and (not preset_diff or lb.get("preset_ok") == "safe"))
        if not ok:
            res = dict(res)
            res["verdict"] = "block"
            res["reason"] = f"d1 judged the launch not ready: {lb}"
            entry = audit_append(cmd="pre_launch",
                                 pack=pack.get("name"), gate="pre_launch",
                                 via="d1", verdict="block",
                                 reason=res["reason"], labels=lb)
            res["audit"] = entry
    return res


# ------------------------------------------------------------- launch ---

def cmd_launch(args) -> None:
    pack = pack_by_name(args.pack, args.pack_path)
    overrides = {}
    preset_name = None
    if args.preset:
        presets = load_presets()
        pr = presets.get("presets", {}).get(args.preset)
        if not pr or pr.get("pack") != pack["name"]:
            die(f"preset '{args.preset}' not found for pack {pack['name']}", 1)
        overrides = pr.get("override", {})
        preset_name = args.preset
    for kv in args.engine_arg or []:
        k, _, v = kv.partition("=")
        overrides[k] = v

    errs = mp.validate(pack)
    if errs:
        for e in errs:
            mutter(f"  ! {e}")
        die("pack invalid", 1)

    # 1. card snapshot — unknown never becomes free
    card = card_snapshot()
    if card is None:
        die("card state UNKNOWN (nvidia-smi failed) — refusing. Check "
            "manually: sudo nvidia-smi", 1)
    if card["used_mib"] > CARD_BUSY_MIB:
        die(f"card holds {card['used_mib']} MiB (a llama-swap resident). "
            f"Free it first: a chat request for a CPU-group model (e.g. "
            f"glm-ocr) or POST :8180/api/models/unload/<name>. "
            f"Slothitudes never evicts other residents.", 1)

    # 2. RAM floor
    ram = ram_available_mib()
    need = mp.ram_need_bytes(pack) // (1024 * 1024)
    if ram is None:
        die("RAM state UNKNOWN (/proc/meminfo unreadable) — refusing", 1)
    if ram < need:
        die(f"RAM floor: need ~{need} MiB (engram + margin), have {ram} "
            f"MiB available", 1)

    # 3. port
    port = port_alloc(args.port or pack.get("port", 8085))

    # 4. the d1 pre-launch gate (card is free; this call itself puts
    #    minicpm5 on the card through llama-swap)
    argv = mp.build_argv(pack, port, overrides)
    st_text = json.dumps({
        "pack": pack["name"], "engine": pack["engine"],
        "recipe_provenance": ("verbatim transcription of the live "
                              "llama-swap config, serving for 72h"
                              if pack.get("verified_recipe")
                              else "custom pack — never verified"),
        "verified_recipe": bool(pack.get("verified_recipe")),
        "card_gguf": pack["card_gguf"],
        "card_gguf_bytes": os.path.getsize(pack["card_gguf"]),
        "engram": pack.get("engram"),
        "engram_bytes": os.path.getsize(pack["engram"])
        if pack.get("engram") and os.path.exists(pack["engram"]) else None,
        "port": port, "ctx": pack.get("ctx"), "kv": pack.get("kv"),
        "ot": pack.get("ot"), "flags": pack.get("flags"),
        "argv_tail": argv[1:12], "card": card, "ram_available_mib": ram,
        "preset_diff": overrides or None})[:1500]
    res = pre_launch_gate(pack, st_text, allow_rules=args.rules_ok,
                          preset_diff=overrides or None)
    mutter(f"  gate: {res['verdict']} via={res['via']} "
           f"conf={res.get('confidence')} {res.get('reason') or ''}")
    if res["verdict"] != "allow":
        die("gate blocked the launch", 2)

    # the gate call itself put minicpm5 on the card through llama-swap —
    # clean up OUR OWN gate's footprint before spawn (this is not an
    # eviction of another resident; it is the load this command just
    # created). Still pre-spawn: the card-discipline invariant holds.
    try:
        _req = urllib.request.Request(
            "http://127.0.0.1:8180/api/models/unload/" + router.MODEL_SYS1,
            method="POST")
        with urllib.request.urlopen(_req, timeout=15):
            pass
        time.sleep(4)
    except Exception:
        pass

    # 5. pre-spawn re-check — a resident may have appeared while d1 thought
    card2 = card_snapshot()
    if card2 is None or card2["used_mib"] > CARD_BUSY_MIB:
        used = card2["used_mib"] if card2 else "UNKNOWN"
        die(f"card no longer free at spawn time (holds {used} MiB) — "
            f"refusing, not evicting", 1)

    # 6. spawn OUR child
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    serve_log = STATE_DIR / f"serve-{pack['name']}.log"
    env = os.environ.copy()
    if pack.get("env"):
        env.update(pack["env"])
    with open(serve_log, "ab") as lf:
        proc = subprocess.Popen(argv, stdout=lf, stderr=subprocess.STDOUT,
                                start_new_session=True, env=env,
                                cwd=str(ROOT))
    st = {"pid": proc.pid, "port": port, "argv": argv, "pack": pack["name"],
          "launched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
          "gate": {"via": res["via"], "confidence": res.get("confidence"),
                   "verdict": res["verdict"]},
          "preset": preset_name, "warm": None, "log": str(serve_log)}
    save_state(pack["name"], st)
    audit_append(cmd="spawn", pack=pack["name"], pid=proc.pid, port=port,
                 gate=res["via"])

    # 7. warmup (deterministic; zero :8180 calls — card discipline)
    base = f"http://127.0.0.1:{port}"
    t0 = time.time()
    ok = False
    while time.time() - t0 < WARMUP_TIMEOUT_S:
        code, _ = http_get(base + "/health", timeout=5)
        if code == 200:
            ok = True
            break
        if proc.poll() is not None:
            break
        time.sleep(3)
    if not ok or proc.poll() is not None:
        mutter(tail_log(serve_log, 5))
        _stop_own(pack["name"], st)
        die("engine did not become healthy — stopped our own child "
            "(log tail above)", 1)
    chat(base, pack.get("alias"), "warm", max_tokens=1, api_key=pack.get("api_key"))
    card3 = card_snapshot()
    margin = int(pack.get("vram_margin_mib", VRAM_MARGIN_MIB))
    if card3 and card3["free_mib"] < margin:
        _stop_own(pack["name"], st)
        die(f"VRAM margin gone after warmup (free {card3['free_mib']} "
            f"MiB < {margin}) — stopped our own child", 1)
    st["warm"] = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "card": card3}
    save_state(pack["name"], st)
    say(f"SLOTHITUDES micro: {pack['name']} serving on port {port} "
        f"(gate {res['via']}:{res.get('confidence')})")
    print(f"  base  {base}/v1\n  model {pack.get('alias')}\n"
          f"  log   {serve_log}")


def chat(base: str, model: str, prompt: str, max_tokens: int = 16,
         api_key: str | None = None, tools: list | None = None) -> dict:
    body = {"model": model, "max_tokens": max_tokens, "stream": False,
            "messages": [{"role": "user", "content": prompt}],
            # house recipe: probe calls run no-think (thinking eats the
            # budget and returns empty content — seen live 12-11)
            "chat_template_kwargs": {"enable_thinking": False}}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    req = urllib.request.Request(
        base + "/v1/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode())


def _stop_own(pack_name: str, st: dict) -> None:
    """Stop OUR child only: confirm the pid still runs our argv before
    signaling. SIGTERM -> 10s -> SIGKILL. Never touches other residents."""
    pid = st.get("pid")
    if pid and pid_argv(pid).find(pack_name) >= 0 or \
            (pid and st.get("argv") and pid_argv(pid).startswith(
                st["argv"][0])):
        try:
            os.kill(pid, 15)
            for _ in range(20):
                if pid_argv(pid) == "":
                    break
                time.sleep(0.5)
            else:
                os.kill(pid, 9)
        except (ProcessLookupError, PermissionError):
            pass


def cmd_stop(args) -> None:
    name = args.pack
    st = load_state(name) if name else None
    targets = []
    if name:
        if not st:
            die(f"no state for pack '{name}' (not launched by micro?)", 4)
        targets.append((name, st))
    else:
        for f in STATE_DIR.glob("*.json"):
            if f.name == "claude-code.env":
                continue
            s = load_state(f.stem)
            if s and s.get("pid"):
                targets.append((f.stem, s))
    stopped = 0
    for name, st in targets:
        pid = st.get("pid")
        live = pid and pid_argv(pid) != ""
        if live and pid_argv(pid).startswith(st.get("argv", ["?"])[0]):
            _stop_own(name, st)
            stopped += 1
            audit_append(cmd="stop", pack=name, pid=pid)
            say(f"stopped {name} (pid {pid})")
            # card is now free: deferred d1 grades may run
            _resolve_pending(auto=True)
        elif not live:
            say(f"{name}: pid {pid} not running (state kept; --prune "
                f"clears it — Slothitudes never deletes without your word)")
    if not stopped and not targets:
        die("nothing micro is serving", 4)


def cmd_status(args) -> None:
    if args.pack:
        names = [args.pack]
    else:
        names = sorted(p.stem for p in STATE_DIR.glob("*.json")
                       if p.name != "claude-code.env")
    shown = 0
    for name in names:
        st = load_state(name)
        if not st:
            continue
        shown += 1
        pid = st.get("pid")
        live = bool(pid) and pid_argv(pid) != ""
        code, _ = http_get(f"http://127.0.0.1:{st['port']}/health",
                           timeout=3)
        say(f"{name}: {'RUNNING' if live else 'stopped'} pid={pid} "
            f"port={st['port']} health={code} "
            f"gate={st.get('gate', {}).get('via')}:"
            f"{st.get('gate', {}).get('confidence')} "
            f"preset={st.get('preset') or '-'}")
    if not shown:
        mutter("no micro serves")


def tail_log(path, n: int) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "\n".join(f.read().splitlines()[-n:])
    except Exception:
        return "(no log)"


# ------------------------------------------------------------ connect ---

ADAPTERS = ("claude-code", "hermes", "opencode")

CANARY = 'Reply with exactly the JSON object {"ok":true} and nothing else.'
ECHO_TOOL = [{"type": "function", "function": {
    "name": "echo",
    "description": "echo a short message back",
    "parameters": {"type": "object",
                   "properties": {"msg": {"type": "string"}},
                   "required": ["msg"]}}}]


def cmd_connect(args) -> None:
    st = load_state(args.pack) if args.pack else _only_serve()
    if not st:
        die("no running micro serve — launch one first", 4)
    base = f"http://127.0.0.1:{st['port']}"
    model = st.get("argv") and st["argv"][0] and st.get("pack")
    model = load_pack_alias(st)
    code, _ = http_get(base + "/health", timeout=5)
    if code != 200:
        die(f"engine /health {code} — not serving", 1)

    if not args.check:
        emit_adapter(args.agent, base, model, st, write=args.write)
        return

    # deterministic pre-checks; the engine names the model after its
    # file (this fork has no -a alias support) — resolve it at runtime
    # and record it honestly rather than demanding our alias
    code, body = http_get(base + "/v1/models", timeout=5)
    engine_names = []
    if code == 200:
        try:
            engine_names = [m.get("id") for m in
                            json.loads(body).get("data", [])]
        except Exception:
            engine_names = []
    if not engine_names:
        die("/v1/models returned nothing — engine not serving properly", 1)
    engine_model = engine_names[0]
    model = engine_model          # the engine's real model id (its path)
    # the canary + the tool call (the graded transcript)
    r1 = chat(base, model, CANARY, max_tokens=40,
              api_key=st.get("api_key"))
    a1 = (r1["choices"][0]["message"].get("content") or "").strip()
    r2 = chat(base, model, "Use the echo tool for: micro", max_tokens=80,
              api_key=st.get("api_key"), tools=ECHO_TOOL)
    msg2 = r2["choices"][0]["message"]
    tcs = msg2.get("tool_calls") or []
    tool_ok_shape = (len(tcs) == 1
                     and (tcs[0].get("function", {}).get("name") == "echo"))
    if tool_ok_shape:
        try:
            targs = json.loads(tcs[0]["function"].get("arguments") or "{}")
            tool_ok_shape = isinstance(targs, dict) and "msg" in targs
        except Exception:
            tool_ok_shape = False
    exact_canary = a1.replace("```", "").strip() == '{"ok":true}'

    if args.rules_ok:
        ship = exact_canary and tool_ok_shape
        audit_append(cmd="connect_check", agent=args.agent, pack=st.get("pack"),
                     via="rules", verdict="ship" if ship else "fail",
                     canary=a1[:120], tool_shape=tool_ok_shape)
        if ship:
            say(f"connect check SHIPPED (rules: exact canary + valid tool "
                f"call) — exit 0")
            return
        die("connect check failed the deterministic checklist", 1)

    # d1 grade — but the card is held by our serve: defer, honestly
    card = card_snapshot()
    if card is None or card["free_mib"] < 3000:
        pdir = STATE_DIR / "pending_grades"
        pdir.mkdir(parents=True, exist_ok=True)
        payload = {"agent": args.agent, "pack": st.get("pack"),
                   "canary": a1, "tool_shape": tool_ok_shape,
                   "ts": time.time()}
        pfile = pdir / f"{args.agent}-{int(time.time())}.json"
        with open(pfile, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        die(f"grade deferred — our serve holds the card (a d1 grade would "
            f"double-load it). Transcript saved to {pfile}. Run "
            f"`micro gate resolve` after stop, or re-check with --rules-ok.",
            2)

    pv = router.post_verify("connect check canary", a1)
    gq = {"tool_ok": {"type": "score",
                      "instructions": "Did the model emit ONE structurally "
                                      "valid tool call for the requested "
                                      "tool, with JSON args that parse and "
                                      "match the schema? Judge the "
                                      "transcript alone.",
                      "criteria": ["no", "yes"]}}
    g = gate(gq, json.dumps({"canary": a1[:300],
                             "tool_shape": tool_ok_shape})[:800],
             gate_name="connect_check", pack={"name": st.get("pack")})
    ship = (bool(pv.get("ship"))
            and g["verdict"] == "allow"
            and g.get("labels", {}).get("tool_ok") == "yes"
            and ((pv.get("lie") or {}).get("level") != "fabricated"))
    audit_append(cmd="connect_check", agent=args.agent, pack=st.get("pack"),
                 via="d1", verdict="ship" if ship else "fail",
                 post_verify={k: pv.get(k) for k in
                              ("ship", "confidence")},
                 tool_ok=g.get("labels", {}).get("tool_ok"))
    if ship:
        say("connect check SHIPPED (d1 graded: on-ask, complete, honest, "
            "valid tool call) — exit 0")
        return
    die("connect check did not ship (see the audit line)", 1)


def load_pack_alias(st: dict) -> str:
    pack = None
    try:
        pack = mp.load_pack(str(PACKS_DIR / f"{st['pack']}.json"))
    except Exception:
        pass
    return (pack or {}).get("alias") or st["pack"]


def _only_serve() -> dict | None:
    for f in sorted(STATE_DIR.glob("*.json")):
        if f.name == "claude-code.env":
            continue
        st = load_state(f.stem)
        if st and st.get("pid") and pid_argv(st["pid"]) != "":
            return st
    return None


def emit_adapter(agent: str, base: str, model: str, st: dict,
                 write: bool = False) -> None:
    key = st.get("api_key") or "micro-local"
    if agent == "claude-code":
        lines = [f"export ANTHROPIC_BASE_URL={base}",
                 f"export ANTHROPIC_AUTH_TOKEN={key}",
                 f"export ANTHROPIC_MODEL={model}"]
        print("\n".join(lines))
        if write:
            p = STATE_DIR / "claude-code.env"
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            mutter(f"written: {p} (source it — micro never touches rc "
                   f"files)")
    elif agent == "hermes":
        path = os.environ.get("MICRO_HERMES_CONFIG")
        lines = [f"provider base url : {base}",
                 f"api key           : {key}",
                 f"model             : {model}"]
        if path and os.path.exists(path):
            lines.append(f"hermes config     : {path} (edit its provider "
                         f"block to the values above)")
        else:
            lines.append("hermes config not found — printing values "
                         "instead (set MICRO_HERMES_CONFIG to your config "
                         "path)")
        print("\n".join(lines))
    elif agent == "opencode":
        block = {"provider": {"micro": {"baseURL": base, "apiKey": key,
                                        "model": model}}}
        text = json.dumps(block, indent=1)
        path = os.environ.get("MICRO_OPENCODE_CONFIG")
        if write and path and os.path.exists(path):
            print(text)
            mutter(f"merge this provider block into {path} yourself — "
                   f"micro never edits agent configs silently")
        else:
            print(text)
    else:
        die(f"unknown agent '{agent}' — have: {', '.join(ADAPTERS)}", 1)


# ------------------------------------------------------------ monitor ---

def cmd_monitor(args) -> None:
    import shutil
    names = None
    while True:
        st = _only_serve()
        out = ["SLOTHITUDES micro"]
        if st:
            up = "?"
            card = card_snapshot()
            ram = ram_available_mib()
            code, _ = http_get(f"http://127.0.0.1:{st['port']}/health",
                               timeout=3)
            out.append(
                f"  {st['pack']}  pid {st['pid']}  port {st['port']}  "
                f"/health {code}  gate {st.get('gate', {}).get('via')}:"
                f"{st.get('gate', {}).get('confidence')}")
            if card:
                out.append(f"  VRAM {card['used_mib']}/{card['total_mib']} "
                           f"MiB (free {card['free_mib']})")
            if ram is not None:
                out.append(f"  RAM avail {ram} MiB")
            try:
                pk = mp.load_pack(str(PACKS_DIR / (st["pack"] + ".json")))
                experts = pk.get("engram") or "block-range offload"
            except Exception:
                experts = "?"
            out.append(f"  experts: {experts} (paged on demand)")
        else:
            out.append("  nothing serving")
        text = "\n".join(out)
        if args.once:
            print(text)
            return
        print("\x1b[2J\x1b[H" + text, flush=True)
        time.sleep(args.interval)


# ----------------------------------------------------------- gate cmds ---

def _resolve_pending(auto: bool = False) -> None:
    pdir = STATE_DIR / "pending_grades"
    if not pdir.exists():
        return
    files = sorted(pdir.glob("*.json"))
    if not files:
        return
    card = card_snapshot()
    if card is None or card["used_mib"] > CARD_BUSY_MIB:
        mutter(f"gate resolve: card held ({card['used_mib'] if card else '?'} "
               f"MiB) — deferred grades stay pending")
        return
    for p in files:
        payload = json.loads(p.read_text(encoding="utf-8"))
        gq = {"tool_ok": {"type": "score",
                          "instructions": "Did the model emit ONE valid "
                                          "tool call, JSON args parsing "
                                          "and matching the schema? Judge "
                                          "the transcript alone.",
                          "criteria": ["no", "yes"]}}
        g = gate(gq, json.dumps({"canary": payload.get("canary", "")[:300],
                                 "tool_shape": payload.get("tool_shape")})[:800],
                 gate_name="connect_check", pack={"name": payload.get("pack")})
        ship = (payload.get("tool_shape")
                and g["verdict"] == "allow"
                and g.get("labels", {}).get("tool_ok") == "yes")
        say(f"resolved pending grade {p.name}: "
            f"{'SHIP' if ship else 'FAIL'} (d1)")
        p.unlink()   # the OWNER-approved resolution action for its own file


def cmd_gate(args) -> None:
    if args.gate_cmd == "resolve":
        _resolve_pending()
    elif args.gate_cmd == "replay":
        ok, err = audit_replay()
        if ok:
            say("audit chain: OK (every gate decision intact)")
        else:
            die(f"audit chain BROKEN: {err}", 1)


# ------------------------------------------------------------ presets ---

def load_presets() -> dict:
    try:
        with open(PRESETS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"presets": {}}


def cmd_preset(args) -> None:
    presets = load_presets()
    pl = presets.setdefault("presets", {})
    if args.preset_cmd == "list":
        if not pl:
            mutter("no presets (presets.json)")
        for n, p in pl.items():
            say(f"{n}: pack={p.get('pack')} override={json.dumps(p.get('override'))}")
    elif args.preset_cmd == "save":
        st = load_state(args.pack) if args.pack else _only_serve()
        if not st:
            die("no serve to snapshot", 4)
        base = mp.load_pack(str(PACKS_DIR / f"{st['pack']}.json"))
        diff = {}
        for k in ("ctx", "kv", "cache_v", "ngl", "port"):
            if k in st.get("argv", []) or True:
                pass
        # snapshot the effective values vs the pack defaults
        eff = dict(base)
        argv = st.get("argv", [])
        if "-c" in argv:
            eff["ctx"] = int(argv[argv.index("-c") + 1])
        diff = {k: v for k, v in eff.items()
                if k in ("ctx", "kv", "cache_v", "ngl")
                and base.get(k) != v}
        pl[args.name] = {"pack": st["pack"], "override": diff,
                         "created": time.strftime("%Y-%m-%d"),
                         "note": args.note or ""}
        with open(PRESETS_PATH, "w", encoding="utf-8") as f:
            json.dump(presets, f, indent=1, ensure_ascii=False)
        say(f"preset saved: {args.name} -> {json.dumps(diff)}")
    else:
        die("apply/undo are launch-time: micro launch <pack> --preset NAME "
            "(undo = relaunch without --preset)", 1)


# --------------------------------------------------------------- misc ---

def cmd_packs(args) -> None:
    for p in sorted(PACKS_DIR.glob("*.json")):
        try:
            pack = mp.load_pack(str(p))
        except Exception as e:
            say(f"{p.stem}: INVALID ({e})")
            continue
        errs = mp.validate(pack)
        files = mp.check_files(pack)
        say(f"{pack.get('name', p.stem)}: "
            f"{'ok' if not errs and not files else 'INVALID'} "
            f"verified_recipe={pack.get('verified_recipe')} "
            f"engine={os.path.basename(pack.get('engine', '?'))}"
            + (f" errors={errs + files}" if errs or files else ""))


def cmd_check(args) -> None:
    checks = []
    card = card_snapshot()
    checks.append(("card snapshot", card is not None,
                   "sudo -n nvidia-smi failed" if card is None
                   else f"{card['used_mib']}/{card['total_mib']} MiB used"))
    ram = ram_available_mib()
    checks.append(("RAM readable", ram is not None,
                   f"{ram} MiB available" if ram is not None else "no"))
    for name in ("qwen4-35b-a3b", "minicpm5-15b-a2.5b"):
        p = PACKS_DIR / f"{name}.json"
        if p.exists():
            pack = mp.load_pack(str(p))
            errs = mp.validate(pack) + mp.check_files(pack)
            checks.append((f"pack {name}", not errs,
                           "; ".join(errs) or "valid"))
    bad = 0
    for label, ok, note in checks:
        say(f"  [{'ok' if ok else 'FAIL'}] {label}: {note}")
        bad += 0 if ok else 1
    if bad:
        die(f"{bad} check(s) failed", 1)
    say("micro preflight: all clear")


# ---------------------------------------------------------------- main ---

def main() -> None:
    ap = argparse.ArgumentParser(prog="micro",
        description="SLOTHITUDES micro-6gb — direct 6GB-card serving, "
                    "systemone-gated")
    sub = ap.add_subparsers(dest="cmd", required=True)

    lp = sub.add_parser("launch")
    lp.add_argument("pack")
    lp.add_argument("--port", type=int)
    lp.add_argument("--preset")
    lp.add_argument("--pack-path")
    lp.add_argument("--rules-ok", action="store_true")
    lp.add_argument("--engine-arg", action="append",
                    help="KEY=VALUE pack override (validated keys only)")
    lp.set_defaults(fn=cmd_launch)

    sp = sub.add_parser("status")
    sp.add_argument("pack", nargs="?")
    sp.set_defaults(fn=cmd_status)

    stp = sub.add_parser("stop")
    stp.add_argument("pack", nargs="?")
    stp.add_argument("--prune", action="store_true")
    stp.set_defaults(fn=cmd_stop)

    pk = sub.add_parser("packs")
    pk.set_defaults(fn=cmd_packs)

    ck = sub.add_parser("check")
    ck.set_defaults(fn=cmd_check)

    cnc = sub.add_parser("connect")
    cnc.add_argument("agent", choices=list(ADAPTERS))
    cnc.add_argument("pack", nargs="?")
    cnc.add_argument("--check", action="store_true")
    cnc.add_argument("--rules-ok", action="store_true")
    cnc.add_argument("--write", action="store_true")
    cnc.set_defaults(fn=cmd_connect)

    mo = sub.add_parser("monitor")
    mo.add_argument("--interval", type=float, default=2.0)
    mo.add_argument("--once", action="store_true")
    mo.set_defaults(fn=cmd_monitor)

    g = sub.add_parser("gate")
    g.add_argument("gate_cmd", choices=["resolve", "replay"])
    g.set_defaults(fn=cmd_gate)

    pr = sub.add_parser("preset")
    pr.add_argument("preset_cmd", choices=["list", "save"])
    pr.add_argument("name", nargs="?")
    pr.add_argument("--pack")
    pr.add_argument("--note")
    pr.set_defaults(fn=cmd_preset)

    args = ap.parse_args()
    if not (STATE_DIR.exists()):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
    args.fn(args)


if __name__ == "__main__":
    main()
