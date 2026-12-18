from datetime import timedelta

from django.core.cache import cache
from django.db.models import F, Q
from django.utils import timezone

from account.models import Transaction

from .models import DataPackage, NetworkProviderConfig, Order
from .provider_status import dataplug_order_filter, parse_provider_time

REFRESH_SECONDS = 60
LOOKBACK_HOURS = 24
SAMPLE_LIMIT = 5
MAX_DELIVERY_DURATION = timedelta(minutes=30)
CACHE_KEY = 'data:delivery-stats:v5'
NETWORK_NAMES = dict(NetworkProviderConfig.Network.choices)
NETWORK_PRIORITY = {'mtn': 0, 'mtn_express': 1}


def _network_key(network):
    return network.strip().lower().replace('-', '_').replace(' ', '_')


def _speed(seconds):
    if seconds < 10 * 60:
        return 'super_fast'
    if seconds < 30 * 60:
        return 'fast'
    if seconds < 60 * 60:
        return 'moderate'
    return 'slow'


def _scoped_summaries(scoped_orders, now):
    active_networks = DataPackage.objects.filter(is_active=True).values_list('network', flat=True).distinct().order_by('network')
    labels_by_network = {}
    for label in active_networks:
        if label.strip():
            labels_by_network.setdefault(_network_key(label), []).append(label)

    completed = scoped_orders.filter(
        status=Order.Status.COMPLETED,
        payment_status=Transaction.Status.COMPLETED,
        refunded_at__isnull=True,
        delivered_at__range=(now - timedelta(hours=LOOKBACK_HOURS), now),
        delivered_at__gte=F('created_at'),
    ).filter(
        ~dataplug_order_filter() | Q(delivery_details__provider_state__status='delivered'),
    ).order_by('-delivered_at', '-pk').values_list(
        'created_at', 'delivered_at', 'delivery_details__provider_state__placed_at',
    )

    summaries = []
    for network in sorted(labels_by_network, key=lambda key: (NETWORK_PRIORITY.get(key, len(NETWORK_PRIORITY)), key)):
        labels = labels_by_network[network]
        recent = []
        for created_at, delivered_at, provider_placed_at in completed.filter(package__network__in=labels)[:SAMPLE_LIMIT]:
            placed_at = parse_provider_time(provider_placed_at) or created_at
            duration = delivered_at - placed_at
            if created_at <= placed_at and timedelta() <= duration <= MAX_DELIVERY_DURATION:
                recent.append((placed_at, delivered_at, duration))
        if not recent:
            continue
        total = sum((duration for _placed_at, _delivered_at, duration in recent), timedelta())
        average = total // timedelta(seconds=len(recent))
        placed_at, delivered_at, duration = recent[0]
        summaries.append({
            'network': network,
            'name': NETWORK_NAMES.get(network, labels[0].strip()),
            'sample_size': len(recent),
            'average_seconds': average,
            'speed': _speed(average),
            'latest_delivery': {
                'network': network,
                'placed_at': placed_at,
                'delivered_at': delivered_at,
                'duration_seconds': duration // timedelta(seconds=1),
            },
        })
    return summaries


def get_delivery_stats(scoped_orders, storefront_key):
    def snapshot():
        now = timezone.now()
        return {
            'networks': _scoped_summaries(scoped_orders, now),
            'overall': {'sample_size': 0, 'average_seconds': None, 'speed': None, 'latest_delivery': None},
            'updated_at': now,
            'stale': False,
            'refresh_seconds': REFRESH_SECONDS,
            'lookback_hours': LOOKBACK_HOURS,
        }

    return cache.get_or_set(f'{CACHE_KEY}:store:{storefront_key}', snapshot, timeout=REFRESH_SECONDS)
