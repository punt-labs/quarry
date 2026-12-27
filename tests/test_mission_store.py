"""Behaviour of :class:`quarry.mission_store.MissionStore`."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from quarry.mission_store import MissionScan, MissionStore
from quarry.path_guard import SealedTree
from tests.inert_git import plant_repository
from tests.mission_fixtures import CLOSED_MISSION, OPEN_MISSION, repo_with_missions

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return repo_with_missions(tmp_path / "repo")


def _store(repo: Path) -> MissionStore:
    store = MissionStore.for_repo(repo)
    assert store is not None
    return store


def _contract_less_directory(repo: Path) -> Path:
    """Leave the shape another checkout's dispatch leaves: a log, no contract."""
    stray = repo / ".punt-labs" / "ethos" / "missions" / "m-2026-09-30-003"
    stray.mkdir()
    (stray / "log-3f2a9c1e-0000-4000-8000-000000000000-1-1.jsonl").write_text(
        '{"event": "delegated"}\n'
    )
    return stray


class TestForRepo:
    def test_finds_the_tree_from_a_subdirectory(self, repo: Path) -> None:
        deep = repo / "src" / "pkg"
        deep.mkdir(parents=True)
        assert MissionStore.for_repo(deep) is not None

    def test_no_tree_is_none_with_an_info_line(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        bare = tmp_path / "bare"
        bare.mkdir()
        plant_repository(bare)
        with caplog.at_level("INFO", logger="quarry.mission_store"):
            assert MissionStore.for_repo(bare) is None
        assert any(
            "no .punt-labs/ethos/missions/" in r.getMessage() for r in caplog.records
        )


class TestSingleContractRead:
    """Status, current_round and decisions come from one read of the contract."""

    def test_scan_reads_each_contract_once(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reads: list[str] = []
        real = SealedTree.read_text

        def counting(self: SealedTree, path: Path) -> str:
            reads.append(path.name)
            return real(self, path)

        monkeypatch.setattr(SealedTree, "read_text", counting)
        scan = _store(repo).scan(CLOSED_MISSION)
        assert scan.errors == ()
        assert reads.count("contract.yaml") == 1


class TestMigratedSidecars:
    def test_a_bare_sequence_sidecar_does_not_skip_the_mission(
        self, repo: Path
    ) -> None:
        mission = repo / ".punt-labs" / "ethos" / "missions" / CLOSED_MISSION
        (mission / "results.yaml").write_text(
            "- round: 1\n  author: gvr\n  verdict: pass\n"
        )
        scan = _store(repo).scan(CLOSED_MISSION)
        assert scan.errors == ()
        (record,) = scan.missions
        assert [r.number for r in record.rounds] == [1]


class TestScan:
    def test_parses_both_fixture_missions_in_order(self, repo: Path) -> None:
        scan = _store(repo).scan()
        assert scan.errors == ()
        ids = [m.contract.mission_id for m in scan.missions]
        assert ids == sorted([CLOSED_MISSION, OPEN_MISSION])

    def test_closed_mission_freezes_its_reflectionless_final_round(
        self, repo: Path
    ) -> None:
        closed = next(
            m
            for m in _store(repo).scan().missions
            if m.contract.mission_id == CLOSED_MISSION
        )
        frozen = closed.frozen_rounds()
        assert [r.number for r in frozen] == [1, 2]
        assert frozen[1].has_result and not frozen[1].has_reflection

    def test_open_mission_freezes_only_completed_rounds(self, repo: Path) -> None:
        open_ = next(
            m
            for m in _store(repo).scan().missions
            if m.contract.mission_id == OPEN_MISSION
        )
        assert [r.number for r in open_.rounds] == [1, 2]
        assert [r.number for r in open_.frozen_rounds()] == [1]

    def test_repo_less_contract_takes_the_scanned_checkout(self, repo: Path) -> None:
        open_ = next(
            m
            for m in _store(repo).scan().missions
            if m.contract.mission_id == OPEN_MISSION
        )
        assert open_.contract.repo == str(repo)
        assert open_.contract.repo_name == "repo"

    def test_mission_filter_restricts_to_one_directory(self, repo: Path) -> None:
        scan = _store(repo).scan(mission_id=CLOSED_MISSION)
        assert [m.contract.mission_id for m in scan.missions] == [CLOSED_MISSION]

    def test_unknown_mission_filter_is_one_error(self, repo: Path) -> None:
        """Asking for a mission that is not there must not read as 'filed 0'."""
        scan = _store(repo).scan(mission_id="m-9999-99-99-999")
        assert scan.missions == ()
        missions_dir = repo / ".punt-labs" / "ethos" / "missions"
        assert scan.errors == (
            f"mission m-9999-99-99-999 not found under {missions_dir}",
        )

    def test_contract_less_directory_is_skipped(self, repo: Path) -> None:
        """A delegation log with no contract.yaml is not a mission: no error line."""
        _contract_less_directory(repo)
        scan = _store(repo).scan()
        assert scan.errors == ()
        ids = [m.contract.mission_id for m in scan.missions]
        assert ids == sorted([CLOSED_MISSION, OPEN_MISSION])

    def test_contract_less_mission_filter_is_an_empty_scan(self, repo: Path) -> None:
        """A named directory that holds no contract is a skip, not an error."""
        stray = _contract_less_directory(repo)
        scan = _store(repo).scan(mission_id=stray.name)
        assert scan == MissionScan(missions=(), errors=())

    def test_absent_round_files_read_as_no_rounds(self, repo: Path) -> None:
        missions_dir = repo / ".punt-labs" / "ethos" / "missions"
        (missions_dir / CLOSED_MISSION / "results.yaml").unlink()
        (missions_dir / CLOSED_MISSION / "reflections.yaml").unlink()
        closed = next(
            m
            for m in _store(repo).scan().missions
            if m.contract.mission_id == CLOSED_MISSION
        )
        assert closed.rounds == ()


class TestScanErrors:
    """One bad directory is one error line; the rest of the scan proceeds."""

    def _missions_dir(self, repo: Path) -> Path:
        return repo / ".punt-labs" / "ethos" / "missions"

    def test_malformed_yaml_is_collected(self, repo: Path) -> None:
        bad = self._missions_dir(repo) / "m-2026-09-30-001"
        bad.mkdir()
        (bad / "contract.yaml").write_text("mission_id: [unclosed\n")
        scan = _store(repo).scan()
        assert len(scan.missions) == 2
        assert len(scan.errors) == 1
        assert "m-2026-09-30-001" in scan.errors[0]

    def test_missing_worker_is_collected(self, repo: Path) -> None:
        bad = self._missions_dir(repo) / "m-2026-09-30-002"
        bad.mkdir()
        (bad / "contract.yaml").write_text(
            "mission_id: m-2026-09-30-002\ncurrent_round: 1\n"
        )
        scan = _store(repo).scan()
        assert any(
            e.endswith("contract.yaml: worker is missing or blank") for e in scan.errors
        )

    def test_non_integer_round_is_collected(self, repo: Path) -> None:
        results = self._missions_dir(repo) / CLOSED_MISSION / "results.yaml"
        results.write_text("results:\n  - round: two\n")
        scan = _store(repo).scan()
        assert any(
            CLOSED_MISSION in e and e.endswith("round must be an integer (got str)")
            for e in scan.errors
        )
        assert [m.contract.mission_id for m in scan.missions] == [OPEN_MISSION]

    def test_non_mapping_contract_is_collected(self, repo: Path) -> None:
        (self._missions_dir(repo) / CLOSED_MISSION / "contract.yaml").write_text(
            "- a\n"
        )
        scan = _store(repo).scan()
        assert any(e.endswith("contract.yaml is not a mapping") for e in scan.errors)

    def test_non_list_results_is_collected(self, repo: Path) -> None:
        (self._missions_dir(repo) / CLOSED_MISSION / "results.yaml").write_text(
            "results: nope\n"
        )
        scan = _store(repo).scan()
        assert any(
            e.endswith("results.yaml: 'results' is not a list") for e in scan.errors
        )

    def test_the_detail_is_logged_for_the_operator(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (self._missions_dir(repo) / CLOSED_MISSION / "results.yaml").write_text(
            "results: nope\n"
        )
        with caplog.at_level(logging.WARNING, logger="quarry.mission_store"):
            _store(repo).scan()
        assert [r.levelno for r in caplog.records] == [logging.WARNING]
        assert CLOSED_MISSION in caplog.text
        assert "is not a list" in caplog.text

    def test_an_error_line_never_carries_the_exception_message(
        self, repo: Path
    ) -> None:
        (self._missions_dir(repo) / CLOSED_MISSION / "results.yaml").write_text(
            "results: nope\n"
        )
        scan = _store(repo).scan()
        assert not any("nope" in e for e in scan.errors)

    def test_stray_files_in_the_tree_are_ignored(self, repo: Path) -> None:
        (self._missions_dir(repo) / "missions.jsonl").write_text("{}\n")
        assert _store(repo).scan().errors == ()


class TestScanContainment:
    """``--mission`` is hostile input and the tree is cloned content.

    An id is matched against the slug ethos mints before it is joined onto the
    root, and every directory read must be reached without a symlink, so
    neither a crafted id nor a committed symlink can make the sync read (and
    then POST) another tree's YAML.
    """

    def _missions_dir(self, repo: Path) -> Path:
        return repo / ".punt-labs" / "ethos" / "missions"

    def _foreign_mission(self, tmp_path: Path) -> Path:
        """Plant a real mission outside the repo for a symlink or ``..`` to reach."""
        other = repo_with_missions(tmp_path / "other", (CLOSED_MISSION,))
        return other / ".punt-labs" / "ethos" / "missions" / CLOSED_MISSION

    @pytest.mark.parametrize(
        "mission_id",
        [
            "../other/.punt-labs/ethos/missions/m-2026-09-09-001",
            "/etc",
            "m-2026-09-09-001/..",
            "m-2026-09-09-001/../m-2026-09-02-003",
            "M-2026-09-09-001",
            "m-2026-09-09",
            "missions.jsonl",
            "",
        ],
    )
    def test_non_slug_id_is_rejected_without_a_filesystem_probe(
        self, repo: Path, mission_id: str
    ) -> None:
        if not mission_id:
            return  # the empty id is the "every mission" form, covered elsewhere
        scan = _store(repo).scan(mission_id=mission_id)
        assert scan.missions == ()
        assert scan.errors == (f"invalid mission id: {mission_id!r}",)

    def test_dot_dot_id_cannot_reach_a_foreign_mission(
        self, repo: Path, tmp_path: Path
    ) -> None:
        foreign = self._foreign_mission(tmp_path)
        assert foreign.is_dir()
        traversal = f"../../../../other/.punt-labs/ethos/missions/{CLOSED_MISSION}"
        assert (self._missions_dir(repo) / traversal).resolve() == foreign
        scan = _store(repo).scan(mission_id=traversal)
        assert scan.missions == ()
        assert len(scan.errors) == 1

    def test_symlinked_mission_directory_is_refused_by_id(
        self, repo: Path, tmp_path: Path
    ) -> None:
        foreign = self._foreign_mission(tmp_path)
        link = self._missions_dir(repo) / "m-2026-09-30-005"
        link.symlink_to(foreign)
        scan = _store(repo).scan(mission_id=link.name)
        assert scan.missions == ()
        assert len(scan.errors) == 1
        assert "symlink" in scan.errors[0]

    def test_symlinked_mission_directory_is_skipped_by_the_full_scan(
        self, repo: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        foreign = self._foreign_mission(tmp_path)
        (self._missions_dir(repo) / "m-2026-09-30-005").symlink_to(foreign)
        with caplog.at_level("WARNING", logger="quarry.mission_store"):
            scan = _store(repo).scan()
        assert [m.contract.mission_id for m in scan.missions] == sorted(
            [CLOSED_MISSION, OPEN_MISSION]
        )
        assert scan.errors == ()
        assert any("symlink" in r.getMessage() for r in caplog.records)

    def test_symlinked_contract_file_is_an_error_not_a_read(
        self, repo: Path, tmp_path: Path
    ) -> None:
        foreign = self._foreign_mission(tmp_path)
        mission = self._missions_dir(repo) / OPEN_MISSION
        (mission / "contract.yaml").unlink()
        (mission / "contract.yaml").symlink_to(foreign / "contract.yaml")
        scan = _store(repo).scan()
        assert [m.contract.mission_id for m in scan.missions] == [CLOSED_MISSION]
        assert len(scan.errors) == 1
        assert OPEN_MISSION in scan.errors[0]
        assert "symlink" in scan.errors[0]

    def test_symlinked_round_file_is_an_error_not_a_read(
        self, repo: Path, tmp_path: Path
    ) -> None:
        foreign = self._foreign_mission(tmp_path)
        mission = self._missions_dir(repo) / OPEN_MISSION
        (mission / "results.yaml").unlink()
        (mission / "results.yaml").symlink_to(foreign / "results.yaml")
        scan = _store(repo).scan(mission_id=OPEN_MISSION)
        assert scan.missions == ()
        assert len(scan.errors) == 1
        assert "symlink" in scan.errors[0]

    def test_symlinked_missions_root_is_refused(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """A checkout whose whole ``missions/`` is a link reads nothing."""
        other = repo_with_missions(tmp_path / "other", (CLOSED_MISSION,))
        bare = tmp_path / "bare"
        (bare / ".punt-labs" / "ethos").mkdir(parents=True)
        plant_repository(bare)
        (bare / ".punt-labs" / "ethos" / "missions").symlink_to(
            other / ".punt-labs" / "ethos" / "missions"
        )
        store = MissionStore.for_repo(bare)
        assert store is not None
        assert store.scan().missions == ()
        by_id = store.scan(mission_id=CLOSED_MISSION)
        assert by_id.missions == ()
        assert len(by_id.errors) == 1

    def test_valid_id_still_reads_its_mission(self, repo: Path) -> None:
        scan = _store(repo).scan(mission_id=OPEN_MISSION)
        assert [m.contract.mission_id for m in scan.missions] == [OPEN_MISSION]


class TestOneBadMissionNeverEscapes:
    """Whatever a mission file holds, it costs that mission only (never the scan)."""

    def _write(self, repo: Path, name: str, text: str) -> None:
        missions = repo / ".punt-labs" / "ethos" / "missions"
        (missions / CLOSED_MISSION / name).write_text(text)

    @pytest.mark.parametrize(
        "text",
        [
            "results:\n  - round: 1\n    author: a\n    verdict: pass\n"
            "    confidence: 0X" + "F" * 300 + "\n",
            "results:\n  - round: 1\n    created_at: !!timestamp [a]\n",
            "results:\n  - round: 1\n    author: !!map [a]\n",
            "results:\n  - round: !!int SECRETVALUE\n",
        ],
    )
    def test_it_is_one_error_line_and_the_other_mission_loads(
        self, repo: Path, text: str
    ) -> None:
        self._write(repo, "results.yaml", text)
        scan = _store(repo).scan()
        assert [m.contract.mission_id for m in scan.missions] == [OPEN_MISSION]
        assert len(scan.errors) == 1
        assert "SECRET" not in scan.errors[0]


class TestAliasesFollowEthos:
    """Ethos refuses a YAML alias in contract.yaml and reflections.yaml only.

    DecodeContractStrict and decodeReflectionsFile call rejectDuplicateYAMLKeys
    (round_decisions.go:132); decodeResultsFile (store.go:3748) does not.
    """

    def _missions_dir(self, repo: Path) -> Path:
        return repo / ".punt-labs" / "ethos" / "missions"

    def test_an_alias_in_the_contract_is_one_value_free_error(self, repo: Path) -> None:
        contract = self._missions_dir(repo) / CLOSED_MISSION / "contract.yaml"
        contract.write_text(
            contract.read_text() + "x: &a SECRETVALUE\ny: *a\n", encoding="utf-8"
        )
        scan = _store(repo).scan()
        assert [m.contract.mission_id for m in scan.missions] == [OPEN_MISSION]
        assert len(scan.errors) == 1
        assert "SECRET" not in scan.errors[0]

    def test_an_alias_in_reflections_is_one_error(self, repo: Path) -> None:
        refl = self._missions_dir(repo) / CLOSED_MISSION / "reflections.yaml"
        refl.write_text(
            "reflections:\n  - {round: 1, author: &x gvr, converging: true,\n"
            "    recommendation: continue, reason: *x}\n"
        )
        scan = _store(repo).scan()
        assert len(scan.errors) == 1
        assert [m.contract.mission_id for m in scan.missions] == [OPEN_MISSION]

    def test_an_alias_in_results_is_read(self, repo: Path) -> None:
        results = self._missions_dir(repo) / CLOSED_MISSION / "results.yaml"
        results.write_text(
            "results:\n  - &a {round: 1, author: a, verdict: pass}\n  - *a\n"
        )
        assert not _store(repo).scan().errors


class TestScanLinesAreValueFree:
    """Whatever a file holds, the scan's error line and log carry no file text."""

    _SCANNER = "mission_id: m\nsecret: 'PRIVATE PROSE unterminated\n"
    _TAB = "mission_id: m\nkey:\n\tPRIVATE: 1\n"
    _PARSER = "a: [PRIVATE,\n b: }\n"
    _COMPOSER = "a: *PRIVATE\n"
    _DEEP = "a: " + "[" * 3000 + "]" * 3000 + "\n"

    def _missions_dir(self, repo: Path) -> Path:
        return repo / ".punt-labs" / "ethos" / "missions"

    @pytest.mark.parametrize(
        "text",
        [_SCANNER, _TAB, _PARSER, _COMPOSER, "k: !PRIVATE x\n", "? [a]\n: PRIVATE\n"],
    )
    def test_a_yaml_error_names_no_source_text(
        self, repo: Path, caplog: pytest.LogCaptureFixture, text: str
    ) -> None:
        (self._missions_dir(repo) / CLOSED_MISSION / "contract.yaml").write_text(text)
        with caplog.at_level(logging.WARNING, logger="quarry.mission_store"):
            scan = _store(repo).scan()
        assert [m.contract.mission_id for m in scan.missions] == [OPEN_MISSION]
        assert len(scan.errors) == 1
        assert "PRIVATE" not in scan.errors[0] + caplog.text
        assert "line " not in caplog.text
        assert "contract.yaml" in scan.errors[0]

    def test_a_repeated_key_is_not_named(self, repo: Path) -> None:
        path = self._missions_dir(repo) / CLOSED_MISSION
        (path / "contract.yaml").write_text("PRIVATEKEY: 1\nPRIVATEKEY: 2\n")
        (line,) = _store(repo).scan().errors
        assert line == (f"{path}: contract.yaml: a mapping writes the same key twice")

    def test_a_field_rule_refusal_reaches_the_line_as_its_own_text(
        self, repo: Path
    ) -> None:
        path = self._missions_dir(repo) / CLOSED_MISSION
        (path / "results.yaml").write_text(
            "results:\n  - round: 1\n    author: a\n    verdict: maybe\n"
        )
        (line,) = _store(repo).scan().errors
        assert line == (
            f"{path}: results.yaml: verdict is not one of pass, fail, escalate"
        )

    def test_a_contract_current_round_error_names_the_kind_only(
        self, repo: Path
    ) -> None:
        path = self._missions_dir(repo) / CLOSED_MISSION
        contract = (path / "contract.yaml").read_text()
        (path / "contract.yaml").write_text(
            contract.replace("current_round: 2", "current_round: PRIVATEROUND")
        )
        (line,) = _store(repo).scan().errors
        assert line == (
            f"{path}: contract.yaml: current_round must be an integer (got str)"
        )

    def test_a_deeply_nested_file_costs_one_mission_not_the_scan(
        self, repo: Path
    ) -> None:
        path = self._missions_dir(repo) / CLOSED_MISSION
        (path / "contract.yaml").write_text(self._DEEP)
        scan = _store(repo).scan()
        assert [m.contract.mission_id for m in scan.missions] == [OPEN_MISSION]
        assert scan.errors == (
            f"{path}: contract.yaml: a mission file nests too deeply",
        )


class TestRound12Lines:
    """Exact scan lines for the loader and number refusals."""

    def _dir(self, repo: Path) -> Path:
        return repo / ".punt-labs" / "ethos" / "missions" / CLOSED_MISSION

    def test_an_unreadable_character_is_one_fixed_line(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (self._dir(repo) / "results.yaml").write_text("note: SEKRET\x01\n")
        with caplog.at_level(logging.WARNING, logger="quarry.mission_store"):
            (line,) = _store(repo).scan().errors
        assert line == (
            f"{self._dir(repo)}: results.yaml: ReaderError: "
            "a character that YAML does not allow"
        )
        assert "SEKRET" not in caplog.text

    def test_a_uri_escape_is_one_fixed_line(self, repo: Path) -> None:
        (self._dir(repo) / "results.yaml").write_text("a: !<%53%45%4B%ff> 1\n")
        (line,) = _store(repo).scan().errors
        assert line == (
            f"{self._dir(repo)}: results.yaml: ScannerError: "
            "a URI escape is not valid UTF-8"
        )

    def test_a_huge_hex_current_round_is_one_value_free_line(self, repo: Path) -> None:
        contract = self._dir(repo) / "contract.yaml"
        contract.write_text(
            contract.read_text().replace(
                "current_round: 2", f"current_round: 0x{'f' * 6000}"
            )
        )
        (line,) = _store(repo).scan().errors
        assert line.startswith(f"{self._dir(repo)}: contract.yaml: current_round")
        assert "internal error" not in line

    def test_a_round_below_one_in_results_names_its_file(self, repo: Path) -> None:
        (self._dir(repo) / "results.yaml").write_text(
            "results:\n  - round: -987654321\n"
        )
        (line,) = _store(repo).scan().errors
        assert line == f"{self._dir(repo)}: results.yaml: round is below 1"


class TestNonUtf8Files:
    """A file that is not UTF-8 is one named refusal that quotes no byte."""

    @pytest.mark.parametrize(
        ("name", "body"),
        [
            ("contract.yaml", b"mission_id: private prose \xe9t\xe9\n"),
            ("results.yaml", b"z: SECRET\xff\xfeVAL\n"),
        ],
    )
    def test_the_scan_line_and_the_log_name_no_byte(
        self, repo: Path, caplog: pytest.LogCaptureFixture, name: str, body: bytes
    ) -> None:
        mission = repo / ".punt-labs" / "ethos" / "missions" / CLOSED_MISSION
        (mission / name).write_bytes(body)
        with caplog.at_level(logging.WARNING, logger="quarry.mission_store"):
            (line,) = _store(repo).scan().errors
        assert line == f"{mission}: {name}: the file is not valid UTF-8"
        for text in (line, caplog.text):
            said = text.replace(str(repo), "")
            assert "0x" not in said
            assert "position" not in said
            assert "SECRET" not in said
            assert "private prose" not in said
