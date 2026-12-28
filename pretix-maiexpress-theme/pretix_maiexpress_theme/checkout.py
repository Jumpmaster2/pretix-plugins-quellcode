"""Read-only checkout metadata. Never creates orders or payments."""
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
from django.utils.timezone import now
from django.utils.translation import override

from django.http import Http404
from django.db.models import Q
from django.shortcuts import get_object_or_404
from pretix.api.auth.permission import EventPermission
from pretix.base.models import Order
from pretix.base.settings import DEFAULTS
from pretix.multidomain.urlreverse import eventreverse_absolute
from pretix.plugins.banktransfer.templatetags.ibanformat import ibanformat
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

SETTINGS = '''attendee_names_asked attendee_names_required attendee_emails_asked attendee_emails_required
attendee_company_asked attendee_company_required attendee_addresses_asked attendee_addresses_required
order_phone_asked order_phone_required invoice_name_required invoice_address_asked invoice_address_required invoice_address_company_required
locales confirm_texts max_items_per_order name_scheme payment_term_last tax_rule_payment customer_accounts
customer_accounts_require_login_for_order_access'''.split()


class CheckoutViewSet(viewsets.ViewSet):
    permission_classes = [EventPermission]
    permission = 'event.orders:read'
    http_method_names = ['get', 'head', 'options']

    def initial(self, request, *args, **kwargs):
        if kwargs.get('organizer') != 'maiexpress':
            raise Http404
        super().initial(request, *args, **kwargs)

    def providers(self):
        return {
            key: p for key, p in self.request.event.get_payment_providers().items()
            if p.is_enabled and not p.settings.get('_hidden', as_type=bool)
            and 'web' in p.settings.get('_restrict_to_sales_channels', as_type=list, default=['web'])
            and p._is_available_by_time()
        }

    def tax_rule(self):
        e = self.request.event
        return e.cached_default_tax_rule.pk if e.settings.tax_rule_payment == 'default' and e.cached_default_tax_rule else None

    def list(self, request, **kwargs):
        e = request.event
        providers = self.providers()
        payments = []
        for key in ('banktransfer', 'paypal_standard'):
            if key not in providers:
                continue
            p = providers[key]
            # Restrictions needing an address cannot safely be satisfied in the app.
            if p.settings.get('_restricted_countries', as_type=list) or p.settings.get('_restricted_business', as_type=bool):
                continue
            if key == 'banktransfer' and p.settings.bank_details_type != 'sepa':
                continue
            with override(e.settings.locale or 'de-informal'):
                public_name = str(p.public_name)
                # Also work with installations without compiled gettext catalogues.
                if (e.settings.locale or 'de-informal').startswith('de'):
                    public_name = {'Bank transfer': 'Überweisung'}.get(public_name, public_name)
            payments.append(dict(id=key, public_name=public_name,
                                 _fee_abs=format(p.settings.get('_fee_abs', as_type=Decimal, default=0), '.2f'),
                                 _fee_percent=str(p.settings.get('_fee_percent', as_type=Decimal, default=0)),
                                 _fee_reverse_calc=p.settings.get('_fee_reverse_calc', as_type=bool, default=True),
                                 total_min=p.settings.get('_total_min'), total_max=p.settings.get('_total_max'),
                                 tax_rule=self.tax_rule()))
        keys = set(SETTINGS) | {k for k in DEFAULTS if k.startswith('invoice_address_')}
        settings = {key: e.settings.get(key, as_type=DEFAULTS[key]['type']) for key in keys}
        for key in keys:
            if key.startswith('invoice_address_') and settings[key] is not None and not isinstance(settings[key], (str, bool, list, int, float)):
                settings[key] = str(settings[key])
        with override(e.settings.locale or 'de-informal'):
            settings['confirm_texts'] = [str(t) for t in settings['confirm_texts']]
        last = settings['payment_term_last']
        settings['payment_term_last'] = str(last.date(e)) if last else None
        # pretix 2026.10.2 has provider amount limits, no event-wide minimum.
        settings['minimum_order_value'] = None
        settings['payment_deadline_passed'] = bool(last and last.date(e) and last.date(e) < now().astimezone(ZoneInfo(e.settings.timezone)).date())
        settings.update(presale_is_running=e.presale_is_running, has_subevents=e.has_subevents,
                        has_seating_plan=bool(e.seating_plan_id), has_discounts=e.discounts.filter(active=True).filter(
                            Q(available_from__isnull=True) | Q(available_from__lte=now())
                        ).filter(
                            Q(available_until__isnull=True) | Q(available_until__gte=now())
                        ).filter(Q(all_sales_channels=True) | Q(limit_sales_channels__identifier='web')).exists(),
                        has_addons=e.categories.filter(Q(is_addon=True) | Q(cross_selling_mode='only')).exists())
        return Response(dict(settings=settings, payments=payments,
                             other_payments=any(k not in ('banktransfer', 'paypal_standard') for k in providers)))

    @action(detail=False, methods=['get'])
    def fee(self, request, **kwargs):
        p = self.providers().get(request.query_params.get('provider'))
        try:
            total = Decimal(request.query_params.get('total', ''))
            if not total.is_finite() or total < 0 or total > Decimal('10000000'):
                raise InvalidOperation
        except InvalidOperation:
            raise ValidationError('Invalid total')
        if not p or p.identifier not in ('banktransfer', 'paypal_standard'):
            raise ValidationError('Invalid provider')
        if ((p.settings._total_min is not None and total < Decimal(p.settings._total_min)) or
                (p.settings._total_max is not None and total > Decimal(p.settings._total_max))):
            raise ValidationError('Payment unavailable')
        return Response(dict(fee=str(p.calculate_fee(total)), tax_rule=self.tax_rule()))

    @action(detail=False, methods=['get'], url_path=r'order/(?P<code>[^/.]+)')
    def order(self, request, code=None, **kwargs):
        o = get_object_or_404(Order, event=request.event, code=code)
        bank = None
        pay_url = None
        if o.status == Order.STATUS_PENDING:
            payment = o.payments.order_by('-local_id').first()
            if payment and payment.provider == 'banktransfer' and payment.state in ('created', 'pending'):
                p = request.event.get_payment_providers()['banktransfer']
                if p.settings.bank_details_type == 'sepa':
                    bank = dict(holder=p.settings.bank_details_sepa_name,
                                iban=ibanformat(p.settings.bank_details_sepa_iban), bic=p.settings.bank_details_sepa_bic,
                                bank=p.settings.bank_details_sepa_bank, reference=p._code(o, force=True))
            elif payment and payment.provider == 'paypal_standard' and payment.state == 'created':
                pay_url = eventreverse_absolute(request.event, 'presale:event.order.pay', kwargs={
                    'order': o.code, 'secret': o.secret, 'payment': payment.pk,
                })
            elif payment and payment.provider == 'paypal_standard':
                # Begonnen oder abgebrochen: pretix nimmt diese Zahlung nicht wieder auf, nur einen neuen Versuch.
                pay_url = eventreverse_absolute(request.event, 'presale:event.order.pay.change', kwargs={
                    'order': o.code, 'secret': o.secret,
                })
        result = dict(bank=bank, payUrl=pay_url, expiresAt=o.expires,
                             can_modify_answers=o.can_modify_answers, modify_deadline=o.modify_deadline,
                             user_cancel_allowed=o.status == Order.STATUS_PENDING and o.payment_refund_sum == 0
                             and not o.payments.filter(state__in=['confirmed', 'pending']).exists()
                             and o.user_cancel_fee == 0 and o.user_cancel_allowed)
        if request.query_params.get('website') == '1':
            result['websitePayUrl'] = None
            try:
                from pretix_paypal_standard.payment import website_start_url
            except ImportError:
                pass
            else:
                if o.status == Order.STATUS_PENDING and payment:
                    result['websitePayUrl'] = website_start_url(payment)
        return Response(result)
