"""Command handlers.

Importing this package registers every handler with :mod:`blaze.hub`.
"""

from . import (  # noqa: F401  (imported for the registration side effect)
    authentication,
    game,
    gamereporting,
    misc,
    stats,
    usersessions,
    util,
)
