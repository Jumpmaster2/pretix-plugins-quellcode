from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _
from pretix.base.logentrytypes import OrderLogEntryType, log_entry_types
from pretix.base.signals import register_payment_providers


@receiver(register_payment_providers, dispatch_uid='pretix_paypal_standard.provider')
def register_payment_provider(sender, **kwargs):
    from .payment import PayPalStandard
    return PayPalStandard


@log_entry_types.new_from_dict({
    'pretix_paypal_standard.ipn': _('PayPal Standard reported {status} (transaction {txn_id}).'),
    'pretix_paypal_standard.rejected': _('PayPal Standard IPN rejected: {reason}.'),
    'pretix_paypal_standard.confirmation_failed': _('PayPal received the money, but the order could not be marked as paid: {reason}. Manual review is required.'),
    'pretix_paypal_standard.canceled': _('The buyer canceled the PayPal Standard payment.'),
})
class PayPalStandardLogEntryType(OrderLogEntryType):
    def shred_pii(self, logentry):
        # Keep valid JSON for LogEntry.data, which is NOT NULL in 2026.9.1.
        logentry.data = '{}'
