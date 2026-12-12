"""One YAML file of a mission directory, read through a path guard."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self, cast, final

import yaml

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from quarry.path_guard import PathGuard


_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"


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
        """Parse the file through the guard, timestamps kept as text; any shape."""
        loader = yaml.SafeLoader(self._guard.read_text(self._path))
        # Ethos reads ``created_at`` into a string and pairs a reflection with
        # its round decision by comparing those strings. Resolving an unquoted
        # timestamp to a datetime would change it (``2026-09-09T05:50:07Z``
        # becomes ``2026-09-09 05:50:07+00:00``) and break the pairing.
        loader.yaml_implicit_resolvers = {
            first: [(tag, rx) for tag, rx in resolvers if tag != _TIMESTAMP_TAG]
            for first, resolvers in loader.yaml_implicit_resolvers.items()
        }
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
