"""Read-only structural guard for the P4 module split (ticket #91, parent #62).

This is the one test allowed to look at source layout: it fixes the size limits
(normal modules <=1000, route submodules <=400, services <=800) and the
dependency direction that the camera / xhs / autonomy / routes.chat /
routes.chatroom split established. It parses files with :mod:`ast` and never
imports the application, opens a database, or touches the network, so it is
fast and deterministic.

Dependency direction: ``routes -> services -> repositories/providers``.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent
#: The deleted-module import ban covers the sibling Visitor Lounge package too,
#: not just ``aion-chat``.  Caches, virtualenvs and Node dependencies are skipped.
REPO_ROOT = ROOT.parent
IMPORT_SCAN_ROOTS = (ROOT, REPO_ROOT / "AionsHome-Visitor-Lounge")
IMPORT_SCAN_SKIP_DIRS = frozenset({"__pycache__", ".venv", "node_modules", ".git"})

#: P6-T7 deleted the legacy business module outright.  The name is assembled
#: from pieces so that a grep for direct imports of the dead module stays clean.
LEGACY_BUSINESS_MODULE = "ai_" + "providers"

#: Ordinary runtime modules (capability packages, services, repositories).
NORMAL_LIMIT = 1000
#: Route submodules only parse/serialize HTTP, so they stay small.
ROUTE_LIMIT = 400
#: Services are business orchestration; the spec asks for 300-800 lines.  Only
#: the upper bound is enforceable because several cohesive services are smaller.
SERVICE_LIMIT = 800

NORMAL_PACKAGES = ("camera", "xhs", "autonomy", "services", "repositories", "chat_runtime")
ROUTE_PACKAGES = ("routes/chat", "routes/chatroom")
P4_PACKAGES = NORMAL_PACKAGES + ROUTE_PACKAGES

#: Root modules that would shadow a P4 package (or resurrect a deleted shim).
FORBIDDEN_ROOT_MODULES = (
    "camera.py",
    "xhs.py",
    "xhs_lite.py",
    "autonomy.py",
    "autonomy_state.py",
    "autonomy_niches.py",
    "autonomy_journey.py",
    "autonomy_reading.py",
    "routes/chat.py",
    "routes/chatroom.py",
    f"{LEGACY_BUSINESS_MODULE}.py",
)

#: ``camera.legacy`` / duplicate-implementation style files must not return.
FORBIDDEN_DUPLICATE_MODULES = (
    "camera/legacy.py",
    "xhs/legacy.py",
    "xhs/xhs_lite.py",
    "autonomy/legacy.py",
)

#: Pre-existing lazy imports from services into route modules that are OUTSIDE
#: the five P4 packages (``routes.moments``, ``routes.lounge_friends``,
#: ``routes.files``). #62 leaves those modules out of scope, so removing the
#: reverse import would be an out-of-scope refactor. Entries are explicit
#: ``(file, module)`` pairs: any new reverse import still fails the guard.
ALLOWED_SERVICE_ROUTE_IMPORTS = frozenset(
    {
        ("services/chat_context.py", "routes.files"),
        ("services/chat_commands.py", "routes.lounge_friends"),
        ("services/chatroom_turn_commands.py", "routes.lounge_friends"),
        ("services/chatroom_turn_commands.py", "routes.moments"),
        ("services/chat_edit_resend.py", "routes.moments"),
        ("services/chat_generation.py", "routes.moments"),
        ("services/chat_send.py", "routes.moments"),
    }
)

FASTAPI_MODULES = ("fastapi", "starlette")
HTTP_CLIENT_MODULES = (
    "aiohttp",
    "http.client",
    "httpx",
    "requests",
    "urllib.request",
    "urllib3",
    "websockets",
)
PROVIDER_MODULES = (LEGACY_BUSINESS_MODULE, "providers")


# ---------------------------------------------------------------------------
# Source helpers (read-only, no imports of the app)
# ---------------------------------------------------------------------------

def _python_files(package: str) -> list[Path]:
    return sorted((ROOT / package).rglob("*.py"))


def _relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.Module) -> list[str]:
    """Absolute module targets, including ``from routes import x`` -> ``routes.x``."""
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level or not node.module:
                continue
            if node.module == "routes":
                # ``from routes import moments`` imports the module routes.moments.
                modules.extend(f"routes.{alias.name}" for alias in node.names)
            else:
                modules.append(node.module)
    return modules


def _matches(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in prefixes)


def _is_route_module(module: str) -> bool:
    return module == "routes" or module.startswith("routes.")


def _is_p4_route_module(module: str) -> bool:
    return module == "routes.chat" or module.startswith("routes.chat.") or (
        module == "routes.chatroom" or module.startswith("routes.chatroom.")
    )


def _is_reexport_only(tree: ast.Module) -> bool:
    """True for a module whose whole body is a docstring and imports.

    Package ``__init__`` files are the sanctioned import-compatibility facade
    and are excluded by the caller. Any function, class, assignment (other than
    ``__all__``) or call means the module owns behavior, not a shim.
    """
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            if isinstance(node.value.value, str):
                continue
        if isinstance(node, ast.Assign) and all(
            isinstance(target, ast.Name) and target.id == "__all__"
            for target in node.targets
        ):
            continue
        return False
    return True


def _has_module_getattr(tree: ast.Module) -> bool:
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "__getattr__"
        for node in tree.body
    )


# ---------------------------------------------------------------------------
# Size limits
# ---------------------------------------------------------------------------

def test_normal_runtime_modules_stay_within_line_limit():
    oversized = []
    for package in NORMAL_PACKAGES:
        for path in _python_files(package):
            lines = len(path.read_text(encoding="utf-8").splitlines())
            if lines > NORMAL_LIMIT:
                oversized.append(f"{_relative(path)}: {lines} > {NORMAL_LIMIT}")
    assert not oversized, "Normal modules exceed the 1000-line limit:\n" + "\n".join(oversized)


def test_route_submodules_stay_within_line_limit():
    oversized = []
    for package in ROUTE_PACKAGES:
        for path in _python_files(package):
            lines = len(path.read_text(encoding="utf-8").splitlines())
            if lines > ROUTE_LIMIT:
                oversized.append(f"{_relative(path)}: {lines} > {ROUTE_LIMIT}")
    assert not oversized, "Route submodules exceed the 400-line limit:\n" + "\n".join(oversized)


def test_services_stay_within_line_limit():
    oversized = []
    for path in _python_files("services"):
        lines = len(path.read_text(encoding="utf-8").splitlines())
        if lines > SERVICE_LIMIT:
            oversized.append(f"{_relative(path)}: {lines} > {SERVICE_LIMIT}")
    assert not oversized, "Services exceed the 800-line limit:\n" + "\n".join(oversized)


# ---------------------------------------------------------------------------
# Dependency direction
# ---------------------------------------------------------------------------

def test_services_do_not_import_fastapi():
    violations = []
    for path in _python_files("services"):
        tree = _parse(path)
        for module in _imported_modules(tree):
            if _matches(module, FASTAPI_MODULES):
                violations.append(f"{_relative(path)} imports {module}")
    assert not violations, "Services must stay transport-agnostic:\n" + "\n".join(violations)


def test_repositories_do_not_import_fastapi_http_or_providers():
    forbidden = FASTAPI_MODULES + HTTP_CLIENT_MODULES + PROVIDER_MODULES + ("routes", "services")
    violations = []
    for path in _python_files("repositories"):
        tree = _parse(path)
        for module in _imported_modules(tree):
            if _matches(module, forbidden):
                violations.append(f"{_relative(path)} imports {module}")
    assert not violations, "Repositories must stay data-only:\n" + "\n".join(violations)


def test_services_do_not_import_route_modules():
    violations = []
    for path in _python_files("services"):
        rel = _relative(path)
        for module in _imported_modules(_parse(path)):
            if _is_route_module(module) and (rel, module) not in ALLOWED_SERVICE_ROUTE_IMPORTS:
                violations.append(f"{rel} imports {module}")
    assert not violations, (
        "Services must not import route modules "
        "(only the documented out-of-scope exceptions may):\n" + "\n".join(violations)
    )


def test_capability_packages_do_not_import_p4_route_modules():
    violations = []
    for package in ("camera", "xhs", "autonomy"):
        for path in _python_files(package):
            for module in _imported_modules(_parse(path)):
                if _is_p4_route_module(module):
                    violations.append(f"{_relative(path)} imports {module}")
    assert not violations, (
        "Capability packages must not depend on the P4 route packages "
        "(camera's old routes.chatroom cycle must stay gone):\n" + "\n".join(violations)
    )


# ---------------------------------------------------------------------------
# No compatibility shims or duplicate implementations
# ---------------------------------------------------------------------------

def test_no_shadowing_or_duplicate_modules():
    present = [name for name in FORBIDDEN_ROOT_MODULES if (ROOT / name).exists()]
    present += [name for name in FORBIDDEN_DUPLICATE_MODULES if (ROOT / name).exists()]
    assert not present, "Compatibility shims / duplicate implementations returned:\n" + "\n".join(present)


def _import_scan_files() -> list[Path]:
    """All production/test modules covered by the deleted-module import ban."""
    paths: list[Path] = []
    for base in IMPORT_SCAN_ROOTS:
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if any(
                part in IMPORT_SCAN_SKIP_DIRS
                for part in path.relative_to(base).parts
            ):
                continue
            paths.append(path)
    return paths


def test_no_module_imports_the_deleted_legacy_module():
    """Production *and* test modules, in both packages, must not reach for it."""
    files = _import_scan_files()
    # Guard the guard: the Visitor Lounge scan must not silently become a no-op.
    assert any(
        "AionsHome-Visitor-Lounge" in path.as_posix() for path in files
    ), "Visitor Lounge was not scanned"
    violations = []
    for path in files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        for module in _imported_modules(_parse(path)):
            if _matches(module, (LEGACY_BUSINESS_MODULE,)):
                violations.append(f"{rel} imports {module}")
    assert not violations, (
        "The deleted business module must not be imported anywhere "
        "(import from ``chat_runtime`` instead):\n" + "\n".join(violations)
    )


def test_deleted_legacy_module_cannot_be_imported():
    code = f"""
import importlib.util, sys
sys.path.insert(0, r'{ROOT}')
assert importlib.util.find_spec({LEGACY_BUSINESS_MODULE!r}) is None, 'legacy module is discoverable'
try:
    __import__({LEGACY_BUSINESS_MODULE!r})
except ModuleNotFoundError:
    pass
else:
    raise AssertionError('legacy module imported')
print('ok')
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_chat_runtime_is_covered_by_the_shim_and_size_guards():
    """The P6 business package participates in the P4 guard set (T1 added it)."""
    assert "chat_runtime" in NORMAL_PACKAGES
    assert "chat_runtime" in P4_PACKAGES


def test_no_module_level_getattr_shims():
    violations = [
        _relative(path)
        for package in P4_PACKAGES
        for path in _python_files(package)
        if _has_module_getattr(_parse(path))
    ]
    assert not violations, "module-level __getattr__ compatibility shims found:\n" + "\n".join(violations)


def test_no_reexport_only_shim_modules():
    violations = []
    for package in P4_PACKAGES:
        for path in _python_files(package):
            if path.name == "__init__.py":
                # Package roots intentionally re-export public names (#62).
                continue
            if _is_reexport_only(_parse(path)):
                violations.append(_relative(path))
    assert not violations, (
        "Re-export-only shim modules found (move the name to its defining module "
        "or delete the module):\n" + "\n".join(violations)
    )
