"""Private-chat route package.

``router`` is the single assembly point consumed by ``main`` and therefore keeps
the public HTTP surface unchanged after the module became a package.
"""

from fastapi import APIRouter

from . import legacy
from . import history

router = APIRouter()
router.include_router(history.router)
router.include_router(legacy.router)


def __getattr__(name):
    """Keep the pre-split import names available while callers migrate.

    This shim is for imports only.  Patch targets must point at the defining
    submodule (``routes.chat.legacy`` or ``routes.chat.history``).
    """
    if hasattr(legacy, name):
        return getattr(legacy, name)
    if hasattr(history, name):
        return getattr(history, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
