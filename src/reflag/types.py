"""Native JSON types accepted and returned by the SDK."""

from collections.abc import Callable, Mapping
from typing import Literal, TypeAlias, TypedDict

JSONValue: TypeAlias = None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]
Context: TypeAlias = Mapping[str, object]
FlagOverrides: TypeAlias = Mapping[str, object] | Callable[[Context], Mapping[str, object]]
ClientStatus: TypeAlias = Literal[
    "new", "starting", "ready", "fallback", "degraded", "offline", "closed"
]


class UserContext(TypedDict, total=False):
    id: str | int
    name: str
    email: str
    avatar: str
    attributes: Mapping[str, object]


class CompanyContext(TypedDict, total=False):
    id: str | int
    name: str
    avatar: str
    attributes: Mapping[str, object]
