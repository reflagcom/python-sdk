"""Strict installed-package consumer checks, including expected compile failures."""

import logging
from typing import TypedDict, assert_type

from reflag import AsyncClient, Client, JSONValue


class Model(TypedDict):
    name: str


def logging_consumer() -> None:
    logger = logging.getLogger("application.flags")
    adapter = logging.LoggerAdapter(logger, {"component": "feature-flags"})
    Client(offline=True, logger=logger)
    Client(offline=True, logger=adapter)
    AsyncClient(offline=True, logger=logger)
    AsyncClient(offline=True, logger=adapter)


def sync_consumer(client: Client) -> None:
    assert_type(client.get_flag("boolean"), bool)
    assert_type(client.get_flag("name", default="small"), str)
    assert_type(client.get_flag("limit", default=10), int | float)
    assert_type(client.get_flag("raw", default=None), JSONValue)
    model: Model = {"name": "small"}
    assert_type(client.get_flag("model", default=model), dict[str, JSONValue])
    values: list[str] = ["small"]
    assert_type(client.get_flag("list", default=values), list[JSONValue])
    bound = client.bind({"user": {"id": "u"}})
    assert_type(bound.get_flag("boolean"), bool)
    assert_type(bound.get_flag("limit", default=10), int | float)
    # A category match does NOT prove the object has the default's exact schema.
    unsafe: Model = client.get_flag("model", default=model)  # type: ignore[assignment]
    assert_type(unsafe, Model)


async def async_consumer(client: AsyncClient) -> None:
    await client.initialize()
    assert_type(client.get_flag("boolean"), bool)
    await client.get_flag("boolean")  # type: ignore[misc]
    await client.track("u", "opened")
    bound = client.bind({"user": {"id": "u"}})
    assert_type(bound.get_flag("boolean"), bool)
    await bound.track("opened")
    await client.flush()
    await client.aclose()
