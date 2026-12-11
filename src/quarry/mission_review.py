"""Which evaluator review a filed round memory carries, as a line in its body.

A round can be filed three ways: with the full reflection prose, with only the
contract's decision (the prose is local to another checkout), or with no
review at all. Two checkouts syncing the same round therefore compose
different bodies, and a body comparison cannot tell an upgrade from a
downgrade. The composer writes one ``Filed review:`` line on the round's first
page instead, and the sync compares those lines: a stored round is rewritten
only when the review it holds is not the one the authority admits, or when the
same review can now be filed in full.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Self, final

if TYPE_CHECKING:
    from quarry.mission_records import MissionRound

type ReviewKind = Literal["none", "decision", "full reflection"]

_PREFIX = "Filed review: "
_LINE = re.compile(
    rf"^{_PREFIX}(?:(?P<none>none)|(?P<kind>full reflection|decision) "
    r"by (?P<author>[^,\n]+), (?P<recommendation>[^\n]+))$",
    re.MULTILINE,
)
_RANK: dict[ReviewKind, int] = {"none": 0, "decision": 1, "full reflection": 2}


@final
@dataclass(frozen=True, slots=True)
class FiledReview:
    """The review a round memory carries: its kind and whose decision it is.

    ``author`` and ``recommendation`` are empty for ``none``: no evaluator
    decided the round, so there is no one to name.
    """

    kind: ReviewKind
    author: str = ""
    recommendation: str = ""

    @classmethod
    def of(cls, round_: MissionRound) -> Self:
        """Return the review *round_* files: its reflection, else its decision."""
        if (reflection := round_.reflection) is not None:
            return cls(
                "full reflection",
                reflection.author.strip(),
                reflection.recommendation.strip(),
            )
        if (decision := round_.decision) is not None:
            return cls("decision", decision.author, decision.recommendation)
        return cls("none")

    @classmethod
    def find(
        cls, text: str
    ) -> Self | None:  # None: filed before bodies carried the line
        """Return the review line in *text*, or ``None`` when it has none."""
        if (match := _LINE.search(text)) is None:
            return None
        if match["none"]:
            return cls("none")
        kind: ReviewKind = (
            "full reflection" if match["kind"] == "full reflection" else "decision"
        )
        return cls(kind, match["author"].strip(), match["recommendation"].strip())

    @classmethod
    def required(cls, text: str) -> Self:
        """Return the review line of a body this checkout composed; raise if absent."""
        if (review := cls.find(text)) is None:
            msg = "composed round memory has no 'Filed review:' line"
            raise ValueError(msg)
        return review

    def line(self) -> str:
        """Return the body line :meth:`find` reads back."""
        if self.kind == "none":
            return f"{_PREFIX}none"
        return f"{_PREFIX}{self.kind} by {self.author}, {self.recommendation}"

    def supersedes(
        self,
        stored: FiledReview | None,  # None: a filing older than the review line
    ) -> bool:
        """Return whether filing this review should replace *stored*.

        A different decision replaces the stored one: the contract's
        authority overrules whatever was filed before it. The same decision
        replaces it only when this one is fuller, so a checkout that holds
        just the decision never overwrites the prose another checkout filed.
        A filing without the line predates this check and is replaced only by
        the fullest review, so it is never downgraded either.
        """
        if stored is None:
            return self.kind == "full reflection"
        if (stored.author, stored.recommendation) != (
            self.author,
            self.recommendation,
        ):
            return True
        return _RANK[self.kind] > _RANK[stored.kind]
