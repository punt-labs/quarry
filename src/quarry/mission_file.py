"""One YAML file of a mission directory, read through a path guard."""

from __future__ import annotations

import logging
import math
import re
from typing import TYPE_CHECKING, ClassVar, Protocol, Self, cast, final, override

import yaml

from quarry.mission_nodes import Entry, NodeGraph
from quarry.mission_refusal import MissionRefusalError
from quarry.mission_rules import EthosRules
from quarry.path_guard import SealedTreeEncodingError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from quarry.path_guard import PathGuard


logger = logging.getLogger(__name__)

_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"
_INT_TAG = "tag:yaml.org,2002:int"
_INT64_MIN = -(2**63)
_UINT64_MAX = 2**64 - 1
_MAP_TAG = "tag:yaml.org,2002:map"
_SEQ_TAG = "tag:yaml.org,2002:seq"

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
_DAY_MINUTES = 24 * 60
_QUOTED = re.compile(r"(['\"]).*?\1")
_DAY = r"(?P<y>[0-9]{4})-(?P<mo>[0-9]{1,2})-(?P<d>[0-9]{1,2})"
_CLOCK = r"(?P<h>[0-9]{1,2}):(?P<mi>[0-9]{1,2}):(?P<s>[0-9]{1,2})(?:[.,][0-9]+)?"
_TIMESTAMP_FORMATS = (
    re.compile(rf"^{_DAY}$"),
    re.compile(rf"^{_DAY}[Tt]{_CLOCK}(?:Z|[-+](?P<oh>[0-9]{{2}}):(?P<om>[0-9]{{2}}))$"),
    re.compile(rf"^{_DAY} +{_CLOCK}$"),
)


class _Matcher(Protocol):
    """What PyYAML's resolver calls on a pattern."""

    def match(self, text: str, /) -> object:
        """Return something truthy when *text* is of the kind."""


@final
class _GoInt:
    """A pattern for what Go's ``ParseInt`` or ``ParseUint`` reads as an int.

    yaml.v3 tries an int64, then a uint64; a number that fits neither falls to
    the float pattern, and to a string when even a float64 cannot hold it.
    """

    __slots__ = ()

    @staticmethod
    def split_sign(text: str) -> tuple[str, str]:
        """Return the one leading sign (or ``""``) and the rest."""
        return (text[0], text[1:]) if text[:1] in ("+", "-") else ("", text)

    @staticmethod
    def value(text: str) -> int:
        """Return the int *text* reads as under base 0; ``ValueError`` if none."""
        sign, body = _GoInt.split_sign(text)
        if body[:1] in ("+", "-"):
            msg = "more than one sign"
            raise ValueError(msg)
        is_octal = body[:1] == "0" and body[1:2].isdigit()
        return int(sign + body, 8 if is_octal else 0)

    def match(self, text: str) -> object:
        """Return a match when *text* is an int Go can hold, else ``None``."""
        clean = text.replace("_", "")
        if _INT.match(clean) is None:
            return None
        try:
            number = self.value(clean)
        except ValueError:
            return None  # too many decimal digits for Python is too many for Go
        return _INT64_MIN <= number <= _UINT64_MAX or None


@final
class _GoFloat:
    """A pattern for a number whose ``ParseFloat`` is finite."""

    __slots__ = ()

    def match(self, text: str) -> object:
        """Return a match when *text* is a float64, else ``None``."""
        clean = text.replace("_", "")
        if _FLOAT.match(clean) is None:
            return None
        return math.isfinite(float(clean)) or None


@final
class _Timestamp:
    """The timestamps yaml.v3 reads; a date that does not exist is plain text."""

    __slots__ = ()

    def match(self, text: str) -> bool:
        """Return whether *text* is a date or datetime that exists."""
        found = (m for f in _TIMESTAMP_FORMATS if (m := f.match(text)))
        return any(map(_Timestamp._exists, found))

    @staticmethod
    def exceeds_datetime(text: str) -> bool:
        """Return whether *text* is a year 0 or a zone Python's datetime cannot hold."""
        for pattern in _TIMESTAMP_FORMATS:
            if found := pattern.match(text):
                fields = found.groupdict()
                hours, minutes = fields.get("oh"), fields.get("om")
                zone = int(hours or 0) * 60 + int(minutes or 0)
                return int(fields["y"]) == 0 or zone >= _DAY_MINUTES
        return False

    @staticmethod
    def _exists(found: re.Match[str]) -> bool:
        """Return whether the matched fields are in Go's ranges.

        ``time.Parse`` takes year 0, which ``datetime`` does not, so the day is
        checked by the rule ethos applies to ``created_at``.
        """
        absent = dict.fromkeys(("h", "mi", "s", "oh", "om"), 0)
        given = {k: int(v) for k, v in found.groupdict().items() if v is not None}
        fields = {**absent, **given}
        return EthosRules.day_exists(fields) and EthosRules.clock_in_range(fields)


@final
class _RefusalError(MissionRefusalError, yaml.YAMLError):
    """A parse error that names kinds only: no value, no mark, no source line.

    PyYAML's own errors quote the source line, which may be private prose, so
    nothing that leaves the loader is one of those.
    """

    __slots__ = ()

    @classmethod
    def wrong_kind(cls, expected: str, node: yaml.Node) -> Self:
        """Return the error for a node of the wrong kind."""
        found = type(node).__name__.removesuffix("Node").lower()
        return cls(f"expected a {expected} node, but found a {found} node")

    @classmethod
    def from_syntax(cls, name: str, exc: yaml.YAMLError) -> Self:
        """Return the error for text PyYAML could not read, scan, parse or compose.

        Only PyYAML's fixed wording survives, with any quoted text elided: its
        context, marks and source snippet are the file's own lines. Two
        diagnostics embed more of the file than a quote: a reader's character
        and a decoder's byte and offset, so those get fixed text.
        """
        problem = str(getattr(exc, "problem", None) or "")
        if isinstance(exc, yaml.reader.ReaderError):
            problem = "a character that YAML does not allow"
        elif "codec" in problem:
            problem = "a URI escape is not valid UTF-8"
        problem = problem or "the text is not valid YAML"
        return cls(f"{name}: {type(exc).__name__}: {_QUOTED.sub('...', problem)}")

    @classmethod
    def unconstructible(
        cls, node: yaml.Node, known_tags: Mapping[str | None, object]
    ) -> Self:
        """Return the error for a node PyYAML could not construct.

        A tag is named only when it is one PyYAML's safe constructors know;
        any other tag is source text.
        """
        kind = type(node).__name__.removesuffix("Node").lower()
        if node.tag in known_tags:
            short = node.tag.rsplit(":", 1)[-1]
            article = "an" if short[0] in "aeiou" else "a"
            return cls(f"{article} !!{short} {kind} node cannot be built")
        return cls(f"a {kind} node has an unsupported tag")


@final
class IntText(str):
    """An int node Python cannot read, kept as the text that was written.

    A field that takes any scalar reads this as that text. It stays distinct
    from a string node so a check that wants a string node refuses it, as ethos
    refuses an int there.
    """

    __slots__ = ()


@final
class _ScalarRules:
    """The implicit scalar resolvers, as yaml.v3 reads them."""

    __slots__ = ()

    _SCALARS: tuple[tuple[str, _Matcher, str], ...] = (
        ("tag:yaml.org,2002:bool", _BOOL, "tTfF"),
        ("tag:yaml.org,2002:int", _GoInt(), "-+0123456789"),
        ("tag:yaml.org,2002:float", _FLOAT_WORD, "-+."),
        ("tag:yaml.org,2002:float", _GoFloat(), "-+0123456789."),
        (_TIMESTAMP_TAG, _Timestamp(), "0123456789"),
    )

    @staticmethod
    def construct_int(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> int | IntText:
        """Build an int as Go's ``ParseInt`` with base 0 reads it.

        That is ``0o``, ``0b`` and ``0x`` in either case, and a leading zero
        for octal.
        """
        text = loader.construct_scalar(node).replace("_", "")
        try:
            return _GoInt.value(text)
        except ValueError:
            if not _GoInt.split_sign(text)[1].isdecimal():
                raise
            # An explicit `!!int` Python cannot read (`08`, or thousands of
            # digits) is still an int node to yaml.v3, so not a string node.
            return IntText(text)

    @classmethod
    def resolvers(cls) -> dict[str | None, list[tuple[str, _Matcher]]]:
        """Return the implicit resolvers with scalar resolution as yaml.v3 does it."""
        replaced = {tag for tag, _, _ in cls._SCALARS} | {"tag:yaml.org,2002:value"}
        table: dict[str | None, list[tuple[str, _Matcher]]] = {}
        for tag, pattern, firsts in cls._SCALARS:
            for first in firsts:
                table.setdefault(first, []).append((tag, pattern))
        for first, rules in yaml.SafeLoader.yaml_implicit_resolvers.items():
            kept = [(tag, rx) for tag, rx in rules if tag not in replaced]
            table.setdefault(first, []).extend(kept)
        return table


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
        if not _Timestamp().match(text):
            msg = "a !!timestamp scalar is not a date or datetime"
            raise _RefusalError(msg)
        return cls(text)

    def as_datetime_text(self, field: str) -> str:
        """Return the text PyYAML's datetime gave, which earlier filings carry.

        Go takes a year 0 and a zone up to 24:60, which ``datetime`` cannot
        hold; those stay as written and *field* is logged, never the value.
        Any other text PyYAML cannot read is a refusal.
        """
        text = str(self)
        if _Timestamp.exceeds_datetime(text):
            logger.info("missions: %s is a timestamp kept as written", field)
            return text
        try:
            return str(yaml.safe_load(text))
        except (yaml.YAMLError, ValueError):
            msg = f"{field} is a timestamp that cannot be read"
            raise MissionRefusalError(msg) from None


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
            raise _RefusalError.wrong_kind("sequence", node)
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
    """A mapping that also remembers what its node wrote, as written.

    Ethos decodes any scalar into a string field as its source text, so
    ``author: 0x10`` is ``"0x10"`` and ``author: 007`` is ``"007"``. The values
    stay native (an ``int`` for ``round``) because ethos requires ints there;
    only the string fields read :meth:`written`.

    :attr:`_entries` is what the node itself wrote, read before PyYAML merged
    ``<<`` into it: a merge adds no entry, because ethos counts the nodes of
    the entry, not the fields merged into it. :attr:`_texts` is every scalar
    field's text after the merge, so a merged field keeps its spelling too.
    """

    __slots__ = ("_entries", "_operands", "_texts")

    _entries: tuple[Entry, ...]
    _operands: tuple[tuple[str | None, ...] | None, ...]
    _texts: dict[str, str]

    def __new__(cls) -> Self:
        """Build an empty mapping with no recorded text."""
        self = super().__new__(cls)
        self._entries = ()
        self._operands = ()
        self._texts = {}
        return self

    @classmethod
    def construct(cls, loader: yaml.SafeLoader, node: yaml.Node) -> Iterator[Self]:
        """Yield one, then fill it from a mapping node; PyYAML's constructor hook.

        The loader's :class:`NodeGraph` has already refused a key written twice,
        in this node or in a merge operand.
        """
        if not isinstance(node, yaml.MappingNode):
            raise _RefusalError.wrong_kind("mapping", node)
        graph = cast("_GraphLoader", loader).graph()
        data = cls()
        data._entries = graph.entries(node)
        data._operands = graph.operands(node)
        yield data
        data.update(cast("dict[str, object]", loader.construct_mapping(node)))
        data._texts = {
            k: v for k, v in cls._pairs(node) if k is not None and v is not None
        }

    @staticmethod
    def _pairs(node: yaml.MappingNode) -> Iterator[tuple[str | None, str | None]]:
        for key, value in node.value:
            yield (
                key.value if isinstance(key, yaml.ScalarNode) else None,
                value.value if isinstance(value, yaml.ScalarNode) else None,
            )

    def keys_as_written(self) -> tuple[str | None, ...]:
        """Return the keys the node wrote, a ``<<`` merge key included.

        ``None`` marks a key that is not a scalar.
        """
        return tuple(entry.key for entry in self._entries)

    def merge_operands(self) -> tuple[tuple[str | None, ...] | None, ...]:
        """Return the keys each ``<<`` operand wrote; ``None`` is a non-mapping."""
        return self._operands

    def written(self, key: str) -> str | None:
        """Return *key*'s scalar text as written; ``None`` when none is recorded."""
        return self._texts.get(key)


class _GraphLoader(yaml.SafeLoader):
    """A ``SafeLoader`` that reads the composed document before it builds it.

    The :class:`NodeGraph` is made before any constructor runs, so what it
    reads is what the file wrote and PyYAML's flattening has not yet expanded.
    """

    _strict: ClassVar[bool] = False
    _graph: NodeGraph

    @override
    def get_single_data(self) -> object:
        """Return the document's value; a document ethos would refuse is refused."""
        node = self.get_single_node()
        if node is None:
            return None
        try:
            self._graph = NodeGraph(node, strict=self._strict)
        except MissionRefusalError as exc:
            raise _RefusalError(str(exc)) from None
        return self.construct_document(node)

    def graph(self) -> NodeGraph:
        """Return what the document's mapping nodes wrote."""
        return self._graph


class _RefusingLoader(_GraphLoader):
    """A ``SafeLoader`` whose construction errors are :class:`_RefusalError`."""

    @override
    def construct_object(self, node: yaml.Node, deep: bool = False) -> object:
        """Build *node*; whatever PyYAML raises becomes a value-free refusal."""
        try:
            return super().construct_object(node, deep=deep)
        except _RefusalError:
            raise
        except (yaml.YAMLError, ValueError, KeyError):
            raise _RefusalError.unconstructible(node, self.yaml_constructors) from None


class _FirstWinsLoader(_RefusingLoader):
    """A loader that builds only the pairs that survive a merge.

    A key a mapping sets itself, or an earlier operand set, wins; PyYAML would
    still build the value it overrides, which the graph did not read.
    """

    @override
    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        """Flatten *node*'s merges, then drop each pair a later one overrides."""
        super().flatten_mapping(node)
        last = {
            key.value: at
            for at, (key, _) in enumerate(node.value)
            if isinstance(key, yaml.ScalarNode)
        }
        node.value = [
            (key, value)
            for at, (key, value) in enumerate(node.value)
            if not isinstance(key, yaml.ScalarNode) or last[key.value] == at
        ]


class _MissionLoader(_FirstWinsLoader):
    """A loader that reads scalars as yaml.v3 does and keeps their text.

    Both tables are built once, on this class, so the process-wide
    ``SafeLoader`` other modules use is left alone.
    """

    yaml_implicit_resolvers: dict[str | None, list[tuple[str, _Matcher]]] = (
        _ScalarRules.resolvers()
    )
    yaml_constructors: ClassVar[dict[str | None, Callable[..., object]]] = {
        **yaml.SafeLoader.yaml_constructors,
        _TIMESTAMP_TAG: TimestampText.construct,
        _INT_TAG: _ScalarRules.construct_int,
        _MAP_TAG: SourceMapping.construct,
        _SEQ_TAG: SourceSequence.construct,
    }

    @override
    def construct_scalar(self, node: yaml.Node) -> str:
        """Return a scalar node's text; any other kind is a value-free error."""
        if not isinstance(node, yaml.ScalarNode):
            raise _RefusalError.wrong_kind("scalar", node)
        return super().construct_scalar(node)


@final
class _AliasFreeLoader(_MissionLoader):
    """A mission loader for the files ethos reads with aliases refused.

    Those are also the files it checks with ``rejectDuplicateYAMLKeys``, so a
    mapping here may not repeat any key or have a key that is not a scalar.
    """

    _strict = True

    @override
    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        """Compose a node; an alias, which PyYAML would resolve, is refused."""
        if self.check_event(yaml.AliasEvent):
            msg = "a YAML alias is not supported in this mission file"
            raise _RefusalError(msg)
        return super().compose_node(parent, index)


@final
class MissionFile:
    """One YAML file of a mission directory, read through the directory's guard."""

    __slots__ = ("_guard", "_loader", "_path")

    _path: Path
    _guard: PathGuard
    _loader: type[_MissionLoader]

    def __new__(
        cls, path: Path, guard: PathGuard, *, refuses_aliases: bool = False
    ) -> Self:
        """Bind one file path to the guard every read of it goes through.

        Ethos refuses a YAML alias in some mission files and not others; set
        *refuses_aliases* for the ones that do.
        """
        self = super().__new__(cls)
        self._path = path
        self._guard = guard
        self._loader = _AliasFreeLoader if refuses_aliases else _MissionLoader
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
            raise MissionRefusalError(msg)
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

    def _shape_error(self, data: object, key: str) -> MissionRefusalError:
        if isinstance(data, dict):
            return MissionRefusalError(f"{self._path.name}: {key!r} is not a list")
        return MissionRefusalError(
            f"{self._path.name} is neither a mapping nor a sequence"
        )

    def _parse(self) -> object:
        """Parse the file through the guard as YAML 1.2, timestamps kept as text."""
        name = self._path.name
        try:
            return self._load(self._guard.read_text(self._path))
        except _RefusalError as exc:
            raise _RefusalError(f"{name}: {exc}") from None
        except yaml.constructor.ConstructorError:
            msg = f"{name}: a collection node could not be constructed"
            raise _RefusalError(msg) from None
        except yaml.YAMLError as exc:
            raise _RefusalError.from_syntax(name, exc) from None
        except RecursionError:
            msg = f"{name}: a mission file nests too deeply"
            raise _RefusalError(msg) from None
        except SealedTreeEncodingError:
            msg = f"{name}: the file is not valid UTF-8"
            raise _RefusalError(msg) from None

    def _load(self, text: str) -> object:
        """Build the loader inside the caller's try: the reader checks the text."""
        loader = self._loader(text)
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
