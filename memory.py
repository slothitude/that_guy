#!/usr/bin/env python3
"""that_guy memory — BM25 + an embedding graph over the routing ledger.

The ledger (memory.jsonl) holds one JSON per routing outcome: {ts, ask,
lane, depth, brain, ship, conf}. On top of it:

  BM25    Okapi over tokenized asks, stdlib only — the lexical leg.
  GRAPH   embeddings from llama-swap (nomic-embed via /embeddings), one
          vector per entry; every node keeps edges to its k nearest
          neighbours above a cosine floor — a node knows its kin. The
          graph is the semantic leg: "3 similar coding asks shipped on
          qwen4" is one hop away even when no word overlaps.

recall(query) merges both legs — BM25 hits + graph neighbours of the
query's nearest nodes — as short outcome lines for the prepass state.
Embeddings down -> BM25-only recall and a note; the router never blocks
on its own memory.

Stdlib only (embeddings ride llama-swap's OpenAI-compatible /embeddings).
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.request

EMBED_MODEL = os.environ.get("THAT_GUY_EMBED_MODEL", "nomic-embed")
EMBED_URL = os.environ.get(
    "THAT_GUY_EMBED_URL",
    os.environ.get("THAT_GUY_LLM_URL", "http://192.168.0.33:8180/v1")
    .rstrip("/") + "/embeddings")
NN_K = 3          # graph edges kept per node
EDGE_FLOOR = 0.55  # min cosine for a graph edge
RECALL_K = 5

_vecs: dict[int, list[float]] = {}   # entry index -> embedding (session cache)
_embed_ok = True
_embed_retry_at = 0.0   # self-healing lane: 60s cooldown after a failure,
                        # never a permanent latch (news/ingest need it)


def tokenize(text: str) -> list[str]:
    return re.findall(r"\w+", (text or "").lower())


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def embed(texts: list[str]) -> list[list[float]] | None:
    """Embeddings from llama-swap; None when the lane is down (honest).
    A failure cools the lane down for 60s - it self-heals, because the
    first embed after a llama-swap model swap often times out."""
    global _embed_ok, _embed_retry_at
    if not _embed_ok and time.time() < _embed_retry_at:
        return None
    try:
        body = json.dumps({"model": EMBED_MODEL, "input": texts}).encode()
        req = urllib.request.Request(EMBED_URL, data=body,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=45) as r:
            data = json.loads(r.read().decode())["data"]
        _embed_ok = True
        return [d["embedding"] for d in data]
    except Exception:
        _embed_ok = False
        _embed_retry_at = time.time() + 60
        return None


def bm25_scores(query: str, entries: list[dict],
                key: str = "ask") -> list[tuple[int, float]]:
    """Okapi BM25 (k1=1.5, b=0.75) over the text field `key` (the ledger
    recalls on "ask"; the docs store searches on "text"). Missing corpus
    -> []."""
    q = [t for t in tokenize(query) if t]
    docs = [tokenize(e.get(key) or "") for e in entries]
    if not q or not docs:
        return []
    n = len(docs)
    avgdl = (sum(len(d) for d in docs) / n) or 1.0
    df = {}
    for d in docs:
        for t in set(d):
            df[t] = df.get(t, 0) + 1
    k1, b = 1.5, 0.75
    scores = []
    for i, d in enumerate(docs):
        s = 0.0
        for t in q:
            if t not in d:
                continue
            idf = math.log((n - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5) + 1.0)
            tf = d.count(t)
            s += idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * len(d) / avgdl))
        scores.append((i, s))
    return [(i, s) for i, s in sorted(scores, key=lambda x: -x[1]) if s > 0]


def recall(query: str, entries: list[dict], k: int = RECALL_K,
           embedder=None, key: str = "ask",
           use_graph: bool = True) -> tuple[list[dict], str]:
    """Hybrid recall: BM25 lexical + embedding-graph neighbours of the
    query's nearest nodes. `key` picks the text field; use_graph=False
    forces lexical-only (mixed stores). Returns (entry list, mode note)."""
    if not entries:
        return [], "empty ledger"
    hits: dict[int, None] = {}
    for i, _ in bm25_scores(query, entries, key)[:k]:
        hits[i] = None
    mode = "bm25"
    vecs = embedder or embed
    if use_graph and entries and any(isinstance(e.get("vec"), list) for e in entries):
        qv = (vecs([query]) or [None])[0] if vecs else None
        if qv:
            mode = "bm25+graph"
            near = sorted(((i, _cos(qv, e["vec"]))
                           for i, e in enumerate(entries)
                           if isinstance(e.get("vec"), list)),
                          key=lambda x: -x[1])[:k]
            for i, sim in near:
                if sim < EDGE_FLOOR:
                    continue
                hits[i] = None
                # one graph hop: this node's kin
                for j, sim2 in graph_edges(entries, i)[:NN_K]:
                    if sim2 >= EDGE_FLOOR:
                        hits[j] = None
    idxs = sorted(hits)[:max(k * 2, 6)]
    return [entries[i] for i in idxs], mode


def graph_edges(entries: list[dict], i: int) -> list[tuple[int, float]]:
    """Neighbours of node i above the floor, nearest first (its kin)."""
    vi = entries[i].get("vec")
    if not isinstance(vi, list):
        return []
    sims = []
    for j, e in enumerate(entries):
        if j == i or not isinstance(e.get("vec"), list):
            continue
        sims.append((j, _cos(vi, e["vec"])))
    return [(j, s) for j, s in sorted(sims, key=lambda x: -x[1])[:NN_K]
            if s >= EDGE_FLOOR]


def graph_stats(entries: list[dict]) -> dict:
    nodes = sum(1 for e in entries if isinstance(e.get("vec"), list))
    edges = sum(len(graph_edges(entries, i))
                for i, e in enumerate(entries) if isinstance(e.get("vec"), list))
    return {"nodes": nodes, "edges": edges // 2, "embed_lane": _embed_ok}
