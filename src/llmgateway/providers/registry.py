"""Provider registry instantiating and managing configured upstream providers."""

from __future__ import annotations

from collections.abc import Sequence

import httpx

from llmgateway.config import ProviderConfig
from llmgateway.providers.base import BaseProvider
from llmgateway.providers.mock_echo import MockEchoProvider
from llmgateway.providers.openai_compat import OpenAICompatibleProvider


class ProviderRegistry:
    """Lifecycle-managed registry mapping provider names to concrete provider instances."""

    def __init__(
        self,
        configs: Sequence[ProviderConfig],
        *,
        transports: dict[str, httpx.AsyncBaseTransport] | None = None,
    ) -> None:
        transport_map = transports or {}
        self._providers: dict[str, BaseProvider] = {}

        for cfg in configs:
            if cfg.name in self._providers:
                raise ValueError(f"Duplicate provider name: '{cfg.name}'")
            if cfg.kind == "openai_compatible":
                provider: BaseProvider = OpenAICompatibleProvider(
                    cfg,
                    transport=transport_map.get(cfg.name),
                )
            elif cfg.kind == "mock_echo":
                provider = MockEchoProvider(cfg)
            else:
                raise ValueError(f"Unsupported provider kind: {cfg.kind!r}")
            self._providers[cfg.name] = provider

    def get(self, name: str) -> BaseProvider:
        """Return the registered provider for `name`, raising KeyError if unknown."""
        if name not in self._providers:
            raise KeyError(f"Unknown provider: '{name}'")
        return self._providers[name]

    def all(self) -> list[BaseProvider]:
        """Return all registered providers in configuration order."""
        return list(self._providers.values())

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._providers

    def __len__(self) -> int:
        return len(self._providers)

    async def aclose(self) -> None:
        """Close all registered providers, ensuring every provider is attempted."""
        first_error: Exception | None = None
        for provider in self._providers.values():
            try:
                await provider.aclose()
            except Exception as exc:  # pragma: no cover - defensive cleanup
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
