"""Tests for the outcome one prune of stray quarry state reports."""

from __future__ import annotations

from quarry.prune_outcome import PluginInstall, PruneKind, PruneOutcome

_INSTALL = PluginInstall(scope="project", project_path="/Users/x/my proj")


def test_nothing_to_prune_says_so() -> None:
    assert PruneOutcome().message() == "nothing to prune"
    assert PruneOutcome().kind is PruneKind.ABSENT


def test_counts_and_paths_of_what_was_removed() -> None:
    message = PruneOutcome(removed=("/a", "/b")).message()

    assert message == "removed 2 stray quarry MCP entries (/a, /b)"


def test_preserved_entries_are_named_with_their_projects() -> None:
    message = PruneOutcome(preserved=("/x",)).message()

    assert "left 1 custom 'quarry' MCP entry in ~/.claude.json (/x)" in message


def test_an_outside_install_gets_the_exact_command_to_run_there() -> None:
    message = PruneOutcome(installs=(_INSTALL,)).message()

    assert (
        "cd '/Users/x/my proj' && claude plugin uninstall quarry@punt-labs "
        "--scope project" in message
    )


def test_an_install_without_a_project_path_says_where_to_run_it() -> None:
    install = PluginInstall(scope="local", project_path="")

    assert "--scope local" in install.advice()
    assert "cd " not in install.advice()


def test_merging_adds_every_field() -> None:
    merged = PruneOutcome(removed=("/a",)).merged_with(
        PruneOutcome(preserved=("/b",), installs=(_INSTALL,), problems=("p",))
    )

    assert merged.removed == ("/a",)
    assert merged.preserved == ("/b",)
    assert merged.installs == (_INSTALL,)
    assert merged.problems == ("p",)


def test_a_clean_removal_passes() -> None:
    result = PruneOutcome(removed=("/a",)).as_check_result()

    assert result.passed is True
    assert result.required is False
    assert result.name == "Stray quarry MCP entries"


def test_nothing_to_prune_passes() -> None:
    assert PruneOutcome().as_check_result().passed is True


def test_every_unfinished_outcome_is_a_warning() -> None:
    unfinished = [
        PruneOutcome(detail="not JSON"),
        PruneOutcome(problems=("could not rewrite",)),
        PruneOutcome(preserved=("/x",)),
        PruneOutcome(installs=(_INSTALL,)),
        PruneOutcome(removed=("/a",), preserved=("/x",)),
    ]

    for outcome in unfinished:
        result = outcome.as_check_result()
        assert result.passed is False, outcome
        assert result.required is False, outcome


def test_an_unreadable_file_is_never_called_clean() -> None:
    message = PruneOutcome(detail="larger than 999 bytes").message()

    assert "could not check" in message
    assert "larger than 999 bytes" in message
    assert "nothing to prune" not in message


def test_the_scope_is_quoted_as_well_as_the_path() -> None:
    install = PluginInstall(scope="project; touch /tmp/x", project_path="/p")

    assert "--scope 'project; touch /tmp/x'" in install.advice()
