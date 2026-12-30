"""The model client against a stand-in API server: what is sent, and how each reply is read."""

import json
from pathlib import Path

import pytest
from model_server import ModelServer

from nycynapse.llm import client
from nycynapse.pipeline.plan import plan_schema

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": ["string", "null"]}},
    "required": ["answer"],
    "additionalProperties": False,
}


@pytest.fixture
def use(monkeypatch):
    monkeypatch.setenv("TEST_KEY", "secret")
    monkeypatch.setattr(client.time, "sleep", lambda s: None)

    def provider(url, kind, **entry):
        p = {"type": kind, "model": "test", "api_key_env": "TEST_KEY", "base_url": url, **entry}
        cfg = {"providers": {"main": p}, "roles": {"default": "main"}}
        monkeypatch.setattr(client, "_config", cfg)

    return provider


@pytest.mark.parametrize("kind", ["anthropic", "openai", "google"])
def test_each_vendor_gets_the_schema_and_reports_usage(use, kind):
    with ModelServer({"answer": "yes"}) as api:
        use(api.url, kind, effort="low", price_per_mtok={"input": 2, "output": 10})
        r = client.complete("sql", "Rules", "Question", SCHEMA)
    body = api.requests[0][2]
    assert r.json() == {"answer": "yes"}
    assert (r.tokens_in, r.tokens_out) == (100, 20)
    assert r.cost_usd == pytest.approx(0.0004)
    sent = {
        "anthropic": lambda: body["output_config"]["format"]["schema"],
        "openai": lambda: body["response_format"]["json_schema"]["schema"],
        "google": lambda: body["generationConfig"]["responseJsonSchema"],
    }[kind]()
    assert "answer" in sent["properties"]
    assert "Rules" in json.dumps(body) and "Question" in json.dumps(body)


def test_claude_instructions_are_marked_for_the_prompt_cache(use):
    with ModelServer("hello") as api:
        use(api.url, "anthropic")
        client.complete("sql", "Rules", "Question")
    assert api.requests[0][2]["system"][0]["cache_control"] == {"type": "ephemeral"}


def test_plan_keeps_its_free_form_map(use):
    plan = {"model": "trips", "having_min": {"trips": 100}}
    with ModelServer(plan) as api:
        use(api.url, "anthropic")
        r = client.complete("planner", "s", "q", plan_schema())
    body = api.requests[0][2]
    assert r.json() == plan
    assert "format" not in body.get("output_config", {})
    assert "having_min" in body["messages"][0]["content"]


@pytest.mark.parametrize("kind", ["anthropic", "openai", "google"])
def test_out_of_allowance_stops_without_retrying(use, kind):
    with ModelServer("x", status=429) as api:
        use(api.url, kind)
        with pytest.raises(client.ProviderLimit):
            client.complete("sql", "s", "q")
    assert len(api.requests) == 1


def test_declined_reply_is_not_an_answer(use):
    with ModelServer({"answer": "part"}, stop="refusal") as api:
        use(api.url, "anthropic")
        with pytest.raises(client.LLMError, match="refusal"):
            client.complete("sql", "s", "q", SCHEMA, retries=0)


def test_cached_input_is_priced_as_cached():
    p = {"price_per_mtok": {"input": 2, "output": 10, "cache_read": 0.1}}
    usage = {
        "input_tokens": 1_000_000,
        "output_tokens": 0,
        "input_token_details": {"cache_read": 500_000},
    }
    assert client._list_price(p, usage) == pytest.approx(1.05)


def test_example_providers_file_is_usable(monkeypatch):
    cfg = json.loads((Path(__file__).parents[1] / "providers.example.json").read_text())
    assert set(cfg["roles"].values()) <= set(cfg["providers"])
    for p in cfg["providers"].values():
        monkeypatch.setenv(p["api_key_env"], "k")
        client.chat_model(p)
