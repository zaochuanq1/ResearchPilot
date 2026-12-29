"""Bounded per-study concurrency; browser and parser operations are not fanned out."""
from dataclasses import dataclass
from os import getenv
from contextvars import ContextVar

# ContextVar is task-local and inherited by each LangGraph/asyncio child call.
model_paper_id = ContextVar('model_paper_id', default=None)

@dataclass(frozen=True)
class ExecutionPolicy:
    paper_concurrency: int = 2
    text_concurrency: int = 4

    def __post_init__(self):
        if not 1 <= self.paper_concurrency <= 2 or not 1 <= self.text_concurrency <= 4:
            raise ValueError('Paper concurrency must be 1–2; text model concurrency must be 1–4.')

    @classmethod
    def from_env(cls):
        return cls(int(getenv('RESEARCHPILOT_PAPER_CONCURRENCY','2')),
                   int(getenv('RESEARCHPILOT_TEXT_CONCURRENCY','4')))
