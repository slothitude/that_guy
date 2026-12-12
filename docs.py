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
EMBED_BATCH = 1   # llama-swap's embedding slot 500s on multi-doc batches
                  # (seen live 12-12: 3 news texts = instant 500, singles fine)


def chunk_text(text: str, size: int = CHUNK_SIZE,
               overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Sentence-aware chunking (owner 12-12 audit: "are we chunking
    correctly" - the old packer cut mid-sentence with no cross-boundary
    overlap). Sentences are packed to `size`; every chunk after the first
    opens with the tail sentences of the previous one (true `overlap`),
    so no fact ever sits only on a boundary. Returns >=1 chunks."""
    text = text or ""
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", text) if x.strip()]
    if not sentences:
        return []
    # long sentences are hard-split first (rare; overlap still applies)
    fixed: list[str] = []
    for sent in sentences:
        if len(sent) <= size:
            fixed.append(sent)
            continue
        step = max(1, size - overlap)
        for i in range(0, len(sent), step):
            piece = sent[i:i + size].strip()
            if piece:
                fixed.append(piece)
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    tail: list[str] = []          # last sentences of the previous chunk
    for sent in fixed:
        if cur and cur_len + len(sent) + 1 > size:
            chunks.append(" ".join(cur))
            tail = cur[-2:] if len(cur) > 1 else cur
            tlen = sum(len(t) + 1 for t in tail)
            cur, cur_len = [], 0
            for t in tail:        # overlap: reopen with the previous tail
                if cur_len + len(t) + 1 > size:
                    continue
                cur.append(t)
                cur_len += len(t) + 1
        cur.append(sent)
        cur_len += len(sent) + 1
    if cur:
        chunks.append(" ".join(cur))
    # drop pure-overlap duplicates (a chunk that adds nothing new)
    out = [c for i, c in enumerate(chunks)
           if i == 0 or c != chunks[i - 1]]
    return out or [text[:size]]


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
        vecs = memory.embed([entries[j]["text"][:1300] for j in batch])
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


NEWS_FEEDS = [
    ("9News", "https://www.9news.com.au/rss"),
    ("ABC News Australia", "https://www.abc.net.au/news/feed/2942460/rss.xml"),
    ("Guardian Australia", "https://www.theguardian.com/au/rss"),
    ("Crikey", "https://www.crikey.com.au/feed/"),
    ("Canberra Times", "https://www.canberratimes.com.au/rss.xml"),
    ("PerthNow", "https://www.perthnow.com.au/feed"),
    ("Business News WA", "https://www.businessnews.com.au/rssfeed/latest.rss"),
    ("IBTimes AU", "https://www.ibtimes.com.au/rss"),
    ("Goulburn Post", "https://www.goulburnpost.com.au/rss.xml"),
    ("Ozzie News", "https://ozzienews.com/feed/"),
    ("Independent Australia", "https://feeds.feedburner.com/IndependentAustralia"),
    ("Australian Newsagency Blog", "https://www.newsagencyblog.com.au/feed/"),
    ("The Australian Jewish News", "https://ajn.timesofisrael.com/feed/"),
    ("The Shovel", "https://www.theshovel.com.au/feed/rss"),
]


def fetch_news(per_feed: int = 6) -> list[dict]:
    """Pull the AU news RSS feeds (rsscatalog.com/Australian+News list) and
    render each feed as a doc-ready text block. Stdlib XML parsing; dead
    feeds are skipped silently - the lane never blocks."""
    import xml.etree.ElementTree as ET
    out = []
    for name, url in NEWS_FEEDS:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (that-guy news lane)"})
            with urllib.request.urlopen(req, timeout=15) as r:
                root = ET.fromstring(r.read())
            lines = []
            for it in root.findall(".//item")[:per_feed]:
                t = (it.findtext("title") or "").strip()
                if not t:
                    continue
                pd = (it.findtext("pubDate") or "").strip()
                d = (it.findtext("description") or "").strip()
                # strip HTML: raw href/attribute blobs are token-dense and
                # blew the embed context ceiling (seen live 12-12)
                import re as _re
                t = _re.sub(r"<[^>]+>", " ", t)
                d = _re.sub(r"<[^>]+>", " ", d)
                t = _re.sub(r"\s+", " ", t).strip()
                d = _re.sub(r"\s+", " ", d).strip()
                line = f"- {t}" + (f" [{pd}]" if pd else "")
                if d:
                    line += "\n  " + d[:200]
                lines.append(line)
            if lines:
                stamp = time.strftime("%Y-%m-%d %H:%M")
                for ci, ct in enumerate(chunk_text(
                        f"{name} - {len(lines)} stories (fetched {stamp}):\n"
                        + "\n".join(lines))):
                    out.append({"source": f"news: {name}", "chunk": ci,
                                "text": ct})
        except Exception:
            continue
    return out


def stats(entries: list[dict] | None = None) -> dict:
    entries = entries if entries is not None else load_docs()
    vecs = sum(1 for e in entries if isinstance(e.get("vec"), list))
    return {"chunks": len(entries),
            "embedded": vecs,
            "sources": len({e.get("source") for e in entries})}
