from pretix.api.urls import event_router, orga_router
from .checkout import CheckoutViewSet
from .customers import CustomerViewSet

event_router.register('app_checkout', CheckoutViewSet, basename='app-checkout')
orga_router.register('app_customers', CustomerViewSet, basename='app-customers')
urlpatterns = []
