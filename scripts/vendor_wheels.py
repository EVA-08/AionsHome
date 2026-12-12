"""Shared helpers for the vendor manifest tools (ticket #96).

This module reads wheel metadata, parses ``requirements`` files and resolves the
full/dev direct-dependency closure while applying PEP 508 environment markers
for the running interpreter.  It never downloads anything and never touches the
real ``vendor/`` directory unless a caller points it there.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from packaging.markers import Marker, default_environment
from packaging.requirements import Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.tags import Tag, sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

SCHEMA_VERSION = 1

#: The committed bundle carries Windows x64 wheels for every supported
#: interpreter (the runtime floor is Python 3.12).
TARGET_PYTHON = ">=3.12,<3.15"

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Shared CLI setup
# ---------------------------------------------------------------------------

def build_parser(description: str) -> argparse.ArgumentParser:
    """The argument parser shared by the generator and validator."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--vendor",
        type=Path,
        default=REPO_ROOT / "vendor",
        help="包含 wheel 的目录（默认仓库 vendor/）",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="清单文件（默认 <vendor>/manifest.json）",
    )
    parser.add_argument(
        "--requirements-full",
        type=Path,
        default=REPO_ROOT / "aion-chat" / "requirements-full.txt",
    )
    parser.add_argument(
        "--requirements-dev",
        type=Path,
        default=REPO_ROOT / "aion-chat" / "requirements-dev.txt",
    )
    parser.add_argument(
        "--requirements-core",
        type=Path,
        default=REPO_ROOT / "aion-chat" / "requirements.txt",
        help="core 组清单，用于给条目分组",
    )
    parser.add_argument(
        "--optional-dir",
        type=Path,
        default=REPO_ROOT / "aion-chat" / "requirements-optional",
        help="可选组清单目录（*.txt，文件名即组名）",
    )
    return parser


def manifest_path_for(args: argparse.Namespace) -> Path:
    """The explicit ``--manifest`` or ``<vendor>/manifest.json``."""
    return args.manifest or (args.vendor / "manifest.json")


# ---------------------------------------------------------------------------
# Wheel metadata
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WheelInfo:
    """One wheel file plus the metadata the manifest records."""

    path: Path
    filename: str
    name: str
    version: Version
    requires_dist: tuple[str, ...]
    requires_python: str | None
    tags: frozenset[Tag]

    def tag_values(self, attribute: str) -> list[str]:
        return sorted({getattr(tag, attribute) for tag in self.tags})


def _metadata_bytes(path: Path) -> bytes:
    with zipfile.ZipFile(path) as archive:
        candidates = sorted(
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        if not candidates:
            raise ValueError(f"{path.name}: 缺少 .dist-info/METADATA")
        return archive.read(candidates[0])


def read_wheel_info(path: Path) -> WheelInfo:
    """Parse a wheel filename and its ``METADATA`` entry."""
    name, version, _build, tags = parse_wheel_filename(path.name)
    message = BytesParser(policy=policy.default).parsebytes(_metadata_bytes(path))
    metadata_name = message.get("Name")
    metadata_version = message.get("Version")
    if metadata_name and canonicalize_name(metadata_name) != name:
        raise ValueError(
            f"{path.name}: METADATA 包名 {metadata_name!r} 与文件名 {name!r} 不一致"
        )
    if metadata_version and Version(metadata_version) != version:
        raise ValueError(
            f"{path.name}: METADATA 版本 {metadata_version!r} 与文件名 {version} 不一致"
        )
    return WheelInfo(
        path=path,
        filename=path.name,
        name=name,
        version=version,
        requires_dist=tuple(message.get_all("Requires-Dist") or ()),
        requires_python=message.get("Requires-Python"),
        tags=frozenset(tags),
    )


def scan_wheels(vendor: Path) -> dict[str, list[WheelInfo]]:
    """Return every wheel in ``vendor`` keyed by canonical distribution name."""
    wheels: dict[str, list[WheelInfo]] = defaultdict(list)
    if not vendor.is_dir():
        raise FileNotFoundError(f"vendor 目录不存在：{vendor}")
    for path in sorted(vendor.iterdir()):
        if path.is_file() and path.suffix == ".whl":
            info = read_wheel_info(path)
            wheels[info.name].append(info)
    for items in wheels.values():
        items.sort(key=lambda item: (item.version, item.filename))
    return dict(wheels)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Requirements parsing / markers
# ---------------------------------------------------------------------------

def read_requirements(path: Path) -> list[Requirement]:
    """Parse a requirements file, following ``-r`` includes.

    Comments and blank lines are ignored; pip options other than ``-r`` are not
    interpreted because the P5 manifests only contain PEP 508 lines.
    """
    requirements: list[Requirement] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith(("-r ", "--requirement ")):
            included = line.split(None, 1)[1].strip()
            requirements.extend(read_requirements(path.parent / included))
            continue
        if line.startswith(("-r", "--requirement=")):
            included = line.split("=", 1)[1].strip() if "=" in line else line[2:].strip()
            requirements.extend(read_requirements(path.parent / included))
            continue
        if line.startswith("-"):
            continue
        requirements.append(Requirement(line))
    return requirements


def current_environment() -> dict[str, str]:
    return dict(default_environment())


def marker_applies(
    marker: Marker | None,
    extras: Iterable[str] = (),
    environment: Mapping[str, str] | None = None,
) -> bool:
    """Evaluate a PEP 508 marker for the running interpreter.

    ``extra`` is not part of the default environment, so each requested extra is
    tried in turn (an empty extra covers dependencies without an extra guard).
    """
    if marker is None:
        return True
    environment = dict(environment or current_environment())
    requested = sorted({extra.lower() for extra in extras}) or [""]
    for extra in requested:
        if marker.evaluate({**environment, "extra": extra}):
            return True
    return False


def _satisfies(version: Version, specifiers: Sequence[SpecifierSet]) -> bool:
    return all(specifier.contains(version, prereleases=True) for specifier in specifiers)


def _runtime_version() -> Version:
    return Version(
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )


def _requires_python_ok(wheel: WheelInfo) -> bool:
    if not wheel.requires_python:
        return True
    try:
        return SpecifierSet(wheel.requires_python).contains(
            _runtime_version(), prereleases=True
        )
    except InvalidSpecifier:
        return True


# A distribution required by several optional groups is attributed to the
# first group in this canonical order.  In particular lxml stays a ``reading``
# transitive dependency (ebooklib / python-docx) even though akshare also needs
# it, matching the P5 lxml decision.
_OPTIONAL_GROUP_ORDER = (
    "voice",
    "camera",
    "reading",
    "music",
    "finance",
    "mcp",
    "google",
)


def _group_rank(group: str) -> tuple[int, str]:
    if group == "core":
        return (0, "")
    if group == "dev":
        return (2, "")
    try:
        index = _OPTIONAL_GROUP_ORDER.index(group)
    except ValueError:
        return (1, f"99:{group}")
    return (1, f"{index:02d}")


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DirectDependency:
    requirement: Requirement
    group: str


@dataclass(frozen=True)
class ResolutionIssue:
    kind: str  # "missing" | "version"
    name: str
    specifiers: tuple[str, ...]
    available: tuple[str, ...]
    reason: str

    def line(self) -> str:
        need = self.name + ",".join(item for item in self.specifiers if item)
        if self.kind == "version":
            return (
                f"[version] {need}（目录中只有 {', '.join(self.available) or '无'}）"
            )
        detail = self.reason or "目录中没有满足条件的 wheel"
        return f"[missing] {need}（{detail}）"


@dataclass
class Resolution:
    selected: dict[str, Version | None]
    groups: dict[str, str]
    constraints: dict[str, list[SpecifierSet]]
    wheels: dict[str, list[WheelInfo]]
    issues: list[ResolutionIssue]

    def entry_wheels(self) -> list[tuple[WheelInfo, str]]:
        """Every wheel belonging to a selected distribution version."""
        entries: list[tuple[WheelInfo, str]] = []
        for name, version in self.selected.items():
            if version is None:
                continue
            for wheel in self.wheels.get(name, []):
                if wheel.version == version:
                    entries.append((wheel, self.groups.get(name, "core")))
        entries.sort(key=lambda item: item[0].filename)
        return entries


def _representative(
    wheels: Sequence[WheelInfo], version: Version, compatible: set[Tag]
) -> WheelInfo:
    candidates = [
        wheel
        for wheel in wheels
        if wheel.version == version
        and _requires_python_ok(wheel)
        and (not compatible or wheel.tags & compatible)
    ]
    if not candidates:
        candidates = [wheel for wheel in wheels if wheel.version == version]
    return sorted(candidates, key=lambda wheel: wheel.filename)[0]


def _collect_direct(
    requirements_full: Path,
    requirements_dev: Path,
    requirements_core: Path | None,
    optional_dir: Path | None,
    environment: Mapping[str, str],
) -> list[DirectDependency]:
    group_by_name: dict[str, str] = {}
    if requirements_core is not None and requirements_core.is_file():
        for requirement in read_requirements(requirements_core):
            group_by_name[canonicalize_name(requirement.name)] = "core"
    if optional_dir is not None and optional_dir.is_dir():
        for path in sorted(optional_dir.glob("*.txt")):
            group = path.stem
            for requirement in read_requirements(path):
                # A shared declaration (numpy in voice + camera) resolves to the
                # lexically first group, deterministically.
                group_by_name.setdefault(canonicalize_name(requirement.name), group)

    direct: list[DirectDependency] = []
    for requirement in read_requirements(requirements_full):
        if not marker_applies(requirement.marker, (), environment):
            continue
        name = canonicalize_name(requirement.name)
        direct.append(DirectDependency(requirement, group_by_name.get(name, "core")))
    for requirement in read_requirements(requirements_dev):
        if not marker_applies(requirement.marker, (), environment):
            continue
        name = canonicalize_name(requirement.name)
        direct.append(DirectDependency(requirement, group_by_name.get(name, "dev")))
    return direct


def _collect_constraints(
    direct: Sequence[DirectDependency],
    selected: Mapping[str, Version | None],
    wheels: Mapping[str, Sequence[WheelInfo]],
    extras: Mapping[str, set[str]],
    environment: Mapping[str, str],
    compatible: set[Tag],
) -> tuple[
    dict[str, list[SpecifierSet]],
    dict[str, set[str]],
    dict[str, str],
]:
    constraints: dict[str, list[SpecifierSet]] = defaultdict(list)
    requested_extras: dict[str, set[str]] = defaultdict(set)
    groups: dict[str, str] = {}

    def add(requirement: Requirement, group: str) -> None:
        name = canonicalize_name(requirement.name)
        if requirement.specifier not in constraints[name]:
            constraints[name].append(requirement.specifier)
        requested_extras[name].update(requirement.extras)
        if name not in groups or _group_rank(group) < _group_rank(groups[name]):
            groups[name] = group

    for dependency in direct:
        add(dependency.requirement, dependency.group)

    for name, version in selected.items():
        if version is None or not wheels.get(name):
            continue
        info = _representative(wheels[name], version, compatible)
        parent_group = groups.get(name, "core")
        parent_extras = extras.get(name, set())
        for raw in info.requires_dist:
            requirement = Requirement(raw)
            if not marker_applies(requirement.marker, parent_extras, environment):
                continue
            add(requirement, parent_group)

    return dict(constraints), dict(requested_extras), groups


def _select_versions(
    constraints: Mapping[str, list[SpecifierSet]],
    wheels: Mapping[str, Sequence[WheelInfo]],
    compatible: set[Tag],
) -> tuple[dict[str, Version | None], list[ResolutionIssue]]:
    selected: dict[str, Version | None] = {}
    issues: list[ResolutionIssue] = []
    for name in sorted(constraints):
        specifiers = constraints[name]
        name_wheels = list(wheels.get(name, []))
        matching_versions = {
            wheel.version for wheel in name_wheels if _satisfies(wheel.version, specifiers)
        }
        compatible_versions = {
            wheel.version
            for wheel in name_wheels
            if wheel.version in matching_versions
            and _requires_python_ok(wheel)
            and wheel.tags & compatible
        }
        if compatible_versions:
            selected[name] = max(compatible_versions)
            continue
        selected[name] = None
        available = tuple(sorted({str(wheel.version) for wheel in name_wheels}))
        rendered = tuple(str(specifier) for specifier in specifiers if str(specifier))
        if matching_versions:
            reason = "没有兼容当前解释器平台/Python 标记的 wheel"
            kind = "missing"
        elif name_wheels:
            reason = "版本不满足要求"
            kind = "version"
        else:
            reason = "目录中没有该包的任何 wheel"
            kind = "missing"
        issues.append(ResolutionIssue(kind, name, rendered, available, reason))
    return selected, issues


def resolve(
    direct: Sequence[DirectDependency],
    wheels: Mapping[str, Sequence[WheelInfo]],
    environment: Mapping[str, str] | None = None,
    tags: Iterable[Tag] | None = None,
) -> Resolution:
    """Resolve the dependency closure against the wheels present in ``vendor``.

    Convergence: constraints are recomputed from the direct requirements plus the
    metadata of currently selected versions until the selection is stable.  This
    handles transitive constraints and extras without a real installer.
    """
    environment = dict(environment or current_environment())
    compatible = set(tags if tags is not None else sys_tags())

    constraints, extras, groups = _collect_constraints(
        direct, {}, wheels, {}, environment, compatible
    )
    selected, issues = _select_versions(constraints, wheels, compatible)

    for _ in range(100):
        new_constraints, new_extras, new_groups = _collect_constraints(
            direct, selected, wheels, extras, environment, compatible
        )
        new_selected, new_issues = _select_versions(
            new_constraints, wheels, compatible
        )
        if (
            new_selected == selected
            and new_extras == extras
            and new_groups == groups
            and new_issues == issues
        ):
            constraints, extras, groups = new_constraints, new_extras, new_groups
            break
        constraints, extras, groups = new_constraints, new_extras, new_groups
        selected, issues = new_selected, new_issues

    return Resolution(
        selected=selected,
        groups=groups,
        constraints=constraints,
        wheels=dict(wheels),
        issues=issues,
    )


def build_resolution(
    vendor: Path,
    requirements_full: Path,
    requirements_dev: Path,
    requirements_core: Path | None = None,
    optional_dir: Path | None = None,
    environment: Mapping[str, str] | None = None,
    tags: Iterable[Tag] | None = None,
) -> Resolution:
    environment = dict(environment or current_environment())
    direct = _collect_direct(
        requirements_full,
        requirements_dev,
        requirements_core,
        optional_dir,
        environment,
    )
    wheels = scan_wheels(vendor)
    return resolve(direct, wheels, environment=environment, tags=tags)


# ---------------------------------------------------------------------------
# Manifest shape
# ---------------------------------------------------------------------------

def manifest_entry(wheel: WheelInfo, group: str) -> dict[str, object]:
    return {
        "file": wheel.filename,
        "name": wheel.name,
        "version": str(wheel.version),
        "sha256": sha256_file(wheel.path),
        "group": group,
        "requires_dist": list(wheel.requires_dist),
        "requires_python": wheel.requires_python,
        "python_tags": wheel.tag_values("interpreter"),
        "abi_tags": wheel.tag_values("abi"),
        "platform_tags": wheel.tag_values("platform"),
    }


def target_python() -> str:
    """The supported interpreter range recorded in the manifest."""
    return TARGET_PYTHON


def build_manifest(
    vendor: Path,
    requirements_full: Path,
    requirements_dev: Path,
    requirements_core: Path | None = None,
    optional_dir: Path | None = None,
    environment: Mapping[str, str] | None = None,
    tags: Iterable[Tag] | None = None,
) -> tuple[dict[str, object] | None, Resolution]:
    """Build the manifest document; returns ``(None, resolution)`` on failures."""
    resolution = build_resolution(
        vendor,
        requirements_full,
        requirements_dev,
        requirements_core,
        optional_dir,
        environment,
        tags,
    )
    if resolution.issues:
        return None, resolution
    entries = [
        manifest_entry(wheel, group) for wheel, group in resolution.entry_wheels()
    ]
    return (
        {
            "schema_version": SCHEMA_VERSION,
            "target_python": target_python(),
            "entries": entries,
        },
        resolution,
    )
