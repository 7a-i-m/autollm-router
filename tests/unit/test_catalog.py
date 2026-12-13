# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

from pathlib import Path

import pytest
import yaml

from autollm_router.catalog import _requirements, load_catalog
from autollm_router.config import DEFAULT_POLICY, Config, Provider, load_config
from autollm_router.decision import prompt

MINIMAL = """
providers:
  local: {base_url: http://vllm:8000/v1/}
decision_model: {provider: local, model: judge}
models:
  first: {provider: local, model: custom, description: Short edits.}
  second: {provider: local, model: custom, reasoning_effort: high, description: Code review.}
fallback: [second]
"""


@pytest.fixture
def catalog():
    return load_catalog()


@pytest.fixture
def minimal(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOLLM_API_KEY", "test-token")
    path = tmp_path / "autollm.yaml"
    path.write_text(MINIMAL)
    return path


def test_defaults_and_unknown_models(minimal, catalog):
    config = load_config(minimal, catalog)
    assert config.model_name == "auto"
    assert config.prometheus is True
    assert config.custom_prompt == DEFAULT_POLICY
    assert config.providers["local"].base_url == "http://vllm:8000/v1"
    assert config.providers["local"].api_key_env is None
    assert list(config.models) == ["first", "second"]
    assert config.models["first"].reasoning_effort is None
    assert config.models["first"].service_tier is None
    assert config.models["second"].reasoning_effort == "high"
    assert catalog.exclusions(config, "chat/completions", {"stream": True, "new": 42}) == {}
    assert set(catalog.exclusions(config, "responses", {})) == set(config.models)


@pytest.mark.parametrize(
    "change",
    [
        {"model_name": " "},
        {"prometheus": "true"},
        {"custom_prompt": None},
        {"custom_prompt": 1},
        {"openai_base_url": "https://example.org"},
        {"strategy": "test"},
        {"fallback": ["second", "second"]},
        {"fallback": ["other"]},
        {"fallback": []},
        {"providers": {}},
        {"models": {}},
        {"decision_model": {"provider": "oops", "model": "judge"}},
        {"decision_model": {"provider": "local", "model": "judge", "api": "chat"}},
    ],
)
def test_invalid_settings(change, minimal, catalog):
    minimal.write_text(yaml.safe_dump(yaml.safe_load(MINIMAL) | change))
    with pytest.raises(ValueError):
        load_config(minimal, catalog)


@pytest.mark.parametrize(
    "item",
    [
        "provider: local, model: x, reasoning_effort: [high, low]",
        "provider: local, model: x, service_tier: [fast, flex]",
        "provider: local, model: x, service_tier: ' '",
        "provider: local, model: x, api_key: secret",
        "provider: wrong, model: x",
        "provider: local, model: ' '",
        "provider: local, model: x, model: y",
    ],
)
def test_invalid_entries(item, minimal, catalog):
    minimal.write_text(MINIMAL.replace("provider: local, model: custom,", item + ",", 1))
    with pytest.raises(ValueError):
        load_config(minimal, catalog)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"description": None},
        {"description": False},
        {"description": ""},
        {"description": " \t\n"},
    ],
)
def test_description_required_even_for_one_candidate(fields, minimal, catalog):
    data = yaml.safe_load(MINIMAL)
    data["models"] = {"second": {"provider": "local", "model": "custom", **fields}}
    minimal.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match=r"models\.second\.description: expected nonblank text"):
        load_config(minimal, catalog)


def test_duplicate_names_and_illegal_yaml(minimal, catalog):
    for text in (
        MINIMAL.replace("second:", "first:"),
        MINIMAL + "fallback: [first]\n",
        MINIMAL + "custom_prompt: !!python/name:os.environ",
        MINIMAL.replace("first:", "'  ':"),
    ):
        minimal.write_text(text)
        with pytest.raises(ValueError):
            load_config(minimal, catalog)


def test_choice_limit():
    data = yaml.safe_load(MINIMAL)
    candidate = data["models"]["first"]
    data["models"] = {f"item-{n}": candidate for n in range(255)}
    data["fallback"] = ["item-0"]
    assert len(Config.model_validate(data).models) == 255
    data["models"]["last"] = candidate
    with pytest.raises(ValueError):
        Config.model_validate(data)


@pytest.mark.parametrize(
    "url",
    [
        "not-an-url",
        "https:///v1",
        "https://a:b@host",
        "https://host/v1#",
        "https://host/v1?token=secret",
        "ftp://localhost/",
        "http://remote.example.com",
        "https://x:70000",
        "https://host/path with spaces",
        "https://host:0/v1",
        "https://./",
        "https://%20/",
        "https://host..invalid/",
        "http://134744072/",
    ],
)
def test_invalid_provider_urls(url):
    with pytest.raises(ValueError) as failure:
        Provider(base_url=url)
    assert "secret" not in str(failure.value)


def test_secrets_are_required_and_distinct(minimal, catalog, monkeypatch):
    minimal.write_text(MINIMAL.replace("base_url:", "api_key_env: UPSTREAM_KEY, base_url:"))
    monkeypatch.delenv("UPSTREAM_KEY", raising=False)
    with pytest.raises(ValueError, match="UPSTREAM_KEY"):
        load_config(minimal, catalog)
    monkeypatch.setenv("UPSTREAM_KEY", "test-token")
    with pytest.raises(ValueError, match="distinct") as failure:
        load_config(minimal, catalog)
    assert "test-token" not in str(failure.value)
    monkeypatch.delenv("AUTOLLM_API_KEY")
    with pytest.raises(ValueError, match="AUTOLLM_API_KEY"):
        load_config(minimal, catalog)


@pytest.mark.parametrize(
    "payload",
    [
        {"tools": [{"type": "function"}]},
        {"tools": [{"type": "code_interpreter"}]},
        {"messages": [{"content": [{"type": "image_url", "image_url": {"url": "x"}}]}]},
        {"messages": [{"content": [{"type": "file", "file": {"file_id": "x"}}]}]},
        {"messages": [{"role": "tool"}]},
        {"messages": [{"encrypted_content": "abc"}]},
        {"messages": [{"content": [{"type": "input_audio"}]}]},
        {"response_format": {"type": "json_schema"}},
        {"reasoning": {"summary": "auto"}},
        {"previous_response_id": "resp_1"},
        {"tool_choice": {"type": "function"}},
    ],
)
def test_unknown_capabilities_are_conservative(payload, catalog, minimal):
    config = load_config(minimal, catalog)
    assert set(catalog.exclusions(config, "chat/completions", payload)) == set(config.models)


@pytest.mark.parametrize(
    "kind, call",
    [
        ("function", {"tool_calls": [{"type": "function", "function": {"arguments": "x" * 4000}}]}),
        ("custom", {"tool_calls": [{"type": "custom", "custom": {"input": "x" * 4000}}]}),
        ("function", {"function_call": {"arguments": "x" * 4000}}),
    ],
)
def test_chat_history_counts_arguments_and_preserves_tool_kind(kind, call):
    messages = [
        {"role": "assistant", **call},
        {"role": "tool", "content": "ok"},
        {"role": "user", "content": "Next"},
    ]
    required, size = _requirements({"messages": messages}, "chat/completions")
    assert required == {kind}
    assert size == 4006


@pytest.mark.parametrize("filename", ["autollm.example.yaml", "autollm.mixed.example.yaml"])
def test_example_routing_instructions(filename, monkeypatch, catalog):
    monkeypatch.setenv("AUTOLLM_API_KEY", "test-service")
    monkeypatch.setenv("OPENAI_API_KEY", "test-provider")
    config = load_config(Path(__file__).parents[2] / filename, catalog)
    assert "custom_prompt" in config.model_fields_set
    instructions = prompt(config, list(config.models))
    for model in config.models.values():
        assert model.description.strip() and model.description in instructions
    assert instructions.endswith(config.custom_prompt)


def test_catalog_contains_only_technical_metadata(catalog):
    for destination in catalog.model_dump()["destinations"].values():
        assert "container_prices" not in destination
        for model in destination["models"].values():
            assert "generation" not in model and "decision" not in model


def test_packaged_catalog_and_example(monkeypatch, catalog, minimal):
    monkeypatch.setenv("OPENAI_API_KEY", "provider-test")
    path = Path(__file__).parents[2] / "autollm.example.yaml"
    config = load_config(path, catalog)
    url = config.providers["openai"].base_url
    assert catalog.supports(url, "containers")
    assert catalog.lookup("https://other.test/v1", "gpt-6-luna") is None
    for payload in ({"temperature": 0}, {"tools": [{"type": "function"}]}):
        assert set(catalog.exclusions(config, "chat/completions", payload)) == {"normal", "premium"}
    assert not catalog.exclusions(config, "chat/completions", {"service_tier": "flex"})
    assert not catalog.exclusions(config, "responses", {"tools": [{"type": "function"}]})
    assert not catalog.exclusions(config, "responses", {"tools": [{"type": "code_interpreter"}]})
    assert set(catalog.exclusions(config, "responses", {"max_output_tokens": 128001})) == set(
        config.models
    )
    minimal.write_text(
        path.read_text().replace("reasoning_effort: medium", "reasoning_effort: none")
    )
    with pytest.raises(ValueError, match="effort"):
        load_config(minimal, catalog)


@pytest.mark.parametrize(
    "model,allowed,blocked",
    [
        ("gpt-6-luna", "flex", "ultrafast"),
        ("gpt-6.1-terra", "flex", "ultrafast"),
        ("gpt-6.2-sol", "ultrafast", "flex"),
        ("gpt-6.2-astra", "ultrafast", "flex"),
        ("gpt-6.3-astra", "fast", "ultrafast"),
    ],
)
def test_configured_service_tier_checked_at_startup(minimal, catalog, model, allowed, blocked):
    data = yaml.safe_load(MINIMAL)
    data["providers"]["local"]["base_url"] = "https://api.openai.com/v1"
    candidate = data["models"]["first"]
    candidate.update(model=model, service_tier=allowed)
    minimal.write_text(yaml.safe_dump(data))
    assert load_config(minimal, catalog).models["first"].service_tier == allowed

    candidate["service_tier"] = blocked
    minimal.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="Unsupported service tier for configuration first"):
        load_config(minimal, catalog)


def test_override_catalog(minimal, tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text("""
destinations:
  http://vllm:8000/v1/:
    operations: [containers, responses]
    models:
      custom:
        endpoints: [responses]
        features: [code_interpreter]
        code_interpreter_efforts: [high]
        context: 128
""")
    catalog = load_catalog(path)
    config = load_config(minimal, catalog)
    assert not catalog.supports("https://api.openai.com/v1", "containers")
    assert catalog.lookup("http://vllm:8000/v1", "custom") is not None
    assert set(
        catalog.exclusions(config, "responses", {"tools": [{"type": "code_interpreter"}]})
    ) == {"first"}
    assert not catalog.exclusions(config, "responses", {"input": "x" * 120, "max_output_tokens": 8})
    assert (
        len(catalog.exclusions(config, "responses", {"input": "x" * 120, "max_output_tokens": 9}))
        == 2
    )
    original = path.read_text()
    for invalid in ("context: 0", "context: 128\n        max_output: 129", "unknown: true"):
        path.write_text(original.replace("context: 128", invalid))
        with pytest.raises(ValueError):
            load_catalog(path)


@pytest.mark.parametrize(
    "tool", ["web_search", "file_search", "code_interpreter", "image_generation"]
)
def test_hosted_tools_require_responses(tool, monkeypatch, catalog):
    monkeypatch.setenv("AUTOLLM_API_KEY", "test-service")
    monkeypatch.setenv("OPENAI_API_KEY", "test-provider")
    config = load_config(Path(__file__).parents[2] / "autollm.example.yaml", catalog)
    payload = {"tools": [{"type": tool}]}
    assert set(catalog.exclusions(config, "chat/completions", payload)) == set(config.models)
    assert not catalog.exclusions(config, "responses", payload)
