"""Static packaging contract for the P5 core/optional/full/dev manifests (#99).

These tests only parse files: the core, optional, full and dev requirement
lists, the freeze snapshot and the install scripts.  They never install a
package, resolve the network or import an optional dependency, so the default
suite stays offline and has no side effects.

The contracts fixed here are the ones the spec calls out explicitly:

* ``requirements.txt`` is core only; each of the seven optional groups has a
  file; ``requirements-full.txt`` is the deduplicated union of core + optional;
  ``requirements-dev.txt`` carries the test tooling.
* every direct dependency has a compatible version range (exact pins count);
  ``edge-tts`` keeps its exact lock; ``pywin32`` is Windows-only.
* ``lxml`` is only ever transitive, never a direct line.
* the installed shape is reproducible through ``requirements-lock.txt``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent
OPTIONAL_DIR = ROOT / "requirements-optional"

GROUP_IDS = ("voice", "camera", "reading", "music", "finance", "mcp", "google")

CORE_PACKAGES = {
    "fastapi",
    "uvicorn",
    "httpx",
    "aiosqlite",
    "pillow",
    "pydantic",
    "python-multipart",
    "websockets",
    "cryptography",
    "psutil",
    "pywin32",
}

OPTIONAL_PACKAGES = {
    "voice": {"sounddevice", "webrtcvad-wheels", "numpy", "edge-tts"},
    "camera": {"opencv-python", "numpy"},
    "reading": {"ebooklib", "beautifulsoup4", "python-docx"},
    "music": {"pyncm"},
    "finance": {"akshare", "chinese-calendar"},
    "mcp": {"mcp"},
    "google": {"google-auth"},
}

CORE_FILE = ROOT / "requirements.txt"
FULL_FILE = ROOT / "requirements-full.txt"
DEV_FILE = ROOT / "requirements-dev.txt"
LINT_FILE = ROOT / "requirements-lint.txt"
LOCK_FILE = ROOT / "requirements-lock.txt"


def _requirements(path: Path) -> list[Requirement]:
    """Parse a PEP 508 requirement list, ignoring comments and blank lines."""
    requirements: list[Requirement] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        requirements.append(Requirement(line))
    return requirements


def _by_name(path: Path) -> dict[str, Requirement]:
    result: dict[str, Requirement] = {}
    for requirement in _requirements(path):
        name = canonicalize_name(requirement.name)
        assert name not in result, f"{path.name} lists {name} twice"
        result[name] = requirement
    return result


def _signature(requirement: Requirement) -> tuple:
    """Version/extras/marker identity, insensitive to file ordering."""
    return (
        canonicalize_name(requirement.name),
        tuple(sorted(str(specifier) for specifier in requirement.specifier)),
        tuple(sorted(requirement.extras)),
        str(requirement.marker) if requirement.marker else "",
    )


def _all_direct_files() -> dict[str, Path]:
    files = {
        "core": CORE_FILE,
        "full": FULL_FILE,
        "dev": DEV_FILE,
        "lint": LINT_FILE,
    }
    for group_id in GROUP_IDS:
        files[group_id] = OPTIONAL_DIR / f"{group_id}.txt"
    return files


# ---------------------------------------------------------------------------
# Core / optional / full / dev composition
# ---------------------------------------------------------------------------

def test_core_manifest_contains_only_core_packages():
    assert _by_name(CORE_FILE).keys() == CORE_PACKAGES


def test_every_optional_group_has_a_file_with_its_packages():
    present = {
        path.stem for path in OPTIONAL_DIR.glob("*.txt")
    } if OPTIONAL_DIR.is_dir() else set()
    assert present == set(GROUP_IDS)

    for group_id in GROUP_IDS:
        path = OPTIONAL_DIR / f"{group_id}.txt"
        assert path.is_file(), f"missing {path.relative_to(REPO_ROOT)}"
        assert _by_name(path).keys() == OPTIONAL_PACKAGES[group_id], group_id


def test_dependency_group_table_points_at_existing_files():
    """The #93 table is the single source of truth for group paths."""
    import dependency_groups

    for group in dependency_groups.DEPENDENCY_GROUPS:
        path = ROOT / group.requirement_file
        assert path.is_file(), f"{group.group_id}: missing {group.requirement_file}"


def test_full_manifest_is_core_union_optional_deduplicated():
    union = {_signature(requirement) for requirement in _requirements(CORE_FILE)}
    for group_id in GROUP_IDS:
        union.update(
            _signature(requirement)
            for requirement in _requirements(OPTIONAL_DIR / f"{group_id}.txt")
        )

    full_requirements = _requirements(FULL_FILE)
    full_signatures = [_signature(requirement) for requirement in full_requirements]

    # The union is deduplicated, so numpy (voice + camera) appears once.
    assert len(full_signatures) == len(set(full_signatures))
    assert set(full_signatures) == union


def test_dev_manifest_carries_test_tooling():
    names = _by_name(DEV_FILE).keys()
    assert {"pytest", "pytest-timeout", "packaging"} <= names


def test_lint_manifest_carries_static_analysis_tooling():
    names = _by_name(LINT_FILE).keys()
    assert {"ruff", "pyright"} <= names
    assert "pytest" not in names


# ---------------------------------------------------------------------------
# Duplicates
# ---------------------------------------------------------------------------

def test_no_duplicates_across_direct_group_lists_except_shared_numpy():
    """Core/optional/dev may only share numpy (voice + camera), identically."""
    owners: dict[str, list[tuple[str, Requirement]]] = {}
    sources = {"core": CORE_FILE, "dev": DEV_FILE}
    sources.update(
        {group_id: OPTIONAL_DIR / f"{group_id}.txt" for group_id in GROUP_IDS}
    )

    for label, path in sources.items():
        for requirement in _requirements(path):
            name = canonicalize_name(requirement.name)
            owners.setdefault(name, []).append((label, requirement))

    for name, entries in owners.items():
        if len(entries) == 1:
            continue
        assert name == "numpy", f"{name} is declared by {[label for label, _ in entries]}"
        assert {label for label, _ in entries} == {"voice", "camera"}
        assert len({_signature(requirement) for _, requirement in entries}) == 1


# ---------------------------------------------------------------------------
# Version bounds and platform markers
# ---------------------------------------------------------------------------

def _operators(requirement: Requirement) -> set[str]:
    return {specifier.operator for specifier in requirement.specifier}


def test_every_direct_dependency_has_a_lower_and_upper_bound():
    offenders = []
    for label, path in _all_direct_files().items():
        for requirement in _requirements(path):
            operators = _operators(requirement)
            has_lower = bool(operators & {">=", "=="})
            has_upper = bool(operators & {"<", "=="})
            if not (has_lower and has_upper):
                offenders.append(f"{label}: {requirement}")
    assert not offenders, "Direct dependencies need a bounded range:\n" + "\n".join(offenders)


def test_edge_tts_keeps_its_exact_pin():
    requirement = _by_name(OPTIONAL_DIR / "voice.txt")["edge-tts"]
    assert str(requirement.specifier) == "==7.4.2"


def test_existing_ranges_are_preserved_with_upper_bounds():
    reading = _by_name(OPTIONAL_DIR / "reading.txt")
    google = _by_name(OPTIONAL_DIR / "google.txt")

    assert str(reading["python-docx"].specifier) == "<2,>=1.2.0"
    assert google["google-auth"].extras == {"requests"}
    assert str(google["google-auth"].specifier) == "<3,>=2.30"


def test_pywin32_is_windows_only():
    requirement = _by_name(CORE_FILE)["pywin32"]
    assert requirement.marker is not None
    assert requirement.marker.evaluate({"sys_platform": "win32"})
    assert not requirement.marker.evaluate({"sys_platform": "linux"})

    # The union manifest keeps the same marker, so non-Windows installs skip it.
    assert _by_name(FULL_FILE)["pywin32"].marker == requirement.marker


# ---------------------------------------------------------------------------
# lxml stays transitive only
# ---------------------------------------------------------------------------

def test_lxml_is_never_a_direct_requirement():
    offenders = [
        label
        for label, path in _all_direct_files().items()
        if "lxml" in _by_name(path)
    ]
    assert not offenders, f"lxml must stay transitive only, found in: {offenders}"


# ---------------------------------------------------------------------------
# Reproducible freeze snapshot
# ---------------------------------------------------------------------------

def test_lock_snapshot_records_python_and_platform():
    assert LOCK_FILE.is_file(), "missing requirements-lock.txt"

    lines = LOCK_FILE.read_text(encoding="utf-8").splitlines()
    header = [line for line in lines if line.lstrip().startswith("#")]
    assert any("Python" in line for line in header), "lock header must record Python version"
    assert any(
        "Platform" in line and ("win32" in line or "Windows" in line)
        for line in header
    ), "lock header must record the platform"

    pinned = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    assert pinned, "lock snapshot is empty"
    assert all(re.fullmatch(r"[A-Za-z0-9_.\-\[\]]+==[^\s;]+", line.strip()) for line in pinned)
    # A freeze of a working full install is far larger than the direct lists.
    assert len(pinned) > 40


def test_install_scripts_do_not_use_the_lock_snapshot():
    scripts = list(REPO_ROOT.glob("*.bat"))
    assert scripts, "expected install scripts at the repo root"
    offenders = [
        path.name
        for path in scripts
        if "requirements-lock" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert not offenders, f"install scripts must not use the freeze snapshot: {offenders}"
