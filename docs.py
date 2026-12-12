#!/usr/bin/env python3
"""that_guy docs — the knowledge base: uploaded documents, chunked,
embedded and searchable (BM25 + embedding graph, same legs as memory).

docs.jsonl holds one JSON per CHUNK: {source, chunk, text, vec?} — vec
rides nomic-embed via llama-swap's /embeddings, same lane as memory.
Embed lane down -> BM25-only search, honest about it; the router never
blocks on its own knowledge.

Owner 12-12: upload -> chunk -> embed -> search; the sheriff reads what
he is given.

Stdlib only.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request

import memory

DOCS_PATH = os.environ.get(
    "THAT_GUY_DOCS_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs.jsonl"))
CHUNK_SIZE = 1200     # chars per chunk
CHUNK_OVERLAP = 150   # chars of overlap on hard-split long paragraphs
EMBED_BATCH = 16


def chunk_text(text: str, size: int = CHUNK_SIZE,
               overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Paragraph-aware packing: blank-line paragraphs joined up to size;
    a paragraph longer than size is hard-split with overlap. Returns the
    chunk list (>=1 chunk for any non-blank text)."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    if not paras:
        return []
    chunks: list[str] = []
    cur = ""
    for para in paras:
        if len(para) > size:
            step = max(1, size - overlap)
            for i in range(0, len(para), step):
                piece = para[i:i + size]
                if cur:
                    chunks.append(cur)
                    cur = ""
                chunks.append(piece)
            continue
        if len(cur) + len(para) + 2 <= size:
            cur = (cur + "\n\n" + para).strip()
        else:
            if cur:
                chunks.append(cur)
            cur = para
    if cur:
        chunks.append(cur)
    return chunks


def load_docs() -> list[dict]:
    try:
        with open(DOCS_PATH, encoding="utf-8", errors="replace") as f:
            return [json.loads(x) for x in f.read().splitlines() if x.strip()]
    except FileNotFoundError:
        return []
    except Exception:
        return []


def save_docs(entries: list[dict]) -> None:
    if os.path.exists(DOCS_PATH):
        import shutil
        shutil.copy2(DOCS_PATH, DOCS_PATH + ".bak-"
                     + time.strftime("%Y%m%d-%H%M%S"))
    with open(DOCS_PATH, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def embed_missing(entries: list[dict], cap: int = 200) -> int:
    """Embed chunks that lack a vec (best effort, batched). Returns the
    number embedded; lane down -> 0, chunks stay searchable via BM25."""
    todo = [i for i, e in enumerate(entries) if not isinstance(e.get("vec"), list)]
    todo = todo[:cap]
    done = 0
    for i in range(0, len(todo), EMBED_BATCH):
        batch = todo[i:i + EMBED_BATCH]
        vecs = memory.embed([entries[j]["text"] for j in batch])
        if not vecs:
            break
        for j, v in zip(batch, vecs):
            entries[j]["vec"] = v
            done += 1
    if done:
        save_docs(entries)
    return done


def search(query: str, k: int = 5) -> list[dict]:
    """Hybrid BM25 + graph search over doc chunks. Graph leg only when
    every chunk carries a vec (mixed store -> lexical, honest)."""
    entries = load_docs()
    if not entries:
        return []
    full_graph = all(isinstance(e.get("vec"), list) for e in entries)
    hits, _mode = memory.recall(query, entries, k=k, key="text",
                                use_graph=full_graph)
    return hits


def stats(entries: list[dict] | None = None) -> dict:
    entries = entries if entries is not None else load_docs()
    vecs = sum(1 for e in entries if isinstance(e.get("vec"), list))
    return {"chunks": len(entries),
            "embedded": vecs,
            "sources": len({e.get("source") for e in entries})}
