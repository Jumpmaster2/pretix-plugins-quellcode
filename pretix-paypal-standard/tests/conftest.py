from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import responses
from django.test import RequestFactory
from django.utils.timezone import now
from django_scopes import scopes_disabled
from pretix.base.models import Event, Item, Order, OrderPosition, Organizer, Quota

from pretix_paypal_standard.payment import PayPalStandard


@pytest.fixture(autouse=True)
def unscoped():
    with scopes_disabled():
        yield


@pytest.fixture(autouse=True)
def offline_http():
    # Any unregistered requests call fails: tests cannot access the network.
    with responses.RequestsMock() as mock:
        yield mock


@pytest.fixture
def shop(db):
    organizer = Organizer.objects.create(name='Example Organizer', slug='example')
    event = Event.objects.create(organizer=organizer, name='Example Event', slug='tickets',
                                 date_from=now() + timedelta(days=30), currency='EUR', live=True,
                                 plugins='pretix_paypal_standard,pretix.plugins.paypal2')
    event.settings.locales = ['en', 'de']
    event.settings.invoice_generate = 'False'
    event.settings.mail_sales_channel_placed_paid = []
    event.settings.mail_send_order_paid_attendee = False
    provider = PayPalStandard(event)
    provider.settings.set('email', 'seller@example.org')
    provider.settings.set('mode', 'sandbox')
    provider.settings.set('_enabled', True)
    item = Item.objects.create(event=event, name='Admission', default_price=Decimal('10.00'))
    quota = Quota.objects.create(event=event, name='Admission', size=100)
    quota.items.add(item)
    request = RequestFactory().get('/')
    request.LANGUAGE_CODE = 'de'

    def make_payment(total=Decimal('10.00'), target_event=None):
        target_event = target_event or event
        order = Order.objects.create(event=target_event, sales_channel=organizer.sales_channels.get(identifier='web'), total=total, locale='en', email='buyer@example.org',
                                     status=Order.STATUS_PENDING, expires=now() + timedelta(days=7))
        OrderPosition.objects.create(order=order, item=item, price=Decimal('10.00'))
        payment = order.payments.create(provider='paypal_standard', amount=total, state='created')
        url = PayPalStandard(target_event).execute_payment(request, payment)
        payment.refresh_from_db()
        params = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
        return payment, url, params

    payment, url, params = make_payment()
    return SimpleNamespace(organizer=organizer, event=event, provider=provider, item=item, quota=quota,
                           payment=payment, url=url, params=params, request=request, make_payment=make_payment)


@pytest.fixture
def ipn_data(shop):
    return {
        'custom': shop.params['custom'], 'invoice': shop.params['invoice'],
        'receiver_email': 'SELLER@example.org', 'mc_currency': 'EUR', 'mc_gross': '10.00',
        'txn_id': 'TXN-EXAMPLE-1', 'payment_status': 'Completed', 'charset': 'utf-8',
        'payer_email': 'buyer@example.org',
    }


@pytest.fixture
def post_ipn(client, shop, offline_http):
    from urllib.parse import urlencode

    def post(data, verification='VERIFIED', exception=None, raw=None, url=None, status=200):
        offline_http.add(responses.POST, shop.provider.verification_url,
                         body=exception or verification, status=status)
        target = urlsplit(url or shop.params['notify_url'])
        response = client.post(target.path, data=raw if raw is not None else urlencode(data).encode(),
                               content_type='application/x-www-form-urlencoded',
                               HTTP_HOST=target.netloc, secure=True)
        shop.payment.refresh_from_db()
        return response
    return post
