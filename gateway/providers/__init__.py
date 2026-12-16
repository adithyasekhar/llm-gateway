"""Build provider instances from the `providers:` section of the config."""
from __future__ import annotations

from .aws import BedrockConverseProvider, anthropic_provider, bedrock_anthropic_provider
from .base import Completion, Provider, ProviderError
from .http_providers import OllamaProvider, databricks_provider, openai_provider
from .mock import ChaosProvider, EchoProvider

FACTORIES = {
    "ollama": lambda name, **kw: OllamaProvider(name, **kw),
    "databricks": databricks_provider,
    "openai": openai_provider,
    "anthropic": anthropic_provider,
    "bedrock-anthropic": bedrock_anthropic_provider,
    "bedrock": lambda name, **kw: BedrockConverseProvider(name, **kw),
    "echo": lambda name, **kw: EchoProvider(name, **kw),
}

__all__ = ["Completion", "Provider", "ProviderError", "build_providers"]


def build_providers(specs: dict[str, dict]) -> dict[str, Provider]:
    providers: dict[str, Provider] = {}
    # Chaos providers wrap another provider, so build everything else first.
    for name, spec in sorted(specs.items(), key=lambda kv: kv[1].get("type") == "chaos"):
        spec = dict(spec)
        kind = spec.pop("type")
        enabled = spec.pop("enabled", True)
        if not enabled:
            p = Provider()
            p.name = name
            p.disable("disabled in config")
        elif kind == "chaos":
            p = ChaosProvider(name, inner=providers[spec.pop("inner")], **spec)
        elif kind in FACTORIES:
            p = FACTORIES[kind](name, **spec)
        else:
            raise ValueError(f"provider {name!r}: unknown type {kind!r}")
        providers[name] = p
    return providers
