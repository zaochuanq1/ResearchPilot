import asyncio
import hashlib
import math
import re
from dataclasses import replace
from collections import Counter

import httpx

from .schema import Fragment
from .settings import Settings
from .storage import Store
from .model import ResearchModel, ModelError


def tokens(text: str) -> list[str]:
    result = []
    for word in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.lower()):
        if "\u3400" <= word[0] <= "\u9fff":
            result.extend(word)
            result.extend(word[index:index + 2] for index in range(len(word) - 1))
        else:
            result.append(word)
    return result


RERANK_CANDIDATES = 30


class Retriever:
    def __init__(self, store: Store, settings: Settings, api_management=None, reranker_revision=None):
        self.store = store
        self.settings = settings
        self.api_management = api_management
        self.reranker_revision = reranker_revision
        config = next((c for c in reversed(api_management.connections()) if c['purpose']=='embedding' and c['enabled']), None) if api_management else None
        self.dimensions = config.get('dimensions') if config else None
        self.embedder = api_management.gateway(config['id']) if config else ResearchModel(replace(settings,
            model_url=settings.embedding_url, model=settings.embedding_model, api_key=settings.embedding_key)) if settings.embedding_url and settings.embedding_model else None
        identity = f"{config['base_url']}\n{config['model']}\n{self.dimensions}" if config else f"{settings.embedding_url}\n{settings.embedding_model}"
        self.vector_key = hashlib.sha256(identity.encode()).hexdigest()
        self.mode = "hybrid" if self.embedder else "keyword"
        self.last_error = ""
        self.diagnostics = {}
        self.index_lock = asyncio.Lock()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self.embedder is None:
            raise ModelError('未配置 Embedding 服务。')
        return await self.embedder.embed(texts, self.dimensions)

    async def build_index(self, paper_ids: list[str]) -> dict:
        async with self.index_lock:
            rows = self.corpus(await asyncio.to_thread(self.store.fragments, paper_ids))
            missing = [row[0] for row in rows if row[2] != self.vector_key or not row[1]]
            built = 0
            for start in range(0, len(missing), 10):
                batch = missing[start:start+10]
                vectors = await self.embed([fragment.text for fragment in batch])
                await asyncio.to_thread(self.store.save_vectors, list(zip((f.id for f in batch), vectors)), self.vector_key)
                built += len(batch)
            return {'total':len(rows),'created':built,'reused':len(rows)-len(missing),'vector_key':self.vector_key}

    @staticmethod
    def corpus(rows):
        rows = [row for row in rows if not row[0].metadata.get('superseded')]
        preferred={}
        for f,_,_ in rows:
            if f.page is not None and f.metadata.get('parser_preferred') and f.kind in {'text','table'}:
                preferred[(f.paper_id,f.page)]=f.metadata['parser_run_id']
        rows=[row for row in rows if row[0].origin=='model_interpretation' or row[0].kind=='figure' or
              (row[0].paper_id,row[0].page) not in preferred or
              row[0].metadata.get('parser_run_id')==preferred[(row[0].paper_id,row[0].page)]]
        pages={(f.paper_id,f.page) for f,_,_ in rows if f.metadata.get('context_window')}
        tables={(f.paper_id,f.page) for f,_,_ in rows if f.metadata.get('table_id')}
        # Keep source fragments for old citations, but rank the richer, non-duplicate
        # representations where available. BM25 and hybrid use exactly this corpus.
        return [row for row in rows if not (
            row[0].kind=='text' and (row[0].paper_id,row[0].page) in pages and not row[0].metadata.get('context_window')
            or row[0].kind=='table' and (row[0].paper_id,row[0].page) in tables and not row[0].metadata.get('table_id'))]

    async def find(self, query: str, paper_ids: list[str], limit: int = 12, mode: str | None = None) -> list[Fragment]:
        rows = self.corpus(await asyncio.to_thread(self.store.fragments, paper_ids))
        requested = mode or ('hybrid_rerank' if self.reranker_revision else 'hybrid' if self.embedder else 'keyword')
        if not rows:
            self.mode = 'keyword'
            self.last_error = ''
            self.diagnostics = {'requested_mode':requested,'mode':'empty','corpus_size':0,'result_ids':[]}
            return []
        lexical = self.lexical(query, [row[0] for row in rows])
        self.mode = 'keyword'
        self.last_error = ''
        self.diagnostics = {'requested_mode':requested,'corpus_size':len(rows),'lexical_ids':[rows[i][0].id for i in lexical[:limit]]}
        if requested in {"hybrid", "hybrid_rerank"}:
            try:
                index = await self.build_index(paper_ids)
                rows = self.corpus(await asyncio.to_thread(self.store.fragments, paper_ids))
                lexical = self.lexical(query, [row[0] for row in rows])
                query_vector = (await self.embed([query]))[0]
                semantic = sorted(range(len(rows)), key=lambda index: similarity(query_vector, rows[index][1] or []), reverse=True)
                scores = Counter()
                for ranking in (lexical, semantic):
                    for rank, index in enumerate(ranking[:50], 1):
                        scores[index] += 1 / (60 + rank)
                lexical = [index for index, _ in scores.most_common()]
                self.mode = 'hybrid'
                self.diagnostics.update(index=index,semantic_ids=[rows[i][0].id for i in semantic[:limit]])
            except (httpx.HTTPError, ModelError, ValueError, KeyError, TypeError):
                self.mode = "keyword_fallback"
                self.last_error = '向量索引或查询失败，已降级到 BM25；未将本次检索标记为混合成功。'
        if requested == 'hybrid_rerank':
            if self.mode == 'hybrid':
                candidates = lexical[:RERANK_CANDIDATES]
                self.diagnostics['rerank_candidate_ids'] = [rows[i][0].id for i in candidates]
                try:
                    config = self.api_management.reranker_config() if self.api_management else None
                    if not config or config['revision'] != self.reranker_revision:
                        raise ModelError('重排序配置未连接或本次研究没有授权此版本。')
                    size = min(limit, len(candidates))
                    ranks = await self.api_management.gateway(config['id']).rerank(
                        query, [rows[i][0].text for i in candidates], size)
                    # Validate gateway boundary too: never allow invented Evidence IDs.
                    if len(ranks) != size or len({i for i,_ in ranks}) != size or any(
                            type(i) is not int or not 0 <= i < len(candidates) or type(score) not in (int,float)
                            or not math.isfinite(score) or not 0 <= score <= 1 for i,score in ranks):
                        raise ModelError('重排序返回无效索引或分数。')
                    ranks = sorted(ranks,key=lambda pair:(-pair[1],pair[0]))
                    lexical = [candidates[i] for i,_ in ranks]
                    self.mode = 'hybrid_rerank'
                    self.diagnostics.update(rerank_status='applied',rerank_model=config['model'],
                                            rerank_scores=[{'id':rows[candidates[i]][0].id,'score':score} for i,score in ranks])
                except (httpx.HTTPError, ModelError, ValueError, KeyError, TypeError, IndexError, AttributeError):
                    self.mode = 'hybrid_rerank_fallback'
                    self.last_error = '重排序不可用或本次未授权该配置，已保留 RRF 混合检索结果。'
                    self.diagnostics['rerank_status'] = 'fallback'
            else:
                self.diagnostics['rerank_status'] = 'skipped_embedding_failed'
        self.diagnostics.update(mode=self.mode,error=self.last_error,result_ids=[rows[i][0].id for i in lexical[:limit]])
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
