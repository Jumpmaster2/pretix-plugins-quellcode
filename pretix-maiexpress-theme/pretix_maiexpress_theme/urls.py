from pretix.api.urls import event_router
from .checkout import CheckoutViewSet

event_router.register('app_checkout', CheckoutViewSet, basename='app-checkout')
urlpatterns = []
