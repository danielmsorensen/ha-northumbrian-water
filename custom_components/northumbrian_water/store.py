"""A dataclass kept in Home Assistant's storage, versioned.

A saved value that is missing, of another version or unreadable loads as None,
so a damaged or outdated file never stops setup.
"""

from __future__ import annotations

import logging
import types
from dataclasses import MISSING, fields, is_dataclass
from datetime import date, datetime
from typing import Any, Union, get_args, get_origin, get_type_hints

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)


class DataclassStore[T]:
    """One dataclass value in storage.

    Fields may be dataclasses, dates, aware datetimes, sets, lists, tuples,
    plain scalars, or None where the type allows it. A field added with a
    default needs no version bump: a value saved without it loads with the
    default.
    """

    def __init__(
        self, hass: HomeAssistant, version: int, key: str, kind: type[T]
    ) -> None:
        self._kind = kind
        self._store: Store[dict[str, Any]] = Store(hass, version, key, private=True)

    async def async_load(self) -> T | None:
        """Return the saved value, or None if there is none it can use."""
        try:
            raw = await self._store.async_load()
        except (NotImplementedError, HomeAssistantError) as err:
            # Another version (no migration, or newer after a downgrade), or
            # an unreadable file.
            _LOGGER.debug("Ignoring %s: %r", self._store.key, err)
            return None
        if raw is None:
            return None
        try:
            return _decode(self._kind, raw)
        except (NameError, TypeError, ValueError) as err:
            _LOGGER.debug("Ignoring unreadable %s: %s", self._store.key, err)
            return None

    async def async_save(self, value: T) -> None:
        """Replace the saved value."""
        await self._store.async_save(_encode(value))

    async def async_remove(self) -> None:
        """Delete the saved value."""
        await self._store.async_remove()


def _encode(value: Any) -> Any:
    """Return ``value`` as JSON-ready data: dates as ISO text, sets sorted."""
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _encode(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, set):
        return [_encode(item) for item in sorted(value)]
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    return value


def _decode(kind: Any, value: Any) -> Any:
    """Rebuild a value of type ``kind`` from ``_encode``'s output.

    Raises TypeError or ValueError on anything that does not fit, so a damaged
    file is dropped whole rather than half read.
    """
    origin = get_origin(kind)
    if origin in (Union, types.UnionType):
        if value is None:
            if type(None) in get_args(kind):
                return None
            raise TypeError("unexpected null")
        (inner,) = (arg for arg in get_args(kind) if arg is not type(None))
        return _decode(inner, value)
    if origin in (list, set, tuple):
        args = get_args(kind)
        if origin is tuple and args[1:] != (Ellipsis,):
            raise TypeError(f"cannot read fixed-length {kind!r}")
        if not isinstance(value, list):
            raise TypeError(f"expected a list, got {type(value).__name__}")
        return origin(_decode(args[0], item) for item in value)
    if is_dataclass(kind):
        if not isinstance(value, dict):
            raise TypeError(f"expected an object for {kind.__name__}")
        hints = get_type_hints(kind)
        kwargs = {}
        for item in fields(kind):
            if item.name in value:
                kwargs[item.name] = _decode(hints[item.name], value[item.name])
            elif item.default is MISSING and item.default_factory is MISSING:
                raise ValueError(f"{kind.__name__} lacks {item.name}")
        return kind(**kwargs)
    if kind is datetime:
        if not isinstance(value, str):
            raise TypeError("expected an ISO time")
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            raise ValueError("expected an aware time")
        return stamp
    if kind is date:
        if not isinstance(value, str):
            raise TypeError("expected an ISO date")
        return date.fromisoformat(value)
    # JSON blurs whole floats and ints; either way round the number is kept.
    if kind is float and type(value) is int:
        return float(value)
    if kind is int and type(value) is float and value.is_integer():
        return int(value)
    if kind in (bool, int, float, str):
        if type(value) is not kind:
            raise TypeError(f"expected {kind.__name__}, got {type(value).__name__}")
        return value
    raise TypeError(f"cannot read {kind!r}")
