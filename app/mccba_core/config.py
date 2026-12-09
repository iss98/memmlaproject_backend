"""MCCBA-specific model settings. Existing experiment settings are untouched."""

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

RESOURCE_DIR = Path(__file__).resolve().parent / "resources"


@dataclass(frozen=True)
class Settings:
    llm_provider: str
    openai_api_key: str
    openai_chat_model: str
    openai_reasoning_effort: str
    gemini_model: str
    max_followups_per_question: int
    rubric_version: str


@lru_cache
def get_settings() -> Settings:
    return Settings(
        llm_provider=os.getenv("MCCBA_LLM_PROVIDER", "mock"),
        openai_api_key=os.getenv("OPENAI_API_KEY", ""),
        openai_chat_model=os.getenv("MCCBA_OPENAI_MODEL", ""),
        openai_reasoning_effort=os.getenv("MCCBA_REASONING_EFFORT", "none"),
        gemini_model=os.getenv("MCCBA_GEMINI_MODEL", ""),
        max_followups_per_question=int(os.getenv("MCCBA_MAX_FOLLOWUPS", "2")),
        rubric_version="draft-3",
    )
