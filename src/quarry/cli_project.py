"""Serialize project command results for CLI presentation."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import TYPE_CHECKING, Self, final

if TYPE_CHECKING:
    from collections.abc import Iterable

    from quarry.cli_captures import CliPlumbing
    from quarry.enable_contract import DisableResult, EnableResult


@final
class ProjectOutput:
    """Emit equivalent human-readable and JSON project command results."""

    __slots__ = ("_p",)

    _p: CliPlumbing

    def __new__(cls, plumbing: CliPlumbing) -> Self:
        """Bind the project output adapter to the active CLI."""
        self = super().__new__(cls)
        self._p = plumbing
        return self

    def emit(self, result: EnableResult | DisableResult, lines: list[str]) -> None:
        """Emit a command result in the output mode selected by the user."""
        self._p.emit(
            dataclasses.asdict(result, dict_factory=self._json_safe_dict),
            "\n".join(lines),
        )

    @staticmethod
    def _json_safe_dict(pairs: Iterable[tuple[str, object]]) -> dict[str, object]:
        """``dataclasses.asdict``'s ``dict_factory``: stringify every ``Path``.

        ``EnableResult.skills_deposited`` nests
        :class:`~quarry.skills_install.SkillOutcome`, whose ``path`` field is
        a ``Path`` -- JSON has no native path type, so the bare ``dict``
        default factory leaves a ``PosixPath`` in the payload and
        ``json.dump`` raises at the ``--json`` emit boundary. Applied
        uniformly (not just on the one nested field) so any future
        ``Path``-carrying field gets the same treatment for free.
        """
        return dict(map(ProjectOutput._json_safe_pair, pairs))

    @staticmethod
    def _json_safe_pair(pair: tuple[str, object]) -> tuple[str, object]:
        key, value = pair
        return key, str(value) if isinstance(value, Path) else value
