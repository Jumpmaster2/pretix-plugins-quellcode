from decimal import Decimal
from importlib.metadata import entry_points
from urllib.parse import parse_qs, urlsplit

import pytest
from django import forms
from django.core import signing
from django.core.exceptions import ValidationError
from django.utils.translation import override
from pretix.base.models import Event, Order, OrderFee, OrderPayment
from pretix.base.payment import BasePaymentProvider, PaymentException
from pretix.multidomain.models import KnownDomain

from pretix_paypal_standard.payment import BROWSER_SALT, IPN_SALT, PayPalStandard

pytestmark = pytest.mark.django_db


def test_registration_and_parallel_paypal2(shop):
    providers = shop.event.get_payment_providers()
    assert isinstance(providers['paypal_standard'], PayPalStandard)
    assert 'paypal' in providers
    assert str(providers['paypal_standard'].public_name) == 'PayPal'
    assert any(ep.module == 'pretix_paypal_standard' for ep in entry_points(group='pretix.plugin'))


def test_redirect_parameters(shop):
    p = shop.params
    assert shop.url.startswith('https://www.sandbox.paypal.com/cgi-bin/webscr?')
    assert p['cmd'] == '_xclick'
    assert p['business'] == 'seller@example.org'
    assert p['item_name'] == f'Example Event {shop.payment.order.code}'
    assert p['amount'] == '10.00'
    assert p['currency_code'] == 'EUR'
    assert p['lc'] == 'DE'
    assert (p['no_shipping'], p['no_note'], p['charset']) == ('1', '1', 'utf-8')
    assert signing.loads(p['custom'], salt=IPN_SALT) == [shop.event.pk, shop.payment.pk, p['invoice']]
    assert len(p['custom']) <= 256
    for key in ('return', 'cancel_return', 'notify_url'):
        assert p[key].startswith('https://tickets.example.org/example/tickets/paypal-standard/')
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING


def test_stable_invoice_unique_attempt_and_prefix(shop):
    shop.provider.settings.set('item_prefix', 'Example prefix')
    retry = shop.provider.execute_payment(shop.request, shop.payment)
    assert parse_qs(urlsplit(retry).query)['invoice'] == [shop.params['invoice']]
    assert parse_qs(urlsplit(retry).query)['item_name'][0].startswith('Example prefix Example Event ')
    _, _, second = shop.make_payment()
    assert second['invoice'] != shop.params['invoice']


def test_live_endpoints_and_no_testmode_override(shop):
    shop.provider.settings.set('mode', 'live')
    shop.event.testmode = True
    assert shop.provider.execute_payment(shop.request, shop.payment).startswith('https://www.paypal.com/')
    assert shop.provider.verification_url == 'https://ipnpb.paypal.com/cgi-bin/webscr'
    assert 'Real payments' in str(shop.provider.test_mode_message)


def test_settings_and_inherited_fees(shop):
    fields = shop.provider.settings_form_fields
    assert {'email', 'mode', 'item_prefix', '_enabled', '_fee_abs', '_fee_percent', '_fee_reverse_calc'} <= fields.keys()
    base = BasePaymentProvider.settings_form_fields.fget(shop.provider)
    assert all(type(fields[key]) is type(field) for key, field in base.items())
    form = forms.Form()
    form.fields = fields
    assert isinstance(form.fields['email'], forms.EmailField)
    with pytest.raises(ValidationError):
        fields['email'].clean('invalid-address')
    with pytest.raises(ValidationError):
        fields['email'].clean('')
    assert fields['email'].clean('seller@example.org') == 'seller@example.org'
    with pytest.raises(ValidationError):
        fields['mode'].clean('other')
    assert fields['mode'].initial == 'live'
    assert 'manually' in str(fields['email'].help_text)
    assert 'IPN' in str(fields['email'].help_text)


@pytest.mark.parametrize('reverse,expected', [(False, Decimal('1.50')), (True, Decimal('1.53'))])
def test_fee_calculation_inherited(shop, reverse, expected):
    shop.provider.settings.set('_fee_abs', Decimal('1.00'))
    shop.provider.settings.set('_fee_percent', Decimal('2.00'))
    shop.provider.settings.set('_fee_reverse_calc', reverse)
    assert shop.provider.calculate_fee(Decimal('25.00')) == expected
    assert PayPalStandard.calculate_fee is BasePaymentProvider.calculate_fee


def test_fee_in_redirect_and_ipn(shop, ipn_data, post_ipn):
    shop.provider.settings.set('_fee_abs', Decimal('0.75'))
    shop.provider.settings.set('_fee_percent', Decimal('2.5'))
    shop.provider.settings.set('_fee_reverse_calc', False)
    fee = shop.provider.calculate_fee(Decimal('10.00'))
    assert fee == Decimal('1.00')
    payment, _, params = shop.make_payment(Decimal('10.00') + fee)
    payment.order.fees.create(fee_type=OrderFee.FEE_TYPE_PAYMENT, value=fee, description='PayPal')
    assert params['amount'] == '11.00'
    ipn_data.update(custom=params['custom'], invoice=params['invoice'])
    assert post_ipn(ipn_data).status_code == 200  # 10.00 excludes the fee
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_PENDING
    ipn_data['mc_gross'] = '11.00'
    assert post_ipn(ipn_data).status_code == 200
    payment.refresh_from_db()
    payment.order.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    assert payment.order.status == Order.STATUS_PAID


@pytest.mark.parametrize('mode', ['organizer', 'event'])
def test_custom_domains(client, shop, ipn_data, post_ipn, mode):
    KnownDomain.objects.create(domainname='shop.example.org', organizer=shop.organizer,
                               event=shop.event if mode == 'event' else None, mode=mode)
    # Resolve against fresh instances rather than any cached pre-domain reverse.
    shop.event = Event.objects.get(pk=shop.event.pk)
    shop.provider = PayPalStandard(shop.event)
    params = {key: values[0] for key, values in parse_qs(urlsplit(shop.provider.execute_payment(shop.request, shop.payment)).query).items()}
    for key in ('return', 'cancel_return', 'notify_url'):
        target = urlsplit(params[key])
        assert target.netloc == 'shop.example.org'
        assert target.path.startswith('/tickets/' if mode == 'organizer' else '/paypal-standard/')
    assert post_ipn(ipn_data, url=params['notify_url']).status_code == 200
    response = client.get(urlsplit(params['return']).path, HTTP_HOST='shop.example.org', secure=True)
    assert response.status_code == 302
    assert urlsplit(response.url).netloc == 'shop.example.org'


def test_return_without_ipn(client, shop):
    response = client.get(urlsplit(shop.params['return']).path, secure=True)
    shop.payment.refresh_from_db()
    shop.payment.order.refresh_from_db()
    assert response.status_code == 200
    assert b'fa-spinner fa-spin fa-3x' in response.content and shop.payment.order.code.encode() in response.content
    assert b'aria-live="polite"' in response.content
    assert b'<script>' not in response.content
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert shop.payment.order.status == Order.STATUS_PENDING
    assert not list(response.wsgi_request._messages)


def test_cancel_and_retry(client, shop):
    response = client.get(urlsplit(shop.params['cancel_return']).path, secure=True)
    assert response.status_code == 302
    shop.payment.refresh_from_db()
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_FAILED
    assert shop.payment.order.status == Order.STATUS_PENDING
    assert shop.payment.order.all_logentries().filter(action_type='pretix_paypal_standard.canceled').count() == 1
    assert client.get(urlsplit(shop.params['cancel_return']).path, secure=True).status_code == 302
    assert shop.payment.order.all_logentries().filter(action_type='pretix_paypal_standard.canceled').count() == 1
    assert shop.provider.payment_prepare(shop.request, shop.payment)
    # pretix creates a fresh OrderPayment for the new attempt.
    payment, _, params = shop.make_payment()
    assert payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert params['invoice'] != shop.params['invoice']


def test_cancel_after_completed_does_not_fail(client, shop, ipn_data, post_ipn):
    post_ipn(ipn_data)
    client.get(urlsplit(shop.params['cancel_return']).path, secure=True)
    shop.payment.refresh_from_db()
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_browser_tokens_reject_tampering_and_wrong_purpose(client, shop):
    for token in ('modified', shop.params['custom'], signing.dumps([shop.event.pk + 1, shop.payment.pk, shop.params['invoice']], salt=BROWSER_SALT)):
        assert client.get(f'/example/tickets/paypal-standard/cancel/{token}/', secure=True).status_code == 404
    shop.payment.refresh_from_db()
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING


def test_templates_escape_data_and_refunds_disabled(shop):
    shop.payment.info_data = {'txn_id': 'EXAMPLE-TXN', 'payer_email': '<script>example</script>',
                              'payment_status': 'Pending', 'pending_reason': 'echeck', 'confirmation_error': 'Example review'}
    for renderer in (shop.provider.payment_pending_render, shop.provider.payment_control_render):
        html = renderer(shop.request, shop.payment)
        assert 'EXAMPLE-TXN' in html and 'echeck' in html and 'Pending' in html
        assert '<script>' not in html and '&lt;script&gt;' in html
    assert 'manual review' in shop.provider.payment_control_render(shop.request, shop.payment)
    assert 'redirected to PayPal' in shop.provider.checkout_confirm_render(shop.request)
    assert not shop.provider.payment_refund_supported(shop.payment)
    assert not shop.provider.payment_partial_refund_supported(shop.payment)


def test_missing_settings_and_finished_attempt(shop):
    shop.provider.settings.set('email', '')
    with pytest.raises(PaymentException):
        shop.provider.execute_payment(shop.request, shop.payment)
    shop.provider.settings.set('email', 'seller@example.org')
    shop.payment.state = OrderPayment.PAYMENT_STATE_FAILED
    shop.payment.save(update_fields=['state'])
    with pytest.raises(PaymentException):
        shop.provider.execute_payment(shop.request, shop.payment)


def test_german_translation(shop):
    with override('de'):
        assert str(shop.provider.settings_form_fields['email'].label) == 'PayPal-E-Mail-Adresse des Empfängers'
        assert 'Bestätigung' in shop.provider.payment_pending_render(shop.request, shop.payment)


@pytest.mark.parametrize('email,valid', [('seller@example.org', True), ('', False), ('not-an-email', False)])
def test_pretix_provider_settings_form(shop, email, valid):
    from collections import OrderedDict
    from pretix.control.forms.event import ProviderForm

    prefix = shop.provider.settings.get_prefix()
    form = ProviderForm(obj=shop.event, settingspref=prefix, provider=shop.provider, data={
        prefix + '_enabled': 'on', prefix + 'email': email, prefix + 'mode': 'sandbox',
        prefix + '_restrict_to_sales_channels': ['web'], prefix + '_fee_abs': '0.75',
        prefix + '_fee_percent': '2.5',
    })
    form.fields = OrderedDict((prefix + key, field) for key, field in shop.provider.settings_form_fields.items())
    form.prepare_fields()
    assert form.is_valid() == valid, form.errors
    if valid:
        form.save()
        fresh = PayPalStandard(Event.objects.get(pk=shop.event.pk))
        assert fresh.settings.get('_fee_abs', as_type=Decimal) == Decimal('0.75')
        assert fresh.settings.get('_fee_percent', as_type=Decimal) == Decimal('2.5')
    else:
        assert prefix + 'email' in form.errors


@pytest.mark.parametrize('language,expected', [('de-informal', 'DE'), ('en', 'US'), ('en-GB', 'GB')])
def test_paypal_locale_country_code(shop, language, expected):
    shop.request.LANGUAGE_CODE = language
    url = shop.provider.execute_payment(shop.request, shop.payment)
    assert parse_qs(urlsplit(url).query)['lc'] == [expected]


@pytest.mark.parametrize('pretix_version', ['2026.9.1', '2026.10.0', '2027.1.0'])
def test_plugin_compatibility_does_not_exit_after_updates(monkeypatch, pretix_version):
    import pretix_paypal_standard
    from pretix.base import plugins
    from pretix_paypal_standard.apps import PaypalStandardConfig

    original_version = plugins.metadata.version
    monkeypatch.delenv('PRETIX_IGNORE_CONFLICTS', raising=False)
    monkeypatch.setattr(plugins.metadata, 'version', lambda name: (
        pretix_version if name == 'pretix' else original_version(name)
    ))
    config = PaypalStandardConfig('pretix_paypal_standard', pretix_paypal_standard)
    assert config.PretixPluginMeta.compatibility == 'pretix>=2026.9.1'


def test_wait_status_and_tokens(client, shop):
    path = urlsplit(shop.params['return']).path.replace('/return/', '/status/')
    assert client.get(path, secure=True).json() == {'status': 'pending'}
    assert client.get(path.replace(path.split('/')[-2], 'invalid'), secure=True).status_code == 404
    for state, expected in [(OrderPayment.PAYMENT_STATE_CONFIRMED, 'paid'), (OrderPayment.PAYMENT_STATE_FAILED, 'failed')]:
        shop.payment.state = state
        shop.payment.save(update_fields=['state'])
        assert client.get(path, secure=True).json() == {'status': expected}
        assert client.get(urlsplit(shop.params['return']).path, secure=True).status_code == 302


def test_pending_hides_empty_fields(shop):
    html = shop.provider.payment_pending_render(shop.request, shop.payment)
    assert 'Transaction ID' not in html and 'Payer email' not in html


def test_wait_refresh_limit(client, shop):
    path = urlsplit(shop.params['return']).path
    assert b'elapsed=60' in client.get(path + '?elapsed=55', secure=True).content
    content = client.get(path + '?elapsed=60', secure=True).content
    assert b'http-equiv="refresh"' not in content


def test_wheel_contains_wait_script(tmp_path):
    import subprocess
    import sys
    from zipfile import ZipFile
    subprocess.run([sys.executable, '-m', 'pip', 'wheel', '--no-index', '--no-deps',
                    '--no-build-isolation', '-w', str(tmp_path), '.'], check=True, capture_output=True)
    wheel = next(tmp_path.glob('*.whl'))
    with ZipFile(wheel) as archive:
        assert 'pretix_paypal_standard/static/pretix_paypal_standard/wait.js' in archive.namelist()
        assert 'pretix_paypal_standard/static/pretix_paypal_standard/wait.css' in archive.namelist()


def test_wait_german_money_and_order_label(client, shop):
    from decimal import Decimal
    shop.payment.amount = Decimal('1.39')
    shop.payment.save(update_fields=['amount'])
    with override('de'):
        response = client.get(urlsplit(shop.params['return']).path, secure=True, HTTP_ACCEPT_LANGUAGE='de')
    content = response.content.decode()
    assert 'Bestellung ' + shop.payment.order.code in content
    assert '1,39' in content and '€' in content
    assert '1.39 EUR' not in content


@pytest.mark.parametrize('language, expected', [
    ('de-informal', 'Nach Abschluss deiner Bestellung wirst du zu PayPal weitergeleitet, um deine Zahlung abzuschließen.'),
    ('de', 'Nach Abschluss Ihrer Bestellung werden Sie zu PayPal weitergeleitet, um Ihre Zahlung abzuschließen.'),
])
def test_checkout_german_address(shop, language, expected):
    with override(language):
        html = shop.provider.checkout_confirm_render(shop.request)
    assert expected in html
    assert 'IPN' not in html


def test_additional_emails_validation(shop):
    from django.core.exceptions import ValidationError

    field = shop.provider.settings_form_fields['additional_emails']
    value = 'one@example.org, two@example.org\nthree@example.org four@example.org'
    assert field.clean(value) == value
    assert field.clean('') == ''
    with pytest.raises(ValidationError, match='invalid-address'):
        field.clean('one@example.org, invalid-address')
