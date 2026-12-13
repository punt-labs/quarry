"""What a git child inherits: no repository selection, all transport and identity."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from quarry.git_environment import GitEnvironment
from quarry.shadow._git import GitRunner

if TYPE_CHECKING:
    from collections.abc import Mapping

REPOSITORY_SELECTORS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_PREFIX",
)
TRANSPORT_AND_IDENTITY = (
    "GIT_SSH_COMMAND",
    "GIT_SSH",
    "GIT_ASKPASS",
    "GIT_SSL_CAINFO",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_KEY_0",
    "GIT_CONFIG_VALUE_0",
    "GIT_AUTHOR_NAME",
    "GIT_COMMITTER_EMAIL",
)


@pytest.mark.parametrize("name", REPOSITORY_SELECTORS)
def test_a_variable_that_selects_a_repository_is_dropped(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, "/elsewhere")
    assert name not in GitEnvironment.scrubbed()


@pytest.mark.parametrize("name", TRANSPORT_AND_IDENTITY)
def test_a_transport_or_identity_variable_is_kept(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, "value")
    assert GitEnvironment.scrubbed()[name] == "value"


def test_a_push_reaches_git_with_its_ssh_command_but_not_the_exported_git_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ShadowRepo.push`` runs ``git push`` through this runner."""
    seen: list[Mapping[str, str]] = []

    def fake_run(
        argv: list[str], **kwargs: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        seen.append(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /keys/deploy")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other"))
    monkeypatch.setattr(subprocess, "run", fake_run)
    GitRunner(tmp_path).run(["git", "push", "-u", "origin", "main"])
    assert seen[0]["GIT_SSH_COMMAND"] == "ssh -i /keys/deploy"
    assert "GIT_DIR" not in seen[0]
