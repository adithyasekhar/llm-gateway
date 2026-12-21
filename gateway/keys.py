"""Team API keys: SHA-256 hashes from the config, optionally replaced by hashes kept in AWS Secrets Manager.

With GATEWAY_KEYS_SECRET_ARN set, the secret holds {"team": ["<sha256>", ...], ...} and is re-read every
`refresh_s` seconds, so a key can be issued or revoked without a redeploy. Team limits, budgets and allowed routes
stay in the config; a team named in the secret but not in the config is ignored. If a refresh fails (throttling,
a bad edit to the secret), the last good set of keys stays in force and the error is logged.

Only hashes are stored anywhere: the plaintext key is shown once when it is created (scripts/new_key.py).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time

from .config import Settings

log = logging.getLogger("gateway.keys")


def sha256(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class KeyRing:
    def __init__(self, settings: Settings, secret_arn: str | None = None, client=None, refresh_s: float = 300,
                 clock=time.monotonic):
        self._teams = set(settings.teams)
        self._by_hash = {h: name for name, team in settings.teams.items() for h in team.key_sha256}
        self._arn, self._client, self._refresh_s, self._clock = secret_arn, client, refresh_s, clock
        self._loaded_at: float | None = None
        self._lock = asyncio.Lock()
        self.source = "secretsmanager" if secret_arn else "config"
        self.last_error: str | None = None

    def _fetch(self) -> dict[str, str]:
        if self._client is None:
            import boto3

            self._client = boto3.client("secretsmanager")
        doc = json.loads(self._client.get_secret_value(SecretId=self._arn)["SecretString"])
        if not isinstance(doc, dict):
            raise ValueError("secret must be a JSON object of team -> list of SHA-256 hashes")
        by_hash = {}
        for team, hashes in doc.items():
            if team not in self._teams:
                log.warning("key secret names team %r, which is not in the config; ignored", team)
                continue
            for h in hashes if isinstance(hashes, list) else [hashes]:
                if not (isinstance(h, str) and len(h) == 64 and all(c in "0123456789abcdef" for c in h)):
                    raise ValueError(f"team {team!r}: {h!r} is not a lowercase SHA-256 hex digest")
                by_hash[h] = team
        return by_hash

    async def refresh(self, force: bool = False) -> None:
        if not self._arn:
            return
        now = self._clock()
        if not force and self._loaded_at is not None and now - self._loaded_at < self._refresh_s:
            return
        async with self._lock:
            if not force and self._loaded_at is not None and self._clock() - self._loaded_at < self._refresh_s:
                return
            try:
                self._by_hash = await asyncio.to_thread(self._fetch)
                self.last_error = None
            except Exception as e:  # noqa: BLE001 - keep serving with the last good keys
                self.last_error = f"{type(e).__name__}: {str(e)[:200]}"
                log.error("could not refresh API keys from Secrets Manager: %s", self.last_error)
                if self._loaded_at is None:
                    raise  # never start with keys we could not load
            self._loaded_at = self._clock()

    async def team_for(self, raw_key: str) -> str | None:
        await self.refresh()
        return self._by_hash.get(sha256(raw_key))


def load_env_secret(secret_arn: str | None = None, client=None) -> list[str]:
    """Copy provider credentials (e.g. ANTHROPIC_API_KEY, DATABRICKS_TOKEN) from a Secrets Manager JSON secret into
    the environment, so they never sit in plaintext Lambda configuration. A variable already set wins. Runs before
    the config is read, so `${ANTHROPIC_ENABLED:-false}`-style switches can live in the secret too.
    Returns the names it set (never the values)."""
    secret_arn = secret_arn or os.environ.get("GATEWAY_ENV_SECRET_ARN")
    if not secret_arn:
        return []
    if client is None:
        import boto3

        client = boto3.client("secretsmanager")
    doc = json.loads(client.get_secret_value(SecretId=secret_arn)["SecretString"])
    if not isinstance(doc, dict):
        raise ValueError("GATEWAY_ENV_SECRET_ARN must point to a JSON object of NAME -> value")
    set_names = []
    for name, value in doc.items():
        if not name.isidentifier() or not name.isupper():
            raise ValueError(f"{name!r} is not an UPPER_CASE environment variable name")
        if name not in os.environ:
            os.environ[name] = str(value)
            set_names.append(name)
    log.info("loaded %d provider setting(s) from Secrets Manager: %s", len(set_names), ", ".join(sorted(set_names)))
    return set_names
