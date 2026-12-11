from enum import StrEnum
from typing import Final


class Metric(StrEnum):
    CALL_MS = "call_ms"
    STT_MS = "stt_ms"
    LLM_TOKENS = "llm_tokens"
    TTS_CHARS = "tts_chars"


# Mirrors the `metrics` table; tests/test_ingest.py fails if the two drift.
METRIC_IDS: Final[dict[Metric, int]] = {
    Metric.CALL_MS: 1,
    Metric.STT_MS: 2,
    Metric.LLM_TOKENS: 3,
    Metric.TTS_CHARS: 4,
}
