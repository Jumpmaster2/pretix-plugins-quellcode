from datetime import timedelta
from unittest.mock import PropertyMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core import signing
from django.utils.timezone import now
from pretix.base.models import Event, Order, OrderPayment
from pretix.base.payment import PaymentException

from pretix_paypal_standard.payment import (
    BROWSER_SALT, WEBSITE_SALT, PayPalStandard, website_order_url, website_start_url,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def website_shop(shop, settings):
    settings.PAYPAL_STANDARD_WEBSITE_ORDER_URLS = {
        'example': 'https://maiexpress.de/mitglieder/bestellung/{event}/{code}',
    }
    shop.payment.state = OrderPayment.PAYMENT_STATE_CREATED
    shop.payment.save(update_fields=['state'])
    return shop


def start(client, shop, suffix='', **extra):
    return client.get(urlsplit(website_start_url(shop.payment)).path + suffix, secure=True, **extra)


def assert_unchanged(payment, before):
    payment.refresh_from_db()
    assert (payment.state, payment.process_initiated, payment.info_data) == before


def snapshot(payment):
    return payment.state, payment.process_initiated, payment.info_data


def test_website_start_and_second_click(client, website_shop):
    shop = website_shop
    url = website_start_url(shop.payment)
    token = urlsplit(url).path.split('/')[-2]
    assert signing.loads(token, salt=WEBSITE_SALT) == [shop.event.pk, shop.payment.pk]
    response = start(client, shop)
    assert response.status_code == 302
    assert response['Cache-Control'] == 'no-store'
    assert response['Referrer-Policy'] == 'no-referrer'
    params = parse_qs(urlsplit(response.url).query)
    assert urlsplit(response.url).netloc == 'www.sandbox.paypal.com'
    for key in ('cmd', 'business', 'item_name', 'amount', 'currency_code', 'invoice',
                'no_shipping', 'no_note', 'charset', 'notify_url'):
        assert params[key] == [shop.params[key]]
    assert params['lc'] == ['US']
    from pretix_paypal_standard.payment import IPN_SALT
    reference = [shop.event.pk, shop.payment.pk, shop.params['invoice']]
    assert signing.loads(params['custom'][0], salt=IPN_SALT) == reference
    for key in ('return', 'cancel_return'):
        assert signing.loads(urlsplit(params[key][0]).path.split('/')[-2], salt=BROWSER_SALT) == reference
    shop.payment.refresh_from_db()
    assert shop.payment.process_initiated
    assert shop.payment.info_data['website'] is True
    assert shop.payment.info_data['invoice'] == shop.params['invoice']
    before = snapshot(shop.payment)
    response = client.get(urlsplit(url).path, secure=True)
    assert response.url == website_order_url(shop.payment) + '?zahlung=nicht-moeglich'
    assert_unchanged(shop.payment, before)


@pytest.mark.parametrize('status', [Order.STATUS_PAID, Order.STATUS_CANCELED, Order.STATUS_EXPIRED])
def test_unpayable_orders(client, website_shop, status):
    shop = website_shop
    shop.payment.order.status = status
    shop.payment.order.save(update_fields=['status'])
    shop.event.settings.payment_term_accept_late = False
    before = snapshot(shop.payment)
    assert start(client, shop).url.endswith('?zahlung=nicht-moeglich')
    assert_unchanged(shop.payment, before)


def test_expired_but_payable(client, website_shop):
    shop = website_shop
    shop.payment.order.status = Order.STATUS_EXPIRED
    shop.payment.order.save(update_fields=['status'])
    shop.event.settings.payment_term_accept_late = True
    assert start(client, shop).url.startswith(shop.provider.webscr_url)


@pytest.mark.parametrize('reason', ['disabled', 'approval', 'deadline', 'exception'])
def test_rejected_start_has_no_side_effects(client, website_shop, reason):
    shop = website_shop
    if reason == 'disabled':
        shop.provider.settings.set('_enabled', False)
    elif reason == 'approval':
        shop.payment.order.require_approval = True
        shop.payment.order.save(update_fields=['require_approval'])
    before = snapshot(shop.payment)
    if reason == 'deadline':
        with patch.object(Order, 'payment_term_last', new_callable=PropertyMock,
                          return_value=now() - timedelta(days=1)):
            response = start(client, shop)
    elif reason == 'exception':
        original = PayPalStandard.execute_payment

        def fail_after_execution(provider, request, payment):
            original(provider, request, payment)
            raise PaymentException('Test failure')

        with patch.object(PayPalStandard, 'execute_payment', fail_after_execution):
            response = start(client, shop)
    else:
        response = start(client, shop)
    assert response.url.endswith('?zahlung=nicht-moeglich')
    assert_unchanged(shop.payment, before)
    assert not list(response.wsgi_request._messages)


@pytest.mark.parametrize('kind', ['invalid', 'event', 'salt', 'browser', 'provider'])
def test_start_bad_reference(client, website_shop, kind):
    shop = website_shop
    reference = [shop.event.pk, shop.payment.pk]
    if kind == 'event':
        reference[0] += 1
    token = signing.dumps(reference, salt=BROWSER_SALT if kind == 'salt' else WEBSITE_SALT)
    if kind == 'invalid':
        token = 'broken'
    if kind == 'browser':
        token = urlsplit(shop.params['return']).path.split('/')[-2]
    if kind == 'provider':
        shop.payment.provider = 'other'
        shop.payment.save(update_fields=['provider'])
    before = snapshot(shop.payment)
    response = client.get(f'/example/tickets/paypal-standard/website/{token}/', secure=True)
    assert response.status_code == 404
    assert_unchanged(shop.payment, before)


def test_other_event_and_unpublished(client, website_shop):
    shop = website_shop
    token = signing.dumps([shop.event.pk, shop.payment.pk], salt=WEBSITE_SALT)
    Event.objects.create(organizer=shop.organizer, name='Other', slug='other',
                         date_from=now(), live=True, plugins='pretix_paypal_standard')
    assert client.get(f'/example/other/paypal-standard/website/{token}/', secure=True).status_code == 404
    shop.event.live = False
    shop.event.save(update_fields=['live'])
    before = snapshot(shop.payment)
    assert start(client, shop).status_code == 403
    assert_unchanged(shop.payment, before)


@pytest.mark.parametrize('callback,result', [('return', 'paypal'), ('cancel_return', 'abgebrochen')])
@pytest.mark.parametrize('paid', [False, True])
def test_website_callbacks(client, website_shop, callback, result, paid):
    shop = website_shop
    start(client, shop)
    if paid:
        shop.payment.state = OrderPayment.PAYMENT_STATE_CONFIRMED
        shop.payment.save(update_fields=['state'])
        result = 'paypal'
    response = client.get(urlsplit(shop.params[callback]).path, secure=True)
    assert response.url == website_order_url(shop.payment) + '?zahlung=' + result
    assert not list(response.wsgi_request._messages)
    shop.payment.refresh_from_db()
    if callback == 'cancel_return' and not paid:
        assert shop.payment.state == OrderPayment.PAYMENT_STATE_FAILED
        assert shop.payment.order.all_logentries().filter(action_type='pretix_paypal_standard.canceled').count() == 1
    else:
        assert shop.payment.state == ('confirmed' if paid else 'pending')


def test_shop_callbacks_without_mark(client, website_shop):
    shop = website_shop
    shop.provider.execute_payment(shop.request, shop.payment)
    assert client.get(urlsplit(shop.params['return']).path, secure=True).status_code == 200
    response = client.get(urlsplit(shop.params['cancel_return']).path, secure=True)
    assert 'maiexpress.de' not in response.url
    assert len(list(response.wsgi_request._messages)) == 1


def test_inheritance_only_same_order_and_provider(client, website_shop):
    shop = website_shop
    start(client, shop)
    payment = shop.payment.order.payments.create(provider='paypal_standard', amount=10, state='created',
                                                info='{"keep": "value"}')
    shop.provider.execute_payment(shop.request, payment)
    payment.refresh_from_db()
    assert payment.info_data['website'] is True
    assert payment.info_data['keep'] == 'value'
    other, _, _ = shop.make_payment()
    assert 'website' not in other.info_data
    shop.payment.info_data = {}
    shop.payment.save(update_fields=['info'])
    payment.provider = 'other'
    payment.save(update_fields=['provider'])
    fresh = shop.payment.order.payments.create(provider='paypal_standard', amount=10, state='created')
    shop.provider.execute_payment(shop.request, fresh)
    fresh.refresh_from_db()
    assert 'website' not in fresh.info_data


@pytest.mark.parametrize('template', [None, 'http://example.org/{code}',
    'https://user:password@example.org/{code}', 'https://user@example.org/{code}',
    'https:///missing-host', 'https://example.org:invalid/{code}', 'https://example.org/{unknown}'])
def test_missing_or_invalid_config(client, website_shop, settings, template):
    shop = website_shop
    settings.PAYPAL_STANDARD_WEBSITE_ORDER_URLS = {} if template is None else {'example': template}
    assert website_start_url(shop.payment) is None
    shop.payment.info_data = {**shop.payment.info_data, 'website': True}
    shop.payment.save(update_fields=['info'])
    assert client.get(urlsplit(shop.params['return']).path, secure=True).status_code == 200
    response = client.get(urlsplit(shop.params['cancel_return']).path, secure=True)
    assert 'maiexpress.de' not in response.url
    assert len(list(response.wsgi_request._messages)) == 1


def test_default_unknown_organizer_and_eligibility(shop, settings):
    assert website_start_url(shop.payment) is None
    shop.payment.state = 'created'
    assert website_start_url(shop.payment) is None
    shop.organizer.slug = 'maiexpress'
    shop.organizer.save(update_fields=['slug'])
    shop.payment.order.event.organizer.refresh_from_db()
    assert website_order_url(shop.payment) == f'https://maiexpress.de/mitglieder/bestellung/tickets/{shop.payment.order.code}'
    assert website_start_url(shop.payment).startswith('https://tickets.example.org/')
    shop.payment.provider = 'banktransfer'
    assert website_start_url(shop.payment) is None


def test_host_and_query_do_not_control_destination(client, website_shop):
    shop = website_shop
    from django.test import RequestFactory
    from pretix_paypal_standard.views import success, website

    suffix = '?next=https://evil.example/&host=evil.example'
    path = urlsplit(website_start_url(shop.payment)).path
    # pretix rejects unknown domains before dispatching to any plugin view.
    assert client.get(path + suffix, secure=True, HTTP_HOST='evil.example').status_code == 400
    # Also exercise the views with an untrusted host, query and referer directly.
    request = RequestFactory().get(path + suffix, secure=True, HTTP_HOST='evil.example',
                                   HTTP_REFERER='https://evil.example/')
    request.event = shop.event
    response = website(request, path.split('/')[-2])
    params = parse_qs(urlsplit(response.url).query)
    assert params['notify_url'] == [shop.params['notify_url']]
    assert urlsplit(params['return'][0]).netloc == 'tickets.example.org'
    token = urlsplit(params['return'][0]).path.split('/')[-2]
    response = success(request, token)
    assert response.url == website_order_url(shop.payment) + '?zahlung=paypal'


def test_url_quoting_and_query_fragment(website_shop, settings):
    shop = website_shop
    settings.PAYPAL_STANDARD_WEBSITE_ORDER_URLS = {'example': 'https://maiexpress.de/{event}/{code}?fixed=1#detail'}
    shop.payment.order.event.slug = 'a/b ?'
    shop.payment.order.code = 'c/d &'
    assert website_order_url(shop.payment) == 'https://maiexpress.de/a%2Fb%20%3F/c%2Fd%20%26?fixed=1#detail'


def test_ipn_after_website_start(client, website_shop, ipn_data, post_ipn):
    shop = website_shop
    response = start(client, shop)
    params = {k: v[0] for k, v in parse_qs(urlsplit(response.url).query).items()}
    ipn_data.update(custom=params['custom'], invoice=params['invoice'])
    assert post_ipn(ipn_data).status_code == 200
    shop.payment.refresh_from_db()
    shop.payment.order.refresh_from_db()
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    assert shop.payment.order.status == Order.STATUS_PAID
    assert shop.payment.info_data['website'] is True


def test_fresh_start_preserves_other_info(client, website_shop):
    shop = website_shop
    shop.payment.info_data = {'keep': 'value'}
    shop.payment.save(update_fields=['info'])
    response = start(client, shop)
    assert response.status_code == 302
    shop.payment.refresh_from_db()
    params = parse_qs(urlsplit(response.url).query)
    assert shop.payment.info_data['keep'] == 'value'
    assert shop.payment.info_data['website'] is True
    assert params['invoice'] == [shop.payment.info_data['invoice']]
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
