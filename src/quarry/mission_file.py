"""One YAML file of a mission directory, read through a path guard."""

from __future__ import annotations

import datetime
import re
from typing import TYPE_CHECKING, Protocol, Self, cast, final, override

import yaml

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from quarry.path_guard import PathGuard


_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"
_INT_TAG = "tag:yaml.org,2002:int"
_MAP_TAG = "tag:yaml.org,2002:map"
_SEQ_TAG = "tag:yaml.org,2002:seq"
_MERGE_TAG = "tag:yaml.org,2002:merge"

# Scalar resolution as yaml.v3 does it (YAML 1.2 core plus its documented
# leniencies), not as PyYAML's YAML 1.1 does it: a bare ``no`` is a string,
# ``1:30`` is a string (no base 60), ``0o10`` is the int 8 and ``=`` is a string.
# Go strips ``_`` before parsing a number, so the number patterns see the text
# with them removed. A timestamp is only what ``time.Parse`` accepts.
_BOOL = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_INT = re.compile(
    r"^[-+]?(?:0[bB][01]+|0[oO][0-7]+|0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)$"
)
_FLOAT = re.compile(r"^[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?$")
_FLOAT_WORD = re.compile(r"^(?:[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$")
_DAY = r"(?P<y>\d{4})-(?P<mo>\d{1,2})-(?P<d>\d{1,2})"
_CLOCK = r"(?P<h>\d{1,2}):(?P<mi>\d{1,2}):(?P<s>\d{1,2})(?:\.\d+)?"
_TIMESTAMP_FORMATS = (
    re.compile(rf"^{_DAY}$"),
    re.compile(rf"^{_DAY}[Tt]{_CLOCK}(?:Z|[-+]\d{{2}}:\d{{2}})$"),
    re.compile(rf"^{_DAY} {_CLOCK}$"),
)


class _Matcher(Protocol):
    """What PyYAML's resolver calls on a pattern."""

    def match(self, text: str, /) -> object:
        """Return something truthy when *text* is of the kind."""


@final
class _WithoutUnderscores:
    """A pattern that reads the text with its ``_`` separators removed."""

    __slots__ = ("_pattern",)

    _pattern: re.Pattern[str]

    def __new__(cls, pattern: re.Pattern[str]) -> Self:
        """Wrap *pattern*."""
        self = super().__new__(cls)
        self._pattern = pattern
        return self

    def match(self, text: str) -> object:
        """Return the match of the text without ``_``, or ``None``."""
        return self._pattern.match(text.replace("_", ""))


@final
class _Timestamp:
    """The timestamps yaml.v3 reads; a date that does not exist is plain text."""

    __slots__ = ()

    def match(self, text: str) -> bool:
        """Return whether *text* is a date or datetime that exists."""
        found = (m for f in _TIMESTAMP_FORMATS if (m := f.match(text)))
        return any(map(_Timestamp._exists, found))

    @staticmethod
    def _exists(found: re.Match[str]) -> bool:
        """Return whether the matched date and clock fields name a real moment."""
        fields = {**dict.fromkeys(("h", "mi", "s"), "0"), **found.groupdict()}
        try:
            datetime.datetime(
                int(fields["y"]),
                int(fields["mo"]),
                int(fields["d"]),
                int(fields["h"]),
                int(fields["mi"]),
                int(fields["s"]),
            )
        except ValueError:
            return False
        return True


_YAML12_SCALARS: tuple[tuple[str, _Matcher, str], ...] = (
    ("tag:yaml.org,2002:bool", _BOOL, "tTfF"),
    ("tag:yaml.org,2002:int", _WithoutUnderscores(_INT), "-+0123456789"),
    ("tag:yaml.org,2002:float", _FLOAT_WORD, "-+."),
    ("tag:yaml.org,2002:float", _WithoutUnderscores(_FLOAT), "-+0123456789."),
    (_TIMESTAMP_TAG, _Timestamp(), "0123456789"),
)
_REPLACED_TAGS = frozenset({tag for tag, _, _ in _YAML12_SCALARS}) | {
    "tag:yaml.org,2002:value"
}


def _yaml12_resolvers() -> dict[str | None, list[tuple[str, _Matcher]]]:
    """Return the implicit resolvers with scalar resolution as yaml.v3 does it."""
    table: dict[str | None, list[tuple[str, _Matcher]]] = {}
    for tag, pattern, firsts in _YAML12_SCALARS:
        for first in firsts:
            table.setdefault(first, []).append((tag, pattern))
    for first, rules in yaml.SafeLoader.yaml_implicit_resolvers.items():
        kept = [(tag, rx) for tag, rx in rules if tag not in _REPLACED_TAGS]
        table.setdefault(first, []).extend(kept)
    return table


def _construct_int(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> int:
    """Build an int as Go's ``ParseInt`` with base 0 reads it.

    That is ``0o``, ``0b`` and ``0x`` in either case, and a leading zero for octal.
    """
    text = loader.construct_scalar(node).replace("_", "")
    sign, body = ("-", text[1:]) if text[:1] == "-" else ("", text.removeprefix("+"))
    is_octal = body[:1] == "0" and body[1:2].isdigit()
    return int(sign + body, 8 if is_octal else 0)


def _kind_error(expected: str, node: yaml.Node) -> yaml.constructor.ConstructorError:
    """Return the parse error for a node of the wrong kind, naming kinds only.

    PyYAML's own error quotes the source line, which may be private prose.
    """
    found = type(node).__name__.removesuffix("Node").lower()
    msg = f"expected a {expected} node, but found a {found} node"
    return yaml.constructor.ConstructorError(None, None, msg, None)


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
        """Build one from a timestamp scalar node; PyYAML's constructor hook.

        A scalar tagged ``!!timestamp`` that is no date or datetime is refused
        here, so no later reader renders text that was never a timestamp.
        """
        # The loader's construct_scalar refuses a collection node.
        text = loader.construct_scalar(node)
        if not loader.timestamp_regexp.match(text):
            msg = "a !!timestamp scalar is not a date or datetime"
            raise ValueError(msg)
        loader.construct_yaml_timestamp(node)
        return cls(text)

    def as_datetime_text(self) -> str:
        """Return the text PyYAML's datetime gave, which earlier filings carry."""
        return str(yaml.safe_load(str(self)))


@final
class SourceSequence(list[object]):
    """A sequence that also remembers each scalar item's text as written.

    ``signals: [0x10, ~]`` is ``["0x10", ""]`` to ethos; the native items
    would read ``16`` and ``None``.
    """

    __slots__ = ("_written",)

    _written: tuple[str | None, ...]

    def __new__(cls) -> Self:
        """Build an empty sequence with no recorded text."""
        self = super().__new__(cls)
        self._written = ()
        return self

    @classmethod
    def construct(cls, loader: yaml.SafeLoader, node: yaml.Node) -> Iterator[Self]:
        """Yield one, then fill it from a sequence node; PyYAML's constructor hook."""
        if not isinstance(node, yaml.SequenceNode):
            raise _kind_error("sequence", node)
        data = cls()
        yield data
        data.extend(loader.construct_sequence(node))
        data._written = tuple(
            item.value if isinstance(item, yaml.ScalarNode) else None
            for item in node.value
        )

    def written(self) -> tuple[str | None, ...]:
        """Return each item's text as written; ``None`` marks a collection item."""
        return self._written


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
    def construct(cls, loader: yaml.SafeLoader, node: yaml.Node) -> Iterator[Self]:
        """Yield one, then fill it from a mapping node; PyYAML's constructor hook.

        A key written twice is refused, as yaml.v3 refuses it. The check reads
        the literal keys before PyYAML merges ``<<`` into the node, so a key
        that overrides a merged one is not a repeat. The message names the key,
        never its value.
        """
        if not isinstance(node, yaml.MappingNode):
            raise _kind_error("mapping", node)
        cls._refuse_repeats(node)
        data = cls()
        yield data
        data.update(cast("dict[str, object]", loader.construct_mapping(node)))
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode) and isinstance(value, yaml.ScalarNode):
                data._written[key.value] = value.value

    @staticmethod
    def _refuse_repeats(node: yaml.MappingNode) -> None:
        """Raise ``ValueError`` naming the first scalar key *node* writes twice."""
        seen: set[str] = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag == _MERGE_TAG:
                continue
            if key.value in seen:
                msg = f"duplicate key {key.value!r} in a mapping"
                raise ValueError(msg)
            seen.add(key.value)

    def written(self, key: str, default: str) -> str:
        """Return *key*'s scalar text as written, or *default* when unrecorded."""
        return self._written.get(key, default)


def _constructors() -> dict[str | None, Callable[..., object]]:
    """Return the safe constructors with text-keeping ones for the three kinds."""
    return {
        **yaml.SafeLoader.yaml_constructors,
        _TIMESTAMP_TAG: TimestampText.construct,
        _INT_TAG: _construct_int,
        _MAP_TAG: SourceMapping.construct,
        _SEQ_TAG: SourceSequence.construct,
    }


@final
class _MissionLoader(yaml.SafeLoader):
    """A ``SafeLoader`` that reads scalars as yaml.v3 does and keeps their text.

    Both tables are built once, on this class, so the process-wide
    ``SafeLoader`` other modules use is left alone.
    """

    yaml_implicit_resolvers = _yaml12_resolvers()
    yaml_constructors = _constructors()

    @override
    def construct_scalar(self, node: yaml.Node) -> str:
        """Return a scalar node's text; any other kind is a value-free error."""
        if not isinstance(node, yaml.ScalarNode):
            raise _kind_error("scalar", node)
        return super().construct_scalar(node)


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
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
