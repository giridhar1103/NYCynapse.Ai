"""Provider-agnostic model client, built on LangChain chat models.

Providers and the role each one plays (router, planner, sql, judge, ...) come from a JSON file
outside the repository, named by NYCYNAPSE_PROVIDERS (see providers.example.json). Three
provider types are supported:

- anthropic: the Claude API (ChatAnthropic)
- openai: the OpenAI API, or any compatible endpoint with a base_url (ChatOpenAI)
- google: the Gemini API (ChatGoogleGenerativeAI)

Each reads its key from the environment variable named by api_key_env.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import random
import re
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel


# Calls in flight per provider. Each vendor has its own limits, so different vendors can run
# side by side.
_CONCURRENCY = int(os.environ.get("NYCYNAPSE_LLM_CONCURRENCY", "2"))
# Calls waiting longer than this for a free slot give up, so a busy site says so instead of
# hanging.
_WAIT_S = float(os.environ.get("NYCYNAPSE_LLM_WAIT_S", "90"))
_locks: dict[str, threading.BoundedSemaphore] = {}
_locks_guard = threading.Lock()


def _lock_for(pid: str) -> threading.BoundedSemaphore:
    with _locks_guard:
        if pid not in _locks:
            _locks[pid] = threading.BoundedSemaphore(_CONCURRENCY)
        return _locks[pid]


_config: dict | None = None
log = logging.getLogger(__name__)


class LLMError(Exception):
    pass


class ProviderLimit(Exception):  # noqa: N818
    """The provider refused for quota reasons. Not an answer failure: callers should stop and
    resume later rather than record it against the question."""


class ProviderBusy(ProviderLimit):
    """Every slot for this provider stayed taken while we waited."""


LIMIT_MARKERS = ("session limit", "usage limit", "rate limit", "quota", "too many requests")


@dataclass
class LLMResult:
    text: str
    model: str
    provider: str
    latency_ms: int
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: float | None = None

    def json(self) -> Any:
        return parse_json(self.text)


def config() -> dict:
    global _config
    if _config is None:
        path = os.environ.get("NYCYNAPSE_PROVIDERS", "/root/.secrets/nycynapse-providers.json")
        if not os.path.isfile(path):
            raise LLMError(f"no provider config at {path}")
        with open(path) as fh:
            _config = json.load(fh)
    return _config


# Roles that stay put when a run switches the model under test: grading and auditing must not
# change with the model being graded.
FIXED_ROLES = ("judge", "auditor")


def use_model(pid: str) -> None:
    """Point every pipeline role at one provider, for an evaluation run of that model."""
    cfg = config()
    if pid not in cfg["providers"]:
        raise LLMError(f"unknown provider {pid}; known: {', '.join(cfg['providers'])}")
    fixed = {r: cfg["roles"][r] for r in FIXED_ROLES if r in cfg["roles"]}
    cfg["roles"] = {"default": pid, **fixed}


# One request can run on a different model than the configured roles (the guide agent falls
# back to a second vendor when the first is out of allowance). Set per thread of work, so
# concurrent requests do not affect each other.
_override: contextvars.ContextVar[str | None] = contextvars.ContextVar("model", default=None)


def override(pid: str | None) -> contextvars.Token:
    if pid is not None and pid not in config()["providers"]:
        raise LLMError(f"unknown provider {pid}")
    return _override.set(pid)


def reset_override(token: contextvars.Token) -> None:
    _override.reset(token)


def provider_for(role: str) -> tuple[str, dict]:
    cfg = config()
    pid = _override.get() if role not in FIXED_ROLES else None
    pid = pid or cfg["roles"].get(role, cfg["roles"]["default"])
    return pid, cfg["providers"][pid]


_THOUGHT = re.compile(r"<ctrl\d+>\s*thought.*?<ctrl\d+>", re.S)


def strip_thought(text: str) -> str:
    """Drop a model's leaked thinking block ("<ctrl94>thought ... <ctrl95>") and a code fence
    around the reply."""
    text = _THOUGHT.sub("", text or "")
    text = re.sub(r"<ctrl\d+>", "", text).strip()
    m = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    return m.group(1).strip() if m and text.lstrip().startswith(("```", "thought")) else text


def parse_json(text: str) -> Any:
    text = strip_thought(text.strip())
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    if start < 0:
        raise LLMError(f"no JSON in reply: {text[:200]}")
    try:
        return json.loads(text[start:])
    except json.JSONDecodeError:
        # A reply with words after its JSON: take the first whole object.
        return json.JSONDecoder().raw_decode(text[start:])[0]


KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google": "GOOGLE_API_KEY",
}

# Stop reasons that mean the reply is cut short, declined, or not what the schema asked for.
UNUSABLE = {
    "refusal",
    "content_filter",
    "safety",
    "prohibited_content",
    "max_tokens",
    "length",
    "model_context_window_exceeded",
    "schema_enforcement_failed",
}


def chat_model(p: dict) -> BaseChatModel:
    """The LangChain chat model for one provider entry. Models are kept between calls so
    their connections are reused. Vendor packages take seconds to load, so only the one in use
    is imported, at its first call."""
    return _build(json.dumps(p, sort_keys=True))


@lru_cache(maxsize=64)
def _build(entry: str) -> BaseChatModel:
    p = json.loads(entry)
    kind = p.get("type")
    if kind not in KEY_ENV:
        raise LLMError(f"unknown provider type {kind!r}; known: {', '.join(KEY_ENV)}")
    key_env = p.get("api_key_env", KEY_ENV[kind])
    key = os.environ.get(key_env, "")
    if not key:
        if kind != "openai" or not p.get("base_url"):
            raise LLMError(f"set {key_env} to use {p['model']}")
        key = "unused"  # a local endpoint without authentication
    # complete_with() retries, so the client does not retry underneath it.
    args: dict[str, Any] = {
        "model": p["model"],
        "api_key": key,
        "timeout": p.get("timeout", 180),
        "max_retries": 0,
    }
    if p.get("base_url"):
        args["base_url"] = p["base_url"]
    if p.get("max_tokens"):
        args["max_tokens"] = p["max_tokens"]
    effort = p.get("effort")
    if kind == "anthropic":
        args.setdefault("max_tokens", 16000)
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(**args, **({"effort": effort} if effort else {}))
    if kind == "openai":
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(**args, **({"reasoning_effort": effort} if effort else {}))
    # The Gemini client counts the first try as one of its retries.
    args["max_retries"] = 1
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(**args, **({"thinking_level": effort} if effort else {}))


def has_open_map(schema: Any) -> bool:
    """Whether a schema holds an object with no listed keys, such as {metric: number}.
    Structured output returns those empty without an error."""
    if isinstance(schema, list):
        return any(has_open_map(v) for v in schema)
    if not isinstance(schema, dict):
        return False
    if schema.get("type") == "object" and not schema.get("properties"):
        return True
    return any(has_open_map(v) for v in schema.values())


def _chat(pid: str, p: dict, system: str, prompt: str, schema: dict | None) -> LLMResult:
    llm = chat_model(p)
    if schema is not None and p.get("strict_schema"):
        schema = strict_schema(schema)
    enforce = schema is not None and p.get("json_schema", True) and not has_open_map(schema)
    if schema is not None and not enforce:
        prompt += (
            "\n\nReply with one JSON object that matches this schema and nothing else:\n"
            + json.dumps(schema)
        )
    # A turn makes several calls with the same instructions. Marking them lets the Claude API
    # read them from its cache; the other vendors cache repeated prefixes on their own.
    instructions: Any = system
    if p["type"] == "anthropic":
        instructions = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    messages = [("system", instructions), ("human", prompt)]
    t0 = time.monotonic()
    try:
        if enforce:
            kwargs = {"strict": True} if p.get("strict_schema") and p["type"] == "openai" else {}
            out = llm.with_structured_output(
                {"title": "result", **schema}, method="json_schema", include_raw=True, **kwargs
            ).invoke(messages)
            reply, parsed = out["raw"], out["parsed"]
        else:
            reply, parsed = llm.invoke(messages), None
    except Exception as e:  # noqa: BLE001 - each vendor SDK has its own error classes
        raise _vendor_error(e) from e
    ms = int((time.monotonic() - t0) * 1000)
    meta = reply.response_metadata
    stop = str(meta.get("stop_reason") or meta.get("finish_reason") or "").lower()
    if stop in UNUSABLE:
        raise LLMError(f"unusable reply: {stop}")
    text = json.dumps(parsed) if parsed is not None else reply.text
    if not text.strip():
        raise LLMError("empty reply")
    usage = reply.usage_metadata or {}
    return LLMResult(
        text,
        p["model"],
        pid,
        ms,
        usage.get("input_tokens"),
        usage.get("output_tokens"),
        _list_price(p, usage),
    )


def _vendor_error(e: Exception) -> Exception:
    """One vendor's exception as ours: out of allowance, out of time, or a plain failure."""
    status = getattr(e, "status_code", None) or getattr(e, "code", None)
    name = type(e).__name__
    if status == 429 or name.endswith("RateLimitError"):
        return ProviderLimit(f"HTTP 429: {str(e)[:280]}")
    if "Timeout" in name or "timed out" in str(e).lower():
        return LLMError("model call timed out")
    return LLMError(f"HTTP {status}: {str(e)[:300]}" if status else f"{name}: {str(e)[:300]}")


def _list_price(p: dict, usage: dict) -> float | None:
    """Cost in dollars at the prices per million tokens in the provider entry. Input read from
    the prompt cache uses cache_read when it is listed."""
    price = p.get("price_per_mtok")
    if not price or usage.get("input_tokens") is None:
        return None
    cached = (usage.get("input_token_details") or {}).get("cache_read") or 0
    return (
        (usage["input_tokens"] - cached) * price["input"]
        + cached * price.get("cache_read", price["input"])
        + (usage.get("output_tokens") or 0) * price["output"]
    ) / 1_000_000


def strict_schema(schema: dict) -> dict:
    """Rewrite a JSON schema into the strict form OpenAI's structured output requires.

    Every object lists all its properties as required and allows nothing else; a property that
    was optional becomes nullable instead. Free-form maps cannot be expressed and are dropped
    (they are optional where they appear), as are keywords strict mode rejects.
    """
    import copy

    def walk(node):
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        node = {k: walk(v) for k, v in node.items() if k not in ("default", "title")}
        if node.get("type") == "object" or "properties" in node:
            props = node.get("properties", {})
            for name in list(props):
                sub = props[name]
                if (
                    isinstance(sub, dict)
                    and sub.get("type") == "object"
                    and not sub.get("properties")
                ):
                    del props[name]  # a free-form map
            required = set(node.get("required", []))
            for name, sub in props.items():
                if name not in required:
                    props[name] = _nullable(sub)
            node["properties"] = props
            node["required"] = list(props)
            node["additionalProperties"] = False
        return node

    return walk(copy.deepcopy(schema))


def _nullable(sub: dict) -> dict:
    t = sub.get("type")
    if isinstance(t, str) and t != "null":
        return {**sub, "type": [t, "null"]}
    if isinstance(t, list) and "null" not in t:
        return {**sub, "type": [*t, "null"]}
    if "anyOf" in sub and not any(x.get("type") == "null" for x in sub["anyOf"]):
        return {**sub, "anyOf": [*sub["anyOf"], {"type": "null"}]}
    if "$ref" in sub:
        return {"anyOf": [sub, {"type": "null"}]}
    return sub


_IMPL = dict.fromkeys(KEY_ENV, _chat)


def complete(
    role: str, system: str, prompt: str, schema: dict | None = None, retries: int = 2
) -> LLMResult:
    pid, _ = provider_for(role)
    return complete_with(pid, system, prompt, schema, retries)


def complete_with(
    pid: str,
    system: str,
    prompt: str,
    schema: dict | None = None,
    retries: int = 2,
    timeout: float | None = None,
) -> LLMResult:
    """Call one named provider, with retries, stopping cleanly on quota errors. `timeout`
    caps each attempt (a turn with little time left cannot wait the provider's full limit)."""
    p = config()["providers"][pid]
    if timeout:
        p = {**p, "timeout": max(20, min(p.get("timeout", 300), int(timeout)))}
    last: Exception | None = None
    for attempt in range(retries + 1):
        asked = time.monotonic()
        try:
            lock = _lock_for(pid)
            if not lock.acquire(timeout=_WAIT_S):
                log.warning("model %s busy: no free slot in %ss", pid, int(_WAIT_S))
                raise ProviderBusy(f"{pid} is busy with other questions")
            waited = int((time.monotonic() - asked) * 1000)
            try:
                r = _IMPL.get(p["type"], _chat)(pid, p, system, prompt, schema)
            finally:
                lock.release()
            log.info(
                "model call %s",
                json.dumps(
                    {
                        "model": pid,
                        "ms": r.latency_ms,
                        "waited_ms": waited,
                        "in": r.tokens_in,
                        "out": r.tokens_out,
                        "usd": r.cost_usd,
                        "attempt": attempt + 1,
                    }
                ),
            )
            return r
        except LLMError as e:
            if any(m in str(e).lower() for m in LIMIT_MARKERS):
                log.warning("model %s at its limit: %s", pid, str(e)[:160])
                raise ProviderLimit(str(e)[:300]) from e
            log.warning("model %s failed (attempt %s): %s", pid, attempt + 1, str(e)[:160])
            last = e
            # A call that ran out of time already used what the turn could give it; trying
            # again would only make the reader wait twice.
            if "timed out" in str(e):
                break
            if attempt < retries:
                time.sleep(0.5 + random.random() * (0.5 + attempt))
    raise LLMError(f"{pid} failed after {retries + 1} attempts: {last}")
