"""Behaviour of :class:`quarry.mission_file.MissionFile`."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast

import pytest
import yaml

from quarry.mission_file import (
    IntText,
    MissionFile,
    SourceMapping,
    SourceSequence,
    TimestampText,
)
from quarry.mission_nodes import NodeGraph
from quarry.mission_round_parts import RoundEntry
from quarry.path_guard import FOLLOW_SYMLINKS

if TYPE_CHECKING:
    from pathlib import Path


def _file(tmp_path: Path, text: str | None) -> MissionFile:
    """Return a file under *tmp_path*; ``None`` leaves it absent."""
    path = tmp_path / "results.yaml"
    if text is not None:
        path.write_text(text)
    return MissionFile(path, FOLLOW_SYMLINKS)


class TestEntries:
    def test_an_absent_file_is_no_entries(self, tmp_path: Path) -> None:
        assert _file(tmp_path, None).entries("results") == []

    def test_entries_under_the_key_are_read(self, tmp_path: Path) -> None:
        entries = _file(tmp_path, "results:\n  - round: 1\n").entries("results")
        assert entries == [{"round": 1}]

    def test_a_bare_sequence_is_the_entry_list(self, tmp_path: Path) -> None:
        entries = _file(tmp_path, "- round: 1\n- round: 2\n").entries("results")
        assert entries == [{"round": 1}, {"round": 2}]

    def test_non_mapping_entries_are_dropped(self, tmp_path: Path) -> None:
        assert _file(tmp_path, "- 7\n- round: 1\n").entries("results") == [{"round": 1}]

    def test_a_scalar_document_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="neither a mapping nor a sequence"):
            _file(tmp_path, "nope\n").entries("results")

    def test_a_non_list_under_the_key_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="'results' is not a list"):
            _file(tmp_path, "results: 3\n").entries("results")


class TestMapping:
    def test_an_empty_file_is_an_empty_mapping(self, tmp_path: Path) -> None:
        assert _file(tmp_path, "").mapping() == {}

    def test_a_sequence_is_not_a_mapping(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"results\.yaml is not a mapping"):
            _file(tmp_path, "- a\n").mapping()


class TestSourceText:
    def test_a_scalar_keeps_its_text_and_its_native_value(self, tmp_path: Path) -> None:
        """Ethos reads ``round`` as an int but ``author`` as the text written."""
        (entry,) = _file(tmp_path, "- round: 1\n  author: 0x10\n").entries("results")
        assert entry["round"] == 1
        assert entry["author"] == 16
        assert isinstance(entry, SourceMapping)
        assert entry.written("author") == "0x10"

    def test_version_stays_an_int(self, tmp_path: Path) -> None:
        data = _file(tmp_path, "round_decisions:\n  version: 1\n").mapping()
        block = data["round_decisions"]
        assert isinstance(block, dict)
        assert block["version"] == 1
        assert type(block["version"]) is int


class TestYaml12Resolution:
    """The loader resolves scalars as yaml.v3 does, not as YAML 1.1 PyYAML does."""

    @pytest.mark.parametrize(
        ("written", "expected"),
        [
            ("0o10", 8),
            ("010", 8),
            ("0b11", 3),
            ("0x1F", 31),
            ("1_000", 1000),
            ("-5", -5),
            ("1:30", "1:30"),
            ("1:30:00", "1:30:00"),
            ("08", 8.0),
            ("1e3", 1000.0),
            ("0.5", 0.5),
            ("=", "="),
            ("yes", "yes"),
        ],
    )
    def test_a_scalar_resolves_as_yaml_v3_does(
        self, tmp_path: Path, written: str, expected: object
    ) -> None:
        data = _file(tmp_path, f"k: {written}\n").mapping()
        assert data["k"] == expected
        assert type(data["k"]) is type(expected)

    def test_a_sequence_item_keeps_its_text(self, tmp_path: Path) -> None:
        data = _file(tmp_path, "k: [0x10, ~, 1_000, a]\n").mapping()
        items = data["k"]
        assert isinstance(items, SourceSequence)
        assert items.written() == ("0x10", "~", "1_000", "a")

    def test_a_repeated_key_is_refused_by_name(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="writes the same key twice") as raised:
            _file(tmp_path, "- author: a\n  author: secret-value\n").entries("r")
        assert "secret-value" not in str(raised.value)
        assert "author" not in str(raised.value)

    def test_a_merge_override_is_not_a_repeat(self, tmp_path: Path) -> None:
        text = "base: &b {author: a, round: 1}\nentry:\n  <<: *b\n  author: z\n"
        entry = _file(tmp_path, text).mapping()["entry"]
        assert isinstance(entry, dict)
        assert entry["author"] == "z"
        assert entry["round"] == 1

    def test_a_timestamp_that_is_no_date_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="timestamp"):
            _file(tmp_path, "k: !!timestamp not-a-date\n").mapping()


_WRONG_KIND_TAGS = [
    "created_at: !!timestamp [a]",
    "created_at: !!timestamp {a: b}",
    "k: !!map [a, b]",
    "k: !!map plain",
    "k: !!seq {a: b}",
    "k: !!seq plain",
    "k: !!int [a]",
    "k: !!float {a: b}",
    "k: !!bool [a]",
    "k: !!str [a]",
]


class TestWrongKindTags:
    """A tag on the wrong kind of node is a parse error, never a crash."""

    @pytest.mark.parametrize("source", _WRONG_KIND_TAGS)
    def test_it_raises_the_loaders_parse_error(
        self, tmp_path: Path, source: str
    ) -> None:
        with pytest.raises((yaml.YAMLError, ValueError)):
            _file(tmp_path, f"{source}\n").mapping()

    def test_the_error_names_the_kind_not_the_value(self, tmp_path: Path) -> None:
        with pytest.raises(yaml.YAMLError, match="sequence") as raised:
            _file(tmp_path, "created_at: !!timestamp [secret-prose]\n").mapping()
        assert "secret" not in str(raised.value)


class TestYamlV3Timestamps:
    """Only what yaml.v3 parseTimestamp accepts is a timestamp; the rest is text."""

    @pytest.mark.parametrize(
        "written", ["2001-13-45", "2026-02-30", "2026-09-09T05:50:07"]
    )
    def test_a_date_yaml_v3_rejects_stays_a_string(
        self, tmp_path: Path, written: str
    ) -> None:
        data = _file(tmp_path, f"k: {written}\nitems: [{written}]\n").mapping()
        assert type(data["k"]) is str
        assert data["items"] == [written]

    @pytest.mark.parametrize(
        "written",
        ["2026-09-09", "2026-9-9", "2026-09-09T05:50:07Z", "2026-09-09 05:50:07"],
    )
    def test_a_date_yaml_v3_accepts_is_a_timestamp(
        self, tmp_path: Path, written: str
    ) -> None:
        data = _file(tmp_path, f"k: {written}\n").mapping()
        assert type(data["k"]) is TimestampText
        assert data["k"] == written


class TestYamlV3Integers:
    @pytest.mark.parametrize(
        ("written", "expected"),
        [("0X10", 16), ("0B1", 1), ("0O7", 7), ("-_1", -1), ("+_1", 1), ("0x_1", 1)],
    )
    def test_go_parseint_spellings_are_ints(
        self, tmp_path: Path, written: str, expected: int
    ) -> None:
        data = _file(tmp_path, f"k: {written}\n").mapping()
        assert data["k"] == expected
        assert type(data["k"]) is int

    def test_a_leading_underscore_is_text(self, tmp_path: Path) -> None:
        assert _file(tmp_path, "k: _1\n").mapping()["k"] == "_1"


class TestShortClockTimestamps:
    """yaml.v3 reads ``15:4:5``: one- or two-digit minutes and seconds."""

    @pytest.mark.parametrize(
        "written", ["2026-01-01T10:5:3Z", "2026-1-1 1:2:3", "2026-01-01T10:05:03Z"]
    )
    def test_it_loads_as_the_text_written(self, tmp_path: Path, written: str) -> None:
        data = _file(tmp_path, f"a: {written}\n").mapping()
        assert type(data["a"]) is TimestampText
        assert data["a"] == written

    def test_an_explicit_tag_on_one_loads_too(self, tmp_path: Path) -> None:
        data = _file(tmp_path, "a: !!timestamp 2026-1-1 1:2:3\n").mapping()
        assert data["a"] == "2026-1-1 1:2:3"


_VALUE_FREE_ERRORS = [
    ("a: !!int SECRETVALUE", "int"),
    ("a: !!int 0xZZSECRET", "int"),
    ("a: !!float SECRETVALUE", "float"),
    ("a: !!omap SECRETVALUE", "collection"),
    ("a: !!set SECRETVALUE", "collection"),
    ("a: !!binary SECRETVALUE", "binary"),
    ("a: !!python/name:os.system SECRETVALUE", "tag"),
    ("a: !!timestamp SECRETVALUE", "timestamp"),
    ("a: !!bool SECRETVALUE", "bool"),
    ("a: !!int [SECRETVALUE]", "sequence"),
]


class TestErrorsNameKindsOnly:
    """What leaves the loader never carries a value or the source line."""

    @pytest.mark.parametrize(("source", "kind"), _VALUE_FREE_ERRORS)
    def test_the_error_is_a_parse_error_without_the_value(
        self, tmp_path: Path, source: str, kind: str
    ) -> None:
        with pytest.raises((yaml.YAMLError, ValueError)) as raised:
            _file(tmp_path, f"{source}\n").mapping()
        text = str(raised.value)
        assert "SECRETVALUE" not in text.upper()
        assert "SECRET" not in text.upper()
        assert source not in text
        assert "line" not in text
        assert kind in text


class TestYamlV3BoolWords:
    """yaml.v3 decodes ``yes``/``on`` into a bool field as true (decode.go:686)."""

    @pytest.mark.parametrize("word", ["yes", "on", "y", "Yes", "ON", "true"])
    def test_a_truthy_word_in_a_flag_is_true(self, tmp_path: Path, word: str) -> None:
        data = _file(tmp_path, f"converging: {word}\n").mapping()
        assert RoundEntry.flag(data, "converging", "f.yaml") is True


class TestWordingAndKeyError:
    def test_an_int_is_an_int_in_the_message(self, tmp_path: Path) -> None:
        with pytest.raises(yaml.YAMLError, match="an !!int scalar node") as raised:
            _file(tmp_path, "a: !!int SECRETVALUE\n").mapping()
        assert "a int" not in str(raised.value)

    def test_a_bool_tag_on_a_non_bool_word_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(yaml.YAMLError, match="bool scalar node"):
            _file(tmp_path, "a: !!bool SECRETVALUE\n").mapping()


class TestTimestampsAreWhatGoParses:
    """yaml.v3 tags a scalar a timestamp when ``time.Parse`` accepts it."""

    @pytest.mark.parametrize(
        "written",
        [
            "2026-01-01T00:00:00,5Z",
            "2026-01-01 00:00:00,5",
            "0000-01-01T00:00:00Z",
            "0000-02-29",
            "2026-01-01T00:00:00+24:60",
        ],
    )
    def test_these_are_timestamps(self, tmp_path: Path, written: str) -> None:
        data = _file(tmp_path, f"a: {written}\n").mapping()
        assert type(data["a"]) is TimestampText

    @pytest.mark.parametrize(
        "written",
        [
            "2026-01-01T00:00:00+25:00",
            "2026-01-01T00:00:00\u0661Z",
            "\u0662026-01-01",
            "0001-02-29",
        ],
    )
    def test_these_are_text(self, tmp_path: Path, written: str) -> None:
        data = _file(tmp_path, f'a: "{written}"\n'.replace('"', "")).mapping()
        assert type(data["a"]) is str


def _strict(tmp_path: Path, text: str) -> MissionFile:
    path = tmp_path / "contract.yaml"
    path.write_text(text)
    return MissionFile(path, FOLLOW_SYMLINKS, refuses_aliases=True)


class TestStrictKeys:
    """contract.yaml and reflections.yaml pass ``rejectDuplicateYAMLKeys``."""

    def test_a_repeated_merge_key_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="same key twice"):
            _strict(tmp_path, "a: {<<: {x: 1}, <<: {y: 2}}\n").mapping()

    def test_a_non_scalar_key_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="not a scalar"):
            _strict(tmp_path, "? [a]\n: 1\n").mapping()

    def test_a_single_merge_key_is_read(self, tmp_path: Path) -> None:
        data = _strict(tmp_path, "a: {<<: {x: 1}, y: 2}\n").mapping()
        assert data["a"] == {"x": 1, "y": 2}

    def test_results_refuse_a_repeated_merge_key_too(self, tmp_path: Path) -> None:
        """yaml.v3's decoder refuses any repeated key before it merges (decode.go)."""
        with pytest.raises(ValueError, match="same key twice"):
            _file(tmp_path, "a: {<<: {x: 1}, <<: {y: 2}}\n").mapping()

    @pytest.mark.parametrize("quoted", ["'<<'", '"<<"'])
    def test_a_repeated_quoted_merge_spelling_is_refused(
        self, tmp_path: Path, quoted: str
    ) -> None:
        with pytest.raises(ValueError, match="same key twice"):
            _file(tmp_path, f"a: {{{quoted}: 1, {quoted}: 2}}\n").mapping()

    @pytest.mark.parametrize(
        "text",
        [
            "a: {<<: {x: 1, x: 2}}\n",
            "a: {<<: [{y: 1}, {x: 1, x: 2}]}\n",
            "a: {<<: {<<: {x: 1, x: 2}}}\n",
        ],
    )
    @pytest.mark.parametrize("strict", [True, False])
    def test_a_merge_operand_that_repeats_a_key_is_refused(
        self, tmp_path: Path, text: str, *, strict: bool
    ) -> None:
        file = _strict(tmp_path, text) if strict else _file(tmp_path, text)
        with pytest.raises(ValueError, match="same key twice"):
            file.mapping()

    def test_a_merge_operand_with_a_non_scalar_key_is_refused_when_strict(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match="not a scalar"):
            _strict(tmp_path, "a: {<<: {? [x] : 1}}\n").mapping()


class TestSyntaxErrorsAreFixedText:
    def test_an_unreadable_character_names_neither_file_text_nor_reader_detail(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match=r"results\.yaml: ReaderError") as raised:
            _file(tmp_path, "note: SEKRET\x01\n").mapping()
        assert "SEKRET" not in str(raised.value)

    def test_a_uri_escape_that_is_not_utf8_leaks_no_byte_or_offset(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match=r"results\.yaml: ScannerError") as raised:
            _file(tmp_path, "a: !<%53%45%4B%ff> 1\n").mapping()
        assert "0xff" not in str(raised.value)
        assert "position" not in str(raised.value)


class TestTwoSpaceTimestamps:
    """Go's ``time.skip`` lets one layout space match any run of spaces."""

    @pytest.mark.parametrize(
        "written", ["2026-01-01  10:00:00", "2026-01-01     10:00:00.5"]
    )
    def test_it_is_a_timestamp(self, tmp_path: Path, written: str) -> None:
        data = _file(tmp_path, f"a: {written}\n").mapping()
        assert type(data["a"]) is TimestampText


class TestMergedScalarSpelling:
    """A merged field's text is as written, as Go fills it."""

    def test_a_merged_scalar_keeps_its_spelling(self, tmp_path: Path) -> None:
        text = "base: &a {author: 007}\nresults:\n- <<: *a\n  round: 1\n"
        (entry,) = _file(tmp_path, text).entries("results")
        assert isinstance(entry, SourceMapping)
        assert entry.written("author") == "007"

    def test_a_literal_key_overrides_the_merged_spelling(self, tmp_path: Path) -> None:
        text = "base: &a {author: 007}\nresults:\n- <<: *a\n  author: 0x10\n"
        (entry,) = _file(tmp_path, text).entries("results")
        assert isinstance(entry, SourceMapping)
        assert entry.written("author") == "0x10"


def _distinct_nodes(root: yaml.Node | None) -> int:
    """Return how many nodes the composed graph holds; an alias is one node."""
    seen: set[int] = set()
    pending = [root]
    while pending:
        node = pending.pop()
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            pending.extend(part for pair in node.value for part in pair)
        elif isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)
    return len(seen)


def _limit_walks_to_the_nodes(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """Fail the walk of *text* once it reads more than twice its distinct nodes.

    The work is counted, not timed: a node read again for every alias to it
    walks millions of times, however fast or loaded the machine is.
    """
    nodes = _distinct_nodes(yaml.compose(text, Loader=yaml.SafeLoader))
    limit = 2 * nodes
    steps = 0
    walk = NodeGraph._walk
    written = NodeGraph._written

    def charge() -> None:
        nonlocal steps
        steps += 1
        assert steps <= limit, f"more than {limit} steps for {nodes} nodes"

    def counted_walk(
        graph: NodeGraph, node: yaml.Node, merged: set[str] | None = None
    ) -> int:
        charge()
        return walk(graph, node, merged)

    def counted_written(graph: NodeGraph, node: yaml.Node) -> frozenset[str]:
        charge()
        return written(graph, node)

    monkeypatch.setattr(NodeGraph, "_walk", counted_walk)
    monkeypatch.setattr(NodeGraph, "_written", counted_written)


def _bomb(depth: int) -> str:
    """Return a results file whose merges expand to 2**depth nodes."""
    node = "&L0 {x: 1}"
    for level in range(1, depth + 1):
        node = f"&L{level} {{<<: [{node}, *L{level - 1}]}}"
    return f"results:\n- <<: {node}\n  round: 1\n  author: a\n  verdict: pass\n"


def _wide(depth: int) -> str:
    lines = ["x0: &a0 {k0: v}"]
    for level in range(1, depth + 1):
        operands = ", ".join([f"*a{level - 1}"] * 8)
        lines.append(f"x{level}: &a{level} {{<<: [{operands}], k{level}: v}}")
    return "\n".join(lines) + "\nresults: []\n"


class TestAliasBudget:
    """Ethos refuses excessive aliasing; so must a file that expands as one."""

    @pytest.mark.parametrize("text", [_bomb(16), _bomb(22), _wide(9)])
    def test_an_expanding_document_is_refused_within_one_walk_per_node(
        self, tmp_path: Path, text: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _limit_walks_to_the_nodes(monkeypatch, text)
        with pytest.raises(ValueError, match="excessive aliasing"):
            _file(tmp_path, text).mapping()

    def test_modest_aliasing_is_read(self, tmp_path: Path) -> None:
        text = "a: &a {x: 1}\nb: {<<: *a}\nc: {<<: *a}\n"
        assert _file(tmp_path, text).mapping()["c"] == {"x": 1}


class TestMergeOperandsAreReadAsWritten:
    def test_an_inherited_key_is_no_repeat(self, tmp_path: Path) -> None:
        text = (
            "d: &d {author: q, verdict: pass, round: 1}\n"
            "a: &a {<<: *d, author: z}\n"
            "results:\n- <<: *a\n  round: 1\n"
        )
        (entry,) = _file(tmp_path, text).entries("results")
        assert entry["author"] == "z"


class TestHugeDecimalIsText:
    def test_a_5000_digit_author_is_its_written_text(self, tmp_path: Path) -> None:
        digits = "7" * 5000
        text = f"results:\n- round: 1\n  author: {digits}\n  verdict: pass\n"
        (entry,) = _file(tmp_path, text).entries("results")
        assert RoundEntry.required(entry, "author", "results.yaml") == digits

    def test_it_is_still_an_int_node_to_a_string_only_check(
        self, tmp_path: Path
    ) -> None:
        (entry,) = _file(tmp_path, f"results:\n- author: {'7' * 5000}\n").entries(
            "results"
        )
        assert entry["author"] == "7" * 5000

    def test_an_explicit_int_node_ethos_would_refuse_as_a_string_is_not_a_str_node(
        self, tmp_path: Path
    ) -> None:
        (entry,) = _file(tmp_path, "results:\n- author: !!int 08\n").entries("results")
        assert isinstance(entry["author"], IntText)

    def test_a_5000_digit_round_is_still_not_an_integer(self, tmp_path: Path) -> None:
        text = f"results:\n- round: {'7' * 5000}\n  author: a\n"
        (entry,) = _file(tmp_path, text).entries("results")
        with pytest.raises(ValueError, match="round must be an integer"):
            RoundEntry.round_number(entry, "results.yaml")


class TestTimestampFallback:
    def test_the_normal_form_is_unchanged(self) -> None:
        stamp = TimestampText("2026-09-09T05:14:15Z")
        assert stamp.as_datetime_text("created_at") == "2026-09-09 05:14:15+00:00"

    @pytest.mark.parametrize(
        "text", ["0000-09-09T05:14:15Z", "2026-09-09T05:14:15+24:30"]
    )
    def test_go_only_timestamps_stay_as_written_and_log_the_field(
        self, text: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="quarry.mission_file"):
            assert TimestampText(text).as_datetime_text("created_at") == text
        assert "created_at" in caplog.text
        assert text not in caplog.text

    def test_any_other_failure_is_a_refusal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(_: str) -> object:
            raise ValueError("SECRET")

        monkeypatch.setattr(yaml, "safe_load", broken)
        with pytest.raises(ValueError, match="created_at is a timestamp") as raised:
            TimestampText("2026-09-09T05:14:15Z").as_datetime_text("created_at")
        assert "SECRET" not in str(raised.value)


class TestAnAnchorMayNotContainItself:
    """yaml.v3 refuses an alias whose target is a node still being decoded."""

    @pytest.mark.parametrize(
        "text",
        [
            "x: &a {<<: *a, k: v}\n",
            "x: &a {k: *a}\n",
            "x: &a [*a]\n",
            "x: &a {<<: [{y: 1}, *a], k: v}\n",
        ],
    )
    def test_results_refuse_a_self_reference(self, tmp_path: Path, text: str) -> None:
        with pytest.raises(
            ValueError, match=r"results\.yaml: an anchor contains itself"
        ):
            _file(tmp_path, text + "results: []\n").mapping()

    def test_a_shared_anchor_is_not_a_self_reference(self, tmp_path: Path) -> None:
        text = "a: &a {x: 1}\nb: {p: *a, q: *a}\nc: [*a, *a]\n"
        assert _file(tmp_path, text).mapping()["c"] == [{"x": 1}, {"x": 1}]

    def test_contract_files_still_refuse_every_alias(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="alias is not supported"):
            _strict(tmp_path, "x: &a {k: *a}\n").mapping()


class TestAliasWorkIsBounded:
    """The budget trips as the work grows, and no node is read twice."""

    def test_many_merges_of_one_long_sequence_are_refused_within_one_walk_per_node(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        items = ",".join(["{a: 1}"] * 20000)
        merges = "\n".join(["- {<<: *s}"] * 1500)
        text = f"s: &s [{items}]\nresults:\n{merges}\n"
        _limit_walks_to_the_nodes(monkeypatch, text)
        with pytest.raises(ValueError, match="excessive aliasing"):
            _file(tmp_path, text).mapping()

    def test_many_shared_anchors_under_the_ratio_still_load(
        self, tmp_path: Path
    ) -> None:
        anchors = "\n".join(f"a{i}: &a{i} {{x: 1}}" for i in range(200))
        refs = ", ".join(f"*a{i}" for i in range(200))
        data = _file(tmp_path, f"{anchors}\nu: [{refs}]\n").mapping()
        assert len(cast("list[object]", data["u"])) == 200


class TestAliasCountingFollowsYamlV3:
    """An alias to a scalar is two decodes and one alias-driven decode."""

    def test_many_aliases_of_one_scalar_load(self, tmp_path: Path) -> None:
        aliases = "\n".join(["- *q"] * 3000)
        text = f"results:\n- open_questions:\n  - &q same\n{aliases}\n"
        text = text.replace("\n- *q", "\n  - *q")
        (entry,) = _file(tmp_path, text).entries("results")
        assert len(cast("list[str]", entry["open_questions"])) == 3001

    def test_a_large_mapping_aliased_often_is_still_refused(
        self, tmp_path: Path
    ) -> None:
        pairs = ", ".join(f"k{i}: 1" for i in range(1500))
        aliases = "\n".join(["  - *q"] * 400)
        text = f"results:\n- open_questions:\n  - &q {{{pairs}}}\n{aliases}\n"
        with pytest.raises(ValueError, match="excessive aliasing"):
            _file(tmp_path, text).mapping()


class TestSelfReferenceIsOnlyOnADecodedPath:
    """A merge operand's value is not decoded where the mapping set its key."""

    @pytest.mark.parametrize(
        "tail",
        [
            "p: kept, <<: {p: *r}",
            "<<: {p: *r}, p: kept",
            "p: kept, <<: [{p: *r}]",
            "<<: [{p: kept}, {p: *r}]",
        ],
    )
    def test_a_skipped_self_reference_loads(self, tmp_path: Path, tail: str) -> None:
        text = f"results:\n- &r {{a: 1, {tail}}}\n"
        (entry,) = _file(tmp_path, text).entries("results")
        assert entry["p"] == "kept"

    @pytest.mark.parametrize(
        "tail", ["<<: *r", "<<: {p: *r}", "<<: [{q: 1}, {p: *r}], p2: x"]
    )
    def test_a_followed_self_reference_is_refused(
        self, tmp_path: Path, tail: str
    ) -> None:
        text = f"results:\n- &r {{a: 1, {tail}}}\n"
        with pytest.raises(ValueError, match="anchor contains itself"):
            _file(tmp_path, text).mapping()


class TestPlainDecimalsResolveAsGoDoes:
    """int64 or uint64 is an int, a finite float64 a float, else a string."""

    @pytest.mark.parametrize(
        ("digits", "kind"),
        [
            ("9" * 19, int),
            ("18446744073709551615", int),
            ("-9223372036854775808", int),
            ("9" * 25, float),
            ("9" * 308, float),
            ("9" * 309, str),
            ("7" * 400, str),
            ("7" * 5000, str),
        ],
    )
    def test_the_kind_follows_the_value(
        self, tmp_path: Path, digits: str, kind: type
    ) -> None:
        assert type(_file(tmp_path, f"x: {digits}\n").mapping()["x"]) is kind


class TestMergeSequencesAreWalkedInLinearTime:
    """Each operand of a ``<<`` sequence is read once, however many there are."""

    def test_one_key_set_serves_every_operand_of_a_2000_operand_merge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Copying the keys set so far for each operand is O(N**2) work.

        The copies do not add walks, so the step limit cannot see them; the
        identity of the set handed to each operand can, at any size.
        """
        operands = ", ".join(f"{{k{i}: {i}}}" for i in range(2000))
        text = f"x: {{<<: [{operands}]}}\n"
        _limit_walks_to_the_nodes(monkeypatch, text)
        key_sets: list[set[str]] = []
        walk = NodeGraph._walk

        def recording_walk(
            graph: NodeGraph, node: yaml.Node, merged: set[str] | None = None
        ) -> int:
            if merged is not None:
                key_sets.append(merged)
            return walk(graph, node, merged)

        monkeypatch.setattr(NodeGraph, "_walk", recording_walk)
        NodeGraph(yaml.compose(text, Loader=yaml.SafeLoader), strict=True)
        assert len(key_sets) == 1 + 2000  # the ``<<`` sequence and its operands
        assert len({id(keys) for keys in key_sets}) == 1

    def test_keys_set_in_a_nested_operand_still_shadow_a_later_one(
        self, tmp_path: Path
    ) -> None:
        text = "results:\n- &r {a: 1, p: kept, <<: {b: 2, <<: {p: *r}}}\n"
        (entry,) = _file(tmp_path, text).entries("results")
        assert entry["p"] == "kept"


class TestExplicitIntSigns:
    """Go reads at most one leading sign on an int."""

    @pytest.mark.parametrize("written", ["++5", "+-2", "--2", "-+2"])
    def test_a_repeated_sign_is_refused_without_its_value(
        self, tmp_path: Path, written: str
    ) -> None:
        with pytest.raises(yaml.YAMLError, match="an !!int scalar node") as raised:
            _file(tmp_path, f"a: !!int {written}\n").mapping()
        assert written not in str(raised.value)

    @pytest.mark.parametrize(("written", "value"), [("+5", 5), ("-5", -5)])
    def test_one_sign_is_read(self, tmp_path: Path, written: str, value: int) -> None:
        assert _file(tmp_path, f"a: !!int {written}\n").mapping()["a"] == value


class TestAShadowedMergeValueIsNotBuiltOrCharged:
    """The key a mapping sets itself wins; the merged value under it is dropped."""

    def test_the_explicit_value_wins_over_an_inline_operand(
        self, tmp_path: Path
    ) -> None:
        text = "x: {e: [{n: 1}], <<: {e: [{n: 2}, {n: 3}]}}\n"
        assert _file(tmp_path, text).mapping()["x"] == {"e": [{"n": 1}]}

    def test_a_shadowed_value_is_built_where_another_mapping_merges_it(
        self, tmp_path: Path
    ) -> None:
        text = "y: {k: 1, <<: &x {k: [{m: 1}]}}\nz: {<<: *x}\n"
        assert _file(tmp_path, text).mapping()["z"] == {"k": [{"m": 1}]}

    def test_a_result_with_a_shadowed_evidence_list_loads(self, tmp_path: Path) -> None:
        text = (
            "results:\n- round: 1\n  author: a\n  evidence: [{name: kept}]\n"
            "  <<: {evidence: [{name: shadowed}]}\n"
        )
        (entry,) = _file(tmp_path, text).entries("results")
        assert entry["evidence"] == [{"name": "kept"}]

    def test_shadowed_values_are_not_charged_to_the_alias_budget(
        self, tmp_path: Path
    ) -> None:
        big = ", ".join(str(i) for i in range(2000))
        receivers = ", ".join(["{a: 1, <<: *big}"] * 400)
        text = f"big: &big {{a: [{big}]}}\nrecv: [{receivers}]\n"
        assert len(cast("list[object]", _file(tmp_path, text).mapping()["recv"])) == 400


class TestAMergeDirectiveIsNeverShadowed:
    """Only a plain key shadows; ``<<`` is a directive, whatever else is written."""

    def test_an_inherited_merge_through_an_alias_is_charged(
        self, tmp_path: Path
    ) -> None:
        keys = ", ".join(f"k{i}: {i}" for i in range(2000))
        receivers = "\n".join(['  - {<<: [{"<<": 1}, *n]}'] * 300)
        text = f"big: &n\n  <<: {{{keys}}}\npad:\n{receivers}\n"
        with pytest.raises(ValueError, match="excessive aliasing"):
            _file(tmp_path, text).mapping()


class TestAQuietlyReadCycleIsCheckedWhereItIsDecoded:
    """A node first read inside a shadowed value is checked when it is decoded."""

    def test_a_cycle_only_inside_a_shadowed_value_loads(self, tmp_path: Path) -> None:
        text = "x: {e: 1, <<: {e: &a [q, *a]}}\n"
        assert _file(tmp_path, text).mapping()["x"] == {"e": 1}

    def test_the_same_anchor_used_unshadowed_is_refused(self, tmp_path: Path) -> None:
        text = "x: {e: 1, <<: {e: &a [q, *a]}}\ny: *a\n"
        with pytest.raises(ValueError, match="an anchor contains itself"):
            _file(tmp_path, text).mapping()


class TestADuplicateKeyInAShadowedValueIsIgnored:
    """Ethos never decodes a shadowed value, so a repeated key there is not seen."""

    def test_a_result_with_a_repeated_key_in_a_discarded_default_loads(
        self, tmp_path: Path
    ) -> None:
        text = (
            "results:\n- round: 1\n  author: a\n  evidence: [{name: kept}]\n"
            "  <<: {evidence: [{name: a, name: b, status: pass}]}\n"
        )
        (entry,) = _file(tmp_path, text).entries("results")
        assert entry["evidence"] == [{"name": "kept"}]

    def test_the_same_value_used_unshadowed_is_still_refused(
        self, tmp_path: Path
    ) -> None:
        text = "x: {e: 1, <<: {e: &d [{n: a, n: b}]}}\ny: *d\n"
        with pytest.raises(ValueError, match="same key twice"):
            _file(tmp_path, text).mapping()
