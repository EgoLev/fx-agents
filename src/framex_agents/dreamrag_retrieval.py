"""Embeddings and retrieval for DreamRAG (System overview: box "Embeddings" in part 1, and steps ① ② ④ of
"Route 3 · search" in part 2). Ported unchanged in its arithmetic from applications/dreamrag/retrieval.py
(20 November 2026), so the recorded runs of evaluation/dreamrag replay to the same lines.

Every message is embedded as a passage "date speaker: text"; no model decides anything here.
  hash     offline feature hashing of words and character trigrams (the default, no network). A lexical
           stand-in for a neural embedding: it finds shared words, not meaning.
  <model>  a provider's embedding model (for example sentence-transformers/all-minilm-l6-v2), called through
           the OpenAI-compatible /embeddings endpoint next to the configured chat endpoint. The benchmark
           records these vectors per dataset and replays them (evaluation/dreamrag).
Optional forgetting curve (MemoryBank): a score is weighted by 0.5 + 0.5 * exp(-age / S), S in days.
Step ③ (the rules label each line) is in dreamrag_pipeline.
"""
from datetime import date
import hashlib
import json
import math
import os
import re

VERSION = "dreamrag-retrieval-1"
DIM = 512
CANDIDATES, PICK, LAMBDA = 20, 8, 0.5
STOP = set("""a an the i me my we our you your he she it they them their is am are was were be been
to of in on at for with and or but so do does did have has had this that these those what which who
how where when now just""".split())


def tokens(text):
    words = [w for w in re.findall(r"[a-z0-9']+", text.lower()) if w not in STOP]
    grams = [w[i:i + 3] for w in words if len(w) > 3 for i in range(len(w) - 2)]
    return words + grams


def normalise(vector):
    length = math.sqrt(sum(x * x for x in vector))
    return [x / length for x in vector] if length else vector


def hash_embed(text, dim=DIM):
    vector = [0.0] * dim
    counts = {}
    for token in tokens(text):
        counts[token] = counts.get(token, 0) + 1
    for token, n in counts.items():
        h = hashlib.md5(token.encode()).digest()
        index = int.from_bytes(h[:4], "little") % dim
        sign = 1.0 if h[4] & 1 else -1.0
        vector[index] += sign * (1.0 + math.log(n)) * (2.0 if " " not in token and len(token) > 3 else 1.0)
    return normalise(vector)


def passage(date_text, speaker, text):
    """What is embedded for a message: its date, its speaker and its text."""
    return f"{date_text} {speaker}: {text}"


def provider_embed(texts, model, provider):
    """A provider's embedding model through the OpenAI-compatible /embeddings endpoint beside the chat endpoint.
    Returns (vectors, usage)."""
    from framex.provider import request  # bounded HTTPS; keys never enter records
    endpoint = re.sub(r"/(chat/completions|responses)$", "", provider["endpoint"].rstrip("/")) + "/embeddings"
    key = os.environ.get(provider.get("key_env") or "OPENAI_API_KEY")
    if not key:
        raise ValueError(f"{provider.get('key_env')} is not set: the embedding model {model} needs the provider's key")
    out, usage = [], {"prompt_tokens": 0, "cost": 0.0}
    for start in range(0, len(texts), 64):
        raw = request(endpoint, method="POST", headers={"Authorization": "Bearer " + key},
                      payload={"model": model, "input": texts[start:start + 64]}, timeout=120, max_bytes=16 * 1024 * 1024)
        envelope = json.loads(raw)
        out += [normalise(d["embedding"]) for d in sorted(envelope["data"], key=lambda d: d["index"])]
        used = envelope.get("usage") or {}
        usage["prompt_tokens"] += used.get("prompt_tokens", 0) or 0
        usage["cost"] += float(used.get("cost", 0) or 0)
    return out, usage


def embed(texts, embedder="hash", provider=None):
    """Vectors for texts with the profile's embedder (hash, or a model name with a provider configuration)."""
    if embedder == "hash":
        return [hash_embed(t) for t in texts]
    if provider is None:
        raise ValueError(f"the embedding model {embedder} needs a provider configuration")
    return provider_embed(texts, embedder, provider)[0]


def cosine(a, b):
    """Both vectors have unit length, so the dot product is the cosine."""
    return sum(x * y for x, y in zip(a, b))


def days_between(a, b):
    return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days


def search(query_vector, vectors, k=CANDIDATES, *, threshold=0.0, dates=None, today=None, strength=None):
    """① the k messages most similar to the query: [(key, score)], best first; ties go to the earlier message
    (keys are uN). With a strength S, the forgetting curve weights each score by its message's age."""
    scored = []
    for key, vector in vectors.items():
        score = cosine(query_vector, vector)
        if strength:
            age = max(days_between(dates[key], today), 0)
            score *= 0.5 + 0.5 * math.exp(-age / strength)
        if score >= threshold:
            scored.append((score, key))
    scored.sort(key=lambda s: (-s[0], int(s[1][1:])))
    return [(key, round(score, 4)) for score, key in scored[:k]]


def mmr(candidates, vectors, pick=PICK, lam=LAMBDA):
    """② Maximal Marginal Relevance (Carbonell and Goldstein 1998), lambda 0.5 as in VL07: keep the passages
    that differ from each other. lambda * relevance - (1 - lambda) * highest similarity to one already kept."""
    chosen, rest = [], list(candidates)
    while rest and len(chosen) < pick:
        def value(item):
            key, relevance = item
            similar = max((cosine(vectors[key], vectors[c]) for c, _ in chosen), default=0.0)
            return lam * relevance - (1 - lam) * similar
        best = max(rest, key=value)
        chosen.append(best)
        rest.remove(best)
    return chosen


def lost_in_the_middle(ranked):
    """④ reorder: rank 1 first, rank 2 last, the weakest in the middle: 1, 3, 5, ..., 4, 2 (Liu et al. 2023)."""
    front, back = ranked[0::2], ranked[1::2]
    return front + back[::-1]


def retrieve(query, passages, k=CANDIDATES, pick=PICK):
    """①, ② and ④ over texts embedded on the spot with hash, keys uN: [(key, score)] in the order to show them."""
    vectors = {key: hash_embed(text) for key, text in passages.items()}
    return lost_in_the_middle(mmr(search(hash_embed(query), vectors, k), vectors, pick))


def estimate_tokens(text):
    """About four characters per token for English; the provider's count is recorded too."""
    return max(1, math.ceil(len(text) / 4))
