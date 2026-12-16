"""Import directly from submodules where needed."""

from .base import BaseSearchProvider, ProviderRegistry, provider_registry
from .duckduckgo import DuckDuckGoProvider
from .google_custom import GoogleCustomSearchProvider
from .serpapi import SerpAPIProvider

__all__ = [
    "BaseSearchProvider",
    "DuckDuckGoProvider",
    "GoogleCustomSearchProvider",
    "ProviderRegistry",
    "SerpAPIProvider",
    "provider_registry",
    "setup_providers",
]


def setup_providers():
    """
    Register all available providers with the registry: each kind not registered yet.

    A registered provider is never replaced: it holds state for the whole process (the
    DuckDuckGo provider's request spacing, and the cooldown after DuckDuckGo refused a
    search, during which it is not available). The check used to be `provider not in
    get_all()`, true for every new instance, so a CompetitorMatchingService made while no
    provider was available (DuckDuckGo cooling down, no API key set) replaced them all.
    """
    for provider_class in (DuckDuckGoProvider, GoogleCustomSearchProvider, SerpAPIProvider):
        try:
            provider = provider_class()
            if provider_registry.get(provider.provider_name) is None:
                provider_registry.register(provider)
        except Exception:
            pass
