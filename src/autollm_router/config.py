# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Validated startup configuration. Secrets stay in the environment."""

from __future__ import annotations

import os
import re
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlsplit

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

if TYPE_CHECKING:
    from .catalog import Catalog

Name = Annotated[str, Field(pattern=r"\S")]
DEFAULT_POLICY = "Prefer the most cost-effective configuration without significantly compromising response quality."


class UniqueLoader(yaml.SafeLoader):
    """Extend safe_load to reject duplicates before PyYAML overwrites them."""

    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, _ in node.value:
            name = self.construct_object(key, deep=deep)
            if not isinstance(name, str):
                raise ValueError(f"Expected a string key at line {key.start_mark.line + 1}")
            if name in keys:
                raise ValueError(f"Duplicate YAML key at line {key.start_mark.line + 1}")
            keys.add(name)
        return super().construct_mapping(node, deep=deep)


class Settings(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True
    )


def read_settings[T: Settings](path: Path, schema: type[T]) -> T:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)
        return schema.model_validate(data)
    except (yaml.YAMLError, UnicodeError, RecursionError) as exc:
        # YAML parser errors can include whole lines, including accidentally embedded secrets.
        raise ValueError(f"Invalid YAML in {path.name} ({type(exc).__name__})") from None
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_context=False, include_url=False)[0]
        # A catalog mapping key can itself be an invalid URL with embedded credentials.
        location = str(error["loc"][0]) if error["loc"] else "root"
        raise ValueError(f"Invalid {path.name} at {location}: {error['msg']}") from None


def normalize_url(value: str) -> str:
    if any(c.isspace() or c in "?#\\" for c in value):
        raise ValueError("Invalid base URL, query and fragment are forbidden")
    try:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
            raise ValueError
        if parts.port == 0 or parts.netloc.endswith(":"):
            raise ValueError
        url = httpx.URL(value)
        host = url.raw_host.decode("ascii").removesuffix(".")
    except (ValueError, httpx.InvalidURL):
        raise ValueError("Expected an absolute HTTP(S) URL without credentials") from None
    try:
        local = ip_address(host).is_private
    except ValueError:
        # Include underscores for Docker service names. Reject numeric host
        # shorthands that resolvers may interpret as public IPv4 addresses.
        if host.replace(".", "").isdigit() or any(
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,62}", label) or label.endswith("-")
            for label in host.split(".")
        ):
            raise ValueError("Invalid provider host") from None
        local = "." not in host or host.endswith((".test", ".localhost", ".local", ".internal"))
    if url.scheme == "http" and not local:
        raise ValueError("Remote providers require HTTPS")
    return str(url).rstrip("/")


class Provider(Settings):
    base_url: str
    api_key_env: Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")] | None = None

    _url = field_validator("base_url")(normalize_url)

    @field_validator("api_key_env")
    @classmethod
    def check_key_name(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("Omit api_key_env for an unauthenticated provider")
        return value


class DecisionModel(Settings):
    provider: Name
    model: Name


class Model(DecisionModel):
    reasoning_effort: Name | None = None
    description: str = ""


class Config(Settings):
    providers: dict[Name, Provider] = Field(min_length=1)
    decision_model: DecisionModel
    # A single Decisions choice question accepts at most 255 distinct alternatives.
    models: dict[Name, Model] = Field(min_length=1, max_length=255)
    fallback: list[Name] = Field(min_length=1)
    model_name: Name = "auto"
    custom_prompt: str = DEFAULT_POLICY
    prometheus: bool = True

    @model_validator(mode="after")
    def validate_references(self) -> Config:
        for item in [self.decision_model, *self.models.values()]:
            if item.provider not in self.providers:
                raise ValueError("Unknown provider reference")
        if len(set(self.fallback)) != len(self.fallback) or set(self.fallback) - self.models.keys():
            raise ValueError("Fallback must contain unique configured model names")
        return self


def _secret(name: str) -> str:
    value = os.environ.get(name, "")
    if (
        not value
        or not value.isascii()
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        raise ValueError(f"Missing or invalid secret in {name}")
    return value


def load_config(path: Path, catalog: Catalog) -> Config:
    config = read_settings(path, Config)
    service_key = _secret("AUTOLLM_API_KEY")
    for provider in config.providers.values():
        if provider.api_key_env and _secret(provider.api_key_env) == service_key:
            raise ValueError("Service and provider keys must be distinct")
    for name, model in config.models.items():
        url = config.providers[model.provider].base_url
        known = catalog.lookup(url, model.model)
        if known and known.efforts is not None and model.reasoning_effort is not None:
            if model.reasoning_effort not in known.efforts:
                raise ValueError(f"Unsupported reasoning effort for configuration {name}")
    template = Path(__file__).with_name("router_prompt.txt").read_text(encoding="utf-8")
    if "{model_list}" not in template or "{custom_prompt}" not in template:
        raise ValueError("Invalid internal router prompt")
    return config
