"""Fixtures that build a test's world: a daemon, a queue, a git repo, documents.

Registered through ``pytest_plugins`` in the rootdir ``conftest.py``, which runs
after ``tests.hermetic_env`` has redirected ``HOME``; none of these is autouse,
so moving them out of ``tests/conftest.py`` changes no test's environment.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from tests.git_sandbox import GitSandbox
from tests.inproc_daemon import InProcessDaemon
from tests.job_abort_world import WRITES, World

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from quarry.client import QuarryClient


@pytest.fixture(scope="session")
def asgi_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[QuarryClient]:
    """A hermetic in-process daemon: real handlers over ASGI, no socket, no ONNX.

    Session-scoped so the app and its (empty) tmp database build once. Yields a
    :class:`QuarryClient` wired to the real daemon app; a CLI/MCP test patches
    ``TargetResolver.connect`` to return this client and exercises the real
    ``CLI → client → daemon → LanceDB`` request path with NO live ``quarryd``
    running — the guarantee the "daemon-mandatory tests must be hermetic" rule
    demands (verifiable with the daemon STOPPED).
    """
    data_dir = tmp_path_factory.mktemp("asgi-daemon")
    daemon = InProcessDaemon(data_dir)
    with daemon.client() as client:
        yield client


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    """Yield a queue whose stores and spool writes the test holds, and releases."""
    with World(tmp_path) as w:
        WRITES.clear()
        yield w


@pytest.fixture
def forbid_asyncio_shield(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``asyncio.shield`` fail: a CPython 3.14.0 shield reports a late failure.

    A test that waits on a future a cancel must not stop uses this to prove the
    code under test does not shield it, on any interpreter.
    """

    def refused(_arg: object) -> object:
        msg = "asyncio.shield reports a late failure to the loop on CPython 3.14.0"
        raise AssertionError(msg)

    monkeypatch.setattr(asyncio, "shield", refused)


@pytest.fixture()
def git_sandbox(tmp_path: Path) -> GitSandbox:
    """Return a fresh :class:`GitSandbox` rooted at ``tmp_path``."""
    return GitSandbox(tmp_path)


@pytest.fixture(scope="session")
def pdf_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Generate 2-page PDF with embedded text via PyMuPDF."""
    import pymupdf

    tmp = tmp_path_factory.mktemp("fixtures")
    path = tmp / "test-document.pdf"

    doc = pymupdf.open()

    page1 = doc.new_page(width=612, height=792)
    page1.insert_text(
        (72, 72),
        (
            "Software Engineering Principles\n\n"
            "Software engineering applies systematic, disciplined approaches\n"
            "to the development, operation, and maintenance of software.\n"
            "Key practices include version control, automated testing,\n"
            "continuous integration, and code review."
        ),
        fontsize=12,
    )

    page2 = doc.new_page(width=612, height=792)
    page2.insert_text(
        (72, 72),
        (
            "Marine Biology Overview\n\n"
            "Marine biology studies organisms in the ocean and other\n"
            "saltwater environments. Coral reefs support approximately\n"
            "25 percent of all marine species despite covering less than\n"
            "one percent of the ocean floor."
        ),
        fontsize=12,
    )

    doc.save(str(path))
    doc.close()
    return path


@pytest.fixture(scope="session")
def docx_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Generate DOCX with heading styles via python-docx."""
    from docx import Document

    tmp = tmp_path_factory.mktemp("fixtures")
    path = tmp / "test-document.docx"

    doc = Document()
    doc.add_heading("Distributed Systems", level=1)
    doc.add_paragraph(
        "Distributed systems coordinate multiple computers to achieve"
        " a common goal. Key challenges include consensus, fault tolerance,"
        " and network partitioning. The CAP theorem states that a distributed"
        " system cannot simultaneously guarantee consistency, availability,"
        " and partition tolerance."
    )

    doc.add_heading("Operating Systems", level=1)
    doc.add_paragraph(
        "Operating systems manage hardware resources and provide services"
        " for application software. Process scheduling, memory management,"
        " and file systems are core responsibilities. Modern operating"
        " systems use virtual memory to give each process an isolated"
        " address space."
    )

    doc.save(str(path))
    return path


@pytest.fixture(scope="session")
def png_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Generate PNG with text via PIL."""
    from PIL import Image, ImageDraw

    tmp = tmp_path_factory.mktemp("fixtures")
    path = tmp / "test-image.png"

    img = Image.new("RGB", (400, 100), color="white")
    draw = ImageDraw.Draw(img)
    draw.text((10, 40), "Hello OCR", fill="black")
    img.save(str(path))
    return path
