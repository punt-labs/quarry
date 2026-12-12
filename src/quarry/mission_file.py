"""One YAML file of a mission directory, read through a path guard."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Self, cast, final

import yaml

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from quarry.path_guard import PathGuard


_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"
_BOOL_TAG = "tag:yaml.org,2002:bool"
_MAP_TAG = "tag:yaml.org,2002:map"
# YAML 1.2, which yaml.v3 reads: only true and false are booleans, so a bare
# ``no`` or ``on`` is the string it looks like. PyYAML defaults to YAML 1.1.
_BOOL_RE = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")


@final
class TimestampText(str):
    """An unquoted YAML timestamp, kept as the text that was written.

    Ethos reads ``created_at`` into a string and pairs a reflection with its
    round decision by comparing those strings, so the text must survive. It is
    still a distinct type because ethos refuses an unquoted timestamp where a
    decision wants a string node.
    """

    __slots__ = ()

    @classmethod
    def construct(cls, loader: yaml.SafeLoader, node: yaml.ScalarNode) -> Self:
        """Build one from a timestamp scalar node; PyYAML's constructor hook."""
        return cls(loader.construct_scalar(node))

    def as_datetime_text(self) -> str:
        """Return the text PyYAML's datetime gave, which earlier filings carry."""
        return str(yaml.safe_load(str(self)))


@final
class SourceMapping(dict[str, object]):
    """A mapping that also remembers each scalar value's text as written.

    Ethos decodes any scalar into a string field as its source text, so
    ``author: 0x10`` is ``"0x10"`` and ``author: 007`` is ``"007"``. The values
    stay native (an ``int`` for ``round``) because ethos requires ints there;
    only the string fields read :meth:`written`.
    """

    __slots__ = ("_written",)

    _written: dict[str, str]

    def __new__(cls) -> Self:
        """Build an empty mapping with no recorded text."""
        self = super().__new__(cls)
        self._written = {}
        return self

    @classmethod
    def construct(
        cls, loader: yaml.SafeLoader, node: yaml.MappingNode
    ) -> Iterator[Self]:
        """Yield one, then fill it from a mapping node; PyYAML's constructor hook."""
        data = cls()
        yield data
        data.update(cast("dict[str, object]", loader.construct_mapping(node)))
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode) and isinstance(value, yaml.ScalarNode):
                data._written[key.value] = value.value

    def written(self, key: str, default: str) -> str:
        """Return *key*'s scalar text as written, or *default* when unrecorded."""
        return self._written.get(key, default)


class _MissionLoader(yaml.SafeLoader):
    """A ``SafeLoader`` whose timestamps stay text, on a class of its own.

    ``add_constructor`` copies the constructor table onto the subclass, so the
    process-wide ``SafeLoader`` other modules use is left alone.
    """


_MissionLoader.add_constructor(_TIMESTAMP_TAG, TimestampText.construct)
_MissionLoader.add_constructor(_MAP_TAG, SourceMapping.construct)


@final
class MissionFile:
    """One YAML file of a mission directory, read through the directory's guard."""

    __slots__ = ("_guard", "_path")

    _path: Path
    _guard: PathGuard

    def __new__(cls, path: Path, guard: PathGuard) -> Self:
        """Bind one file path to the guard every read of it goes through."""
        self = super().__new__(cls)
        self._path = path
        self._guard = guard
        return self

    def present(self) -> bool:
        """Return whether the file is here to read: an ``lstat`` of the leaf only.

        Presence is not trust — the guard decides that inside the read. A
        symlink counts as present so that a sealed read refuses it loudly
        (one error line for the mission) rather than the scan passing the
        mission by as "no contract"; the same holds for a real file below a
        mission directory that is itself a link. A directory named like the
        file is not a file and is absent.
        """
        return self._path.is_symlink() or self._path.is_file(follow_symlinks=False)

    def mapping(self) -> Mapping[str, object]:
        """Parse the file as a YAML mapping; an empty file is an empty mapping."""
        data = self._parse()
        if data is None:
            return {}
        if not isinstance(data, dict):
            msg = f"{self._path.name} is not a mapping"
            raise ValueError(msg)
        return cast("dict[str, object]", data)

    def entries(self, key: str) -> list[Mapping[str, object]]:
        """Return the per-round list in the file; an absent file is an empty list.

        Ethos writes the list under *key* in a mapping, but its migration of
        older trees writes the bare sequence as the whole document. Both are
        the same entries, so neither shape costs the mission its rounds.
        """
        if not self.present():
            return []
        data = self._parse()
        entries = data.get(key) if isinstance(data, dict) else data
        if entries is None:
            return []
        if not isinstance(entries, list):
            raise self._shape_error(data, key)
        # YAML is a wire boundary: each entry is checked by the record parser.
        return [e for e in entries if isinstance(e, dict)]

    def _shape_error(self, data: object, key: str) -> ValueError:
        if isinstance(data, dict):
            return ValueError(f"{self._path.name}: {key!r} is not a list")
        return ValueError(f"{self._path.name} is neither a mapping nor a sequence")

    def _parse(self) -> object:
        """Parse the file through the guard as YAML 1.2, timestamps kept as text."""
        loader = _MissionLoader(self._guard.read_text(self._path))
        resolvers = loader.yaml_implicit_resolvers
        loader.yaml_implicit_resolvers = {
            first: [(tag, _BOOL_RE if tag == _BOOL_TAG else rx) for tag, rx in rs]
            for first, rs in resolvers.items()
        }
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
