"""Shared local API/state. Scheduling and network I/O live in the two adapters."""

import logging
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, overload

from reflag._version import __version__
from reflag.context import normalize_context, normalize_id
from reflag.types import ClientStatus, Context, FlagOverrides, JSONValue

from .compatibility import canonical_key, copy_json, parse_date
from .config import Config, Options
from .definitions import is_version, prepare_collection
from .evaluation import Evaluator, Wire


@dataclass(eq=False)
class Snapshot:
    evaluator: Evaluator
    version: int | None
    source: str = "live"
    etag: str | None = None


def local_result(key: str, value: object = ...) -> Wire:
    result: Wire = {"flagKey": key, "resolved": False, "ruleResults": [], "errors": []}
    if value is not ...:
        result["value"] = value
    return result


def category(value: object) -> str:
    return "number" if type(value) in (int, float) else type(value).__name__


def overrides(value: FlagOverrides) -> Callable[[Context], Mapping[str, object]]:
    if callable(value):
        return value
    copied = copy_json(value)
    if not isinstance(copied, dict) or any(not key for key in copied):
        raise ValueError("Overrides must map nonempty flag keys to JSON values")
    return lambda _: copied


class Core:
    def __init__(self, options: Options) -> None:
        self._config = Config.from_options(options)
        self._logger = options.get("logger", logging.getLogger("reflag"))
        self._lock = threading.RLock()
        self._pid = os.getpid()
        self._snapshot: Snapshot | None = None
        self._status: ClientStatus = "new"
        self._initialized = False
        self._closed = False
        self._fresh_at: float | None = None
        self._last_fetch_start: float | None = None
        self._fallback_attempted = False
        self._events: deque[Wire] = deque()
        self._dedupe: OrderedDict[str, float] = OrderedDict()
        self._warnings: OrderedDict[str, float] = OrderedDict()
        self._notify_events: Callable[[], None] = lambda: None
        self._dropped_events = 0
        self._headers = {
            "Authorization": f"Bearer {self._config.secret_key}",
            "reflag-sdk-version": f"python-sdk/{__version__}",
            "Content-Type": "application/json",
        }
        self._namespace = canonical_key(
            {
                "secret": self._config.secret_key,
                "endpoint": self._config.api_base_url,
                "protocol": 2,
            }
        )
        env: dict[str, object] = {}
        for name, value in (("REFLAG_FLAGS_ENABLED", True), ("REFLAG_FLAGS_DISABLED", False)):
            env.update(
                {key.strip(): value for key in os.getenv(name, "").split(",") if key.strip()}
            )
        supplied = overrides(options.get("flag_overrides", {}))
        self._base_overrides: Callable[[Context], Mapping[str, object]] = lambda ctx: {
            **env,
            **supplied(ctx),
        }
        self._override_scopes: ContextVar[tuple[Callable[[Context], Mapping[str, object]], ...]] = (
            ContextVar("reflag_overrides", default=())
        )

    def _ensure_open(self) -> None:
        if self._pid != os.getpid():
            raise RuntimeError("Create a new Reflag client after forking")
        if self._closed:
            raise RuntimeError("Reflag client is closed")

    @property
    def status(self) -> ClientStatus:
        with self._lock:
            return self._status

    @property
    def dropped_events(self) -> int:
        with self._lock:
            return self._dropped_events

    @property
    def flag_state_version(self) -> int | None:
        with self._lock:
            return self._snapshot.version if self._snapshot else None

    def set_flag_overrides(self, value: FlagOverrides) -> None:
        self._ensure_open()
        factory = overrides(value)
        with self._lock:
            self._base_overrides = factory

    def clear_flag_overrides(self) -> None:
        self.set_flag_overrides({})

    @contextmanager
    def override_flags(self, value: FlagOverrides) -> Iterator[None]:
        self._ensure_open()
        token = self._override_scopes.set((*self._override_scopes.get(), overrides(value)))
        try:
            yield
        finally:
            self._override_scopes.reset(token)

    def _allow(self, store: OrderedDict[str, float], key: str) -> bool:
        now = time.monotonic()
        while store and next(iter(store.values())) <= now - 60:
            store.popitem(last=False)
        if key in store:
            return False
        store[key] = now
        while len(store) > self._config.max_dedupe_entries:
            store.popitem(last=False)
        return True

    def _warn(self, identity: str, message: str, *args: object) -> None:
        with self._lock:
            allowed = self._allow(self._warnings, identity)
        if allowed:
            self._logger.warning(message, *args)

    def _queue_event(self, event: Wire, *, dedupe: bool = False) -> None:
        if self._config.offline:
            return
        with self._lock:
            if self._closed:
                return
            if len(self._events) >= self._config.max_pending_events:
                self._dropped_events += 1
                self._warn("queue-full", "Reflag telemetry queue is full; dropping newest event")
                return
            if dedupe and not self._allow(self._dedupe, canonical_key(event)):
                return
            self._events.append(event)
        self._notify_events()

    def _entity_event(
        self,
        kind: str,
        identity: str | int,
        *,
        attributes: Mapping[str, object] | None = None,
        user_id: str | int | None = None,
        active: bool | None = None,
    ) -> None:
        self._ensure_open()
        event: Wire = {"type": kind, f"{kind}Id": normalize_id(identity)}
        if user_id is not None:
            event["userId"] = normalize_id(user_id)
        if attributes is not None:
            copied = copy_json(attributes)
            if not isinstance(copied, dict):
                raise TypeError("attributes must be a mapping")
            event["attributes"] = copied
        self._set_active(event, active)
        self._queue_event(event, dedupe=True)

    @staticmethod
    def _set_active(event: Wire, active: bool | None) -> None:
        if active is not None:
            if type(active) is not bool:
                raise TypeError("active must be a boolean")
            event["context"] = {"active": active}

    def _track(
        self,
        user_id: str | int,
        event: str,
        *,
        company_id: str | int | None = None,
        attributes: Mapping[str, object] | None = None,
        active: bool | None = None,
    ) -> None:
        self._ensure_open()
        if not isinstance(event, str) or not event.strip():
            raise ValueError("event must be a nonempty string")
        copy_json(event)
        item: Wire = {"type": "event", "userId": normalize_id(user_id), "event": event}
        if company_id is not None:
            item["companyId"] = normalize_id(company_id)
        if attributes is not None:
            copied = copy_json(attributes)
            if not isinstance(copied, dict):
                raise TypeError("attributes must be a mapping")
            item["attributes"] = copied
        self._set_active(item, active)
        self._queue_event(item)

    def _sync_context(self, context: Wire, telemetry: bool, active: bool | None) -> None:
        if not telemetry or self._config.offline:
            return
        user_id = context.get("user", {}).get("id")
        for kind in ("company", "user"):
            entity = context.get(kind, {})
            if "id" in entity:
                self._entity_event(
                    kind,
                    entity["id"],
                    attributes={k: v for k, v in entity.items() if k != "id"},
                    user_id=user_id if kind == "company" else None,
                    active=active,
                )

    def _evaluate(
        self,
        context: Context | None,
        key: str | None,
        telemetry: bool,
        active: bool | None,
    ) -> tuple[Wire, dict[str, Wire], Snapshot | None, bool]:
        self._ensure_open()
        if type(telemetry) is not bool or (active is not None and type(active) is not bool):
            raise TypeError("telemetry/active must be booleans")
        ctx = normalize_context(context)
        with self._lock:
            snapshot = self._snapshot
            base = self._base_overrides
            before_init = not self._initialized and not self._config.offline
        self._sync_context(ctx, telemetry, active)
        flags: dict[str, Wire] = {}
        if snapshot:
            evaluator = snapshot.evaluator
            if key is None:
                flags = evaluator.evaluate_all(ctx)["flags"]
            elif key in evaluator.flags:
                result = evaluator.evaluate_flag(ctx, key)
                result.pop("context", None)
                flags[key] = result
            if snapshot.source == "static":
                flags = {
                    name: local_result(name, result.get("value")) for name, result in flags.items()
                }
        values: dict[str, JSONValue] = {}
        for factory in (base, *self._override_scopes.get()):
            override_values = copy_json(factory(deepcopy(ctx)))
            if not isinstance(override_values, dict) or any(not name for name in override_values):
                raise ValueError("Override callbacks must return a JSON value map")
            values.update(override_values)
        for name, value in values.items():
            if key is None or key == name:
                flags[name] = local_result(name, value)
        if key is not None and key not in flags:
            flags[key] = local_result(key)
        return ctx, flags, snapshot, before_init

    def _warn_diagnostics(self, result: Wire) -> None:
        errors = result["errors"]
        if errors:
            self._warn(
                canonical_key([result["flagKey"], errors]),
                "Flag evaluation diagnostics: %s",
                ",".join(e["code"] for e in errors),
            )

    def _check(self, context: Wire, result: Wire, version: int | None, before_init: bool) -> None:
        errors = deepcopy(result["errors"])
        if before_init:
            errors.append(
                {
                    "code": "CLIENT_NOT_INITIALIZED",
                    "message": "Reflag client has not finished initialization.",
                }
            )
        event: Wire = {
            "type": "feature-flag-event",
            "action": "check",
            "key": result["flagKey"],
            "evalContext": context,
            "evalRuleResults": [r["matched"] for r in result["ruleResults"]],
        }
        if version is not None:
            event["flagStateVersion"] = version
        if errors:
            event["evalErrors"] = errors
        if result["resolved"]:
            event.update(
                evalResult=result["variantKey"],
                sourceVersionId=result["sourceVersionId"],
                matchedRuleId=result["matchedRuleId"],
            )
        self._queue_event(event, dedupe=True)

    @overload
    def get_flag(
        self,
        key: str,
        *,
        context: Context | None = None,
        default: bool = False,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> bool: ...
    @overload
    def get_flag(
        self,
        key: str,
        *,
        default: str,
        context: Context | None = None,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> str: ...
    @overload
    def get_flag(
        self,
        key: str,
        *,
        default: int | float,
        context: Context | None = None,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> int | float: ...
    @overload
    def get_flag(
        self,
        key: str,
        *,
        default: Mapping[str, object],
        context: Context | None = None,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> dict[str, JSONValue]: ...
    @overload
    def get_flag(
        self,
        key: str,
        *,
        default: list[Any],
        context: Context | None = None,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> list[JSONValue]: ...
    @overload
    def get_flag(
        self,
        key: str,
        *,
        default: None,
        context: Context | None = None,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> JSONValue: ...
    @overload
    def get_flag(
        self,
        key: str,
        *,
        default: JSONValue,
        context: Context | None = None,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> JSONValue: ...
    def get_flag(
        self,
        key: str,
        *,
        context: Context | None = None,
        default: object = False,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> JSONValue:
        if not isinstance(key, str) or not key:
            raise ValueError("key must be a nonempty string")
        fallback = copy_json(default)
        ctx, flags, snapshot, early = self._evaluate(context, key, telemetry, active)
        result = flags[key]
        self._warn_diagnostics(result)
        value = result.get("value")
        use_default = "value" not in result or (
            fallback is not None and category(value) != category(fallback)
        )
        if use_default and "value" in result:
            self._warn(
                "type:" + key, "Flag %s returned an unexpected JSON category; using default", key
            )
        if telemetry:
            check = {**result, "resolved": False} if use_default else result
            self._check(ctx, check, snapshot.version if snapshot else None, early)
        return copy_json(fallback if use_default else value)

    def get_flags(
        self,
        *,
        context: Context | None = None,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> dict[str, JSONValue]:
        ctx, flags, snapshot, early = self._evaluate(context, None, telemetry, active)
        version = snapshot.version if snapshot else None
        for result in flags.values():
            self._warn_diagnostics(result)
            if telemetry:
                self._check(ctx, result, version, early)
        return {name: copy_json(result.get("value")) for name, result in flags.items()}

    def get_flags_for_bootstrap(
        self,
        *,
        context: Context | None = None,
        telemetry: bool = True,
        active: bool | None = None,
    ) -> dict[str, Any]:
        ctx, flags, snapshot, _ = self._evaluate(context, None, telemetry, active)
        # Use the evaluated snapshot, not a newer one published by an override callback.
        public_keys = (
            {key for key, flag in snapshot.evaluator.flags.items() if flag.get("secret") is False}
            if snapshot
            else set()
        )
        public_flags = {
            key: {
                **flag,
                "errors": [
                    {field: value for field, value in error.items() if field != "source"}
                    for error in flag["errors"]
                ],
            }
            for key, flag in flags.items()
            if key in public_keys
        }
        result: Wire = {"protocolVersion": 2, "context": ctx, "flags": public_flags}
        if snapshot and snapshot.version is not None:
            result["flagStateVersion"] = snapshot.version
        return result

    def get_flag_definitions(self) -> dict[str, Any]:
        self._ensure_open()
        with self._lock:
            snapshot = self._snapshot
        return (
            deepcopy(snapshot.evaluator.definitions) if snapshot else {"flags": [], "segments": []}
        )

    def _accept_live(self, body: Any) -> Snapshot | None:
        if (
            not isinstance(body, dict)
            or body.get("success") is not True
            or (type(body.get("protocolVersion")) is not int or body["protocolVersion"] != 2)
            or not is_version(body.get("flagStateVersion"))
        ):
            raise ValueError("Invalid protocol-v2 response")
        evaluator = prepare_collection(body)
        version = body["flagStateVersion"]
        with self._lock:
            if self._closed or (
                self._snapshot
                and self._snapshot.version is not None
                and version < self._snapshot.version
            ):
                return None
            snapshot = Snapshot(evaluator, version)
            self._snapshot = snapshot
            self._fresh_at = time.monotonic()
            self._status = "ready"
            self._fallback_attempted = True
            return snapshot

    def _accept_fallback(self, body: object) -> None:
        if (
            not isinstance(body, Mapping)
            or type(body.get("schemaVersion")) is not int
            or (body["schemaVersion"] != 2)
            or not isinstance(body.get("savedAt"), str)
            or parse_date(body["savedAt"]) is None
        ):
            raise ValueError("Invalid schema-2 fallback snapshot")
        source = body.get("source", "live")
        version = body.get("flagStateVersion")
        valid_version = version is None if source == "static" else is_version(version)
        if source not in ("static", "live") or not valid_version:
            raise ValueError("Invalid fallback metadata")
        evaluator = prepare_collection(body)
        with self._lock:
            if not self._closed and self._snapshot is None:
                self._snapshot = Snapshot(evaluator, version, source)
                self._status = "fallback"

    def _fallback_snapshot(self, snapshot: Snapshot) -> Wire:
        return {
            "schemaVersion": 2,
            "savedAt": datetime.now(UTC).isoformat(),
            "flagStateVersion": snapshot.version,
            **deepcopy(snapshot.evaluator.definitions),
        }

    def _publish_etag(self, snapshot: Snapshot, etag: str | None) -> None:
        with self._lock:
            if not self._closed and self._snapshot is snapshot:
                snapshot.etag = etag

    def _validator(self, target: int | None) -> str | None:
        with self._lock:
            return self._snapshot.etag if self._snapshot and target is None else None

    def _revalidated(self, etag: str | None) -> None:
        with self._lock:
            if not self._closed and self._snapshot and etag and self._snapshot.etag == etag:
                self._fresh_at = time.monotonic()

    def _refresh_delay(self, target: int | None) -> float:
        if target is not None or self._last_fetch_start is None:
            return 0
        return max(0, self._last_fetch_start + self._config.min_refresh_interval - time.monotonic())

    def _needs_target(self, target: int | None) -> bool:
        self._ensure_open()
        if target is not None and not is_version(target):
            raise ValueError("wait_for_version must be a nonnegative JS-safe integer")
        with self._lock:
            return not (
                target is not None
                and self._snapshot
                and self._snapshot.version is not None
                and self._snapshot.version >= target
            )

    def _take_batch(self, remaining: int) -> list[Wire]:
        with self._lock:
            return [
                self._events.popleft()
                for _ in range(min(len(self._events), self._config.batch_size, remaining))
            ]


class BoundReads:
    def __init__(self, root: Core, context: Context, telemetry: bool, active: bool | None) -> None:
        root._ensure_open()
        if type(telemetry) is not bool or (active is not None and type(active) is not bool):
            raise TypeError("telemetry/active must be booleans")
        self._root = root
        self._context = normalize_context(context)
        self._telemetry = telemetry
        self._active = active
        root._sync_context(self._context, telemetry, active)

    @property
    def context(self) -> Context:
        return deepcopy(self._context)

    @overload
    def get_flag(self, key: str, *, default: bool = False) -> bool: ...
    @overload
    def get_flag(self, key: str, *, default: str) -> str: ...
    @overload
    def get_flag(self, key: str, *, default: int | float) -> int | float: ...
    @overload
    def get_flag(self, key: str, *, default: Mapping[str, object]) -> dict[str, JSONValue]: ...
    @overload
    def get_flag(self, key: str, *, default: list[Any]) -> list[JSONValue]: ...
    @overload
    def get_flag(self, key: str, *, default: None) -> JSONValue: ...
    @overload
    def get_flag(self, key: str, *, default: JSONValue) -> JSONValue: ...
    def get_flag(self, key: str, *, default: object = False) -> JSONValue:
        return self._root.get_flag(
            key,
            context=self._context,
            default=copy_json(default),
            telemetry=self._telemetry,
            active=self._active,
        )

    def get_flags(self) -> dict[str, JSONValue]:
        return self._root.get_flags(
            context=self._context, telemetry=self._telemetry, active=self._active
        )

    def get_flags_for_bootstrap(self) -> dict[str, Any]:
        return self._root.get_flags_for_bootstrap(
            context=self._context, telemetry=self._telemetry, active=self._active
        )

    def _track_bound(
        self,
        event: str,
        *,
        attributes: Mapping[str, object] | None,
        active: bool | None,
    ) -> None:
        self._root._ensure_open()
        if not self._telemetry:
            return
        user = self._context.get("user", {}).get("id")
        if user is None:
            self._root._warn("bound-no-user", "Cannot track a bound event without a user ID")
            return
        self._root._track(
            user,
            event,
            company_id=self._context.get("company", {}).get("id"),
            attributes=attributes,
            active=self._active if active is None else active,
        )
