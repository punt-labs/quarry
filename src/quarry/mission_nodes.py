"""What a composed YAML document wrote, read before PyYAML builds anything."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple, Self, final

import yaml

from quarry.mission_refusal import MissionRefusalError

if TYPE_CHECKING:
    from collections.abc import Iterator

_MERGE_TAG = "tag:yaml.org,2002:merge"
_MERGE_KEY = "<<"

# yaml.v3's decoder refuses a document whose alias-driven decodes pass a share
# of all decodes (decode.go: allowedAliasRatio), checked past these counts.
_MIN_ALIASED = 100
_MIN_DECODES = 1000
_RATIO_LOW = 400_000
_RATIO_HIGH = 4_000_000


type _OperandKeys = tuple[tuple[str | None, ...] | None, ...]


class Entry(NamedTuple):
    """One key and value of a mapping node, as the node wrote them.

    A scalar's text is its source text; ``None`` marks a node that is not a
    scalar. A merge key reads as ``<<`` however it was tagged.
    """

    key: str | None
    value: str | None


@final
class NodeGraph:
    """The mapping nodes of one composed document, checked once each.

    PyYAML composes an alias as the very node its anchor made, so the document
    is a graph, and its merge flattening rewrites a node's pairs in place and
    expands every alias again. This class reads the pairs a node wrote, and
    counts the decodes yaml.v3 would make, in one walk that visits each node
    once; that is before any flattening and linear in the size of the text.
    """

    __slots__ = (
        "_aliased",
        "_count",
        "_decodes",
        "_entries",
        "_keys_of",
        "_operands",
        "_path",
        "_strict",
    )

    _strict: bool
    _entries: dict[int, tuple[Entry, ...]]
    _operands: dict[int, tuple[_OperandKeys, ...]]
    _keys_of: dict[int, _OperandKeys]
    _count: int
    _decodes: dict[int, int]
    _path: set[int]
    _aliased: int

    def __new__(cls, root: yaml.Node, *, strict: bool) -> Self:
        """Walk the document under *root*; raise when it is not one to read.

        *strict* also refuses a mapping key that is not a scalar, as ethos
        does where it walks every node of a file.
        """
        self = super().__new__(cls)
        self._strict = strict
        self._entries = {}
        self._operands = {}
        self._keys_of = {}
        self._count = 1  # the document node
        self._decodes = {}
        self._path = set()
        self._aliased = 0
        self._walk(root)
        return self

    def entries(self, node: yaml.MappingNode) -> tuple[Entry, ...]:
        """Return what *node* itself wrote, before any merge was flattened."""
        return self._entries[id(node)]

    def operands(
        self, node: yaml.MappingNode
    ) -> tuple[tuple[str | None, ...] | None, ...]:
        """Return the keys each merge operand of *node* wrote.

        ``None`` stands for an operand that is not a mapping.
        """
        return tuple(op for group in self._operands[id(node)] for op in group)

    def _walk(self, node: yaml.Node, merged: set[str] | None = None) -> int:
        """Return the decodes *node* costs; each node is walked once.

        *merged* is set for a merge operand: the keys already set where it
        merges, whose values yaml.v3 does not decode.
        """
        decodes = 1
        self._count += 1
        # Marked before its children: an anchor that contains its own alias ends.
        self._decodes[id(node)] = decodes
        self._path.add(id(node))
        if isinstance(node, yaml.MappingNode):
            self._record(node)
            decodes += self._merge_keys(node, merged)
        for child, below in self._children(node, merged):
            seen = self._decodes.get(id(child))
            if seen is None:
                decodes += self._walk(child, below)
            elif id(child) in self._path:
                msg = "an anchor contains itself"
                raise MissionRefusalError(msg)
            else:
                self._alias(seen)
                decodes += 1 + seen
        self._decodes[id(node)] = decodes
        self._path.discard(id(node))
        return decodes

    def _alias(self, seen: int) -> None:
        """Count an alias: its node, then its anchor's subtree decoded again.

        Only what is decoded inside an alias counts as aliased, as in yaml.v3.
        """
        self._count += 1 + seen
        self._aliased += seen
        self._refuse_aliasing(self._count)

    def _merge_keys(self, node: yaml.MappingNode, merged: set[str] | None) -> int:
        """Return the decodes of the keys yaml.v3 reads again where it merges.

        It does so once, at the outermost mapping that merges.
        """
        if merged is not None or not self._merges(node):
            return 0
        self._count += len(node.value)
        return len(node.value)

    @staticmethod
    def _merges(node: yaml.MappingNode) -> bool:
        return any(key.tag == _MERGE_TAG for key, _ in node.value)

    def _children(
        self, node: yaml.Node, merged: set[str] | None
    ) -> Iterator[tuple[yaml.Node, set[str] | None]]:
        """Yield what yaml.v3 decodes under *node*, with the keys already set.

        A merge operand is given the one set of keys set so far, and its own
        values under those keys are skipped: the first to set a key wins.
        """
        if isinstance(node, yaml.MappingNode):
            return self._under_mapping(node, merged)
        if isinstance(node, yaml.SequenceNode):
            return self._under_sequence(node, merged)
        return iter(())

    def _under_mapping(
        self, node: yaml.MappingNode, skip: set[str] | None
    ) -> Iterator[tuple[yaml.Node, set[str] | None]]:
        for key, value in node.value:
            yield key, None
            if key.tag != _MERGE_TAG and (skip is None or self._text(key) not in skip):
                yield value, None
        # After the plain values: a mapping's own keys do not shadow its own
        # values, only what it merges.
        yield from self._merged_values(node, skip)

    def _merged_values(
        self, node: yaml.MappingNode, skip: set[str] | None
    ) -> Iterator[tuple[yaml.Node, set[str]]]:
        merges = [value for key, value in node.value if key.tag == _MERGE_TAG]
        taken = set() if skip is None else skip
        if merges:
            taken.update(self._written(node))
        for value in merges:
            yield value, taken

    def _under_sequence(
        self, node: yaml.SequenceNode, merged: set[str] | None
    ) -> Iterator[tuple[yaml.Node, set[str] | None]]:
        for item in node.value:
            yield item, merged
            if merged is not None:
                merged.update(self._written(item))

    def _written(self, node: yaml.Node) -> frozenset[str]:
        if not isinstance(node, yaml.MappingNode):
            return frozenset()
        texts = (self._text(key) for key, _ in node.value if key.tag != _MERGE_TAG)
        return frozenset(text for text in texts if text is not None)

    @staticmethod
    def _text(key: yaml.Node) -> str | None:
        return key.value if isinstance(key, yaml.ScalarNode) else None

    def _record(self, node: yaml.MappingNode) -> None:
        entries = tuple(self._entry(key, value) for key, value in node.value)
        self._refuse_keys(entries)
        self._entries[id(node)] = entries
        merged = (v for k, v in node.value if k.tag == _MERGE_TAG)
        self._operands[id(node)] = tuple(self._operand_keys(v) for v in merged)

    def _operand_keys(self, value: yaml.Node) -> _OperandKeys:
        """Return the keys of each operand a ``<<`` value names, read once per node."""
        cached = self._keys_of.get(id(value))
        if cached is None:
            named = value.value if isinstance(value, yaml.SequenceNode) else [value]
            cached = tuple(self._keys(n) for n in named)
            self._keys_of[id(value)] = cached
        return cached

    def _keys(self, node: yaml.Node) -> tuple[str | None, ...] | None:
        if not isinstance(node, yaml.MappingNode):
            return None
        return tuple(self._entry(key, value).key for key, value in node.value)

    @staticmethod
    def _entry(key: yaml.Node, value: yaml.Node) -> Entry:
        if key.tag == _MERGE_TAG:
            return Entry(_MERGE_KEY, None)
        text = key.value if isinstance(key, yaml.ScalarNode) else None
        return Entry(text, value.value if isinstance(value, yaml.ScalarNode) else None)

    def _refuse_keys(self, entries: tuple[Entry, ...]) -> None:
        keys = [entry.key for entry in entries]
        if self._strict and None in keys:
            msg = "a mapping has a key that is not a scalar"
            raise MissionRefusalError(msg)
        scalars = [key for key in keys if key is not None]
        if len(set(scalars)) != len(scalars):
            msg = "a mapping writes the same key twice"
            raise MissionRefusalError(msg)

    def _refuse_aliasing(self, decodes: int) -> None:
        """Refuse what yaml.v3 refuses as excessive aliasing."""
        aliased = self._aliased
        if aliased <= _MIN_ALIASED or decodes <= _MIN_DECODES:
            return
        if decodes <= _RATIO_LOW:
            excessive = aliased * 100 > decodes * 99
        elif decodes >= _RATIO_HIGH:
            excessive = aliased * 10 > decodes
        else:
            slope = (decodes - _RATIO_LOW) / (_RATIO_HIGH - _RATIO_LOW)
            excessive = aliased / decodes > 0.99 - 0.89 * slope
        if excessive:
            msg = "the document has excessive aliasing"
            raise MissionRefusalError(msg)
