import asyncio
import hashlib
import math
import re
from collections import Counter

import httpx

from .schema import Fragment
from .settings import Settings
from .storage import Store


def tokens(text: str) -> list[str]:
    result = []
    for word in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.lower()):
        if "\u3400" <= word[0] <= "\u9fff":
            result.extend(word)
            result.extend(word[index:index + 2] for index in range(len(word) - 1))
        else:
            result.append(word)
    return result


class Retriever:
    def __init__(self, store: Store, settings: Settings):
        self.store = store
        self.settings = settings
        self.vector_key = hashlib.sha256(f"{settings.embedding_url}\n{settings.embedding_model}".encode()).hexdigest()
        self.mode = "hybrid" if settings.embedding_url and settings.embedding_model else "keyword"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        headers = {"Authorization": f"Bearer {self.settings.embedding_key}"} if self.settings.embedding_key else {}
        async with httpx.AsyncClient(timeout=45, headers=headers) as client:
            result = await client.post(f"{self.settings.embedding_url.rstrip('/')}/embeddings",
                                       json={"model": self.settings.embedding_model, "input": texts})
            result.raise_for_status()
            ordered = sorted(result.json()["data"], key=lambda item: item["index"])
        vectors = [item["embedding"] for item in ordered]
        if len(vectors) != len(texts) or not vectors or not vectors[0]:
            raise ValueError("向量返回数量或维度不匹配。")
        if any(len(vector) != len(vectors[0]) or not all(math.isfinite(value) for value in vector) for vector in vectors):
            raise ValueError("向量数据不一致。")
        return vectors

    async def find(self, query: str, paper_ids: list[str], limit: int = 12) -> list[Fragment]:
        rows = await asyncio.to_thread(self.store.fragments, paper_ids)
        if not rows:
            return []
        lexical = self.lexical(query, [row[0] for row in rows])
        if self.mode == "hybrid":
            try:
                missing = [row[0] for row in rows if row[2] != self.vector_key or not row[1]]
                for start in range(0, len(missing), 32):
                    batch = missing[start:start + 32]
                    vectors = await self.embed([fragment.text for fragment in batch])
                    await asyncio.to_thread(self.store.save_vectors, list(zip((fragment.id for fragment in batch), vectors)), self.vector_key)
                rows = await asyncio.to_thread(self.store.fragments, paper_ids)
                query_vector = (await self.embed([query]))[0]
                semantic = sorted(range(len(rows)), key=lambda index: similarity(query_vector, rows[index][1] or []), reverse=True)
                scores = Counter()
                for ranking in (lexical, semantic):
                    for rank, index in enumerate(ranking[:50], 1):
                        scores[index] += 1 / (60 + rank)
                lexical = [index for index, _ in scores.most_common()]
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                self.mode = "keyword_fallback"
        return [rows[index][0] for index in lexical[:limit]]

    @staticmethod
    def lexical(query: str, fragments: list[Fragment]) -> list[int]:
        terms = set(tokens(query))
        counts = [Counter(tokens(fragment.text)) for fragment in fragments]
        lengths = [sum(count.values()) for count in counts]
        average = sum(lengths) / max(1, len(lengths)) or 1
        document_frequency = Counter(term for count in counts for term in terms & count.keys())
        def score(index: int) -> float:
            count = counts[index]
            length_penalty = 1.5 * (0.25 + 0.75 * lengths[index] / average)
            return sum(math.log1p((len(counts) - document_frequency[term] + 0.5) / (document_frequency[term] + 0.5))
                       * (2.5 * count[term] / (count[term] + length_penalty)) for term in terms if count[term])
        return sorted(range(len(counts)), key=score, reverse=True)


def similarity(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        raise ValueError("向量维度不匹配。")
    length = math.sqrt(sum(x * x for x in left) * sum(y * y for y in right))
    return sum(x * y for x, y in zip(left, right)) / length if length else 0
