"""Compatibility facade for the former monolithic ``app/admin.py``.

The implementation now lives in focused modules:

* ``admin_helpers`` - pure extension/registration helpers;
* ``settings_*`` mixins assembled by ``settings_store.SettingsStore``;
* ``admin_context`` - shared request context and auth decorators;
* ``admin_routes_*`` - one module per route domain, wired by
  ``admin_routes.register_admin``.

This module re-exports the public names so existing imports
(``from .admin import SettingsStore``, ``from app.admin import ...`` in tests
and tools) keep working unchanged.
"""

from __future__ import annotations

from .admin_context import _LOGIN_LIMIT, _LOGIN_WINDOW, AdminContext
from .admin_helpers import (
    DB_INTEGRITY_ERRORS,
    INPUT_DB_ERRORS,
    browser_username,
    device_account_for_extension,
    device_registration,
    endpoint_name,
    extension_digits,
    extension_key,
    extension_mailbox,
    extension_registration,
    extension_scope,
    parse_ice_servers,
    same_account,
)
from .admin_routes import register_admin
from .settings_store import SettingsStore

__all__ = [
    "DB_INTEGRITY_ERRORS",
    "INPUT_DB_ERRORS",
    "AdminContext",
    "SettingsStore",
    "browser_username",
    "device_account_for_extension",
    "device_registration",
    "endpoint_name",
    "extension_digits",
    "extension_key",
    "extension_mailbox",
    "extension_registration",
    "extension_scope",
    "parse_ice_servers",
    "register_admin",
    "same_account",
]
