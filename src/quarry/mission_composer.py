"""Compose the ``remember`` body that files one frozen mission round."""

from __future__ import annotations

from typing import TYPE_CHECKING, final

from quarry.api import RememberRequest
from quarry.memory_types import MemoryType
from quarry.mission_review import FiledState

if TYPE_CHECKING:
    from quarry.mission_records import MissionContract, MissionRound

_SUMMARY_SIGNAL_CHARS = 100


@final
class MissionMemoryComposer:
    """Turn one frozen round into the ``remember`` body that records it.

    Stateless: every method derives from the contract and the round, so the
    CLI and the MCP tool cannot produce different documents for one round.
    """

    __slots__ = ()

    @staticmethod
    def document_name(contract: MissionContract, round_: MissionRound) -> str:
        """Return ``mission-<repo>-<id>-r<n>`` — unique per round across machines."""
        return f"mission-{contract.repo_name}-{contract.mission_id}-r{round_.number}"

    @staticmethod
    def collection(contract: MissionContract) -> str:
        """Return ``memory-<worker>`` — where the round is filed and looked up.

        Named explicitly on both the write and the existence check so the two
        cannot disagree: a show has no handle routing, and an unscoped show
        would report a same-named document in any collection as "filed".
        """
        return f"memory-{contract.worker}"

    @staticmethod
    def header(contract: MissionContract, round_: MissionRound) -> str:
        """Return the first line — the identity key the existence check compares."""
        return (
            f"# Mission {contract.mission_id} — round {round_.number} "
            f"(repo {contract.repo_name}, worker {contract.worker}, "
            f"evaluator {contract.evaluator}, created {contract.created_at})"
        )

    @classmethod
    def compose(
        cls, contract: MissionContract, round_: MissionRound
    ) -> RememberRequest:
        """Return the create-if-absent request, addressed to the worker's memory.

        ``overwrite`` is off: the daemon refuses to replace a document that is
        already stored under the name, so the composed request can never
        clobber another checkout's round. The ``--force`` re-file is the
        sync's decision (:meth:`MissionMemorySync._sync_round`), not the
        composer's — the composer produces one document per round.
        """
        return RememberRequest(
            name=cls.document_name(contract, round_),
            content=cls.document(contract, round_),
            collection=cls.collection(contract),
            format_hint="markdown",
            overwrite=False,
            agent_handle=contract.worker,
            memory_type=MemoryType.OBSERVATION.value,
            summary=cls.summary(contract, round_),
        )

    @classmethod
    def summary(cls, contract: MissionContract, round_: MissionRound) -> str:
        """Return ``<id> r<n> (<repo>): worker <verdict>/<recommendation> — <signal>``.

        The signal is the reflection's first, cut to 100 characters.
        """
        verdict = round_.result.verdict if round_.result else "none"
        recommendation = cls._recommendation(contract, round_)
        line = (
            f"{contract.mission_id} r{round_.number} ({contract.repo_name}): "
            f"worker {verdict}/{recommendation}"
        )
        if round_.reflection and round_.reflection.signals:
            line += f" — {round_.reflection.signals[0][:_SUMMARY_SIGNAL_CHARS]}"
        return line

    @classmethod
    def document(cls, contract: MissionContract, round_: MissionRound) -> str:
        """Render the markdown body (Appendix B of the design)."""
        result = round_.result
        verdict = (
            f"Worker verdict (self-assessed): {result.verdict}, "
            f"confidence {result.confidence:.2f}"
            if result
            else "Worker verdict: none — no result submitted"
        )
        review, *detail = cls._review(contract, round_)
        # The state line sits directly under the header, before any free text,
        # so no heading in the prose can push it off the first page.
        state = FiledState.of(round_).line()
        sections = [cls.header(contract, round_), state, "", verdict, review]
        sections.extend(detail)
        if result:
            if result.open_questions:
                sections.extend(("", "## Open questions (worker)"))
                sections.extend(f"- {q}" for q in result.open_questions)
            sections.extend(("", "## Worker report", result.prose))
        return FiledState.shield("\n".join(sections) + "\n")

    @staticmethod
    def _review(contract: MissionContract, round_: MissionRound) -> list[str]:
        """Render the evaluator's side of the round.

        Three absences read differently. A recorded decision without the full
        reflection means the reflection exists in another checkout, so only
        its public recommendation is filed. No decision under a contract that
        records them means the evaluator never reflected. A contract without
        the authority (older ethos) cannot tell, so it keeps the closing note.
        """
        if (reflection := round_.reflection) is not None:
            return [
                (
                    f"Evaluator reflection: {reflection.recommendation} "
                    f"(converging: {str(reflection.converging).lower()}), "
                    f"authored by {reflection.author}"
                ),
                "",
                "## Reflection signals",
                *(f"- {signal}" for signal in reflection.signals),
                "",
                "## Recommendation",
                f"{reflection.recommendation} — {reflection.reason}",
            ]
        closing = f"mission {contract.status} at round {round_.number}"
        if (decision := round_.decision) is not None:
            return [
                (
                    f"Evaluator reflection: {decision.recommendation}, authored by "
                    f"{decision.author} — submitted; the full reflection is not "
                    "available in this checkout"
                )
            ]
        if round_.decisions.recorded:
            return [f"Evaluator reflection: never submitted — {closing}"]
        return [f"Evaluator reflection: none — {closing}"]

    @staticmethod
    def _recommendation(contract: MissionContract, round_: MissionRound) -> str:
        if round_.reflection:
            return round_.reflection.recommendation
        if round_.decision:
            return round_.decision.recommendation
        return contract.status
