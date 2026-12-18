from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle


class GuestCheckoutRateThrottle(AnonRateThrottle):
    """Limit anonymous order/payment creation without throttling order reads."""

    scope = 'guest_checkout'

    def allow_request(self, request, view):
        if request.method != 'POST':
            return True
        return super().allow_request(request, view)


class OrderTrackingRateThrottle(SimpleRateThrottle):
    """Rate-limit recent-order tracking for guests and signed-in users."""

    scope = 'order_tracking'

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            ident = f'user-{request.user.pk}'
        else:
            ident = self.get_ident(request)
        return self.cache_format % {'scope': self.scope, 'ident': ident}


class UtilityServiceRateThrottle(SimpleRateThrottle):
    """Protect provider-backed utility lookups and checkout operations."""

    scope = 'utility_services'

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            ident = f'user-{request.user.pk}'
        else:
            ident = self.get_ident(request)
        return self.cache_format % {'scope': self.scope, 'ident': ident}
