"""SettingsStore: the persistence layer behind the admin console and API.

Composed from one mixin per domain (see the ``settings_*`` modules); each mixin
holds only the methods for its tables, and every method operates on ``self``,
so the split is structural only - behaviour is unchanged. This module is the
single place that assembles them.
"""

from __future__ import annotations

from .webhooks import WebhookStoreMixin
from .settings_core import SettingsCoreMixin
from .settings_users import SettingsUsersMixin
from .settings_extension_identity import SettingsExtensionIdentityMixin
from .settings_extensions import SettingsExtensionsMixin
from .settings_numbers import SettingsNumbersMixin
from .settings_billing import SettingsBillingMixin
from .settings_sip_accounts import SettingsSipAccountsMixin
from .settings_routing import SettingsRoutingMixin
from .settings_flows import SettingsFlowsMixin
from .settings_providers import SettingsProvidersMixin
from .settings_api_keys import SettingsApiKeysMixin
from .settings_email import SettingsEmailMixin
from .settings_config import SettingsConfigMixin
from .settings_sms import SettingsSmsMixin


class SettingsStore(WebhookStoreMixin, SettingsCoreMixin, SettingsUsersMixin, SettingsExtensionIdentityMixin, SettingsExtensionsMixin, SettingsNumbersMixin, SettingsBillingMixin, SettingsSipAccountsMixin, SettingsRoutingMixin, SettingsFlowsMixin, SettingsProvidersMixin, SettingsApiKeysMixin, SettingsEmailMixin, SettingsConfigMixin, SettingsSmsMixin):
    """Database-backed settings, users, extensions, numbers and routing."""
