"""micro_pack.py — SLOTHITUDES MICRO-6GB pack format (pure logic).

A pack = a folder manifest describing a DIRECT llama-server launch on the
6GB card: the card-side GGUF, the optional engram expert sidecar, the
engine path, and the exact flags. Slothitudes NEVER downloads: every file
reference must exist on disk, and any http(s):// reference is a schema
error (owner law).

micro never invents flags: build_argv emits the manifest's recipe
VERBATIM (the two shipped packs are transcribed byte-for-byte from the
known-good llama-swap recipes — read-only — and carry
verified_recipe: true).

stdlib only. No network, no subprocess — everything here is testable
without a GPU.
"""

import json
import os
import re

NO_DOWNLOAD_RE = re.compile(r"^https?://", re.I)

REQUIRED_KEYS = ("name", "engine", "alias", "card_gguf", "port", "ctx",
                 "kv", "np", "threads", "fa", "flags", "ot",
                 "vram_need_mib", "ram_need_mib")
OPTIONAL_KEYS = ("engram", "env", "ngl", "cache_v", "batch", "ubatch",
                 "api_key", "verified_recipe", "notes", "vram_margin_mib",
                 "draft_gguf", "spec_type", "spec_draft_n_max", "draft_ngl")
INT_KEYS = ("port", "ctx", "np", "threads", "vram_need_mib",
            "ram_need_mib")
FORBIDDEN_PORTS = (8180, 8186)   # llama-swap + the that_guy endpoint

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def load_pack(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def validate(pack: dict) -> list[str]:
    errs = []
    for k in REQUIRED_KEYS:
        if k not in pack:
            errs.append(f"missing key: {k}")
    for k in pack:
        if k.startswith("_"):
            continue   # internal keys (_path etc) set by the loader
        if k not in REQUIRED_KEYS and k not in OPTIONAL_KEYS:
            errs.append(f"unknown key: {k}")
    for k in INT_KEYS:
        if k in pack and not isinstance(pack[k], int):
            errs.append(f"key must be int: {k}")
    if pack.get("port") in FORBIDDEN_PORTS:
        errs.append(f"port {pack['port']} is reserved (llama-swap/endpoint)")
    for k in ("engine", "card_gguf", "engram"):
        v = pack.get(k)
        if isinstance(v, str) and NO_DOWNLOAD_RE.match(v):
            errs.append(f"{k} is a URL — Slothitudes never downloads "
                        f"(owner law); reference a local file")
    if pack.get("env"):
        if not isinstance(pack["env"], dict):
            errs.append("env must be a dict")
        else:
            for ek in pack["env"]:
                if not ENV_KEY_RE.match(str(ek)):
                    errs.append(f"bad env key: {ek}")
    if not isinstance(pack.get("flags", []), list) or \
            not isinstance(pack.get("ot", []), list):
        errs.append("flags and ot must be lists")
    for f in ("flags", "ot"):
        for item in pack.get(f, []):
            if not isinstance(item, str):
                errs.append(f"{f} entries must be strings")
    return errs


def check_files(pack: dict) -> list[str]:
    """File existence (deterministic; the missing-file message carries
    the owner law)."""
    errs = []
    for k in ("engine", "card_gguf", "engram", "draft_gguf"):
        v = pack.get(k)
        if v and not os.path.exists(v):
            errs.append(f"missing file: {v} — Slothitudes never downloads "
                        f"(owner law)")
    return errs


def build_argv(pack: dict, port: int, overrides: dict | None = None
               ) -> list[str]:
    """The launch argv, VERBATIM from the manifest (+ validated
    overrides). Never invents, reorders semantically, or 'optimizes'."""
    p = dict(pack)
    for k, v in (overrides or {}).items():
        p[k] = v
    argv = [p["engine"], "-m", p["card_gguf"], "--port", str(port)]
    argv.extend(p.get("flags", []))
    for o in p.get("ot", []):
        argv.extend(("-ot", o))
    if p.get("engram"):
        argv.extend(("--ple", p["engram"]))
    if p.get("ngl") is not None:
        argv.extend(("-ngl", str(p["ngl"])))
    argv.extend(("-c", str(p["ctx"])))
    argv.extend(("--cache-type-k", p["kv"]))
    if p.get("cache_v"):
        argv.extend(("--cache-type-v", p["cache_v"]))
    argv.extend(("-np", str(p["np"])))
    argv.extend(("-t", str(p["threads"])))
    argv.extend(("-fa", p["fa"]))
    if p.get("batch"):
        argv.extend(("-b", str(p["batch"])))
    if p.get("ubatch"):
        argv.extend(("-ub", str(p["ubatch"])))
    if p.get("api_key"):
        argv.extend(("--api-key", p["api_key"]))
    # speculative decoding (SLOTHITUDES drafting, owner 12-13)
    if p.get("draft_gguf"):
        argv.extend(("--model-draft", p["draft_gguf"]))
        if p.get("spec_type"):
            argv.extend(("--spec-type", p["spec_type"]))
        if p.get("spec_draft_n_max"):
            argv.extend(("--spec-draft-n-max", str(p["spec_draft_n_max"])))
        if p.get("draft_ngl") is not None:
            argv.extend(("-ngl-draft", str(p["draft_ngl"])))
    return argv


def ram_need_bytes(pack: dict) -> int:
    """Engram pages experts into system RAM; +4 GiB margin for KV,
    activations and the OS."""
    engram = 0
    if pack.get("engram") and os.path.exists(pack["engram"]):
        engram = os.path.getsize(pack["engram"])
    return engram + 4 * 1024 ** 3


def env_for(pack: dict) -> dict | None:
    """Popen env additions (e.g. LD_LIBRARY_PATH); None = inherit."""
    return pack.get("env") or None
