"""Guard the final shape of the chat/chatroom route packages (P4-T28, #90).

After the split, ``routes.chat`` and ``routes.chatroom`` only expose their
router plus the route submodules.  Private names live in the defining service
or submodule and must be imported from there; the package-root ``__getattr__``
compatibility shim is gone.  This test reads sources only: it never calls the
routes to exercise them.
"""

from __future__ import annotations

import ast
from pathlib import Path

import routes.chat
import routes.chatroom

ROOT = Path(__file__).resolve().parent

# Submodules (and the single public router) are the only names a package root
# may still provide.  Everything else must be imported from its defining module.
PUBLIC_ROOT_NAMES = {
    "routes.chat": {
        "router",
        "attachments",
        "commands",
        "context",
        "history",
        "legacy",
        "send",
    },
    "routes.chatroom": {
        "router",
        "ai_turns",
        "connor",
        "legacy",
        "memory",
        "messages",
        "rooms",
        "settings",
        "uploads",
    },
}


def _python_sources() -> list[Path]:
    return sorted(
        path
        for path in ROOT.rglob("*.py")
        if "node_modules" not in path.parts and "__pycache__" not in path.parts
    )


def _root_imports() -> list[tuple[Path, int, str, str]]:
    """Return ``(file, line, module, imported name)`` for root imports."""
    found: list[tuple[Path, int, str, str]] = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in PUBLIC_ROOT_NAMES:
                for alias in node.names:
                    found.append((path, node.lineno, node.module, alias.name))
    return found


def _root_attribute_accesses() -> list[tuple[Path, int, str, str]]:
    """Return ``(file, line, local root name, attribute)`` for root access.

    ``from routes import chat`` and ``import routes.chat as alias`` bind the
    package root itself; once the ``__getattr__`` shim is gone, only public
    names may be read from it.
    """
    found: list[tuple[Path, int, str, str]] = []
    for path in _python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        root_names: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "routes":
                for alias in node.names:
                    if alias.name in {"chat", "chatroom"}:
                        root_names[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in {"routes.chat", "routes.chatroom"} and alias.asname:
                        root_names[alias.asname] = alias.name.split(".")[-1]
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in root_names
                and node.attr not in PUBLIC_ROOT_NAMES[f"routes.{root_names[node.value.id]}"]
            ):
                found.append((path, node.lineno, node.value.id, node.attr))
    return found


def test_package_roots_have_no_getattr_compat_shim():
    assert "__getattr__" not in vars(routes.chat)
    assert "__getattr__" not in vars(routes.chatroom)


def test_only_public_names_are_imported_from_route_package_roots():
    offenders = [
        f"{path.relative_to(ROOT).as_posix()}:{line} imports "
        f"{module}.{name}"
        for path, line, module, name in _root_imports()
        if name not in PUBLIC_ROOT_NAMES[module]
    ]
    assert offenders == []


def test_only_public_names_are_accessed_on_route_package_roots():
    offenders = [
        f"{path.relative_to(ROOT).as_posix()}:{line} accesses {name}.{attr}"
        for path, line, name, attr in _root_attribute_accesses()
    ]
    assert offenders == []
