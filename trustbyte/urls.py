"""URL configuration for the TrustByte backend."""

from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path


def health_check(request):
    """Cheap liveness check that does not touch the database."""
    response = JsonResponse({'status': 'ok'})
    response['Cache-Control'] = 'no-store'
    return response


urlpatterns = [
    path('health/', health_check, name='health-check'),
    path('admin/', admin.site.urls),
    path('accounts/', include('account.urls')),
    path('data/', include('data.urls')),
    path('targets/', include('targets.urls')),
]
