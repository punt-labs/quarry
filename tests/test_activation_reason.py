"""Behaviour of :class:`quarry.activation_reason.Reason`."""

from __future__ import annotations

import pytest

from quarry.activation_reason import Reason


@pytest.mark.parametrize("reason", [Reason.PERSONAL_OVERRIDE, Reason.PERSONAL_ENABLED])
def test_personal_reasons_live_in_the_personal_tree(reason: Reason) -> None:
    assert reason.is_personal


@pytest.mark.parametrize(
    "reason", [Reason.PROJECT_OPT_OUT, Reason.PROJECT_ENABLED, Reason.NO_MARKER]
)
def test_other_reasons_do_not(reason: Reason) -> None:
    assert not reason.is_personal


def test_reasons_read_as_the_text_the_status_line_shows() -> None:
    assert str(Reason.NO_MARKER) == "no enabled marker"
