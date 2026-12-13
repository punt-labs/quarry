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


type _Edge = tuple[yaml.Node, set[str] | None, bool]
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
        "_loose",
        "_operands",
        "_path",
        "_quiet",
        "_strict",
    )

    _strict: bool
    _entries: dict[int, tuple[Entry, ...]]
    _operands: dict[int, tuple[_OperandKeys, ...]]
    _keys_of: dict[int, _OperandKeys]
    _count: int
    _quiet: int
    _loose: set[int]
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
        self._quiet = 0
        self._loose = set()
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
        self._bill(1)
        self._mark(node)
        # Marked before its children: an anchor that contains its own alias ends.
        self._decodes[id(node)] = decodes
        self._path.add(id(node))
        if isinstance(node, yaml.MappingNode):
            self._record(node)
            decodes += self._merge_keys(node, merged)
        for child, below, is_shadowed in self._children(node, merged):
            decodes += self._visit(child, below, is_shadowed=is_shadowed)
        self._decodes[id(node)] = decodes
        self._path.discard(id(node))
        return decodes

    def _visit(
        self, child: yaml.Node, below: set[str] | None, *, is_shadowed: bool
    ) -> int:
        """Return what *child* adds to its parent's decodes."""
        seen = (
            None
            if self._is_unchecked(child, is_shadowed=is_shadowed)
            else self._decodes.get(id(child))
        )
        if is_shadowed:
            # Not decoded by yaml.v3, but PyYAML builds it where another mapping
            # merges the same node, so it is read, uncharged and never refused.
            if seen is None:
                self._walk_quietly(child)
            return 0
        if seen is None:
            return self._walk(child, below)
        if id(child) in self._path:
            if self._quiet:
                return 0
            msg = "an anchor contains itself"
            raise MissionRefusalError(msg)
        cost = self._aliased_cost(child, seen, below)
        self._alias(cost)
        return 1 + cost

    def _mark(self, node: yaml.Node) -> None:
        """Note that a quiet walk did not check *node*'s cycles; a checked one did."""
        if self._quiet:
            self._loose.add(id(node))
        else:
            self._loose.discard(id(node))

    def _is_unchecked(self, node: yaml.Node, *, is_shadowed: bool) -> bool:
        """Return whether *node* is decoded now but was only read quietly before."""
        return id(node) in self._loose and not (self._quiet or is_shadowed)

    def _walk_quietly(self, node: yaml.Node) -> None:
        self._quiet += 1
        try:
            self._walk(node)
        finally:
            self._quiet -= 1

    def _bill(self, decodes: int) -> None:
        if not self._quiet:
            self._count += decodes

    def _aliased_cost(self, node: yaml.Node, seen: int, below: set[str] | None) -> int:
        """Return the decodes an alias to *node* costs where it merges.

        yaml.v3 reads every key of a merged mapping and the value of each key
        not already set, so a shadowed value is not charged. A ``<<`` is not
        a key that can be set: what it merges is always inherited, so always charged.
        """
        if below is None or not isinstance(node, yaml.MappingNode):
            return seen
        cost = 1
        for key, value in node.value:
            cost += self._decodes.get(id(key), 1)
            if key.tag == _MERGE_TAG or self._text(key) not in below:
                cost += self._decodes.get(id(value), 1)
        return cost

    def _alias(self, cost: int) -> None:
        """Count an alias: its node, then its anchor's subtree decoded again.

        Only what is decoded inside an alias counts as aliased, as in yaml.v3.
        """
        if self._quiet:
            return
        self._count += 1 + cost
        self._aliased += cost
        self._refuse_aliasing(self._count)

    def _merge_keys(self, node: yaml.MappingNode, merged: set[str] | None) -> int:
        """Return the decodes of the keys yaml.v3 reads again where it merges.

        It does so once, at the outermost mapping that merges.
        """
        if merged is not None or not self._merges(node):
            return 0
        self._bill(len(node.value))
        return len(node.value)

    @staticmethod
    def _merges(node: yaml.MappingNode) -> bool:
        return any(key.tag == _MERGE_TAG for key, _ in node.value)

    def _children(self, node: yaml.Node, merged: set[str] | None) -> Iterator[_Edge]:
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
    ) -> Iterator[_Edge]:
        for key, value in node.value:
            yield key, None, False
            if key.tag != _MERGE_TAG:
                yield value, None, skip is not None and self._text(key) in skip
        # After the plain values: a mapping's own keys do not shadow its own
        # values, only what it merges.
        yield from self._merged_values(node, skip)

    def _merged_values(
        self, node: yaml.MappingNode, skip: set[str] | None
    ) -> Iterator[_Edge]:
        merges = [value for key, value in node.value if key.tag == _MERGE_TAG]
        taken = set() if skip is None else skip
        if merges:
            taken.update(self._written(node))
        for value in merges:
            yield value, taken, False

    def _under_sequence(
        self, node: yaml.SequenceNode, merged: set[str] | None
    ) -> Iterator[_Edge]:
        for item in node.value:
            yield item, merged, False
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
        self._refuse_repeats([key for key in keys if key is not None])

    def _refuse_repeats(self, scalars: list[str]) -> None:
        if len(set(scalars)) != len(scalars) and self._decodes_keys():
            msg = "a mapping writes the same key twice"
            raise MissionRefusalError(msg)

    def _decodes_keys(self) -> bool:
        """Return whether ethos looks at a mapping's keys here.

        It does not for a value it never decodes, except in the files it walks
        node by node.
        """
        return self._strict or not self._quiet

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
