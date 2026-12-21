"""Gateway configuration: one YAML file, with ${VAR:-default} environment substitution."""
from __future__ import annotations

import os
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, model_validator

_ENV = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def expand_env(text: str) -> str:
    return _ENV.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), text)


class Target(BaseModel):
    provider: str
    model: str
    timeout_s: float = 30.0

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model}"


class Route(BaseModel):
    """An alias clients ask for (e.g. "smart"), resolved to an ordered list of upstream targets."""

    targets: list[Target]
    retries: int = 1  # extra attempts on the same target for retryable errors, before failing over

    @model_validator(mode="before")
    @classmethod
    def _accept_list(cls, v):
        return {"targets": v} if isinstance(v, list) else v


class Team(BaseModel):
    key_sha256: list[str]
    monthly_budget_usd: float | None = None  # None = no budget
    requests_per_minute: int = 60
    tokens_per_minute: int = 50_000
    routes: list[str] = ["*"]

    def may_use(self, route: str) -> bool:
        return "*" in self.routes or route in self.routes


class Price(BaseModel):
    input_per_mtok: float = 0.0
    output_per_mtok: float = 0.0


class CircuitConfig(BaseModel):
    failure_threshold: int = 3
    cooldown_s: float = 30.0


class Settings(BaseModel):
    # Where rate limits and budgets live: memory:// (in-process Redis), redis://host:6379/0, or
    # dynamodb://TABLE[?region=...]. `redis_url` is the older name and is still accepted.
    store_url: str | None = None
    redis_url: str = "memory://"
    default_max_tokens: int = 512
    backoff_base_s: float = 0.2
    circuit: CircuitConfig = CircuitConfig()
    providers: dict[str, dict]
    routes: dict[str, Route]
    teams: dict[str, Team]
    pricing: dict[str, Price] = {}

    @model_validator(mode="after")
    def _check_refs(self):
        for name, route in self.routes.items():
            for t in route.targets:
                if t.provider not in self.providers:
                    raise ValueError(f"route {name!r} uses unknown provider {t.provider!r}")
        return self

    @property
    def state_store(self) -> str:
        return self.store_url or self.redis_url

    def price(self, provider: str, model: str) -> Price:
        return self.pricing.get(f"{provider}/{model}") or self.pricing.get(model) or Price()


def load_settings(path: str | Path) -> Settings:
    return Settings.model_validate(yaml.safe_load(expand_env(Path(path).read_text(encoding="utf-8"))))
