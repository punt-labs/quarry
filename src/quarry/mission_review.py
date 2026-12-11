"""What a filed round memory holds, as one encoded line under its header.

Two checkouts syncing one round compose different bodies: one holds the full
reflection prose, another only the contract's decision, a third predates the
contract's decisions or has no review at all. A body comparison cannot tell an
upgrade from a downgrade, and the daemon scrubs bodies on the way in, so the
stored prose is not even the text that was sent. The composer therefore writes
one ``Filed state:`` line directly after the header, and the sync compares
those lines.

The line carries no names and no free text: the review's author and
recommendation enter only as a digest of the raw values, so no value needs
escaping, the scrubber has nothing to redact in it, and a heading or a fake
marker in the prose cannot move or impersonate it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Self, final

if TYPE_CHECKING:
    from quarry.mission_records import MissionRound

type ReviewKind = Literal["none", "decision", "full"]
type ReviewSource = Literal["none", "contract", "reflection"]


class CorruptFiledStateError(ValueError):
    """A stored filing carries a state line that is misplaced or unreadable."""


_PREFIX = "Filed state:"
_LINE = re.compile(
    rf"{_PREFIX} v1 result=(?P<result>yes|no) "
    r"review=(?P<review>none|decision|full) "
    r"source=(?P<source>none|contract|reflection) "
    r"digest=(?P<digest>[0-9a-f]{16})"
)
_REVIEWS: dict[str, ReviewKind] = {
    "none": "none",
    "decision": "decision",
    "full": "full",
}
_SOURCES: dict[str, ReviewSource] = {
    "none": "none",
    "contract": "contract",
    "reflection": "reflection",
}
_REVIEW_RANK: dict[ReviewKind, int] = {"none": 0, "decision": 1, "full": 2}
_DIGEST_CHARS = 16
_NOTHING = (False, 0)  # the rank of a filing with no result and no review
_STATE_LINE = 1  # the line index under the header


@final
@dataclass(frozen=True, slots=True)
class FiledState:
    """The state a round memory records: what it holds and on whose authority.

    ``source`` is ``contract`` when the review is backed by the contract's
    recorded decision, ``reflection`` when only a local reflection backs it
    (a contract older than recorded decisions), and ``none`` with no review.
    ``digest`` identifies the decision — author and recommendation — without
    carrying either.
    """

    has_result: bool
    review: ReviewKind
    source: ReviewSource
    digest: str

    @classmethod
    def of(cls, round_: MissionRound) -> Self:
        """Return the state *round_* files.

        A reflection the round still holds was admitted by its decision when
        one is recorded, so its author and recommendation are the decision's.
        """
        has_result = round_.result is not None
        recorded = round_.decisions.recorded
        if (reflection := round_.reflection) is not None:
            source: ReviewSource = "contract" if recorded else "reflection"
            digest = cls._digest(reflection.author, reflection.recommendation)
            return cls(has_result, "full", source, digest)
        if (decision := round_.decision) is not None:
            digest = cls._digest(decision.author, decision.recommendation)
            return cls(has_result, "decision", "contract", digest)
        return cls(has_result, "none", "none", cls._digest("", ""))

    @classmethod
    def read(
        cls, first_page: str
    ) -> Self | None:  # None: filed before bodies carried the line
        """Return the state on the line under the header of *first_page*.

        Only the line directly under the header counts. A line that claims to
        be the state anywhere else, or that does not parse, is corruption, not
        an old filing, and raises: reading it as old would let a thinner body
        overwrite a fuller one.
        """
        if (line := cls._claimed_line(first_page)) is None:
            return None
        if (match := _LINE.fullmatch(line)) is None:
            msg = f"unreadable filed state line: {line!r}"
            raise CorruptFiledStateError(msg)
        return cls(
            match["result"] == "yes",
            _REVIEWS[match["review"]],
            _SOURCES[match["source"]],
            match["digest"],
        )

    @staticmethod
    def _claimed_line(
        page: str,
    ) -> str | None:  # None: no line claims to be the state
        """Return the stripped state line, raising if one is misplaced."""
        lines = [line.strip() for line in page.lstrip().splitlines()]
        claims = FiledState._claims(lines)
        if claims not in ([], [_STATE_LINE]):
            msg = (
                "filed state line is not directly under the header: "
                f"{lines[claims[0]]!r}"
            )
            raise CorruptFiledStateError(msg)
        return lines[_STATE_LINE] if claims else None

    @staticmethod
    def _claims(lines: list[str]) -> list[int]:
        """Return the indexes of the lines that open with the marker."""
        return [i for i, line in enumerate(lines) if line.startswith(_PREFIX)]

    @classmethod
    def required(cls, body: str) -> Self:
        """Return the state of a body this checkout composed; raise if absent."""
        if (state := cls.read(body)) is None:
            msg = "composed round memory has no 'Filed state:' line"
            raise ValueError(msg)
        return state

    @staticmethod
    def shield(body: str) -> str:
        """Return *body* with no free-text line that could pass for the state.

        Review prose is free text; a line of it that opens with the marker
        would make the composed body read back as corrupt. A backslash in
        front keeps the text and takes the marker out of line-start position.
        """
        lines = body.splitlines(keepends=True)
        for i in range(_STATE_LINE + 1, len(lines)):
            if lines[i].strip().startswith(_PREFIX):
                lines[i] = "\\" + lines[i].lstrip()
        return "".join(lines)

    def line(self) -> str:
        """Return the line :meth:`read` reads back."""
        result = "yes" if self.has_result else "no"
        return (
            f"{_PREFIX} v1 result={result} review={self.review} "
            f"source={self.source} digest={self.digest}"
        )

    def replaces(
        self,
        stored: FiledState | None,  # None: a filing older than the state line
    ) -> bool:
        """Return whether filing this state should replace the whole *stored* one.

        A fuller filing replaces a thinner one, and the contract's decision
        replaces anything it does not already hold. Nothing replaces a review
        with no review, and a local reflection never replaces what the
        contract decided — so two checkouts never undo each other. A filing
        from before the line is replaced by anything above no result and no
        review.
        """
        if stored is None:
            return self._rank > _NOTHING
        if self._yields_to(stored):
            return False
        return self._rank > stored._rank or self._overrules(stored)

    def repairs(
        self,
        stored: FiledState | None,  # None: a filing older than the state line
    ) -> bool:
        """Return whether filing this state may rewrite an incomplete *stored* one.

        The pages that did land stay unless this filing is at least as full,
        so a repair never trades indexed prose for a thinner body.
        """
        if stored is None:
            return True
        return not self._yields_to(stored) and self._rank >= stored._rank

    def _yields_to(self, stored: FiledState) -> bool:
        """Return whether *stored* outranks this state on authority alone."""
        drops_review = self.review == "none" and stored.review != "none"
        return drops_review or (
            self.source == "reflection" and stored.source == "contract"
        )

    def _overrules(self, stored: FiledState) -> bool:
        """Return whether a filing no fuller than *stored* still carries news.

        The contract's decision overrules any filing that does not record that
        same decision from the contract. A local reflection overrules only an
        equally full local reflection that names a different decision.
        """
        if self.source == "contract":
            return (stored.source, stored.digest) != ("contract", self.digest)
        same_claim = (self.source, self._rank) == (stored.source, stored._rank)
        return same_claim and self.digest != stored.digest

    @property
    def _rank(self) -> tuple[bool, int]:
        return (self.has_result, _REVIEW_RANK[self.review])

    @staticmethod
    def _digest(author: str, recommendation: str) -> str:
        canonical = f"{author.strip()}\0{recommendation.strip()}".encode()
        return hashlib.sha256(canonical).hexdigest()[:_DIGEST_CHARS]
