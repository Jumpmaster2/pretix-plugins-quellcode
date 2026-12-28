from django.utils.translation import gettext_lazy as _
from pretix.base.plugins import PluginConfig


class PaypalStandardConfig(PluginConfig):
    name = 'pretix_paypal_standard'
    verbose_name = 'PayPal (klassisch, ohne API)'
    default_auto_field = 'django.db.models.BigAutoField'

    class PretixPluginMeta:
        name = 'PayPal (klassisch, ohne API)'
        author = 'pretix-paypal-standard contributors'
        version = '1.4.0'
        category = 'PAYMENT'
        compatibility = 'pretix>=2026.9.1'
        description = _('Accept payments using PayPal Payments Standard.')

    def ready(self):
        from . import signals  # noqa: F401
