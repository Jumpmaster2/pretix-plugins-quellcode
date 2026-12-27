from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode, urlsplit

import pytest
import requests
from django.core import signing
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils.timezone import now
from pretix.base.models import Event, LogEntry, Order, OrderPayment, OrderRefund

from pretix_paypal_standard.models import PayPalTransaction
from pretix_paypal_standard.payment import IPN_SALT

pytestmark = pytest.mark.django_db


def rejected(shop):
    return shop.payment.order.all_logentries().filter(action_type='pretix_paypal_standard.rejected')


def test_verified_completed(shop, ipn_data, post_ipn, offline_http):
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    shop.payment.order.refresh_from_db()
    assert shop.payment.order.status == Order.STATUS_PAID
    assert shop.payment.info_data['txn_id'] == ipn_data['txn_id']
    assert PayPalTransaction.objects.get(txn_id=ipn_data['txn_id']).payment == shop.payment
    call = offline_http.calls[0].request
    assert call.url == 'https://ipnpb.sandbox.paypal.com/cgi-bin/webscr'
    assert call.body == b'cmd=_notify-validate&' + urlencode(ipn_data).encode()
    assert call.headers['User-Agent'] == 'pretix-paypal-standard/1.0.0'


def test_invalid(shop, ipn_data, post_ipn):
    assert post_ipn(ipn_data, verification='INVALID').status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert rejected(shop).count() == 1
    assert not PayPalTransaction.objects.exists()


@pytest.mark.parametrize('changes', [
    {'mc_gross': '9.99'}, {'mc_gross': 'NaN'}, {'mc_gross': 'Infinity'}, {'mc_gross': 'invalid'},
    {'mc_gross': '-10'}, {'mc_currency': 'USD'}, {'receiver_email': 'wrong@example.org'},
    {'receiver_email': '', 'business': ''}, {'business': 'wrong@example.org'},
    {'txn_id': ''}, {'txn_id': 'a' * 256},
    {'payment_status': 'Unknown'},
])
def test_validation_rejects(shop, ipn_data, post_ipn, changes):
    ipn_data.update(changes)
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert rejected(shop).count() == 1


def test_business_fallback(shop, ipn_data, post_ipn):
    ipn_data.pop('receiver_email')
    ipn_data['business'] = 'Seller@example.org'
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_wrong_provider(client, shop, ipn_data, offline_http):
    shop.payment.provider = 'banktransfer'
    shop.payment.save(update_fields=['provider'])
    assert_local_rejection(client, shop, ipn_data, offline_http)


def test_wrong_event(client, shop, ipn_data, offline_http):
    other = Event.objects.create(organizer=shop.organizer, name='Other Event', slug='other',
                                date_from=shop.event.date_from, currency='EUR', live=True,
                                plugins='pretix_paypal_standard')
    from pretix_paypal_standard.payment import PayPalStandard
    provider = PayPalStandard(other)
    provider.settings.set('mode', 'sandbox')
    provider.settings.set('email', 'seller@example.org')
    assert_local_rejection(client, shop, ipn_data, offline_http,
                           path='/example/other/paypal-standard/ipn/')


def test_double_ipn_is_noop(shop, ipn_data, post_ipn):
    assert post_ipn(ipn_data).status_code == 200
    logs = shop.payment.order.all_logentries().count()
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.order.all_logentries().count() == logs
    assert PayPalTransaction.objects.count() == 1


def test_txn_reuse_on_another_order(shop, ipn_data, post_ipn):
    post_ipn(ipn_data)
    second, _, params = shop.make_payment()
    ipn_data.update(custom=params['custom'], invoice=params['invoice'])
    assert post_ipn(ipn_data).status_code == 200
    second.refresh_from_db()
    assert second.state == OrderPayment.PAYMENT_STATE_PENDING
    assert second.order.all_logentries().filter(action_type='pretix_paypal_standard.rejected').exists()
    assert PayPalTransaction.objects.count() == 1


def test_pending_then_completed_and_late_pending(shop, ipn_data, post_ipn):
    ipn_data.update(payment_status='Pending', pending_reason='echeck')
    post_ipn(ipn_data)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert shop.payment.info_data['pending_reason'] == 'echeck'
    ipn_data.update(payment_status='Completed')
    post_ipn(ipn_data)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    assert shop.payment.info_data['pending_reason'] == ''
    ipn_data['payment_status'] = 'Pending'
    post_ipn(ipn_data)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    assert shop.payment.info_data['payment_status'] == 'Completed'


@pytest.mark.parametrize('status', ['Denied', 'Failed', 'Voided', 'Expired'])
def test_failure_status(shop, ipn_data, post_ipn, status):
    ipn_data['payment_status'] = status
    post_ipn(ipn_data)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_FAILED
    assert shop.payment.info_data['payment_status'] == status
    logs = shop.payment.order.all_logentries().count()
    post_ipn(ipn_data)
    assert shop.payment.order.all_logentries().count() == logs


def test_late_failure_after_completed(shop, ipn_data, post_ipn):
    post_ipn(ipn_data)
    ipn_data['payment_status'] = 'Failed'
    post_ipn(ipn_data)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    assert shop.payment.info_data['payment_status'] == 'Completed'


@pytest.mark.parametrize('status', ['Refunded', 'Reversed'])
def test_external_refund_idempotent(shop, ipn_data, post_ipn, status):
    post_ipn(ipn_data)
    ipn_data.update(payment_status=status, parent_txn_id=ipn_data['txn_id'], txn_id='REFUND-EXAMPLE-1', mc_gross='-10.00')
    assert post_ipn(ipn_data).status_code == 200
    refund = shop.payment.refunds.get()
    assert refund.source == OrderRefund.REFUND_SOURCE_EXTERNAL
    assert refund.amount == Decimal('10.00')
    assert refund.info_data['txn_id'] == ipn_data['txn_id']
    post_ipn(ipn_data)
    assert shop.payment.refunds.count() == 1


def test_partial_refunds_and_cumulative_guard(shop, ipn_data, post_ipn):
    post_ipn(ipn_data)
    ipn_data.update(payment_status='Refunded', parent_txn_id=ipn_data['txn_id'], txn_id='PARTIAL-1', mc_gross='-3.00')
    post_ipn(ipn_data)
    assert shop.payment.refunds.get().amount == Decimal('3')
    ipn_data.update(txn_id='PARTIAL-2', mc_gross='-8.00')
    post_ipn(ipn_data)
    assert shop.payment.refunds.count() == 1
    ipn_data['mc_gross'] = '-7.00'
    post_ipn(ipn_data)
    assert shop.payment.refunds.count() == 2


@pytest.mark.parametrize('changes', [{'parent_txn_id': ''}, {'mc_gross': '10.00'}, {'mc_gross': '-11.00'}])
def test_invalid_refund(shop, ipn_data, post_ipn, changes):
    post_ipn(ipn_data)
    ipn_data.update(payment_status='Refunded', parent_txn_id=ipn_data['txn_id'], txn_id='REFUND-1', mc_gross='-10.00')
    ipn_data.update(changes)
    post_ipn(ipn_data)
    assert not shop.payment.refunds.exists()
    assert rejected(shop).exists()


def test_canceled_reversal_is_logged(shop, ipn_data, post_ipn):
    post_ipn(ipn_data)
    ipn_data.update(payment_status='Canceled_Reversal', txn_id='CANCELED-REVERSAL-1')
    post_ipn(ipn_data)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    assert not shop.payment.refunds.exists()
    assert shop.payment.order.all_logentries().filter(action_type='pretix_paypal_standard.ipn', data__contains='Canceled_Reversal').exists()


def test_live_rejects_test_ipn_and_uses_live_verification(shop, ipn_data, post_ipn, offline_http):
    shop.provider.settings.set('mode', 'live')
    ipn_data['test_ipn'] = '1'
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert offline_http.calls[0].request.url.startswith('https://ipnpb.paypal.com/')
    assert rejected(shop).exists()


@pytest.mark.parametrize('error', [requests.Timeout('example timeout'), requests.ConnectionError('example connection')])
def test_verification_transient_error(shop, ipn_data, post_ipn, error):
    assert post_ipn(ipn_data, exception=error).status_code == 503
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert not PayPalTransaction.objects.exists()


@pytest.mark.parametrize('verification,status', [('unrecognized', 200), ('VERIFIED', 500), ('VERIFIED', 302)])
def test_verification_bad_http_or_response(shop, ipn_data, post_ipn, verification, status):
    response = post_ipn(ipn_data, verification=verification, status=status)
    assert response.status_code in (502, 503)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING


def test_charset_and_verbatim_verification(shop, ipn_data, post_ipn, offline_http):
    ipn_data.update(charset='windows-1252', payer_email='käufer@example.org')
    raw = (urlencode(ipn_data, encoding='windows-1252') + '&item_name=Gr%FC%DFe+%26+mehr').encode('ascii')
    assert post_ipn(ipn_data, raw=raw).status_code == 200
    assert offline_http.calls[0].request.body == b'cmd=_notify-validate&' + raw
    assert shop.payment.info_data['payer_email'] == 'käufer@example.org'


@pytest.mark.parametrize('suffix', ['&mc_gross=10.00', '&charset=not-a-real-charset'])
def test_malformed_form(client, shop, ipn_data, offline_http, suffix):
    assert_local_rejection(client, shop, ipn_data, offline_http,
                           raw=(urlencode(ipn_data) + suffix).encode())


def test_post_only_and_csrf_exempt(shop, ipn_data, offline_http):
    client = Client(enforce_csrf_checks=True)
    path = urlsplit(shop.params['notify_url']).path
    assert client.get(path, secure=True).status_code == 405
    offline_http.add('POST', shop.provider.verification_url, body='VERIFIED')
    assert client.post(path, urlencode(ipn_data), content_type='application/x-www-form-urlencoded', secure=True).status_code == 200
    assert shop.payment.__class__.objects.get(pk=shop.payment.pk).state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_ipn_works_for_unpublished_event(shop, ipn_data, post_ipn):
    shop.event.live = False
    shop.event.testmode = True
    shop.event.save(update_fields=['live', 'testmode'])
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_payment_after_cancel_still_recorded(client, shop, ipn_data, post_ipn):
    client.get(urlsplit(shop.params['cancel_return']).path, secure=True)
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_expired_sold_out_retains_payment(shop, ipn_data, post_ipn):
    shop.payment.order.status = Order.STATUS_EXPIRED
    shop.payment.order.expires = now() - timedelta(days=1)
    shop.payment.order.save(update_fields=['status', 'expires'])
    shop.quota.size = 0
    shop.quota.save(update_fields=['size'])
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    shop.payment.order.refresh_from_db()
    assert shop.payment.order.status == Order.STATUS_EXPIRED
    assert shop.payment.info_data['confirmation_error']
    assert shop.payment.order.all_logentries().filter(action_type='pretix_paypal_standard.confirmation_failed').exists()
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.order.all_logentries().filter(action_type='pretix_paypal_standard.confirmation_failed').count() == 1


def test_refund_status_change_does_not_double_refund(shop, ipn_data, post_ipn):
    post_ipn(ipn_data)
    ipn_data.update(payment_status='Reversed', parent_txn_id=ipn_data['txn_id'], txn_id='REFUND-STATUS-CHANGE', mc_gross='-3.00')
    assert post_ipn(ipn_data).status_code == 200
    ipn_data['payment_status'] = 'Refunded'
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.refunds.count() == 1
    assert shop.payment.refunds.get().amount == Decimal('3.00')


def test_refund_before_original_ipn_is_retried(shop, ipn_data, post_ipn):
    original = ipn_data.copy()
    ipn_data.update(payment_status='Refunded', parent_txn_id=ipn_data['txn_id'], txn_id='EARLY-REFUND', mc_gross='-10.00')
    assert post_ipn(ipn_data).status_code == 503
    assert not shop.payment.refunds.exists()
    assert post_ipn(original).status_code == 200
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.refunds.count() == 1


def test_unknown_reference_does_not_log(client, shop, ipn_data, offline_http):
    ipn_data.update(custom='wrong', invoice='wrong')
    assert_local_rejection(client, shop, ipn_data, offline_http)


@pytest.mark.parametrize('size,expected_status', [(0, 400), (64 * 1024 + 1, 413), (3 * 1024 * 1024, 413)])
def test_invalid_body_size_does_not_contact_paypal(client, shop, offline_http, size, expected_status):
    path = urlsplit(shop.params['notify_url']).path
    response = client.post(path, data=b'x' * size,
                           content_type='application/x-www-form-urlencoded', secure=True)
    assert response.status_code == expected_status
    assert len(offline_http.calls) == 0
    shop.payment.refresh_from_db()
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING


def test_body_at_size_limit_is_verified(shop, ipn_data, post_ipn, offline_http):
    from pretix_paypal_standard.views import MAX_IPN_BODY_SIZE

    raw = urlencode(ipn_data).encode() + b'&padding='
    raw += b'x' * (MAX_IPN_BODY_SIZE - len(raw))
    assert len(raw) == 64 * 1024
    assert post_ipn(ipn_data, raw=raw).status_code == 200
    assert offline_http.calls[0].request.body == b'cmd=_notify-validate&' + raw
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED



def assert_local_rejection(client, shop, data, offline_http, path=None, raw=None):
    # The parallel upstream paypal2 response hook initializes its own default
    # on its first request; do that unrelated setup before measuring writes.
    from pretix.plugins.paypal2.payment import PaypalMethod
    PaypalMethod(shop.event)
    logs_before = LogEntry.objects.count()
    with CaptureQueriesContext(connection) as queries:
        response = client.post(path or urlsplit(shop.params['notify_url']).path,
                               data=raw if raw is not None else urlencode(data).encode(),
                               content_type='application/x-www-form-urlencoded', secure=True)
    assert response.status_code == 200
    assert response.content == b'Ignored'
    assert len(offline_http.calls) == 0
    assert LogEntry.objects.count() == logs_before
    assert not [q['sql'] for q in queries if q['sql'].lstrip().lower().startswith(('insert', 'update', 'delete'))]
    shop.payment.refresh_from_db()
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert not PayPalTransaction.objects.exists()


@pytest.mark.parametrize('reference_case', [
    'missing_custom', 'forged_invoice', 'missing_invoice', 'mismatched_invoice',
    'stored_invoice_changed', 'unknown_payment', 'wrong_signature_salt',
])
def test_local_reference_gate(client, shop, ipn_data, offline_http, caplog, monkeypatch, reference_case):
    from pretix_paypal_standard import views

    def premature_provider(event):
        pytest.fail('Provider must not be created before local authentication')

    monkeypatch.setattr(views, 'PayPalStandard', premature_provider)
    if reference_case == 'missing_custom':
        ipn_data.pop('custom')
    elif reference_case == 'forged_invoice':
        ipn_data.update(custom='forged', invoice=f'ps-{shop.event.pk}-{shop.payment.pk}-' + 'a' * 32)
    elif reference_case == 'missing_invoice':
        ipn_data.pop('invoice')
    elif reference_case == 'mismatched_invoice':
        ipn_data['invoice'] += '-modified'
    elif reference_case == 'stored_invoice_changed':
        shop.payment.info_data = {'invoice': 'changed'}
        shop.payment.save(update_fields=['info'])
    elif reference_case == 'unknown_payment':
        ipn_data['custom'] = signing.dumps([shop.event.pk, shop.payment.pk + 100, ipn_data['invoice']], salt=IPN_SALT)
    elif reference_case == 'wrong_signature_salt':
        ipn_data['custom'] = signing.dumps([shop.event.pk, shop.payment.pk, ipn_data['invoice']], salt='wrong')
    assert_local_rejection(client, shop, ipn_data, offline_http)
    warnings = [r.getMessage() for r in caplog.records if r.name == 'pretix_paypal_standard.views']
    assert warnings == ['PayPal Standard IPN ignored: invalid local reference or body']


@pytest.mark.parametrize('raw', [b'charset=not-a-charset', b'charset=utf-8&payer_email=%FF'])
def test_bad_body_is_ignored_locally(client, shop, ipn_data, offline_http, raw):
    assert_local_rejection(client, shop, ipn_data, offline_http, raw=raw)


def test_invalid_logging_is_limited_per_payment(shop, ipn_data, post_ipn):
    assert post_ipn(ipn_data, verification='INVALID').status_code == 200
    assert post_ipn(ipn_data, verification='INVALID').status_code == 200
    assert rejected(shop).count() == 1
    # A different attempt on the same order has an independent limit.
    second = shop.payment.order.payments.create(provider='paypal_standard', amount=shop.payment.amount, state='created')
    from urllib.parse import parse_qs
    params = parse_qs(urlsplit(shop.provider.execute_payment(shop.request, second)).query)
    ipn_data.update(custom=params['custom'][0], invoice=params['invoice'][0])
    assert post_ipn(ipn_data, verification='INVALID').status_code == 200
    assert rejected(shop).count() == 2


def test_invalid_logging_window_and_verified_not_suppressed(shop, ipn_data, post_ipn, monkeypatch):
    from pretix_paypal_standard import views

    assert post_ipn(ipn_data, verification='INVALID').status_code == 200
    later = now() + timedelta(minutes=11)
    monkeypatch.setattr(views, 'now', lambda: later)
    assert post_ipn(ipn_data, verification='INVALID').status_code == 200
    assert rejected(shop).count() == 2
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_additional_receiver_email(shop, ipn_data, post_ipn):
    shop.provider.settings.set('additional_emails', 'primary@example.org\nother@example.org')
    ipn_data.update(receiver_email='PRIMARY@EXAMPLE.ORG', business='Seller@Example.org')
    post_ipn(ipn_data)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


def test_unknown_additional_receiver_is_logged_without_address(shop, ipn_data, post_ipn):
    shop.provider.settings.set('additional_emails', 'primary@example.org')
    ipn_data.update(receiver_email='unknown@example.org', business='seller@example.org')
    post_ipn(ipn_data)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
    entry = rejected(shop).get()
    assert entry.parsed_data['mismatch_fields'] == ['receiver_email']
    assert 'unknown@example.org' not in entry.data
    assert 'seller@example.org' not in entry.data


def test_empty_additional_emails(shop, ipn_data, post_ipn):
    shop.provider.settings.set('additional_emails', '')
    ipn_data.update(receiver_email='other@example.org', business='seller@example.org')
    post_ipn(ipn_data)
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
