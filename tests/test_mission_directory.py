"""Behaviour of :class:`quarry.mission_directory.MissionDirectory`."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml

from quarry.mission_directory import MissionDirectory
from quarry.path_guard import SealedTree, SealedTreeError
from tests.mission_fixtures import (
    CLOSED_MISSION,
    OPEN_MISSION,
    dump_yaml,
    repo_with_missions,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return repo_with_missions(tmp_path / "repo")


def _missions_dir(repo: Path) -> Path:
    return repo / ".punt-labs" / "ethos" / "missions"


def _closed(repo: Path) -> MissionDirectory:
    return MissionDirectory(_missions_dir(repo) / CLOSED_MISSION)


class TestHasContract:
    def test_true_for_a_fixture_mission(self, repo: Path) -> None:
        assert _closed(repo).has_contract()

    def test_false_for_a_log_only_directory(self, repo: Path) -> None:
        stray = _missions_dir(repo) / "m-2026-09-30-003"
        stray.mkdir()
        (stray / "log-3f2a9c1e-0000-4000-8000-000000000000-1-1.jsonl").write_text(
            '{"event": "delegated"}\n'
        )
        assert not MissionDirectory(stray).has_contract()

    def test_false_when_the_contract_is_a_directory(self, repo: Path) -> None:
        stray = _missions_dir(repo) / "m-2026-09-30-004"
        (stray / "contract.yaml").mkdir(parents=True)
        assert not MissionDirectory(stray).has_contract()

    def test_path_is_the_directory_given(self, repo: Path) -> None:
        assert _closed(repo).path == _missions_dir(repo) / CLOSED_MISSION


class TestContract:
    def test_parses_the_fixture_contract(self, repo: Path) -> None:
        assert _closed(repo).record(repo).contract.mission_id == CLOSED_MISSION

    def test_default_repo_fills_a_contract_with_no_repo_key(self, repo: Path) -> None:
        open_ = MissionDirectory(_missions_dir(repo) / OPEN_MISSION)
        assert open_.record(repo).contract.repo == str(repo)

    def test_non_mapping_raises(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "contract.yaml").write_text("- a\n")
        with pytest.raises(ValueError, match="not a mapping"):
            _closed(repo).record(repo)

    def test_malformed_yaml_raises(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "contract.yaml").write_text(
            "mission_id: [unclosed\n"
        )
        with pytest.raises(yaml.YAMLError):
            _closed(repo).record(repo)

    def test_absent_contract_raises_rather_than_returning_nothing(
        self, repo: Path
    ) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "contract.yaml").unlink()
        with pytest.raises(FileNotFoundError):
            _closed(repo).record(repo)


class TestRounds:
    def test_pairs_results_with_reflections_in_round_order(self, repo: Path) -> None:
        rounds = _closed(repo).record(repo).rounds
        assert [r.number for r in rounds] == [1, 2]
        assert rounds[1].has_result and not rounds[1].has_reflection

    def test_absent_round_files_are_no_rounds(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "results.yaml").unlink()
        (_missions_dir(repo) / CLOSED_MISSION / "reflections.yaml").unlink()
        assert _closed(repo).record(repo).rounds == ()

    def test_an_empty_key_is_no_rounds(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "results.yaml").write_text("results:\n")
        (_missions_dir(repo) / CLOSED_MISSION / "reflections.yaml").unlink()
        assert _closed(repo).record(repo).rounds == ()

    def test_non_mapping_entries_are_dropped(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "results.yaml").write_text(
            "results:\n  - 3\n  - not-a-mapping\n"
        )
        (_missions_dir(repo) / CLOSED_MISSION / "reflections.yaml").unlink()
        assert _closed(repo).record(repo).rounds == ()

    def test_a_migrated_bare_sequence_file_is_read_as_its_entries(
        self, repo: Path
    ) -> None:
        """Ethos's legacy migration writes the sidecars as top-level sequences."""
        mission = _missions_dir(repo) / CLOSED_MISSION
        (mission / "results.yaml").write_text(
            "- round: 1\n  author: gvr\n  verdict: pass\n"
        )
        (mission / "reflections.yaml").write_text(
            "- round: 1\n  author: rmh\n  recommendation: stop\n"
        )
        (only,) = _closed(repo).record(repo).rounds
        assert only.result is not None and only.result.verdict == "pass"
        assert only.reflection is not None
        assert only.reflection.recommendation == "stop"

    def test_a_scalar_results_file_raises(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "results.yaml").write_text("nope\n")
        with pytest.raises(ValueError, match=r"results\.yaml is neither"):
            _closed(repo).record(repo)

    def test_an_empty_results_file_is_no_rounds(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "results.yaml").write_text("")
        (_missions_dir(repo) / CLOSED_MISSION / "reflections.yaml").unlink()
        assert _closed(repo).record(repo).rounds == ()

    def test_non_list_raises(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "results.yaml").write_text(
            "results: nope\n"
        )
        with pytest.raises(ValueError, match="'results' is not a list"):
            _closed(repo).record(repo)

    @pytest.mark.parametrize("kind", ["results", "reflections"])
    @pytest.mark.parametrize("number", [0, -2])
    def test_a_legacy_entry_below_round_one_is_malformed(
        self, repo: Path, kind: str, number: int
    ) -> None:
        path = _missions_dir(repo) / CLOSED_MISSION / f"{kind}.yaml"
        data = yaml.safe_load(path.read_text())
        data[kind][0]["round"] = number
        path.write_text(dump_yaml(data))
        with pytest.raises(ValueError, match=f"round {number} is below 1"):
            _closed(repo).record(repo)

    @pytest.mark.parametrize("current", [0, -1])
    def test_a_current_round_below_one_is_malformed(
        self, repo: Path, current: int
    ) -> None:
        contract = _missions_dir(repo) / CLOSED_MISSION / "contract.yaml"
        data = yaml.safe_load(contract.read_text())
        data["current_round"] = current
        contract.write_text(dump_yaml(data))
        with pytest.raises(ValueError, match=f"current_round {current} is below 1"):
            _closed(repo).record(repo)


def _set_round_decisions(repo: Path, block: object) -> None:
    contract = _missions_dir(repo) / CLOSED_MISSION / "contract.yaml"
    data = yaml.safe_load(contract.read_text())
    data["round_decisions"] = block
    contract.write_text(dump_yaml(data))


_DECISION = {
    "id": "0123456789abcdef0123456789abcdef",
    "round": 1,
    "created_at": "2026-09-09T05:50:07Z",
    "author": "rmh",
    "recommendation": "pivot",
}


class TestRoundDecisions:
    """The inline v1 ``round_decisions`` authority in ``contract.yaml``."""

    def test_legacy_contract_has_no_decision_authority(self, repo: Path) -> None:
        rounds = _closed(repo).record(repo).rounds
        assert not any(r.decisions.recorded for r in rounds)
        assert all(r.decision is None for r in rounds)

    def test_decision_is_joined_to_its_round(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "reflections.yaml").unlink()
        _set_round_decisions(repo, {"version": 1, "entries": [_DECISION]})
        first, second = _closed(repo).record(repo).rounds
        assert first.decision is not None
        assert (first.decision.author, first.decision.recommendation) == (
            "rmh",
            "pivot",
        )
        assert not first.has_reflection
        assert second.decision is None and second.decisions.recorded

    def test_decision_alone_makes_a_round(self, repo: Path) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "results.yaml").unlink()
        (_missions_dir(repo) / CLOSED_MISSION / "reflections.yaml").unlink()
        _set_round_decisions(repo, {"version": 1, "entries": [_DECISION]})
        (only,) = _closed(repo).record(repo).rounds
        assert only.number == 1 and not only.is_empty

    def test_a_crossed_round_with_no_decision_is_malformed(self, repo: Path) -> None:
        """Round 1 is behind current_round 2, so the v1 block must decide it."""
        _set_round_decisions(repo, {"version": 1, "entries": []})
        with pytest.raises(ValueError, match="no decision for crossed round 1"):
            _closed(repo).record(repo)

    def test_a_decision_past_the_current_round_is_malformed(self, repo: Path) -> None:
        _set_round_decisions(
            repo,
            {"version": 1, "entries": [_DECISION, {**_DECISION, "round": 3}]},
        )
        with pytest.raises(ValueError, match="round 3 is past current_round 2"):
            _closed(repo).record(repo)

    def test_a_round_whose_only_entry_is_a_refused_reflection_stays_a_round(
        self, repo: Path
    ) -> None:
        results = _missions_dir(repo) / CLOSED_MISSION / "results.yaml"
        data = yaml.safe_load(results.read_text())
        data["results"] = data["results"][:1]
        results.write_text(dump_yaml(data))
        path = _missions_dir(repo) / CLOSED_MISSION / "reflections.yaml"
        refl = yaml.safe_load(path.read_text())
        refl["reflections"].append({**refl["reflections"][0], "round": 2})
        path.write_text(dump_yaml(refl))
        _set_round_decisions(repo, {"version": 1, "entries": [_DECISION]})
        first, second = _closed(repo).record(repo).rounds
        assert (first.number, second.number) == (1, 2)
        assert second.reflection is None
        assert second.reflection_rejected

    def test_a_refused_reflection_past_the_current_round_makes_no_round(
        self, repo: Path
    ) -> None:
        path = _missions_dir(repo) / CLOSED_MISSION / "reflections.yaml"
        data = yaml.safe_load(path.read_text())
        data["reflections"].append({**data["reflections"][0], "round": 9})
        path.write_text(dump_yaml(data))
        _set_round_decisions(repo, {"version": 1, "entries": [_DECISION]})
        numbers = [r.number for r in _closed(repo).record(repo).rounds]
        assert numbers == [1, 2]

    @pytest.mark.parametrize(
        ("block", "message"),
        [
            ({"version": 2, "entries": []}, "version must be 1"),
            ({"version": True, "entries": []}, "version must be 1"),
            ({"version": 1.0, "entries": []}, "version must be 1"),
            (
                {"version": 1, "entries": [{**_DECISION, "recommendation": 5}]},
                "entry 0 recommendation is not a string",
            ),
            (
                {
                    "version": 1,
                    "entries": [{k: v for k, v in _DECISION.items() if k != "author"}],
                },
                "entry 0 has no author",
            ),
            (
                {"version": 1, "entries": [{**_DECISION, "author": 5}]},
                "entry 0 author is not a string",
            ),
            (
                {"version": 1, "entries": [{**_DECISION, "author": "  "}]},
                "entry 0 has no author",
            ),
            ({"entries": []}, "version must be 1"),
            ("v1", "not a mapping"),
            (None, "not a mapping"),
            ({"version": 1}, "'entries' is not a list"),
            ({"version": 1, "entries": None}, "'entries' is not a list"),
            ({"version": 1, "entries": ["pivot"]}, "entry 0 is not a mapping"),
            (
                {"version": 1, "entries": [{**_DECISION, "recommendation": ""}]},
                "entry 0 has no recommendation",
            ),
            (
                {"version": 1, "entries": [{**_DECISION, "round": "1"}]},
                "round must be an integer",
            ),
            (
                {"version": 1, "entries": [_DECISION, _DECISION]},
                "round 1 is decided twice",
            ),
        ],
    )
    def test_unreadable_authority_raises(
        self, repo: Path, block: object, message: str
    ) -> None:
        _set_round_decisions(repo, block)
        with pytest.raises(ValueError, match=message):
            _closed(repo).record(repo)


class TestGuard:
    """Every file read goes through the directory's path guard."""

    def test_default_guard_follows_a_symlinked_file(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """Without a trust boundary named, a link is just a file (the old shape)."""
        outside = tmp_path / "outside.yaml"
        outside.write_text("results:\n")
        target = _missions_dir(repo) / CLOSED_MISSION / "results.yaml"
        target.unlink()
        target.symlink_to(outside)
        (_missions_dir(repo) / CLOSED_MISSION / "reflections.yaml").unlink()
        assert _closed(repo).record(repo).rounds == ()

    def test_sealed_guard_refuses_a_symlinked_file(
        self, repo: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside.yaml"
        outside.write_text("results:\n")
        target = _missions_dir(repo) / CLOSED_MISSION / "results.yaml"
        target.unlink()
        target.symlink_to(outside)
        sealed = MissionDirectory(
            _missions_dir(repo) / CLOSED_MISSION, guard=SealedTree(repo)
        )
        with pytest.raises(SealedTreeError, match="symlink"):
            sealed.record(repo)

    def test_sealed_guard_refuses_a_symlinked_contract(
        self, repo: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "contract.yaml"
        outside.write_text("mission_id: x\nworker: w\n")
        target = _missions_dir(repo) / CLOSED_MISSION / "contract.yaml"
        target.unlink()
        target.symlink_to(outside)
        sealed = MissionDirectory(
            _missions_dir(repo) / CLOSED_MISSION, guard=SealedTree(repo)
        )
        assert sealed.has_contract()  # present — so the failure is loud, not a skip
        with pytest.raises(SealedTreeError, match="symlink"):
            sealed.record(repo)

    def test_sealed_guard_reads_a_real_file(self, repo: Path) -> None:
        sealed = MissionDirectory(
            _missions_dir(repo) / CLOSED_MISSION, guard=SealedTree(repo)
        )
        assert sealed.record(repo).contract.mission_id == CLOSED_MISSION

    def test_sealed_guard_refuses_a_symlinked_mission_directory(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """A real contract below a linked directory is still another tree's."""
        other = repo_with_missions(tmp_path / "other", (CLOSED_MISSION,))
        link = _missions_dir(repo) / "m-2026-09-30-009"
        link.symlink_to(other / ".punt-labs" / "ethos" / "missions" / CLOSED_MISSION)
        sealed = MissionDirectory(link, guard=SealedTree(repo))
        assert sealed.has_contract()  # present — the read refuses it loudly
        with pytest.raises(SealedTreeError, match="symlink"):
            sealed.record(repo)
        with pytest.raises(SealedTreeError, match="symlink"):
            sealed.record(repo)

    def test_sealed_guard_refuses_a_directory_swapped_for_a_link_after_listing(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """A listing that saw a real directory grants nothing to the later read."""
        other = repo_with_missions(tmp_path / "other", (CLOSED_MISSION,))
        mission = _missions_dir(repo) / CLOSED_MISSION
        seal = SealedTree(repo)
        assert seal.check(mission) == mission
        sealed = MissionDirectory(mission, guard=seal)
        mission.rename(tmp_path / "moved")
        mission.symlink_to(other / ".punt-labs" / "ethos" / "missions" / CLOSED_MISSION)
        with pytest.raises(SealedTreeError, match="symlink"):
            sealed.record(repo)

    def test_sealed_guard_reports_an_absent_round_file_as_no_rounds(
        self, repo: Path
    ) -> None:
        (_missions_dir(repo) / CLOSED_MISSION / "results.yaml").unlink()
        (_missions_dir(repo) / CLOSED_MISSION / "reflections.yaml").unlink()
        sealed = MissionDirectory(
            _missions_dir(repo) / CLOSED_MISSION, guard=SealedTree(repo)
        )
        assert sealed.record(repo).rounds == ()
