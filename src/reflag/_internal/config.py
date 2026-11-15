import logging
import math
import os
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict
from urllib.parse import urlsplit

from reflag.types import FlagOverrides


class Options(TypedDict, total=False):
    secret_key: str | None
    api_base_url: str | None
    offline: bool | None
    sync_mode: Literal["push", "polling"]
    push_url: str
    fetch_timeout: float
    fetch_retries: int
    poll_interval: float
    min_refresh_interval: float
    batch_size: int
    batch_interval: float
    shutdown_timeout: float
    max_pending_events: int
    max_dedupe_entries: int
    flag_overrides: FlagOverrides
    logger: logging.Logger | logging.LoggerAdapter[Any]


def validate_url(value: str) -> str:
    url = urlsplit(value)
    if url.scheme not in ("https", "http") or not url.hostname or url.username or url.password:
        raise ValueError("Expected an absolute HTTP(S) URL without credentials")
    if url.query or url.fragment:
        raise ValueError("Base and push URLs must not contain query strings or fragments")
    return value


def _offline(value: bool | None) -> bool:
    if value is not None:
        if type(value) is not bool:
            raise TypeError("offline must be a boolean")
        return value
    env = os.getenv("REFLAG_OFFLINE", "false").lower()
    if env not in ("true", "false", "1", "0", "on", "off"):
        raise ValueError("REFLAG_OFFLINE must be true/false, 1/0 or on/off")
    return env in ("true", "1", "on")


@dataclass(frozen=True)
class Config:
    secret_key: str = field(repr=False)
    api_base_url: str
    offline: bool
    sync_mode: Literal["push", "polling"] = "push"
    push_url: str = "https://front.reflag.com/sse/server"
    fetch_timeout: float = 10
    fetch_retries: int = 3
    poll_interval: float = 60
    min_refresh_interval: float = 1
    batch_size: int = 100
    batch_interval: float = 10
    shutdown_timeout: float = 5
    max_pending_events: int = 10_000
    max_dedupe_entries: int = 10_000

    @classmethod
    def from_options(cls, options: Options) -> "Config":
        offline = _offline(options.get("offline"))
        key = options.get("secret_key")
        key = os.getenv("REFLAG_SECRET_KEY", "") if key is None else key
        if not isinstance(key, str) or (not offline and not key.strip()):
            raise ValueError("secret_key or REFLAG_SECRET_KEY is required unless offline=True")
        base = options.get("api_base_url")
        if base is None:
            base = os.getenv("REFLAG_API_BASE_URL", "https://front.reflag.com")
        if not isinstance(base, str):
            raise TypeError("api_base_url must be a string")
        values: dict[str, Any] = {
            k: v
            for k, v in options.items()
            if k not in {"secret_key", "api_base_url", "offline", "flag_overrides", "logger"}
        }
        config = cls(
            secret_key=key,
            api_base_url=validate_url(base).rstrip("/") + "/",
            offline=offline,
            **values,
        )
        validate_url(config.push_url)
        if config.sync_mode not in ("push", "polling"):
            raise ValueError("sync_mode must be push or polling")
        for value in (
            config.fetch_timeout,
            config.poll_interval,
            config.batch_interval,
            config.shutdown_timeout,
        ):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError("Durations must be finite positive seconds")
        value = config.min_refresh_interval
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("min_refresh_interval must be finite nonnegative seconds")
        if type(config.fetch_retries) is not int or config.fetch_retries < 0:
            raise ValueError("fetch_retries must be a nonnegative integer")
        for value in (config.batch_size, config.max_pending_events, config.max_dedupe_entries):
            if type(value) is not int or value <= 0:
                raise ValueError("Queue and batch sizes must be positive integers")
        return config
