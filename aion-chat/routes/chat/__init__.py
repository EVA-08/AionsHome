"""Private-chat route package.

``router`` is the single assembly point consumed by ``main`` and therefore keeps
the public HTTP surface unchanged after the module became a package.
"""

from fastapi import APIRouter

from . import commands
from . import legacy
from . import history
from . import context
from . import send

router = APIRouter()
router.include_router(history.router)
router.include_router(commands.router)
router.include_router(context.router)
router.include_router(legacy.router)
router.include_router(send.router)


def __getattr__(name):
    """Keep the pre-split import names available while callers migrate.

    This shim is for imports only.  Patch targets must point at the defining
    submodule (``routes.chat.send``, ``routes.chat.legacy``,
    ``routes.chat.history``, ``routes.chat.commands`` or
    ``routes.chat.context``).
    """
    if hasattr(legacy, name):
        return getattr(legacy, name)
    if hasattr(send, name):
        return getattr(send, name)
    if hasattr(commands, name):
        return getattr(commands, name)
    if hasattr(history, name):
        return getattr(history, name)
    if hasattr(context, name):
        return getattr(context, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
