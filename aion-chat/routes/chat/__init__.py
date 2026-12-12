"""Private-chat route package.

``router`` is the single assembly point consumed by ``main`` and therefore keeps
the public HTTP surface unchanged after the module became a package.
"""

from fastapi import APIRouter

from . import attachments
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

