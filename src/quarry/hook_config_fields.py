"""Read the scalar fields in the hooks' auto_capture config block."""

from __future__ import annotations

import logging
from typing import Self, final

logger = logging.getLogger(__name__)

_YAML_BOOLEANS: dict[str, bool] = {
    **dict.fromkeys(("true", "yes", "on"), True),
    **dict.fromkeys(("false", "no", "off"), False),
}


@final
class HookConfigFields:
    """Apply defaults to missing fields but never enable a malformed one."""

    __slots__ = ("_data",)

    _data: dict[str, str]

    def __new__(cls, data: dict[str, str]) -> Self:
        """Bind the parsed fields for one hook config block."""
        self = super().__new__(cls)
        self._data = data
        return self

    def boolean(self, key: str, *, default: bool) -> bool:
        """Read a case-insensitive YAML boolean or use the absent-field default."""
        val = self._data.get(key)
        if val is None:
            return default
        if (parsed := _YAML_BOOLEANS.get(val.lower())) is not None:
            return parsed
        logger.warning(
            "hook-config: unrecognized boolean %r for %s, defaulting to False",
            val,
            key,
        )
        return False
