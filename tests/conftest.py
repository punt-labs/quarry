from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Callable, Generator
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console

from quarry._stdlib import load_hook_config
from quarry.config import Settings
from quarry.db import Database
from quarry.db.storage import get_db
from quarry.db_pointer import SELECTION
from quarry.ingestion.backends import clear_caches
from quarry.scratch_paths import ScratchGuard
from quarry.types import LanceDB
from tests.fakes import FakeEmbeddingBackend, FakeResolver
from tests.hermetic_env import ENV, ProductionTreeGuard
from tests.inert_git import plant_repository

FIXTURES_DIR = Path(__file__).parent / "fixtures"

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _pytest_tmp_base() -> Path:
    """Return a temp base for ``tmp_path`` that the watcher/indexer never refuses.

    Tests build simulated project roots via ``tmp_path``.  The workspace exports
    ``TMPDIR=$PWD/.tmp``, so pytest would place those roots under the repo's own
    ``.tmp`` scratch — which the guard now refuses (DES-045).  ``<repo>/.pytest-
    work`` sidesteps that in CI.  A dev worktree can itself live under a parent
    repo's ``.tmp`` (this one is ``<quarry>/.tmp/watch-wt``); the guard then also
    refuses ``<repo>/.pytest-work``, so fall back to a home-cache base that no
    repo's scratch encloses.  Either way the base is a directory the guard
    permits, so a test's project root stays indexable.
    """
    candidate = _REPO_ROOT / ".pytest-work"
    if ScratchGuard().refuses_root(candidate):
        return Path.home() / ".cache" / "quarry-pytest"
    return candidate


@pytest.fixture()
def unpinned_root() -> Generator[Path]:
    """Yield a repository root with no ethos sidecar in ANY ancestor directory.

    ``tmp_path`` lives under this repo's ``.pytest-work``, so an ancestor walk
    from it reaches the repo's own ``.punt-labs/ethos.yaml`` and vendored
    identities — a test asserting "no ethos here" would read the leader's pin.
    The redirected session HOME has no ``.punt-labs`` above it, so trees that
    must resolve as unpinned are built beneath it and removed afterwards. The
    root carries a ``.git`` marker: :class:`~quarry.ethos_tree.EthosTree`
    bounds its vendored-tree search at the enclosing repository, and the
    operator's real home (an ancestor of the redirected one) holds the global
    tree the search must not reach.
    """
    root = Path(tempfile.mkdtemp(prefix="unpinned-", dir=Path.home()))
    plant_repository(root)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def pytest_configure(config: pytest.Config) -> None:
    """Point pytest's temp base at a guard-permitted directory (DES-045).

    Overriding ``tempfile.tempdir`` (not ``--basetemp``) preserves pytest's
    ``pytest-of-<user>/pytest-<n>`` rotation and its concurrency safety.

    The base is also stamped as a repository boundary (a real ``git init``; an
    empty ``.git`` is not a repository, :class:`~quarry.git_marker.GitMarker`):
    :class:`~quarry.ethos_tree.EthosTree` bounds its vendored-tree search at
    the enclosing git root, and without the stamp an ancestor walk from any
    ``tmp_path`` project reaches THIS repository's committed
    ``.punt-labs/ethos/identities`` — the enable tests then refresh the real
    vendored ext files as a side effect of running.
    """
    del config
    base = _pytest_tmp_base()
    base.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(base)], check=True)
    # Everything under the stamp is ignored, so a project that holds no checkout
    # of its own still finds its capture paths covered by the enclosing rules.
    (base / ".git" / "info" / "exclude").write_text("*\n")
    tempfile.tempdir = str(base)


# Environment variables that .envrc / shell may set and that pydantic-settings
# would otherwise silently inject into Settings instances created in tests.
_QUARRY_ENV_VARS = (
    "EMBEDDING_DIMENSION",
    "EMBEDDING_MODEL",
    "LANCEDB_PATH",
    "LOG_PATH",
    "QUARRY_API_KEY",
    "QUARRY_PROVIDER",
    "REGISTRY_PATH",
)
# QUARRY_ROOT is deliberately absent: ``tests.hermetic_env`` points it at the
# session home, and stripping it would send every Settings() back to the real
# ``~/.punt-labs/quarry/data`` -- away from isolation, not toward it.


@pytest.fixture(autouse=True)
def _no_remote_config() -> Generator[None]:
    """Prevent tests from reading the real mcp-proxy config on disk.

    ``TargetResolver.resolve`` reads ``read_proxy_config`` for the stored-remote
    tier; returning ``{}`` keeps resolution on the loopback default unless a test
    patches the resolver itself.
    """
    with patch("quarry.client.resolver.read_proxy_config", return_value={}):
        yield


@pytest.fixture(autouse=True)
def _isolate_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip related to Quarry env vars so tests get deterministic Settings defaults.

    Without this, .envrc exports leak into every Settings() call, causing
    spurious failures when the test assumes the code-level default.
    """
    for var in _QUARRY_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def real_embedding_factory() -> None:
    """Request this to keep the real embedding factory in place.

    For the factory's own unit tests, which assert on what
    ``get_embedding_backend`` builds and supply their own ONNX-session mocks.
    Distinct from ``@pytest.mark.embedding``: this opts out of the fake but
    stays in the default run and still may not load a real model.
    """
    return


@pytest.fixture(autouse=True)
def _fake_embedding_backend(request: pytest.FixtureRequest) -> Generator[None]:
    """Install the shared fake at the embedding factory, unless opted out.

    Three symbols are replaced, not two, and the third is the one that does the
    work.  Both ``quarry.ingestion.streaming`` and ``quarry.http_resources``
    bind their factory with ``from quarry.ingestion.backends import ...`` at
    module scope, so patching the factory module alone leaves those bound names
    on the real implementation.  ``OnnxEmbeddingBackend`` is imported inside
    ``new_embedding_backend`` and therefore resolves per call, which makes it
    the one point every route -- cached, fresh, current, or added tomorrow --
    passes through.

    A test carrying ``@pytest.mark.embedding`` gets the real factory. The cache
    is cleared on both edges so a real backend built by such a test cannot be
    handed to the next one.
    """
    keeps_real_factory = (
        request.node.get_closest_marker("embedding") is not None
        or "real_embedding_factory" in request.fixturenames
    )
    if keeps_real_factory:
        clear_caches()
        yield
        clear_caches()
        return

    clear_caches()
    with (
        patch(
            "quarry.ingestion.backends.get_embedding_backend",
            FakeEmbeddingBackend.for_settings,
        ),
        patch("quarry.ingestion.backends.new_embedding_backend", FakeEmbeddingBackend),
        patch("quarry.embeddings.OnnxEmbeddingBackend", FakeEmbeddingBackend),
    ):
        yield
    clear_caches()


@pytest.fixture(autouse=True)
def _forbid_real_model_load(request: pytest.FixtureRequest) -> Generator[None]:
    """Fail loudly on an unmarked test that reaches a real ONNX session.

    The fake prevents the load; this proves the prevention holds. Without it a
    refactor that moves the factory turns "410 MB was loaded" back into a silent
    cost that leaves the test passing.
    """
    if request.node.get_closest_marker("embedding") is not None:
        yield
        return

    def _refuse(*args: object, **kwargs: object) -> object:
        del args, kwargs
        msg = (
            f"{request.node.nodeid} loaded a real ONNX model. Mark it with "
            "@pytest.mark.embedding if that is intended (it costs 410 MB and "
            "is deselected by default), or route it through the fake backend."
        )
        raise AssertionError(msg)

    with patch("onnxruntime.InferenceSession", _refuse):
        yield


@pytest.fixture(autouse=True)
def _fake_dns(request: pytest.FixtureRequest) -> Generator[None]:
    """Resolve hostnames from a fake, so the suite makes no DNS query.

    quarry's fetch gate resolves every candidate URL before allowing a fetch,
    which made a real outbound lookup per check: the suite failed whenever DNS
    blipped, and a suite that fails when the network moves is not hermetic
    however carefully its filesystem is isolated.

    The SSRF policy itself is untouched and still fully tested — only the socket
    call goes. A test asserting on the policy's rejections patches this same
    seam with the address it wants classified, and that patch nests inside this
    one and wins.

    ``@pytest.mark.network`` opts a test back out to the real resolver.
    """
    if request.node.get_closest_marker("network") is not None:
        yield
        return
    with patch("quarry.url_safety.socket_module.getaddrinfo", FakeResolver()):
        yield


@pytest.fixture(autouse=True)
def _reset_database_selection() -> Generator[None]:
    """Leave no database selection behind for the next test.

    ``SELECTION`` stands for a process-global choice, and its persisted half is
    a real file under the session home. Without this, a test that selects a
    database silently changes what its successors resolve to.

    The session pointer is resolved at *setup*, before the test can relocate the
    root. A path resolved only at teardown depends on whether ``monkeypatch``
    has already restored ``QUARRY_ROOT``, which pytest does not order against
    this fixture — so it could look under the wrong root and leave the real
    pointer in place. Both paths are removed, since a test may have written
    under either.
    """
    session_pointer = SELECTION.path
    yield
    SELECTION.override("")
    for pointer in {session_pointer, SELECTION.path}:
        pointer.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _guard_production_tree() -> Generator[None]:
    """Fail the test that writes to the operator's real quarry tree.

    Runs unconditionally, including in CI where ``HOME`` differs but the same
    path must stay untouched.  One stat per test, down from three: the other two
    watched files are written constantly by the daemon and its clients, so they
    reported those processes rather than breaches (see ``ProductionTreeGuard``).
    """
    guard = ProductionTreeGuard(ENV.real_tree)
    yield
    if breaches := guard.changed():
        pytest.fail("wrote to the production quarry tree:\n" + "\n".join(breaches))


@pytest.fixture(autouse=True)
def _force_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force quarry's rich consoles to emit plain, ANSI-free CLI output.

    ``CliRunner`` captures output through a pipe, so rich would normally
    disable color on its own. But each ``Console(stderr=True)`` in
    ``src/quarry`` is built with ``force_terminal=None`` and holds a live
    ``os.environ`` reference: rich re-reads ``FORCE_COLOR`` at *render* time,
    not at construction. So a color-forcing ambient env makes these consoles
    emit ANSI escapes into the captured output at print time, breaking the
    plain substring assertions. Deleting the env var at runtime does not help
    — rich re-reads it on the next render. Replacing each console with one
    pinned to ``force_terminal=False, no_color=True`` defeats that render-time
    re-read, making the gate color-deterministic regardless of the shell.

    Every ``rich.console.Console`` holds a live reference to ``os.environ`` and
    reads ``NO_COLOR`` at *render* time, so setting it here makes every console
    (including the one ``CliPlumbing`` injected into each command group) emit
    plain output — no per-object patching needed.  Typer is not patched: every
    ``typer.Typer`` app sets ``rich_markup_mode=None``, so it renders through
    click's plain formatter, never ``rich_utils``.
    """
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setattr(
        "quarry.__main__.err_console",
        Console(stderr=True, no_color=True, force_terminal=False),
    )


@pytest.fixture(scope="session")
def embedding_model_name() -> str:
    return "Snowflake/snowflake-arctic-embed-m-v1.5"


@pytest.fixture(scope="session")
def _warm_embedding_model(embedding_model_name: str) -> None:
    """Load ONNX embedding model once per session."""
    from quarry.ingestion.backends import get_embedding_backend

    settings = Settings(embedding_model=embedding_model_name)
    get_embedding_backend(settings).embed_texts(["warm up"])


@pytest.fixture()
def integration_settings(
    embedding_model_name: str, _warm_embedding_model: None
) -> Settings:
    """Settings with real embedding model."""
    return Settings(embedding_model=embedding_model_name)


@pytest.fixture()
def lance_db(tmp_path: Path) -> LanceDB:
    return get_db(tmp_path / "db")


@pytest.fixture()
def database(lance_db: LanceDB) -> Database:
    """Database facade wrapping the test ``lance_db`` connection."""
    return Database(lance_db)


@pytest.fixture
def confined_config_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> list[str]:
    """Fail a test that renders a session note from a directory outside the sandbox.

    The note reads real project configs; a fixed path such as ``/p`` would read
    whatever a host keeps there.  Returns the directories read.
    """
    sandbox = tmp_path_factory.getbasetemp().resolve()
    real = load_hook_config
    seen: list[str] = []

    def guarded(directory: str) -> object:
        seen.append(directory)
        inside = Path(directory).resolve().is_relative_to(sandbox)
        assert inside, f"config read outside the test sandbox: {directory}"
        return real(directory)

    monkeypatch.setattr("quarry.session_marker_policy.load_hook_config", guarded)
    return seen


@pytest.fixture
def p(tmp_path: Path) -> str:
    """Return a project root under the test sandbox, never a fixed path."""
    return str(tmp_path / "p")


@pytest.fixture
def opt_out() -> Callable[[Path], str]:
    """Return a function that writes ``session_sync: false`` under a directory.

    The function returns the directory as a string, the form markers take.
    """

    def write(directory: Path) -> str:
        config = directory / ".punt-labs/quarry/config.md"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("---\nauto_capture:\n  session_sync: false\n---\n")
        return str(directory)

    return write
