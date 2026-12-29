"""Character-based, bounded text windows with explicit overlap and source offsets."""
from dataclasses import dataclass
from os import getenv
import re


@dataclass(frozen=True)
class ChunkPolicy:
    size: int = 900
    overlap: int = 100

    def __post_init__(self):
        if not 50 <= self.size <= 4000 or not 0 <= self.overlap < self.size:
            raise ValueError("Chunk Size must be 50–4000 characters and 0 <= Overlap < Size.")

    @classmethod
    def from_env(cls):
        return cls(int(getenv("RESEARCHPILOT_CHUNK_SIZE", "900")),
                   int(getenv("RESEARCHPILOT_CHUNK_OVERLAP", "100")))

    @property
    def signature(self):
        return f"layout-chunks-v1-{self.size}-{self.overlap}"


def text_windows(text: str, policy: ChunkPolicy):
    """Prefer sentence/paragraph ends, keep an exact overlap, never drop characters.

    Offsets are Python character offsets in the joined original text, not tokens.
    A hard cut is used only when no suitable boundary is near the size limit.
    """
    start = 0
    while start < len(text):
        end = min(start + policy.size, len(text))
        if end < len(text):
            # A boundary must leave both overlap and enough new text to advance.
            floor = max(start + policy.overlap + 1, start + (policy.size * 3 // 4))
            window = text[floor:end]
            ends = [floor + match.end() for match in re.finditer(r"[。！？；.!?;](?=\s|$)|[。！？；]|\n", window)]
            # Prefer a textual/sentence boundary; whitespace is a secondary option.
            if not ends:
                ends = [floor + match.end() for match in re.finditer(r"\s+", window)]
            if ends:
                end = ends[-1]
        yield start, end
        if end >= len(text):
            break
        start = end - policy.overlap
