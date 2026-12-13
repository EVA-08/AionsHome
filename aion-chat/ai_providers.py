"""Temporary compatibility shell for the business chat runtime.

The implementation moved to :mod:`chat_runtime` (P6-T1).  This module only
re-exports that package's public compatibility surface so existing callers keep
working until the import migration (#113) and the deletion (#114) land.  Do not
add behavior here; import from :mod:`chat_runtime` instead.
"""

from chat_runtime import *
from chat_runtime import __all__  # noqa: F401
