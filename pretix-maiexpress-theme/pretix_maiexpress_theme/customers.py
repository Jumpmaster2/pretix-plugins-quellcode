"""Native customer operations, using pretix's customer authentication components."""
import ipaddress
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core import signing
from django.utils.crypto import constant_time_compare, salted_hmac
from pretix.base.i18n import get_language_without_region
from pretix.helpers.ratelimit import rate_limit

from django import forms
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from django.utils.translation import gettext as _, override
from pretix.api.auth.permission import EventPermission
from pretix.base.services.mail import SendMailException, mail
from pretix.presale.forms.customer import AuthenticationForm, RegistrationForm, ResetPasswordForm, ChangePasswordForm, SetPasswordForm, TokenGenerator
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response


EMAIL_CHANGE_SALT = 'pretix_maiexpress_theme.customer.email-change.v1'


def email_auth_hash(customer):
    return salted_hmac(EMAIL_CHANGE_SALT + '.auth', customer.get_session_auth_hash(), algorithm='sha256').hexdigest()


def website_link(path, **query):
    # Deployment setting only. Never trust a request host for links containing credentials.
    base = getattr(settings, 'MAIEXPRESS_WEBSITE_URL', 'https://maiexpress.de').rstrip('/')
    parsed = urlsplit(base)
    if parsed.scheme != 'https' or not parsed.netloc or parsed.query or parsed.fragment or parsed.username:
        raise ValueError('Invalid MAIEXPRESS_WEBSITE_URL')
    return base + path + '?' + urlencode(query)


class WebsiteRegistrationForm(RegistrationForm):
    def create(self):
        # Same creation and audit trail as RegistrationForm.create, with exactly one website mail.
        customer = self.request.organizer.customers.create(
            email=self.cleaned_data['email'], name_parts=self.cleaned_data['name_parts'],
            phone=self.cleaned_data.get('phone'), is_active=True, is_verified=False,
            locale=get_language_without_region(),
        )
        customer.set_unusable_password()
        customer.save()
        customer.log_action('pretix.customer.created', {})
        ctx = customer.get_email_context()
        ctx['url'] = website_link('/mitglieder/passwort', id=customer.identifier,
                                  token=TokenGenerator().make_token(customer))
        mail(customer.email, self.request.organizer.settings.mail_subject_customer_registration,
             self.request.organizer.settings.mail_text_customer_registration, ctx,
             locale=customer.locale, customer=customer, organizer=self.request.organizer, sensitive=True)
        return customer


@method_decorator(sensitive_post_parameters(), name='dispatch')
@method_decorator(override('de-informal'), name='dispatch')
class CustomerViewSet(viewsets.ViewSet):
    permission_classes = [EventPermission]
    permission = 'organizer.customers:write'
    http_method_names = ['post', 'options']

    def initial(self, request, *args, **kwargs):
        if kwargs.get('organizer') != 'maiexpress':
            raise Http404
        super().initial(request, *args, **kwargs)
        if not request.organizer.settings.customer_accounts or not request.organizer.settings.customer_accounts_native:
            raise Http404
        self.use_client_ip(request)

    @staticmethod
    def use_client_ip(request):
        """
        pretix zaehlt Versuche je Adresse. Alle Anfragen kommen aber vom Website-Server, ohne die Adresse des Handys
        wuerden sich alle App-Nutzer gegenseitig sperren. Nur mit dem Recht organizer.customers:write erreichbar.
        """
        try:
            ip = str(ipaddress.ip_address(str(request.data.get('client_ip', ''))))
        except ValueError:
            return
        raw = request._request
        raw.META['REMOTE_ADDR'] = raw.META['HTTP_X_FORWARDED_FOR'] = ip
        raw.__dict__.pop('headers', None)

    @staticmethod
    def rate_limited(form):
        return any(e.code == 'rate_limit' for errors in form.errors.as_data().values() for e in errors)

    def send_reset(self, request, email):
        form = ResetPasswordForm(request=request, data={'email': email})
        if not form.is_valid() or not form.customer.is_active:
            return
        customer = form.customer
        customer.log_action('pretix.customer.password.resetrequested', {})
        ctx = customer.get_email_context()
        ctx['url'] = website_link('/mitglieder/passwort', id=customer.identifier, token=TokenGenerator().make_token(customer))
        try:
            mail(customer.email, request.organizer.settings.mail_subject_customer_reset,
                 request.organizer.settings.mail_text_customer_reset, ctx, locale=customer.locale,
                 customer=customer, organizer=request.organizer, sensitive=True)
        except SendMailException:
            pass

    @action(detail=False, methods=['post'])
    def login(self, request, **kwargs):
        form = AuthenticationForm(request=request, data=request.data)
        if not form.is_valid():
            if self.rate_limited(form):
                return Response({'error': 'rate_limited'}, status=429)
            customer = form.get_customer()
            if customer and customer.is_active and not customer.is_verified:
                return Response({'error': 'not_verified'}, status=403)
            return Response({'error': 'invalid_login'}, status=401)
        customer = form.get_customer()
        return Response({'identifier': customer.identifier, 'verified': customer.is_verified})

    @action(detail=False, methods=['post'])
    def register(self, request, **kwargs):
        try:
            email = forms.EmailField().clean(request.data.get('email', ''))
        except forms.ValidationError:
            return Response({'error': 'invalid'}, status=422)
        names = request.data.get('name_parts')
        if not isinstance(names, dict) or request.organizer.settings.name_scheme != 'given_family':
            return Response({'error': 'invalid'}, status=422)
        form = WebsiteRegistrationForm(request=request, data={'email': email, 'name_parts_0': names.get('given_name', ''), 'name_parts_1': names.get('family_name', '')}, standalone=False)
        try:
            form.fields['name_parts'].clean([names.get('given_name', ''), names.get('family_name', '')])
        except forms.ValidationError:
            return Response({'error': 'invalid'}, status=422)
        if form.is_valid():
            try:
                with transaction.atomic():
                    form.create()
            except SendMailException:
                # Identical public result, including immediate mail delivery failures.
                pass
            except IntegrityError:
                if not request.organizer.customers.filter(email=email.lower()).exists():
                    raise
        elif self.rate_limited(form):
            return Response({'error': 'rate_limited'}, status=429)
        elif request.organizer.customers.filter(email=email.lower()).exists():
            # Konto gibt es schon (z. B. angelegte Mitglieder ohne Passwort): Link zum Festlegen schicken.
            self.send_reset(request, email)
        else:
            return Response({'error': 'invalid'}, status=422)
        return Response({}, status=202)

    @action(detail=False, methods=['post'])
    def password_reset(self, request, **kwargs):
        self.send_reset(request, request.data.get('email'))
        return Response({}, status=202)

    @action(detail=False, methods=['post'])
    @transaction.atomic
    def set_password(self, request, **kwargs):
        customer = request.organizer.customers.select_for_update().filter(identifier=request.data.get('identifier'), provider__isnull=True, is_active=True, is_verified=True).first()
        if not customer:
            return Response({'error': 'invalid_login'}, status=401)
        form = ChangePasswordForm(customer, data={'password_current': request.data.get('current'), 'password': request.data.get('new'), 'password_repeat': request.data.get('new')})
        if not form.is_valid():
            if 'password_current' in form.errors:
                return Response({'error': 'invalid_login'}, status=401)
            return Response({'error': 'invalid', 'message': ' '.join(str(e) for errors in form.errors.values() for e in errors)}, status=422)
        customer.log_action('pretix.customer.password.set', {})
        customer.set_password(form.cleaned_data['password'])
        customer.save()
        # Shop sessions validate Customer.get_session_auth_hash(), which includes the password.
        customer.send_security_notice(_("Your password has been changed."))
        return Response(status=204)


    @action(detail=False, methods=['post'])
    @transaction.atomic
    def request_email_change(self, request, **kwargs):
        customer = request.organizer.customers.select_for_update().filter(
            identifier=request.data.get('identifier'), provider__isnull=True,
            is_active=True, is_verified=True).first()
        # AuthenticationForm performs pretix's IP throttling and password hash upgrades.
        form = AuthenticationForm(request=request, data={
            'email': customer.email if customer else 'unknown@example.invalid',
            'password': request.data.get('current'),
        })
        valid = form.is_valid()
        if self.rate_limited(form):
            return Response({'error': 'rate_limited'}, status=429)
        if not customer or not valid or form.get_customer().pk != customer.pk:
            return Response({'error': 'invalid_login'}, status=401)
        try:
            email = forms.EmailField().clean(request.data.get('email', '')).lower()
        except forms.ValidationError:
            return Response({'error': 'invalid'}, status=422)
        # A hash upgrade during authentication must also be reflected in the token.
        customer.refresh_from_db()
        if email != customer.email and not request.organizer.customers.filter(email=email).exists():
            token = signing.dumps({'customer': customer.pk, 'email': email, 'previous': customer.email,
                                   'auth': email_auth_hash(customer)}, salt=EMAIL_CHANGE_SALT)
            ctx = customer.get_email_context()
            ctx['url'] = website_link('/mitglieder/email-bestaetigen', token=token)
            try:
                mail(email, request.organizer.settings.mail_subject_customer_email_change,
                     request.organizer.settings.mail_text_customer_email_change, ctx,
                     locale=customer.locale, customer=customer, organizer=request.organizer, sensitive=True)
            except SendMailException:
                pass
        return Response({}, status=202)

    @action(detail=False, methods=['post'])
    def confirm_email_change(self, request, **kwargs):
        if rate_limit('maiexpress_email_confirm', include_ip_from_request=request, max_num=10, expire_time=600):
            return Response({'error': 'rate_limited'}, status=429)
        try:
            data = signing.loads(request.data.get('token', ''), salt=EMAIL_CHANGE_SALT, max_age=24 * 3600)
            if not isinstance(data, dict):
                raise ValueError
            with transaction.atomic():
                customer = request.organizer.customers.select_for_update().filter(
                    pk=data.get('customer'), provider__isnull=True, is_active=True, is_verified=True).first()
                if (not customer or customer.email != data.get('previous') or
                        not constant_time_compare(email_auth_hash(customer), data.get('auth', ''))):
                    return Response({'error': 'invalid_token'}, status=400)
                email = forms.EmailField().clean(data.get('email', '')).lower()
                if email == customer.email:
                    return Response({'error': 'invalid_token'}, status=400)
                old_email = customer.email
                customer.email = email
                customer.save()
                customer.log_action('pretix.customer.changed', {'email': email})
        except (signing.BadSignature, IntegrityError, ValueError, TypeError, forms.ValidationError):
            return Response({'error': 'invalid_token'}, status=400)
        message = _('Your email address has been changed from {old_email} to {email}.').format(old_email=old_email, email=email)
        for address in (old_email, email):
            try:
                customer.send_security_notice(message, email=address)
            except SendMailException:
                pass
        return Response(status=204)

    @action(detail=False, methods=['post'])
    @transaction.atomic
    def recover_password(self, request, **kwargs):
        if rate_limit('maiexpress_password_recover', include_ip_from_request=request, max_num=10, expire_time=600):
            return Response({'error': 'rate_limited'}, status=429)
        customer = request.organizer.customers.select_for_update().filter(
            identifier=request.data.get('identifier'), provider__isnull=True, is_active=True).first()
        token = request.data.get('token', '')
        if not customer or not isinstance(token, str) or not TokenGenerator().check_token(customer, token):
            return Response({'error': 'invalid_token'}, status=400)
        form = SetPasswordForm(customer=customer, data={
            'password': request.data.get('new'), 'password_repeat': request.data.get('new'),
        })
        if not form.is_valid():
            return Response({'error': 'invalid', 'message': ' '.join(str(e) for errors in form.errors.values() for e in errors)}, status=422)
        customer.set_password(form.cleaned_data['password'])
        customer.is_verified = True
        customer.save()
        customer.log_action('pretix.customer.password.set', {})
        try:
            customer.send_security_notice(_('Your password has been changed.'))
        except SendMailException:
            pass
        return Response(status=204)
