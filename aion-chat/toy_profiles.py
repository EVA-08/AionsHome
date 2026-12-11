"""One saved toy selection per home; each controller retains its own protocol."""
from contextvars import ContextVar
from uuid import uuid4
import config
from config import update_config

# Compatibility view for expand-phase readers/tests.
SETTINGS = config.SETTINGS

PROFILES = ('sosexy', 'svakom', 'ankni')
_epoch = uuid4().hex
_permission = ContextVar('selected_toy_permission', default=None)


def selected():
    value = config.SETTINGS.get('toy_profile')
    return value if value in PROFILES else None


def active():
    # Existing homes retain one usable legacy controller until their first selection.
    from capabilities import is_capability_enabled
    return selected() or ('svakom' if is_capability_enabled('svakom') else 'sosexy')


def state():
    return {'profile': selected(), 'active': active(), 'epoch': _epoch}


def select(profile):
    global _epoch
    if profile not in PROFILES:
        raise ValueError('未知玩具')
    if selected() != profile:
        update_config({'toy_profile': profile})
        _epoch = uuid4().hex
    return state()


def custom_phases():
    return {'phases': config.SETTINGS.get('ankni_custom_phases')}


def save_custom_phases(phases):
    update_config({'ankni_custom_phases': phases})
    return custom_phases()


def capture_permission(*, legacy_enabled=False):
    _permission.set((active(), _epoch) if legacy_enabled else None)


def allow_legacy():
    from capabilities import is_capability_enabled
    return active() == 'sosexy' and is_capability_enabled('toy') and _permission.get() == ('sosexy', _epoch)
