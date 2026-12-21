"""Team keys from AWS Secrets Manager: rotation without a redeploy, and safe behaviour when the secret is bad."""
import json

import boto3
import httpx
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from conftest import RESEARCH_KEY, SUPPORT_KEY, chat, make_settings
from gateway.keys import KeyRing, sha256

NEW_KEY = "sk-rotated-research-key"


@pytest.fixture
def sm(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_DEFAULT_REGION": "us-east-2"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        yield boto3.client("secretsmanager", region_name="us-east-2")


def make_secret(sm, doc) -> str:
    return sm.create_secret(Name="gw-keys", SecretString=json.dumps(doc))["ARN"]


async def test_config_keys_when_no_secret():
    ring = KeyRing(make_settings())
    await ring.refresh(force=True)
    assert await ring.team_for(RESEARCH_KEY) == "research" and await ring.team_for("nope") is None
    assert ring.source == "config"


async def test_secret_replaces_config_keys_and_rotation_needs_no_restart(sm):
    arn = make_secret(sm, {"research": [sha256(RESEARCH_KEY)]})
    now = {"t": 0.0}
    ring = KeyRing(make_settings(), secret_arn=arn, client=sm, refresh_s=300, clock=lambda: now["t"])
    await ring.refresh(force=True)
    assert await ring.team_for(RESEARCH_KEY) == "research"
    assert await ring.team_for(SUPPORT_KEY) is None  # the secret, not the config, is the source of keys now

    # Rotate: issue a new key and revoke the old one.
    sm.put_secret_value(SecretId=arn, SecretString=json.dumps({"research": [sha256(NEW_KEY)]}))
    now["t"] = 299.0
    assert await ring.team_for(RESEARCH_KEY) == "research"  # cached until the refresh interval passes
    now["t"] = 301.0
    assert await ring.team_for(NEW_KEY) == "research"
    assert await ring.team_for(RESEARCH_KEY) is None


async def test_bad_secret_edit_keeps_last_good_keys(sm):
    arn = make_secret(sm, {"research": [sha256(RESEARCH_KEY)]})
    now = {"t": 0.0}
    ring = KeyRing(make_settings(), secret_arn=arn, client=sm, refresh_s=1, clock=lambda: now["t"])
    await ring.refresh(force=True)
    sm.put_secret_value(SecretId=arn, SecretString=json.dumps({"research": ["not-a-hash"]}))
    now["t"] = 5.0
    assert await ring.team_for(RESEARCH_KEY) == "research"
    assert "not a lowercase SHA-256" in ring.last_error


async def test_unknown_team_in_secret_is_ignored(sm):
    arn = make_secret(sm, {"intruder": [sha256("x")], "research": [sha256(RESEARCH_KEY)]})
    ring = KeyRing(make_settings(), secret_arn=arn, client=sm)
    await ring.refresh(force=True)
    assert await ring.team_for("x") is None and await ring.team_for(RESEARCH_KEY) == "research"


async def test_gateway_refuses_to_start_if_the_secret_cannot_be_read(sm):
    from gateway.app import create_app

    ring = KeyRing(make_settings(), secret_arn="arn:aws:secretsmanager:us-east-2:123456789012:secret:missing",
                   client=sm)
    app = create_app(make_settings(), keyring=ring)
    with pytest.raises(ClientError, match="ResourceNotFoundException"):
        async with app.router.lifespan_context(app):
            pass


async def test_gateway_authenticates_with_secret_keys(sm):
    from gateway.app import create_app

    arn = make_secret(sm, {"research": [sha256(NEW_KEY)]})
    app = create_app(make_settings(), keyring=KeyRing(make_settings(), secret_arn=arn, client=sm))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c:
            assert (await chat(c, key=NEW_KEY, model="echo")).status_code == 200
            assert (await chat(c, key=RESEARCH_KEY, model="echo")).status_code == 401
            health = (await c.get("/healthz")).json()
            assert health["keys"] == {"source": "secretsmanager"}


def test_env_secret_fills_missing_variables_only(sm, monkeypatch):
    from gateway.keys import load_env_secret

    arn = sm.create_secret(Name="gw-env", SecretString=json.dumps(
        {"GW_TEST_A": "from-secret", "GW_TEST_B": "from-secret"}))["ARN"]
    monkeypatch.setenv("GW_TEST_B", "already-set")
    monkeypatch.delenv("GW_TEST_A", raising=False)
    assert load_env_secret(arn, client=sm) == ["GW_TEST_A"]
    import os
    assert os.environ["GW_TEST_A"] == "from-secret" and os.environ["GW_TEST_B"] == "already-set"
    monkeypatch.delenv("GW_TEST_A")


def test_env_secret_rejects_odd_names(sm):
    from gateway.keys import load_env_secret

    arn = sm.create_secret(Name="gw-env-bad", SecretString=json.dumps({"lower": "x"}))["ARN"]
    with pytest.raises(ValueError, match="UPPER_CASE"):
        load_env_secret(arn, client=sm)


def test_new_key_script_adds_and_revokes_hashes(sm):
    import importlib.util
    import pathlib

    spec = importlib.util.spec_from_file_location("new_key", pathlib.Path("scripts/new_key.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    arn = make_secret(sm, {})
    assert mod.update_secret(arn, "research", "a" * 64, None, "us-east-2") == ["a" * 64]
    assert mod.update_secret(arn, "research", "b" * 64, None, "us-east-2") == ["a" * 64, "b" * 64]
    assert mod.update_secret(arn, "research", None, "a" * 64, "us-east-2") == ["b" * 64]
    assert json.loads(sm.get_secret_value(SecretId=arn)["SecretString"]) == {"research": ["b" * 64]}
