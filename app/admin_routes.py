"""Admin route registration: build the store and context, then register
every route module. Handler definitions live in ``admin_routes_*``."""

from __future__ import annotations

from .admin_context import AdminContext
from .admin_routes_calls import register_calls_routes
from .admin_routes_customers import register_customers_routes
from .admin_routes_dashboard import register_dashboard_routes
from .admin_routes_extensions import register_extensions_routes
from .admin_routes_numbers import register_numbers_routes
from .admin_routes_pages import register_pages_routes
from .admin_routes_platform import register_platform_routes
from .admin_routes_routing import register_routing_routes
from .admin_routes_voicemail import register_voicemail_routes
from .admin_routes_webhooks import register_webhooks_routes
from .settings_store import SettingsStore


def register_admin(app, config, on_telephony_change=None):
    store = SettingsStore(config.DATABASE_URI or config.SETTINGS_DB_PATH, config.SECRET_KEY)
    store.ensure_bootstrap_admin(config.ADMIN_USERNAME, config.ADMIN_PASSWORD)
    store.bootstrap_telephony(config)
    app.extensions["settings_store"] = store
    ctx = AdminContext(app, config, store, on_telephony_change)
    register_pages_routes(ctx)
    register_dashboard_routes(ctx)
    register_extensions_routes(ctx)
    register_numbers_routes(ctx)
    register_calls_routes(ctx)
    register_voicemail_routes(ctx)
    register_webhooks_routes(ctx)
    register_routing_routes(ctx)
    register_customers_routes(ctx)
    register_platform_routes(ctx)
    return store
