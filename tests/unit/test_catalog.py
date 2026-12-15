# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from autollm_router.catalog import ImagePrices, Prices, _requirements, load_catalog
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
    assert config.response_costs is False
    assert config.max_sse_event_mib == 1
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
        {"response_costs": "true"},
        {"max_sse_event_mib": 0},
        {"max_sse_event_mib": 65},
        {"max_sse_event_mib": "32"},
        {"max_sse_event_mib": 32.0},
        {"max_sse_event_mib": True},
        {"max_sse_event_mib": None},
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


def test_configurable_sse_event_budget(minimal, catalog):
    data = yaml.safe_load(MINIMAL)
    data["max_sse_event_mib"] = 32
    minimal.write_text(yaml.safe_dump(data))
    assert load_config(minimal, catalog).max_sse_event_mib == 32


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


def test_file_search_history_counts_queries_and_results():
    search = {
        "type": "file_search_call",
        "queries": ["why?"],
        "results": [{"text": "é"}, {"text": "abc"}, {"file_id": "no-text"}],
    }
    required, size = _requirements({"input": [search]}, "responses")
    assert required == {"file_search"}
    assert size == 9


def test_chat_null_options_do_not_require_capabilities(minimal, catalog):
    config = load_config(minimal, catalog)
    payload = {"web_search_options": None, "messages": [{"role": "assistant", "audio": None}]}
    assert not catalog.exclusions(config, "chat/completions", payload)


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


def test_catalog_contains_decimal_model_and_tool_prices(catalog):
    url = "https://api.openai.com/v1"
    assert catalog.tool_prices(url) == {
        "web_search_call": Decimal("0.01"),
        "file_search_call": Decimal("0.0025"),
    }
    models = catalog.destinations[url].models
    assert all(model.generation is not None for model in models.values())
    decision = catalog.prices(url, "gpt-6-luna", "decision")
    assert decision is not None and decision.output == 0
    assert catalog.prices(url, "gpt-6.1-terra", "decision") is None
    generation = catalog.prices(url, "gpt-6.2-sol", "generation")
    assert generation is not None and generation.output == Decimal("10")
    assert models["gpt-6.2-astra"].generation == models["gpt-6.3-astra"].generation
    assert catalog.prices("https://other.test/v1", "gpt-6-luna", "generation") is None
    assert catalog.prices(url, "gpt-6-luna", "unknown") is None
    assert catalog.tool_prices("https://other.test/v1") == {}


def test_catalog_contains_decimal_image_prices(catalog):
    url = "https://api.openai.com/v1"
    expected = ImagePrices(
        text_input=Decimal("5"),
        cached_text_input=Decimal("1.25"),
        image_input=Decimal("8"),
        cached_image_input=Decimal("2"),
        image_output=Decimal("30"),
    )
    for model in ("gpt-image-2.6-flare", "gpt-image-2.6-sunburst", "gpt-image-2.5-flare"):
        assert catalog.image_prices(url, model) == expected
    assert catalog.image_prices(url, "unknown") is None
    assert catalog.image_prices("https://other.test/v1", "gpt-image-2.6-flare") is None


def test_image_prices_require_complete_nonnegative_rates():
    values = {
        "text_input": 5,
        "cached_text_input": 1.25,
        "image_input": 8,
        "cached_image_input": 2,
        "image_output": 30,
    }
    for field in values:
        incomplete = values.copy()
        incomplete.pop(field)
        with pytest.raises(ValueError):
            ImagePrices.model_validate(incomplete)
        with pytest.raises(ValueError):
            ImagePrices.model_validate(values | {field: -1})


def test_prices_use_exact_categories_and_long_context_boundary():
    rates = Prices.model_validate(
        {
            "input": 1,
            "output": 5,
            "cached_input": 2.5,
            "cache_write": 3,
            "cache_write_12h": 4,
            "long_context_threshold": 10,
            "long_input": 10,
            "long_output": 50,
            "long_cached_input": 20,
            "long_cache_write": 30,
            "long_cache_write_12h": 40,
        }
    )
    tokens = {
        "input": 5,
        "cached_input": 2,
        "cache_write": 2,
        "cache_write_12h": 1,
        "output": 3,
    }
    assert rates.cost(tokens) == Decimal("0.000035")
    assert rates.cost(tokens | {"input": 6}) == Decimal("0.00035")


def test_prices_require_only_rates_for_categories_that_were_used():
    rates = Prices.model_validate({"input": 1, "output": 0})
    assert rates.cost({"input": 2, "cached_input": 0, "output": 3}) == Decimal("0.000002")
    assert rates.cost({"input": 2, "cached_input": 1, "output": 0}) is None
    assert rates.cost({"input": -1, "output": 0}) is None
    assert rates.cost({"input": True, "output": 0}) is None


@pytest.mark.parametrize("value", [True, -1, float("nan"), float("inf"), "bad", []])
def test_prices_reject_invalid_decimal_values(value):
    with pytest.raises(ValueError):
        Prices.model_validate({"input": value, "output": 1})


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


def test_override_catalog(minimal, tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text("""
destinations:
  http://vllm:8000/v1/:
    operations: [containers, responses]
    models:
      custom:
        endpoints: [responses, chat/completions]
        features: [code_interpreter, web_search]
        code_interpreter_efforts: [high]
        context: 128
        generation: {input: 0.25, output: 1}
    tool_prices: {custom_tool_call: 0.75}
""")
    catalog = load_catalog(path)
    config = load_config(minimal, catalog)
    assert not catalog.supports("https://api.openai.com/v1", "containers")
    assert catalog.lookup("http://vllm:8000/v1", "custom") is not None
    prices = catalog.prices("http://vllm:8000/v1", "custom", "generation")
    assert prices is not None
    assert prices.cost({"input": 4, "output": 1}) == Decimal("0.000002")
    assert catalog.tool_prices("http://vllm:8000/v1") == {"custom_tool_call": Decimal("0.75")}
    assert not catalog.exclusions(config, "chat/completions", {"web_search_options": {}})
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
