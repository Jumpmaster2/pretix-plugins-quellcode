"""Native customer operations, using pretix's customer authentication components."""
import ipaddress

from django import forms
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from django.utils.translation import gettext as _, override
from pretix.api.auth.permission import EventPermission
from pretix.base.services.mail import SendMailException, mail
from pretix.multidomain.urlreverse import eventreverse_absolute
from pretix.presale.forms.customer import AuthenticationForm, RegistrationForm, ResetPasswordForm, ChangePasswordForm, TokenGenerator
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response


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
        ctx['url'] = eventreverse_absolute(request.organizer, 'presale:organizer.customer.recoverpw') + '?id=' + customer.identifier + '&token=' + TokenGenerator().make_token(customer)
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
        form = RegistrationForm(request=request, data={'email': email, 'name_parts_0': names.get('given_name', ''), 'name_parts_1': names.get('family_name', '')}, standalone=False)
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
