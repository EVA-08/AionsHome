"""Unit tests for the vendor manifest generator / validator (ticket #96).

The tools operate on a synthetic wheel directory: tiny zip archives whose
``*.dist-info/METADATA`` carries the same fields real wheels do.  No network,
no real ``vendor/`` content and no pip install is involved.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[1]
GENERATOR = REPO_ROOT / "scripts" / "generate_vendor_manifest.py"
VALIDATOR = REPO_ROOT / "scripts" / "validate_vendor.py"

# Decode child output deterministically regardless of the Windows console code
# page (harnesses may preset PYTHONIOENCODING to utf-8:surrogateescape).
_SUBPROCESS_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}


def _write_wheel(
    vendor: Path,
    name: str,
    version: str,
    *,
    requires: tuple[str, ...] = (),
    requires_python: str | None = None,
    tag: str = "py3-none-any",
) -> Path:
    """Write a minimal, structurally valid wheel and return its path."""
    normal = name.replace("-", "_")
    filename = f"{normal}-{version}-{tag}.whl"
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
    ]
    if requires_python:
        lines.append(f"Requires-Python: {requires_python}")
    lines.extend(f"Requires-Dist: {item}" for item in requires)
    path = vendor / filename
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"{normal}-{version}.dist-info/METADATA",
            "\n".join(lines) + "\n",
        )
    return path


def _write_requirements(path: Path, *lines: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture()
def fixture(tmp_path: Path) -> dict[str, Path]:
    """A clean vendor directory plus its core / optional / full / dev files."""
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    requirements = tmp_path / "requirements"
    core = _write_requirements(requirements / "core.txt", "demo-core>=1.0,<2")
    voice = _write_requirements(
        requirements / "optional" / "voice.txt", "demo-voice>=1.0"
    )
    full = _write_requirements(
        requirements / "full.txt",
        "demo-core>=1.0,<2",
        "demo-voice>=1.0",
        'posix-only>=1.0 ; sys_platform == "linux"',
    )
    dev = _write_requirements(requirements / "dev.txt", "pytest>=8")

    _write_wheel(
        vendor,
        "demo-core",
        "1.0.0",
        requires=(
            "demo-dep>=1.0",
            'demo-win>=1.0 ; sys_platform == "win32"',
            'demo-linux>=1.0 ; sys_platform == "linux"',
        ),
    )
    _write_wheel(vendor, "demo-dep", "1.5.0")
    _write_wheel(vendor, "demo-voice", "1.0.0")
    # Only the wheel selected by the running interpreter's markers belongs in
    # a vendor directory built for this interpreter.  The other platform's
    # wheel is deliberately absent: the closure must skip it, not report it.
    if sys.platform == "win32":
        _write_wheel(vendor, "demo-win", "1.0.0")
    elif sys.platform == "linux":
        _write_wheel(vendor, "demo-linux", "1.0.0")
        _write_wheel(vendor, "posix-only", "1.0.0")
    _write_wheel(vendor, "pytest", "8.0.0", requires=("iniconfig>=2",))
    _write_wheel(vendor, "iniconfig", "2.0.0")

    return {
        "vendor": vendor,
        "manifest": vendor / "manifest.json",
        "core": core,
        "optional": requirements / "optional",
        "full": full,
        "dev": dev,
        "tmp": tmp_path,
    }


def _run(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_SUBPROCESS_ENV,
        timeout=60,
    )


def _generate(fixture: dict[str, Path]) -> subprocess.CompletedProcess[str]:
    return _run(
        GENERATOR,
        "--vendor",
        str(fixture["vendor"]),
        "--manifest",
        str(fixture["manifest"]),
        "--requirements-full",
        str(fixture["full"]),
        "--requirements-dev",
        str(fixture["dev"]),
        "--requirements-core",
        str(fixture["core"]),
        "--optional-dir",
        str(fixture["optional"]),
    )


def _validate(
    fixture: dict[str, Path], *extra: str
) -> subprocess.CompletedProcess[str]:
    return _run(
        VALIDATOR,
        "--vendor",
        str(fixture["vendor"]),
        "--manifest",
        str(fixture["manifest"]),
        "--requirements-full",
        str(fixture["full"]),
        "--requirements-dev",
        str(fixture["dev"]),
        "--requirements-core",
        str(fixture["core"]),
        "--optional-dir",
        str(fixture["optional"]),
        *extra,
    )


def test_generator_writes_complete_manifest_and_validator_accepts_it(fixture):
    generated = _generate(fixture)
    assert generated.returncode == 0, generated.stdout + generated.stderr
    assert fixture["manifest"].is_file()

    manifest = json.loads(fixture["manifest"].read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["target_python"] == f"{sys.version_info.major}.{sys.version_info.minor}"

    entries = {entry["name"]: entry for entry in manifest["entries"]}
    expected = {
        "demo-core",
        "demo-dep",
        "demo-voice",
        "pytest",
        "iniconfig",
    }
    if sys.platform == "win32":
        expected.add("demo-win")
    elif sys.platform == "linux":
        expected.update({"demo-linux", "posix-only"})
    assert expected <= set(entries)
    if sys.platform == "win32":
        assert "demo-linux" not in entries
        assert "posix-only" not in entries
    elif sys.platform == "linux":
        assert "demo-win" not in entries

    core_entry = entries["demo-core"]
    wheel_path = fixture["vendor"] / core_entry["file"]
    assert wheel_path.is_file()
    assert core_entry["version"] == "1.0.0"
    assert core_entry["group"] == "core"
    assert core_entry["sha256"] == hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    assert "demo-dep>=1.0" in core_entry["requires_dist"]
    assert core_entry["python_tags"] == ["py3"]
    assert core_entry["platform_tags"] == ["any"]

    assert entries["demo-voice"]["group"] == "voice"
    assert entries["pytest"]["group"] == "dev"
    assert entries["iniconfig"]["group"] == "dev"
    assert entries["demo-dep"]["group"] == "core"

    validated = _validate(fixture)
    assert validated.returncode == 0, validated.stdout + validated.stderr


def test_validator_reports_missing_wheel(fixture):
    assert _generate(fixture).returncode == 0

    (fixture["vendor"] / "demo_dep-1.5.0-py3-none-any.whl").unlink()

    validated = _validate(fixture)
    assert validated.returncode == 1, validated.stdout + validated.stderr
    assert "[missing]" in validated.stderr
    assert "demo-dep" in validated.stderr


def test_validator_reports_version_mismatch(fixture):
    assert _generate(fixture).returncode == 0

    _write_requirements(
        fixture["full"],
        "demo-core>=2.0,<3",
        "demo-voice>=1.0",
        'posix-only>=1.0 ; sys_platform == "linux"',
    )

    validated = _validate(fixture)
    assert validated.returncode == 1, validated.stdout + validated.stderr
    assert "[version]" in validated.stderr
    assert "demo-core" in validated.stderr


def test_validator_reports_unregistered_file(fixture):
    assert _generate(fixture).returncode == 0
    stray = _write_wheel(fixture["vendor"], "stray-package", "9.9.9")

    validated = _validate(fixture)
    assert validated.returncode == 1, validated.stdout + validated.stderr
    assert "[unregistered]" in validated.stderr
    assert stray.name in validated.stderr


def test_structural_check_does_not_hash_and_hash_check_is_opt_in(fixture):
    assert _generate(fixture).returncode == 0
    wheel = fixture["vendor"] / "demo_core-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.comment = b"tampered after manifest generation"

    structural = _validate(fixture)
    assert structural.returncode == 0, structural.stdout + structural.stderr

    hashed = _validate(fixture, "--verify-hashes")
    assert hashed.returncode == 1, hashed.stdout + hashed.stderr
    assert "[sha256]" in hashed.stderr
    assert wheel.name in hashed.stderr


def test_generator_refuses_incomplete_closure(fixture):
    (fixture["vendor"] / "demo_dep-1.5.0-py3-none-any.whl").unlink()

    generated = _generate(fixture)
    assert generated.returncode == 1, generated.stdout + generated.stderr
    assert "[missing]" in generated.stderr
    assert "demo-dep" in generated.stderr
    assert not fixture["manifest"].exists()
