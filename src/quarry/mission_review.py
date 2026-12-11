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

from quarry.scrub import ScrubConfig

if TYPE_CHECKING:
    from quarry.mission_decisions import RoundDecision
    from quarry.mission_records import MissionRound

type ReviewKind = Literal["none", "decision", "full"]
type ReviewSource = Literal["none", "unrecorded", "contract", "reflection"]


_REDACTED = ScrubConfig().hostname_placeholder
_PREFIX = "Filed state:"
_LINE = re.compile(
    rf"{_PREFIX} v1 result=(?P<result>yes|no) "
    r"review=(?P<review>none|decision|full) "
    r"source=(?P<source>none|unrecorded|contract|reflection) "
    r"digest=(?P<digest>[0-9a-f]{16})"
    r"(?: id=(?P<id>[0-9a-f]{16}|-))?"
)
_LEGACY = re.compile(
    r"Filed review: (?:none|(?P<kind>full reflection|decision) by [^,\n]+, [^\n]+)"
)
_LEGACY_REVIEWS: dict[str | None, ReviewKind] = {
    None: "none",
    "decision": "decision",
    "full reflection": "full",
}
_LEGACY_SOURCES: dict[ReviewKind, ReviewSource] = {
    "none": "unrecorded",
    "decision": "reflection",
    "full": "reflection",
}
_RESULT_LINE = "Worker verdict (self-assessed):"
_REVIEWS: dict[str, ReviewKind] = {
    "none": "none",
    "decision": "decision",
    "full": "full",
}
_SOURCES: dict[str, ReviewSource] = {
    "none": "none",
    "unrecorded": "unrecorded",
    "contract": "contract",
    "reflection": "reflection",
}
_REVIEW_RANK: dict[ReviewKind, int] = {"none": 0, "decision": 1, "full": 2}
# Keyed by whether the contract records decisions: which source a review, or the
# lack of one, files under.
_REFLECTED: dict[bool, ReviewSource] = {True: "contract", False: "reflection"}
_UNREVIEWED: dict[bool, ReviewSource] = {True: "none", False: "unrecorded"}
_DIGEST_CHARS = 16
_NO_ID = "-"  # no decision id is known: a local reflection, or an older filing
_STATE_LINE = 1  # the line index under the header


@final
@dataclass(frozen=True, slots=True)
class FiledState:
    """The state a round memory records: what it holds and on whose authority.

    ``source`` is ``contract`` when the review is backed by the contract's
    recorded decision, ``reflection`` when only a local reflection backs it
    (a contract older than recorded decisions), ``none`` when the contract
    records decisions and none for this round, and ``unrecorded`` when the
    contract predates recorded decisions and no review was filed. ``digest``
    identifies the decision's author and recommendation and ``decision_id``
    its id, each as a hash that carries neither; ``-`` means no id is known.
    """

    class CorruptError(ValueError):
        """A stored filing carries a state line that is misplaced or unreadable."""

        @property
        def line(self) -> str:
            """Return the offending state line, or ``""`` when none was kept."""
            return str(self.args[1]) if len(self.args) > 1 else ""

        def __str__(self) -> str:
            """Return the message alone, without the kept line."""
            return str(self.args[0])

    has_result: bool
    review: ReviewKind
    source: ReviewSource
    digest: str
    decision_id: str = _NO_ID

    @classmethod
    def of(cls, round_: MissionRound) -> Self:
        """Return the state *round_* files.

        A reflection the round still holds was admitted by its decision when
        one is recorded, so its author and recommendation are the decision's.
        """
        has_result = round_.result is not None
        recorded = round_.decisions.recorded
        decision = round_.decision
        ident = cls._identify(decision)
        if (reflection := round_.reflection) is not None:
            digest = cls._digest(reflection.author, reflection.recommendation)
            return cls(has_result, "full", _REFLECTED[recorded], digest, ident)
        if decision is not None:
            digest = cls._digest(decision.author, decision.recommendation)
            return cls(has_result, "decision", "contract", digest, ident)
        return cls(has_result, "none", _UNREVIEWED[recorded], cls._digest("", ""))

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
            return cls._legacy(first_page)
        if (match := _LINE.fullmatch(line)) is None:
            msg = f"unreadable filed state line: {line!r}"
            raise FiledState.CorruptError(msg, line)
        return cls(
            match["result"] == "yes",
            _REVIEWS[match["review"]],
            _SOURCES[match["source"]],
            match["digest"],
            match["id"] or _NO_ID,
        )

    @classmethod
    def _legacy(
        cls, first_page: str
    ) -> Self | None:  # None: neither line form: filed before any review line
        """Return the state a body filed with the earlier review line holds.

        That line named the review and its decision but not whether a worker
        result was filed, so the result comes from the verdict line. It had no
        contract source, so its review reads as a local reflection, and the
        digest is unknown. A body with a worker report and no review line holds
        that result and no review, so a write can never drop the report.
        """
        lines = [line.strip() for line in first_page.lstrip().splitlines()]
        has_result = cls._holds_result(lines)
        if (review := cls._legacy_review(lines)) is not None:
            return cls(has_result, review, _LEGACY_SOURCES[review], "")
        # No review line at all: only a stored worker report is worth keeping.
        return cls(has_result, "none", "unrecorded", "") if has_result else None

    @staticmethod
    def _legacy_review(
        lines: list[str],
    ) -> ReviewKind | None:  # None: no earlier-release review line
        """Return the review the first earlier-release line names."""
        kinds = [m["kind"] for line in lines if (m := _LEGACY.fullmatch(line))]
        return _LEGACY_REVIEWS[kinds[0]] if kinds else None

    @staticmethod
    def _holds_result(lines: list[str]) -> bool:
        """Return whether a stored body's verdict line says a result was filed."""
        return any(line.startswith(_RESULT_LINE) for line in lines)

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
            raise FiledState.CorruptError(msg)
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
            f"source={self.source} digest={self.digest} id={self.decision_id}"
        )

    @property
    def rank(self) -> tuple[bool, int]:
        """Return how full the filing is: a worker result first, then the review."""
        return (self.has_result, _REVIEW_RANK[self.review])

    @staticmethod
    def _digest(author: str, recommendation: str) -> str:
        canonical = f"{author.strip()}\0{recommendation.strip()}".encode()
        return hashlib.sha256(canonical).hexdigest()[:_DIGEST_CHARS]

    @staticmethod
    def _identify(decision: RoundDecision | None) -> str:
        """Return the fingerprint of *decision*'s id, or ``-`` when none is known."""
        ident = decision.decision_id.strip() if decision is not None else ""
        if not ident:
            return _NO_ID
        return hashlib.sha256(ident.encode()).hexdigest()[:_DIGEST_CHARS]

    def redacts_to(self, line: str) -> bool:
        """Return whether the daemon's hostname redaction turns this state into *line*.

        The daemon scrubs a body on the way in, so a hostname equal to a word
        of the state line (``review``, say) leaves the placeholder in its
        place. The stored line then no longer parses, yet it is this state's.
        The lines are compared token by token, never through a pattern built
        from the stored text: the same tokens in the same order, each equal or
        a whole key or value replaced by the placeholder, and at least one was.
        """
        stored, expected = line.split(), self.line().split()
        if len(stored) != len(expected) or _REDACTED not in line:
            return False
        return all(map(FiledState._token_fits, stored, expected))

    @staticmethod
    def _token_fits(stored: str, expected: str) -> bool:
        """Return whether *stored* is *expected* with whole words redacted."""
        if stored == expected:
            return True
        key, eq, value = stored.partition("=")
        want_key, _, want_value = expected.partition("=")
        if not eq:
            return stored == _REDACTED
        return key in {want_key, _REDACTED} and value in {want_value, _REDACTED}

    def same_decision(self, other: Self) -> bool:
        """Return whether both record one decision: same digest, no differing id."""
        ids = {self.decision_id, other.decision_id} - {_NO_ID}
        return self.digest == other.digest and len(ids) <= 1
