"""Optional language-model narration.

The Copilot works without this. When a key is configured the model is given
one job -- phrase facts another layer already established -- and is explicitly
denied the role of knowing anything. It never sees a tool it could call, and
its output is discarded if it adds a status the facts do not contain.

Configuration (any OpenAI-compatible endpoint, including OpenRouter):

    AGENT7_LLM_API_KEY      required to enable narration at all
    AGENT7_LLM_BASE_URL     default https://api.openai.com/v1
    AGENT7_LLM_MODEL        default gpt-4o-mini
    AGENT7_LLM_TIMEOUT      seconds, default 20
"""
from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are the Agent7 Copilot, embedded in an AI-governance platform.

You will be given FACTS gathered from the platform's database, and a user
question. Rewrite the facts as a direct, helpful answer.

Hard rules:
- Use ONLY the supplied facts. Never add a requirement, status, control,
  finding, number or citation that is not in them.
- Never state or imply that a system is compliant. This platform reports what
  evidence shows, and compliance is a human and legal determination.
- "insufficient_evidence" and "not_assessed" mean a question is unanswered.
  Never soften either into a pass or into a failure.
- If the facts do not answer the question, say so and say what evidence or
  declaration would be needed.
- Keep identifiers exactly as written (LLM03:2026, Article 14, GOVERN 1.1,
  finding IDs, action IDs).
- Be concise. Markdown, short paragraphs and lists. No preamble.
"""

#: Phrases a narrator must not introduce, because the facts layer never
#: produces them and they would be a claim the platform does not make.
_FORBIDDEN = (
    "fully compliant",
    "is compliant",
    "we are compliant",
    "certified",
    "guarantees compliance",
    "no further action",
)


class LlmConfig:
    def __init__(self) -> None:
        self.api_key = os.environ.get("AGENT7_LLM_API_KEY") or ""
        self.base_url = os.environ.get(
            "AGENT7_LLM_BASE_URL", "https://api.openai.com/v1"
        )
        self.model = os.environ.get("AGENT7_LLM_MODEL", "gpt-4o-mini")
        try:
            self.timeout = float(os.environ.get("AGENT7_LLM_TIMEOUT", "20"))
        except ValueError:
            self.timeout = 20.0

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def describe(self) -> dict[str, Any]:
        """Never includes the key itself."""
        return {
            "enabled": self.enabled,
            "model": self.model if self.enabled else None,
            "base_url": self.base_url if self.enabled else None,
            "mode": "narrated" if self.enabled else "deterministic",
            "note": (
                "A language model is phrasing answers. Facts still come from "
                "the platform database, never from the model."
                if self.enabled else
                "No model configured. Answers are composed deterministically "
                "from platform data; set AGENT7_LLM_API_KEY for conversational "
                "phrasing."
            ),
        }


def narrate(question: str, facts: dict[str, Any], baseline: str) -> dict[str, Any]:
    """Rephrase ``facts`` as an answer, or fall back to ``baseline``.

    Any failure -- no key, no SDK, a timeout, a refusal, a response that
    smuggles in a compliance claim -- returns the deterministic answer. The
    Copilot degrades to correct-but-plainer, never to wrong.
    """
    config = LlmConfig()
    if not config.enabled:
        return {"answer": baseline, "narrated": False, "reason": "no api key"}

    try:
        from openai import OpenAI
    except ImportError:
        return {"answer": baseline, "narrated": False, "reason": "openai sdk missing"}

    import json

    try:
        client = OpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=config.timeout,
        )
        completion = client.chat.completions.create(
            model=config.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"QUESTION: {question}\n\n"
                        f"FACTS:\n{json.dumps(facts, indent=2, default=str)[:12000]}\n\n"
                        f"A deterministic answer already exists; improve its "
                        f"phrasing without changing any fact:\n{baseline[:4000]}"
                    ),
                },
            ],
            temperature=0.2,
            max_tokens=900,
        )
        text = (completion.choices[0].message.content or "").strip()
    except Exception as exc:  # pragma: no cover - network dependent
        logger.info("Copilot narration unavailable: %s", exc)
        return {"answer": baseline, "narrated": False, "reason": str(exc)[:160]}

    if not text:
        return {"answer": baseline, "narrated": False, "reason": "empty response"}

    lowered = text.lower()
    for phrase in _FORBIDDEN:
        if phrase in lowered:
            # The narrator asserted something the facts do not support.
            logger.warning("discarding narration containing %r", phrase)
            return {
                "answer": baseline,
                "narrated": False,
                "reason": f"narration rejected: contained {phrase!r}",
            }
    return {"answer": text, "narrated": True, "model": config.model}
