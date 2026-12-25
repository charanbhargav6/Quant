"""
CRAVE Council v2 — Provider Registry
======================================
Thin council_v2 facade over the shared intelligence.llm_router.LLMRouter.
Handles provider availability reporting and chat routing with ProviderError
wrapping for specialist agents.
"""

import logging
from typing import Optional

log = logging.getLogger("crave.council_v2.providers")


class ProviderError(Exception):
    """Raised when a provider call fails and no fallback is left."""


# ── Registry singleton ─────────────────────────────────────────────────────────

class ProviderRegistry:
    """
    Manages all configured providers and routes calls via the shared LLMRouter.
    """

    def __init__(self):
        from intelligence.llm_router import get_llm_router
        self._router = get_llm_router()

    def available_providers(self) -> list[str]:
        return self._router.available_providers()

    def provider_status(self) -> dict:
        return self._router.provider_status()

    def chat(
        self,
        messages: list[dict],
        max_tokens: int = 800,
        prefer: Optional[str] = None,
        exclude: Optional[list[str]] = None,
    ) -> tuple[str, str]:
        """
        Call LLMs in priority order. Returns (response_text, provider_name).
        """
        from intelligence.llm_router import LLMRouterError
        try:
            text, provider, _model = self._router.chat(
                messages,
                max_tokens=max_tokens,
                prefer=prefer,
                exclude=exclude,
            )
            return text, provider
        except LLMRouterError as e:
            raise ProviderError(str(e)) from e


# Singleton
_registry: Optional[ProviderRegistry] = None


def get_registry() -> ProviderRegistry:
    global _registry
    if _registry is None:
        _registry = ProviderRegistry()
    return _registry

