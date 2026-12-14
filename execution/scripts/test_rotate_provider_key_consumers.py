"""The OPENAI_API_KEY restart list names every daemon whose code reads the key.

`rotate_provider_key.ENV_VAR_CONSUMERS` is a hand-kept list the operator
follows to restart daemons after a rotation. A daemon missing from it keeps
the old key until something else restarts it. This test derives the daemon set
from the source tree instead of copying it: a daemon is a directory under
execution/daemons/, its launchd labels are its shipped plist files plus the
label its install.sh renders, and it reads the key when any of its non-test
Python files names OPENAI_API_KEY.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rotate_provider_key as rpk  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DAEMONS_DIR = REPO_ROOT / "execution" / "daemons"
ENV_VAR = "OPENAI_API_KEY"

_PLIST_SUFFIXES = (".plist.tmpl", ".plist.template", ".plist")
_INSTALL_LABEL = re.compile(r'install_rendered_plist\s+"[^"]+"\s+"([^"]+)"')


def _is_test_support(path: Path) -> bool:
    name = path.name
    return name.startswith(("test_", "fake_")) or name == "conftest.py"


def daemon_reads_var(daemon_dir: Path, env_var: str) -> bool:
    for path in daemon_dir.rglob("*.py"):
        if _is_test_support(path):
            continue
        if env_var in path.read_text(encoding="utf-8", errors="replace"):
            return True
    return False


def launchd_labels(daemon_dir: Path) -> set[str]:
    labels: set[str] = set()
    for path in daemon_dir.iterdir():
        for suffix in _PLIST_SUFFIXES:
            if path.name.endswith(suffix):
                labels.add(path.name[: -len(suffix)])
                break
    install = daemon_dir / "install.sh"
    if install.is_file():
        labels.update(_INSTALL_LABEL.findall(install.read_text(encoding="utf-8")))
    return labels


def daemons_reading(env_var: str) -> dict[str, set[str]]:
    return {
        d.name: launchd_labels(d)
        for d in sorted(DAEMONS_DIR.iterdir())
        if d.is_dir() and daemon_reads_var(d, env_var)
    }


def listed_labels(env_var: str) -> set[str]:
    return {entry.split()[0] for entry in rpk.ENV_VAR_CONSUMERS.get(env_var, [])}


def test_derivation_finds_known_readers_and_skips_non_readers():
    # Prove the instrument before trusting an empty diff: Monedula and Apis
    # name the key in production code; Cotinga does not.
    readers = daemons_reading(ENV_VAR)
    assert "com.markmhendrickson.monedula" in readers.get("monedula", set())
    assert "com.ateles.apis" in readers.get("apis", set())
    assert "cotinga" not in readers


def test_every_daemon_reading_openai_key_is_in_the_restart_list():
    readers = daemons_reading(ENV_VAR)
    listed = listed_labels(ENV_VAR)
    unlabelled = sorted(name for name, labels in readers.items() if not labels)
    assert not unlabelled, (
        f"daemons read {ENV_VAR} but ship no launchd label this test can find: "
        f"{unlabelled}"
    )
    missing = sorted(
        label for labels in readers.values() for label in labels if label not in listed
    )
    assert not missing, (
        f"ENV_VAR_CONSUMERS[{ENV_VAR!r}] omits daemons whose code reads it: {missing}"
    )


def test_restart_list_keeps_the_hosted_neotoma_app():
    entries = rpk.ENV_VAR_CONSUMERS[ENV_VAR]
    assert any("Fly app" in entry and "neotoma" in entry for entry in entries)
