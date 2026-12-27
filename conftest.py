"""Repo-root pytest configuration: keep ambient credentials out of every test.

A test process inherits the environment of whatever started it, and in this
repository that is often a session or daemon that carries live credentials.
Pytest prints local variables and ``assert`` operands on failure, so a failing
assertion that mentions ``os.environ`` (or anything holding a copy of it) can
write every one of those values into a transcript or log. Keeping only the
environment names the code base actually needs makes that impossible by
construction, rather than by each test remembering not to compare the whole
environment.

Two layers, both applied here:

* ``pytest_configure`` drops every name that is not on the shared allowlist
  for the whole process, so collection-time imports, session fixtures and
  child processes cannot read them either.
* An autouse fixture drops any such name present when a test starts
  (restored afterwards by ``monkeypatch``), covering a variable that a
  collection-time import or an earlier test left behind.

A test that needs another variable sets its own value (``monkeypatch.setenv``)
after the fixture has run; that value belongs to the test and is not touched.
There is deliberately no switch that restores the ambient values: a test that
needs a real credential is an integration run and belongs outside the
unit-test lanes.

Which names may pass is declared once, in ``lib/environment_allowlist.py``,
shared with the launchd plist renderer; credential-named names
(``lib/credential_env_names.py``) never pass even when declared.
"""

from __future__ import annotations

import atexit
import importlib.util
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from lib.credential_env_names import is_credential_env_name  # noqa: E402
from lib.environment_allowlist import plan_env_scrub  # noqa: E402


@pytest.fixture(autouse=True)
def _lens_driver_zero_prior_rounds(request, monkeypatch):
    """Lens-driver callers start with a complete, empty receipt count."""
    if request.node.path.name not in {
        "test_fly_lens_review.py", "test_fly_lens_review_prompt.py",
        "test_fly_pause.py", "test_fly_role_block.py",
    }:
        return
    scripts = str(Path(_REPO_ROOT) / "execution" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import fly_lens_review  # noqa: PLC0415

    monkeypatch.setattr(
        fly_lens_review, "read_dispatched_heads",
        lambda repo, numbers: {number: set() for number in numbers},
    )


def credential_env_names(environ) -> list[str]:
    """The credential-named keys currently in *environ* (names only, never values)."""
    return sorted(name for name in list(environ) if is_credential_env_name(name))


def scrub_credential_env(environ) -> list[str]:
    """Scrub *environ* in place; return the names removed.

    Only names on the shared allowlist (``lib/environment_allowlist.py``)
    that are not credential-named stay; everything else is removed. Git
    configuration, proxy settings and any other carrier not declared there
    are removed without having to be recognised.
    """
    remove, updates = plan_env_scrub(environ)
    for name in remove:
        environ.pop(name, None)
    environ.update(updates)
    return remove


def _fly_pause_module():
    """The daemon's ``fly_pause`` module (``execution/scripts`` has a command of
    the same name, so it is loaded by path unless already imported), or None."""
    path = Path(_REPO_ROOT) / "execution" / "daemons" / "apis" / "fly_pause.py"
    if not path.is_file():
        return None
    module = sys.modules.get("fly_pause")
    if module is not None and Path(module.__file__).resolve() == path.resolve():
        return module
    spec = importlib.util.spec_from_file_location("fly_pause", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["fly_pause"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _isolate_fly_halt_records(monkeypatch, tmp_path_factory):
    """Never read or write the account's real Fly pause or role-block record.

    Each is one fixed path that is never taken from the environment, so a test
    replaces it in-process. Here, at the root, so every suite that can reach a
    launch is covered, not only the daemon's own.
    """
    fly_pause = _fly_pause_module()
    if fly_pause is None:
        return
    base = tmp_path_factory.getbasetemp() / "fly-halt" / uuid.uuid4().hex
    base.mkdir(parents=True)
    monkeypatch.setattr(fly_pause, "PAUSE_FILE", base / "fly-runner-pause.json")
    monkeypatch.setattr(fly_pause, "ROLE_BLOCK_FILE", base / "fly-runner-role-block.json")


def pytest_configure(config):  # noqa: ARG001 — pytest hook signature
    scrub_credential_env(os.environ)
    # Daemons build a module-level Notifier at import, during collection and
    # before any fixture runs; Notifier reads its queue path when constructed.
    # Set the session-wide private paths here so those instances (and child
    # processes) never resolve to the live queue in the system temp dir. Set
    # after the scrub, which would otherwise be free to drop them.
    state = tempfile.mkdtemp(prefix="ateles-test-notify-")
    atexit.register(shutil.rmtree, state, ignore_errors=True)
    os.environ["ATELES_DIGEST_QUEUE_PATH"] = str(Path(state) / "digest.json")
    os.environ["ATELES_DEDUPE_JOURNAL_PATH"] = str(Path(state) / "dedupe.json")
    # The Neotoma alert sink (lib/notify/neotoma_sink.py) records to a local
    # directory in its default shadow mode; keep that out of the live one.
    os.environ["ATELES_NOTIFY_SINK_DIR"] = str(Path(state) / "notify-sink")
    # The session-side agent_policy read is cached across processes for a
    # short window (lib/daemon_runtime/policy_fetch_cache.py). Tests start
    # fake Neotoma servers whose rows change between calls, so caching is
    # off for the whole run (and the processes it starts); the cache's own
    # tests turn it on against a private directory.
    os.environ["ATELES_POLICY_CACHE_TTL_S"] = "0"


@pytest.fixture(autouse=True)
def _scrub_credential_environment(monkeypatch):
    """Start every test with only allowlisted names in ``os.environ``."""
    remove, updates = plan_env_scrub(os.environ)
    for name in remove:
        monkeypatch.delenv(name, raising=False)
    for name, value in updates.items():
        monkeypatch.setenv(name, value)


@pytest.fixture(autouse=True)
def _isolate_notifier_state(monkeypatch, tmp_path_factory):
    """Point every Notifier at a private held queue and dedupe journal.

    Both default to files in the system temp dir that every daemon on the host
    shares. A test that sends a held notice (or drains one) without repointing
    them writes fake notices into, or delivers real notices out of, the live
    queue. A test that sets its own paths afterwards is unaffected.
    """
    root = tmp_path_factory.mktemp("notify-state")
    monkeypatch.setenv("ATELES_DIGEST_QUEUE_PATH", str(root / "digest.json"))
    monkeypatch.setenv("ATELES_DEDUPE_JOURNAL_PATH", str(root / "dedupe.json"))
    monkeypatch.setenv("ATELES_NOTIFY_SINK_DIR", str(root / "notify-sink"))
    from lib.notify import neotoma_sink  # noqa: PLC0415

    neotoma_sink._reset_for_tests()


@pytest.fixture(autouse=True)
def _disable_policy_fetch_cache(monkeypatch, tmp_path_factory, _scrub_credential_environment):
    """Keep the cross-process agent_policy cache off, and pointed at a private
    directory, for every test. Fake Neotoma servers change their rows between
    calls in one test, which a shared cache would hide; a cache test turns it
    on itself."""
    monkeypatch.setenv("ATELES_POLICY_CACHE_TTL_S", "0")
    monkeypatch.setenv(
        "ATELES_POLICY_CACHE_DIR", str(tmp_path_factory.mktemp("policy-cache") / "c")
    )
