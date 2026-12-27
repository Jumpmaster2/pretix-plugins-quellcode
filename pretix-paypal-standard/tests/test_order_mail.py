import pytest
from django.utils.translation import override
from pretix.base.i18n import language
from pretix.base.models import OutgoingMail
from pretix.base.services.orders import _order_placed_email

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(('locale', 'expected'), [
    ('de-informal', 'Du hast PayPal als Zahlungsart gewählt. Wenn du die Zahlung bei PayPal abgeschlossen hast, musst du nichts weiter tun: In Kürze bekommst du eine zweite E-Mail mit der Zahlungsbestätigung und deinem Ticket.'),
    ('de', 'Sie haben PayPal als Zahlungsart gewählt. Wenn Sie die Zahlung bei PayPal abgeschlossen haben, müssen Sie nichts weiter tun: In Kürze erhalten Sie eine zweite E-Mail mit der Zahlungsbestätigung und Ihrem Ticket.'),
])
def test_order_placed_mail_uses_order_language(shop, locale, expected):
    order = shop.payment.order
    order.locale = locale
    order.save(update_fields=['locale'])
    with override('en'), language(order.locale):
        _order_placed_email(shop.event, order, shop.event.settings.mail_text_order_placed,
                            shop.event.settings.mail_subject_order_placed,
                            'pretix.event.order.email.order_placed', None, [shop.payment])
    assert expected in ' '.join(OutgoingMail.objects.latest('pk').body_plain.split())


def test_order_placed_banktransfer_has_no_paypal_notice(shop):
    shop.event.plugins += ',pretix.plugins.banktransfer'
    shop.event.save(update_fields=['plugins'])
    shop.payment.provider = 'banktransfer'
    shop.payment.save(update_fields=['provider'])
    order = shop.payment.order
    _order_placed_email(shop.event, order, shop.event.settings.mail_text_order_placed,
                        shop.event.settings.mail_subject_order_placed,
                        'pretix.event.order.email.order_placed', None, [shop.payment])
    assert 'You have chosen PayPal as your payment method' not in OutgoingMail.objects.latest('pk').body_plain
