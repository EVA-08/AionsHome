"""Pure music command pattern shared by the core and music modules (#102).

``schedule``, ``services.chat_commands``, ``routes.music`` and
``context_builder`` all strip the same ``[MUSIC:...]`` tag.  Keeping the
expression in this dependency-free module means they share one definition
without importing the optional music routes (and therefore ``pyncm``).
"""

import re

MUSIC_CMD_PATTERN = re.compile(r"\[MUSIC:(.+?)\]")
