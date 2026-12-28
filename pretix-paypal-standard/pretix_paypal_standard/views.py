import codecs
import json
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import requests
from django.contrib import messages
from django.core import signing
from django.db import DatabaseError, transaction
from django.db.models import Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils.timezone import now
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from pretix.base.payment import PaymentException
from pretix.base.models import Order, OrderPayment, OrderRefund, Quota
from pretix.helpers import OF_SELF
from pretix.multidomain.urlreverse import eventreverse_absolute

from .models import PayPalTransaction
from .payment import BROWSER_SALT, IPN_SALT, WEBSITE_SALT, PayPalStandard, website_order_url

logger = logging.getLogger(__name__)
MAX_IPN_BODY_SIZE = 64 * 1024
INVALID_LOG_INTERVAL = timedelta(minutes=10)
REFUND_STATUSES = {'Refunded', 'Reversed'}
SALE_STATUSES = {'Completed', 'Pending', 'Denied', 'Failed', 'Voided', 'Expired'}


def _reference(token, salt, event):
    reference = signing.loads(token, salt=salt)
    if (not isinstance(reference, list) or len(reference) != 3
            or reference[0] != event.pk or type(reference[1]) is not int
            or not isinstance(reference[2], str)):
        raise signing.BadSignature('Wrong event or reference')
    return reference


def _browser_payment(request, token):
    try:
        _, payment_id, invoice = _reference(token, BROWSER_SALT, request.event)
        payment = OrderPayment.objects.get(pk=payment_id, order__event=request.event, provider='paypal_standard')
        if payment.info_data.get('invoice') != invoice:
            raise signing.BadSignature('Wrong invoice')
        return payment
    except (signing.BadSignature, ValueError, TypeError, OrderPayment.DoesNotExist):
        raise Http404


def _order_url(payment):
    return eventreverse_absolute(payment.order.event, 'presale:event.order', kwargs={
        'order': payment.order.code, 'secret': payment.order.secret,
    })


def _status(payment):
    if payment.state in (OrderPayment.PAYMENT_STATE_CONFIRMED, OrderPayment.PAYMENT_STATE_REFUNDED):
        return 'paid'
    if payment.state in (OrderPayment.PAYMENT_STATE_FAILED, OrderPayment.PAYMENT_STATE_CANCELED):
        return 'failed'
    return 'pending'


def _website_return(payment, result):
    url = website_order_url(payment)
    if not url:
        return None
    parts = urlsplit(url)
    query = parts.query + ('&' if parts.query else '') + urlencode({'zahlung': result})
    return urlunsplit(parts._replace(query=query))


@require_GET
def website(request, token, **kwargs):
    try:
        reference = signing.loads(token, salt=WEBSITE_SALT)
        if (not isinstance(reference, list) or len(reference) != 2
                or type(reference[0]) is not int or reference[0] != request.event.pk
                or type(reference[1]) is not int):
            raise signing.BadSignature('Wrong event or reference')
        payment = OrderPayment.objects.get(pk=reference[1], order__event=request.event,
                                           provider='paypal_standard')
    except (signing.BadSignature, ValueError, TypeError, OrderPayment.DoesNotExist):
        raise Http404
    fallback = _website_return(payment, 'nicht-moeglich')
    if not fallback:
        raise Http404
    destination = fallback
    try:
        with transaction.atomic():
            order = Order.objects.select_for_update(of=OF_SELF).get(pk=payment.order_id)
            payment = OrderPayment.objects.select_for_update(of=OF_SELF).get(pk=payment.pk)
            payment.order = order
            provider = payment.payment_provider
            if (order.status in (Order.STATUS_PENDING, Order.STATUS_EXPIRED)
                    and payment.state == OrderPayment.PAYMENT_STATE_CREATED
                    and provider.is_enabled and provider.payment_is_valid_session(request)
                    and order._can_be_paid() is True
                    and not (order.payment_term_last and now() > order.payment_term_last)):
                data = payment.info_data
                data['website'] = True
                payment.info_data = data
                payment.process_initiated = True
                payment.save(update_fields=['info', 'process_initiated'])
                destination = provider.execute_payment(request, payment)
    except PaymentException:
        destination = fallback
    response = redirect(destination)
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@require_GET
def success(request, token, **kwargs):
    payment = _browser_payment(request, token)
    target = _website_return(payment, 'paypal') if payment.info_data.get('website') is True else None
    if target:
        return redirect(target)
    if _status(payment) != 'pending':
        return redirect(_order_url(payment))
    try:
        elapsed = min(60, max(0, int(request.GET.get('elapsed', 0))))
    except ValueError:
        elapsed = 0
    return render(request, 'pretix_paypal_standard/wait.html', {
        'payment': payment, 'order_url': _order_url(payment),
        'status_url': eventreverse_absolute(request.event, 'plugins:pretix_paypal_standard:status', kwargs={'token': token}),
        'elapsed': elapsed, 'next_elapsed': min(60, elapsed + 5),
    })


@require_GET
def status(request, token, **kwargs):
    response = JsonResponse({'status': _status(_browser_payment(request, token))})
    response['Cache-Control'] = 'no-store'
    return response


@require_GET
def cancel(request, token, **kwargs):
    payment = _browser_payment(request, token)
    with transaction.atomic():
        Order.objects.select_for_update(of=OF_SELF).get(pk=payment.order_id)
        payment = OrderPayment.objects.select_for_update(of=OF_SELF).get(pk=payment.pk)
        target = (_website_return(payment, 'paypal' if _status(payment) == 'paid' else 'abgebrochen')
                  if payment.info_data.get('website') is True else None)
        if payment.state in (OrderPayment.PAYMENT_STATE_CREATED, OrderPayment.PAYMENT_STATE_PENDING):
            # No payment-failed mail for an intentional browser cancellation.
            payment.fail(send_mail=False)
            payment.order.log_action('pretix_paypal_standard.canceled', {'payment': payment.pk})
            if not target:
                messages.info(request, _('You canceled the PayPal payment. You can try again or choose another payment method.'))
    return redirect(target or _order_url(payment))


def _decode_ipn(raw):
    # Read the ASCII charset field first, then decode percent escapes in that
    # charset. Never re-encode this parsed form for PayPal verification.
    probe = parse_qs(raw.decode('ascii', errors='replace'), keep_blank_values=True)
    charsets = probe.get('charset', ['utf-8'])
    if len(charsets) != 1:
        raise ValueError('Ambiguous charset')
    charset = charsets[0] or 'utf-8'
    codecs.lookup(charset)
    form = parse_qs(raw.decode(charset), encoding=charset, errors='strict', keep_blank_values=True)
    if any(len(values) != 1 for values in form.values()):
        raise ValueError('Duplicate fields')
    return {key: values[0] for key, values in form.items()}


def _candidate(event, data):
    """Authenticate the payment reference using only local, read-only checks."""
    try:
        _, pk, invoice = _reference(data.get('custom', ''), IPN_SALT, event)
        payment = OrderPayment.objects.get(pk=pk, order__event=event, provider='paypal_standard')
        if not invoice or payment.info_data.get('invoice') != invoice or data.get('invoice') != invoice:
            return None
        return payment
    except (signing.BadSignature, ValueError, TypeError, UnicodeError, OrderPayment.DoesNotExist):
        return None


def _ignore_ipn():
    # Never include attacker-controlled fields, tokens, or personal data.
    logger.warning('PayPal Standard IPN ignored: invalid local reference or body')
    return HttpResponse('Ignored', status=200)


@transaction.atomic
def _reject_invalid(payment):
    # Serialize per payment so the limit also holds across workers and with
    # pretix's default DummyCache. No new model or cache service is required.
    OrderPayment.objects.select_for_update(of=OF_SELF).get(pk=payment.pk)
    recent = payment.order.all_logentries().filter(
        action_type='pretix_paypal_standard.rejected',
        datetime__gte=now() - INVALID_LOG_INTERVAL,
    )
    for entry in recent:
        data = entry.parsed_data
        if data.get('payment') == payment.pk and data.get('reason_code') == 'paypal_invalid':
            return HttpResponse('Ignored', status=200)
    payment.order.log_action('pretix_paypal_standard.rejected', {
        'reason': str(_('PayPal returned INVALID')),
        'reason_code': 'paypal_invalid', 'payment': payment.pk,
    })
    return HttpResponse('Ignored', status=200)


def _reject(event, payment, reason, extra=None):
    # No full IPN, email addresses, signed tokens or browser capabilities in logs.
    payment.order.log_action('pretix_paypal_standard.rejected', {'reason': str(reason), **(extra or {})})
    return HttpResponse('Ignored', status=200)


@csrf_exempt
@require_POST
def ipn(request, **kwargs):
    # Read at most one byte beyond the limit, including when Content-Length
    # is absent. Rejected requests must never trigger a PayPal round trip.
    raw = request.read(MAX_IPN_BODY_SIZE + 1)
    if not raw:
        return HttpResponse('Empty IPN body', status=400)
    if len(raw) > MAX_IPN_BODY_SIZE:
        return HttpResponse('IPN body too large', status=413)
    try:
        data = _decode_ipn(raw)
    except (LookupError, UnicodeError, ValueError):
        return _ignore_ipn()
    payment = _candidate(request.event, data)
    if payment is None:
        return _ignore_ipn()
    # BasePaymentProvider.__init__ may persist a default setting; only create
    # it after the signature, event, payment and all invoice values match.
    provider = PayPalStandard(request.event)
    try:
        response = requests.post(
            provider.verification_url,
            data=b'cmd=_notify-validate&' + raw,
            headers={'Content-Type': 'application/x-www-form-urlencoded',
                     'User-Agent': 'pretix-paypal-standard/1.0.0'},
            timeout=(5, 30), allow_redirects=False,
        )
        response.raise_for_status()
        if response.status_code != 200:
            return HttpResponse('Unexpected verification HTTP status', status=502)
    except requests.RequestException:
        logger.warning('PayPal Standard IPN verification unavailable')
        return HttpResponse('Verification unavailable', status=503)
    if response.content.strip() == b'INVALID':
        return _reject_invalid(payment)
    if response.content.strip() != b'VERIFIED':
        return HttpResponse('Unexpected verification response', status=502)
    try:
        return _process_ipn(provider, payment, data)
    except DatabaseError:
        # Includes lock timeouts/unique races not resolved by get_or_create.
        # The entire operation is rolled back, so PayPal can safely retry.
        logger.warning('PayPal Standard IPN database operation must be retried')
        return HttpResponse('Please retry', status=503)


@transaction.atomic
def _process_ipn(provider, candidate, data):
    event = provider.event
    Order.objects.select_for_update(of=OF_SELF).get(pk=candidate.order_id)
    payment = OrderPayment.objects.select_for_update(of=OF_SELF).get(pk=candidate.pk)
    reject = lambda reason: _reject(event, payment, reason)
    if payment.provider != provider.identifier:
        return reject(_('Wrong payment provider'))
    try:
        reference = _reference(data.get('custom', ''), IPN_SALT, event)
    except (signing.BadSignature, ValueError, TypeError):
        return reject(_('Invalid signed payment reference'))
    invoice = payment.info_data.get('invoice')
    if not invoice or reference != [event.pk, payment.pk, invoice] or data.get('invoice') != invoice:
        return reject(_('Invoice does not match payment'))
    if not provider.sandbox and data.get('test_ipn') == '1':
        return reject(_('Sandbox IPN received in live mode'))
    recipients = {key: data[key].strip().casefold() for key in ('receiver_email', 'business') if data.get(key)}
    email = (provider.settings.get('email') or '').strip().casefold()
    mismatches = [key for key, value in recipients.items() if value not in provider.accepted_emails]
    if not email or not recipients or mismatches:
        return _reject(event, payment, _('Receiver email does not match'), {'mismatch_fields': mismatches})
    if data.get('mc_currency') != event.currency:
        return reject(_('Currency does not match'))
    status = data.get('payment_status', '')
    if status not in SALE_STATUSES | REFUND_STATUSES | {'Canceled_Reversal'}:
        return reject(_('Unsupported payment status'))
    try:
        gross = Decimal(data.get('mc_gross', ''))
        if not gross.is_finite():
            raise InvalidOperation
    except InvalidOperation:
        return reject(_('Invalid payment amount'))
    if status in REFUND_STATUSES:
        if gross >= 0 or gross.copy_abs() > payment.amount:
            return reject(_('Refund amount does not match'))
        if not data.get('parent_txn_id'):
            return reject(_('Refund parent transaction does not match'))
        parent = PayPalTransaction.objects.filter(txn_id=data['parent_txn_id']).first()
        if not parent:
            return HttpResponse('Waiting for original payment', status=503)
        if parent.payment_id != payment.pk:
            return reject(_('Refund parent transaction does not match'))
        if 'Completed' not in parent.processed_statuses:
            return HttpResponse('Waiting for original payment', status=503)
    elif gross != payment.amount:
        return reject(_('Payment amount does not match (including fees)'))
    txn_id = data.get('txn_id', '')
    if not txn_id or len(txn_id) > 255:
        return reject(_('Missing or invalid transaction ID'))
    # A unique database constraint arbitrates concurrent claims from different
    # payments, even when their payment row locks do not overlap.
    txn, _created = PayPalTransaction.objects.get_or_create(txn_id=txn_id, defaults={'payment': payment})
    txn = PayPalTransaction.objects.select_for_update().get(pk=txn.pk)
    if txn.payment_id != payment.pk:
        return reject(_('Transaction ID already belongs to another payment'))
    if status in txn.processed_statuses:
        return HttpResponse('Already processed')
    info = payment.info_data
    if status in SALE_STATUSES:
        if info.get('txn_id') and info['txn_id'] != txn_id:
            return reject(_('Another transaction is already assigned to this payment'))
        info['txn_id'] = txn_id
    refund_already_recorded = bool(REFUND_STATUSES.intersection(txn.processed_statuses))
    if status in REFUND_STATUSES:
        # Require the original sale, not an arbitrary refund, as parent.
        if data.get('parent_txn_id') != info.get('txn_id') or txn_id == info.get('txn_id'):
            return reject(_('Refund parent transaction does not match'))
        if refund_already_recorded:
            original_refund = next((r for r in payment.refunds.all() if r.info_data.get('txn_id') == txn_id), None)
            if not original_refund or original_refund.amount != gross.copy_abs():
                return reject(_('Refund amount does not match'))
        known_sum = payment.refunds.exclude(state__in=(OrderRefund.REFUND_STATE_CANCELED, OrderRefund.REFUND_STATE_FAILED)).aggregate(s=Sum('amount'))['s'] or Decimal('0')
        if not refund_already_recorded and known_sum + gross.copy_abs() > payment.amount:
            return reject(_('Cumulative refund exceeds payment amount; manual review is required'))
    info.update({
        'last_txn_id': txn_id,
        'payment_status': status,
        'payer_email': data.get('payer_email', ''),
        'pending_reason': data.get('pending_reason', '') if status == 'Pending' else '',
    })
    # A late Pending/Failed message must not downgrade settled payment details.
    settled = payment.state in (OrderPayment.PAYMENT_STATE_CONFIRMED, OrderPayment.PAYMENT_STATE_REFUNDED)
    if settled and status in SALE_STATUSES:
        info['payment_status'] = payment.info_data.get('payment_status', 'Completed')
        info['pending_reason'] = ''
    payment.info_data = info
    payment.save(update_fields=['info'])
    payment.order.log_action('pretix_paypal_standard.ipn', {'status': status, 'txn_id': txn_id, 'payment': payment.pk})
    if status == 'Completed' and not settled:
        try:
            payment.confirm()
        except Quota.QuotaExceededException as exc:
            # Like paypal2/banktransfer: don't roll back the received payment.
            # confirm() has already persisted payment=confirmed; only order
            # fulfillment failed in its own inner transaction.
            payment.refresh_from_db()
            info = payment.info_data
            info['confirmation_error'] = str(exc)
            payment.info_data = info
            payment.save(update_fields=['info'])
            payment.order.log_action('pretix_paypal_standard.confirmation_failed', {'reason': str(exc), 'payment': payment.pk})
    elif status == 'Pending' and not settled:
        payment.state = OrderPayment.PAYMENT_STATE_PENDING
        payment.save(update_fields=['state'])
    elif status in {'Denied', 'Failed', 'Voided', 'Expired'} and not settled:
        payment.fail()
    elif status in REFUND_STATUSES and not refund_already_recorded:
        payment.create_external_refund(amount=gross.copy_abs(), info=json.dumps({
            'txn_id': txn_id, 'parent_txn_id': data['parent_txn_id'], 'payment_status': status,
        }))
    # Canceled_Reversal deliberately requires manual reconciliation; never
    # create a new charge or silently undo an already recorded refund.
    txn.processed_statuses = [*txn.processed_statuses, status]
    txn.save(update_fields=['processed_statuses'])
    return HttpResponse('OK')
