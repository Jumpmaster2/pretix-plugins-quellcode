from collections import OrderedDict
import re
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

from django import forms
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import get_template
from django.utils.translation import gettext_lazy as _
from pretix.base.models import OrderPayment
from pretix.base.payment import BasePaymentProvider, PaymentException
from pretix.helpers import OF_SELF
from pretix.multidomain.urlreverse import eventreverse_absolute

IPN_SALT = 'pretix_paypal_standard.ipn.v1'
BROWSER_SALT = 'pretix_paypal_standard.browser.v1'
WEBSITE_SALT = 'pretix_paypal_standard.website.v1'
DEFAULT_WEBSITE_ORDER_URLS = {
    'maiexpress': 'https://maiexpress.de/mitglieder/bestellung/{event}/{code}',
}


def website_order_url(payment):
    mappings = getattr(settings, 'PAYPAL_STANDARD_WEBSITE_ORDER_URLS', DEFAULT_WEBSITE_ORDER_URLS)
    if not isinstance(mappings, dict):
        return None
    template = mappings.get(payment.order.event.organizer.slug)
    if not isinstance(template, str):
        return None
    try:
        url = template.format(event=quote(payment.order.event.slug, safe=''),
                              code=quote(payment.order.code, safe=''))
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or any(c.isspace() or ord(c) < 32 for c in url)
                or '\\' in url):
            return None
        parsed.port  # Reject invalid port specifications as unconfigured.
    except (ValueError, KeyError, IndexError, AttributeError):
        return None
    return url


def website_start_url(payment):
    if (payment.provider != 'paypal_standard' or payment.state != OrderPayment.PAYMENT_STATE_CREATED
            or not website_order_url(payment)):
        return None
    token = signing.dumps([payment.order.event_id, payment.pk], salt=WEBSITE_SALT)
    return eventreverse_absolute(payment.order.event, 'plugins:pretix_paypal_standard:website',
                                 kwargs={'token': token})


def split_emails(value):
    return [email for email in re.split(r'[,\s]+', value or '') if email]


class AdditionalEmailsField(forms.CharField):
    def clean(self, value):
        value = super().clean(value)
        for email in split_emails(value):
            try:
                validate_email(email)
            except ValidationError:
                raise ValidationError(_('Invalid email address: %(email)s'), params={'email': email})
        return value


class PayPalStandard(BasePaymentProvider):
    identifier = 'paypal_standard'
    verbose_name = _('PayPal (classic, without API)')
    public_name = _('PayPal')
    execute_payment_needs_user = True
    abort_pending_allowed = True

    @property
    def settings_form_fields(self):
        fields = OrderedDict(super().settings_form_fields)
        fields.update([
            ('email', forms.EmailField(
                label=_('PayPal receiver email address'),
                help_text=_('Refunds must be made manually in PayPal. Payment confirmation is received by IPN; the shop must be publicly reachable.'),
            )),
            ('additional_emails', AdditionalEmailsField(
                label=_('Further email addresses of the same PayPal account'),
                help_text=_('One per line. IPNs whose receiver email is one of these addresses are accepted as well (PayPal sends the primary address of the account as receiver email).'),
                required=False, widget=forms.Textarea,
            )),
            ('mode', forms.ChoiceField(label=_('Mode'), initial='live', choices=[
                ('live', _('Live')), ('sandbox', _('Sandbox')),
            ])),
            ('item_prefix', forms.CharField(label=_('Item name prefix'), required=False)),
        ])
        return fields

    @property
    def accepted_emails(self):
        emails = split_emails(self.settings.get('additional_emails'))
        emails.append(self.settings.get('email') or '')
        return {email.strip().casefold() for email in emails if email.strip()}

    @property
    def sandbox(self):
        return self.settings.get('mode', default='live') == 'sandbox'

    @property
    def webscr_url(self):
        host = 'www.sandbox.paypal.com' if self.sandbox else 'www.paypal.com'
        return f'https://{host}/cgi-bin/webscr'

    @property
    def verification_url(self):
        host = 'ipnpb.sandbox.paypal.com' if self.sandbox else 'ipnpb.paypal.com'
        return f'https://{host}/cgi-bin/webscr'

    @property
    def test_mode_message(self):
        if self.sandbox:
            return _('PayPal sandbox is enabled. No real money will be transferred.')
        return _('PayPal live mode is enabled, even if this event is in test mode. Real payments will be made.')

    def order_pending_mail_render(self, order, payment):
        return _(
            'You have chosen PayPal as your payment method. If you have completed the '
            'payment at PayPal, there is nothing else you need to do: you will shortly '
            'receive a second email with the payment confirmation and your ticket.'
        )

    def checkout_prepare(self, request, cart):
        return True

    def payment_prepare(self, request, payment):
        return True

    def payment_is_valid_session(self, request):
        return True

    def payment_form_render(self, request, total, order=None):
        return self.checkout_confirm_render(request, order)

    def checkout_confirm_render(self, request, order=None, info_data=None):
        return get_template('pretix_paypal_standard/checkout.html').render({}, request)

    def execute_payment(self, request, payment):
        if not self.settings.get('email'):
            raise PaymentException(_('Please configure a PayPal receiver email address.'))
        with transaction.atomic():
            payment = OrderPayment.objects.select_for_update(of=OF_SELF).get(
                pk=payment.pk, order__event=self.event, provider=self.identifier,
            )
            if payment.state not in (OrderPayment.PAYMENT_STATE_CREATED, OrderPayment.PAYMENT_STATE_PENDING):
                raise PaymentException(_('This payment attempt is no longer available.'))
            data = payment.info_data
            if data.get('website') is not True:
                for previous in payment.order.payments.filter(provider=self.identifier, pk__lt=payment.pk):
                    if previous.info_data.get('website') is True:
                        data['website'] = True
                        break
            if 'invoice' not in data:
                data['invoice'] = f'ps-{self.event.pk}-{payment.pk}-{uuid4().hex}'
            payment.info_data = data
            payment.state = OrderPayment.PAYMENT_STATE_PENDING
            payment.save(update_fields=['info', 'state'])

        reference = [self.event.pk, payment.pk, data['invoice']]
        custom = signing.dumps(reference, salt=IPN_SALT)
        browser_token = signing.dumps(reference, salt=BROWSER_SALT)
        callback = lambda name: eventreverse_absolute(
            self.event, f'plugins:pretix_paypal_standard:{name}', kwargs={'token': browser_token},
        )
        language = (getattr(request, 'LANGUAGE_CODE', None) or payment.order.locale or 'en').replace('_', '-').lower()
        # Standard's lc is a country code. A bare language (or de-informal)
        # is not a country; use DE for German and US as the English fallback.
        parts = language.split('-')
        locale = parts[1].upper() if len(parts) > 1 and len(parts[1]) == 2 else {
            'de': 'DE', 'en': 'US', 'fr': 'FR', 'es': 'ES', 'it': 'IT',
            'nl': 'NL', 'pl': 'PL', 'pt': 'PT', 'ja': 'JP', 'zh': 'CN',
        }.get(parts[0], 'US')
        params = {
            'cmd': '_xclick',
            'business': self.settings.get('email').strip(),
            'item_name': ' '.join(filter(None, [self.settings.get('item_prefix'), str(self.event.name), payment.order.code]))[:127],
            'amount': format(payment.amount, 'f'),
            'currency_code': self.event.currency,
            'invoice': data['invoice'],
            'custom': custom,
            'no_shipping': '1', 'no_note': '1', 'charset': 'utf-8',
            'return': callback('return'), 'cancel_return': callback('cancel'),
            'notify_url': eventreverse_absolute(self.event, 'plugins:pretix_paypal_standard:ipn'),
            'lc': locale,
        }
        return self.webscr_url + '?' + urlencode(params)

    def payment_pending_render(self, request, payment):
        return get_template('pretix_paypal_standard/pending.html').render({'payment': payment, 'data': payment.info_data}, request)

    def payment_control_render(self, request, payment):
        return get_template('pretix_paypal_standard/control.html').render({'payment': payment, 'data': payment.info_data}, request)

    def matching_id(self, payment):
        return payment.info_data.get('txn_id')

    def payment_refund_supported(self, payment):
        return False

    def payment_partial_refund_supported(self, payment):
        return False
