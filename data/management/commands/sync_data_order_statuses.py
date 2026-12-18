import logging
from contextlib import contextmanager
from datetime import timedelta
from itertools import islice
from time import sleep

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connection
from django.db.models import F, Q
from django.utils import timezone

from account.models import Transaction

from data.delivery_stats import LOOKBACK_HOURS
from data.models import Order
from data.provider_status import (
    FINAL_PROVIDER_STATUSES,
    PROVIDER_ORDER_STATUSES,
    dataplug_order_filter,
    provider_reference_filter,
)
from data.services import (
    can_track_order,
    has_pending_delivery_commissions,
    reconcile_delivery_commissions,
    refresh_order_statuses,
)


logger = logging.getLogger(__name__)
SYNC_LOCK_ID = 281732664108818685
RECHECK_SECONDS = 30


@contextmanager
def _sync_lock():
    if connection.vendor != 'postgresql':
        yield True
        return
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [SYNC_LOCK_ID])
        acquired = cursor.fetchone()[0]
        try:
            yield acquired
        finally:
            if acquired:
                cursor.execute('SELECT pg_advisory_unlock(%s)', [SYNC_LOCK_ID])


def _eligible_orders(now):
    matching_finals = Q()
    for status in FINAL_PROVIDER_STATUSES:
        matching_finals |= Q(status=PROVIDER_ORDER_STATUSES[status], delivery_details__provider_state__status=status)
    seller_commissions = Q(agent__isnull=False, agent_profit__gt=0) | Q(sub_agent__isnull=False, sub_agent_profit__gt=0)
    unsettled_commissions = seller_commissions & Q(delivery_details__provider_state__commissions_settled_at__isnull=True)
    unverified_timestamp = Q(delivered_at__isnull=True, delivery_details__provider_state__confirmed_reference__isnull=True)
    timing_cutoff = now - timedelta(hours=LOOKBACK_HOURS)
    repair_timing = Q(delivery_details__provider_state__timing_checked__isnull=True) & (
        Q(delivered_at__gte=timing_cutoff) | Q(delivered_at__isnull=True, created_at__gte=timing_cutoff)
    )
    needs_delivery_reconciliation = Q(delivery_details__provider_state__status='delivered') & (
        unsettled_commissions | unverified_timestamp | repair_timing
    )
    return Order.objects.filter(
        dataplug_order_filter(),
        provider_reference_filter(),
        Q(delivery_details__provider_state__status__isnull=True) | ~matching_finals | needs_delivery_reconciliation,
        Q(delivery_details__provider_state__checked_at__isnull=True)
        | Q(delivery_details__provider_state__checked_at__lte=(now - timedelta(seconds=RECHECK_SECONDS)).isoformat()),
        payment_status=Transaction.Status.COMPLETED,
        refunded_at__isnull=True,
    ).select_related('provider').order_by(
        F('delivery_details__provider_state__checked_at').asc(nulls_first=True), '-created_at', 'pk',
    )


def _take_orders(queryset, limit):
    orders = (
        order for order in queryset.iterator(chunk_size=100)
        if can_track_order(order, repair_timing=True) or has_pending_delivery_commissions(order)
    )
    return list(islice(orders, limit))


class Command(BaseCommand):
    help = 'Reconcile DataPlug delivery and commissions without resending purchases or changing customer payments.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=25)
        parser.add_argument('--hours', type=int, default=48, help='Age in hours of the priority queue, not an age limit.')
        parser.add_argument('--watch', action='store_true', help='Keep running without waiting for order tracking requests.')
        parser.add_argument('--interval', type=int, default=60, help='Seconds to wait between passes in watch mode.')

    def handle(self, *args, **options):
        limit, hours, interval, watch = (options[key] for key in ('limit', 'hours', 'interval', 'watch'))
        if not 1 <= limit <= 100 or not 1 <= hours <= 24 * 90:
            raise CommandError('--limit must be 1-100 and --hours must be 1-2160.')
        if interval < RECHECK_SECONDS:
            raise CommandError(f'--interval must be at least {RECHECK_SECONDS} seconds.')
        if watch:
            self.stdout.write(f'DataPlug status sync started (interval={interval}s; limit={limit}).')

        while True:
            try:
                with _sync_lock() as acquired:
                    if acquired:
                        self._sync(limit, hours, watch)
            except DatabaseError:
                if not watch:
                    raise
                logger.exception('data.status_sync_database_error')
            finally:
                if watch:
                    close_old_connections()
            if not watch:
                return
            sleep(interval)

    def _sync(self, limit, hours, watch):
        now = timezone.now()
        candidates = _eligible_orders(now)
        if limit == 1:
            orders = _take_orders(candidates, limit)
        else:
            cutoff = now - timedelta(hours=hours)
            recent = _take_orders(candidates.filter(created_at__gte=cutoff), limit)
            recent_quota = limit - max(1, limit // 5)
            older = _take_orders(candidates.filter(created_at__lt=cutoff), limit - min(len(recent), recent_quota))
            orders = recent[:limit - len(older)] + older

        retry_orders = [order for order in orders if has_pending_delivery_commissions(order)]
        settled = sum(reconcile_delivery_commissions(order) for order in retry_orders)
        tracking_orders = [order for order in orders if can_track_order(order, repair_timing=True)]
        refreshed = 0
        for offset in range(0, len(tracking_orders), 5):
            results = refresh_order_statuses(tracking_orders[offset:offset + 5], repair_timing=True)
            refreshed += sum(result[0] for result in results.values())
        if orders or not watch:
            self.stdout.write(
                f'Checked {len(tracking_orders)} DataPlug orders: {refreshed} refreshed, '
                f'{len(tracking_orders) - refreshed} unavailable; commission retries: {settled}/{len(retry_orders)} settled.'
            )
