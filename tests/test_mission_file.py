"""Behaviour of :class:`quarry.mission_file.MissionFile`."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from quarry.mission_file import MissionFile, SourceMapping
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
        assert entry.written("author", "") == "0x10"

    def test_version_stays_an_int(self, tmp_path: Path) -> None:
        data = _file(tmp_path, "round_decisions:\n  version: 1\n").mapping()
        block = data["round_decisions"]
        assert isinstance(block, dict)
        assert block["version"] == 1
        assert type(block["version"]) is int
