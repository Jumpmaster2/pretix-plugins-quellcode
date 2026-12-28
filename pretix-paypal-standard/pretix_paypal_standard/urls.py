from django.urls import re_path

from . import views


event_patterns = [
    re_path(r'^paypal-standard/return/(?P<token>[^/]+)/$', views.success, name='return'),
    re_path(r'^paypal-standard/status/(?P<token>[^/]+)/$', views.status, name='status'),
    re_path(r'^paypal-standard/cancel/(?P<token>[^/]+)/$', views.cancel, name='cancel'),
    re_path(r'^paypal-standard/ipn/$', views.ipn, name='ipn'),
]
# IPNs must keep working for unpublished/test events, without a staff session.
# Browser callbacks are authenticated with their own signed capability.
for entry in event_patterns:
    entry.pattern._require_live = False

# Starting a payment requires the normal published-event access checks.
event_patterns.append(
    re_path(r'^paypal-standard/website/(?P<token>[^/]+)/$', views.website, name='website'),
)
