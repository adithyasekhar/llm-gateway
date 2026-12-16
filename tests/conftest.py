import fakeredis
import httpx
import pytest

from gateway.app import create_app
from gateway.circuit import CircuitBreaker
from gateway.config import Settings
from gateway.providers.base import Completion, Provider, ProviderError
from gateway.providers.mock import EchoProvider

RESEARCH_KEY = "sk-demo-research"
SUPPORT_KEY = "sk-demo-support"
H_RESEARCH = "556df7c4bcd0c781337b3dcad1ec8131cfeb417f6acf7ec293e190d6f55f0e13"
H_SUPPORT = "15b184c4c9b35a2f9a98a5d7c9120c45b6d2e759ed8bc2adc2ed744378a3e983"


class Scripted(Provider):
    """Fails with the given errors in order, then succeeds."""

    def __init__(self, name, errors=(), text="ok", in_tok=10, out_tok=5):
        self.name, self.errors, self.text = name, list(errors), text
        self.in_tok, self.out_tok, self.calls = in_tok, out_tok, 0

    async def complete(self, model, messages, *, max_tokens, temperature, timeout):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return Completion(self.text, self.in_tok, self.out_tok)


def retryable(msg="503"):
    return ProviderError(msg, retryable=True, status=503)


def fatal(msg="403 no access"):
    return ProviderError(msg, retryable=False, status=403)


def make_settings(**over) -> Settings:
    base = {
        "backoff_base_s": 0.0,
        "providers": {"primary": {"type": "echo"}, "backup": {"type": "echo"}, "echo": {"type": "echo"}},
        "routes": {"smart": {"retries": 1, "targets": [{"provider": "primary", "model": "p"},
                                                       {"provider": "backup", "model": "b"}]},
                   "echo": [{"provider": "echo", "model": "echo"}]},
        "teams": {"research": {"key_sha256": [H_RESEARCH], "monthly_budget_usd": 1.0,
                               "requests_per_minute": 1000, "tokens_per_minute": 1_000_000},
                  "support": {"key_sha256": [H_SUPPORT], "requests_per_minute": 2,
                              "tokens_per_minute": 5000, "routes": ["echo"]}},
        "pricing": {"primary/p": {"input_per_mtok": 1000, "output_per_mtok": 2000},
                    "backup/b": {"input_per_mtok": 10, "output_per_mtok": 20}},
    }
    base.update(over)
    return Settings.model_validate(base)


@pytest.fixture
def redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


@pytest.fixture
def build(redis):
    """build(primary=..., backup=..., settings=...) -> async httpx client talking to the app in-process."""
    clients = []

    async def _build(primary=None, backup=None, settings=None, breaker=None):
        settings = settings or make_settings()
        providers = {"primary": primary or Scripted("primary"), "backup": backup or Scripted("backup"),
                     "echo": EchoProvider("echo")}
        app = create_app(settings, providers=providers, redis=redis, breaker=breaker or CircuitBreaker(3, 30))
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw")
        clients.append((client, ctx))
        client.app = app
        return client

    yield _build
    # Clients are closed by pytest-asyncio's loop teardown; nothing persistent to clean.


def chat(client, key=RESEARCH_KEY, model="smart", content="hello world", **extra):
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                       json={"model": model, "messages": [{"role": "user", "content": content}], **extra})
