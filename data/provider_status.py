from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import Order


DATAPLUG_BASE_URL = 'https://api.dataplug.store/functions/v1'
DATAPLUG_PURCHASE_URL = f'{DATAPLUG_BASE_URL}/purchase'
DATAPLUG_TRACK_URL = f'{DATAPLUG_BASE_URL}/track-order'
PROVIDER_STATE_KEY = 'provider_state'
PROVIDER_ORDER_STATUSES = {
    'processing': Order.Status.PROCESSING,
    'waiting': Order.Status.WAITING,
    'unverified': Order.Status.UNVERIFIED,
    'delivered': Order.Status.COMPLETED,
    'failed': Order.Status.FAILED,
    'refunded': Order.Status.REFUNDED,
}
IN_PROGRESS_PROVIDER_STATUSES = ('processing', 'waiting', 'unverified')
FINAL_PROVIDER_STATUSES = ('delivered', 'failed', 'refunded')
FINAL_ORDER_STATUSES = (Order.Status.DELIVERED, Order.Status.COMPLETED, Order.Status.FAILED, Order.Status.REFUNDED)
PROVIDER_REFERENCE_FIELDS = ('order_id', 'reference')
DATAPLUG_MANAGED_ORDER_FIELDS = (
    'provider', 'provider_response', 'status', 'failure_reason', 'delivery_details', 'delivered_at', 'refunded_at',
    'package', 'agent', 'sub_agent', 'transaction', 'payment_status',
    'customer_price', 'agent_base_price', 'sub_agent_base_price', 'agent_profit', 'sub_agent_profit',
)


def as_dict(value):
    return value if isinstance(value, dict) else {}


def parse_provider_time(value):
    if not isinstance(value, str):
        return None
    try:
        timestamp = parse_datetime(value)
    except ValueError:
        return None
    return timestamp if timestamp and timezone.is_aware(timestamp) else None


def is_dataplug(provider):
    return bool(provider and provider.api_url.rstrip('/').lower() == DATAPLUG_PURCHASE_URL)


def dataplug_order_filter():
    return Q(provider__api_url__iexact=DATAPLUG_PURCHASE_URL) | Q(provider__api_url__iexact=f'{DATAPLUG_PURCHASE_URL}/')


def provider_reference(receipt):
    receipt = as_dict(receipt)
    data = as_dict(receipt.get('data'))
    for field in PROVIDER_REFERENCE_FIELDS:
        for value in (data.get(field), receipt.get(field)):
            if isinstance(value, str) and 0 < len(value.strip()) <= 255:
                return value.strip()
    return None


def provider_order_status(data):
    status = as_dict(data).get('status')
    return status if isinstance(status, str) and status in PROVIDER_ORDER_STATUSES else None


def purchase_order_status(receipt):
    receipt = as_dict(receipt)
    data = as_dict(receipt.get('data'))
    return provider_order_status(data if 'status' in data else receipt)


def saved_provider_state(order):
    return as_dict(as_dict(order.delivery_details).get(PROVIDER_STATE_KEY))


def saved_provider_status(order):
    return provider_order_status(saved_provider_state(order)) or purchase_order_status(order.provider_response)


def legacy_unconfirmed_order(order):
    return bool(
        is_dataplug(order.provider)
        and provider_order_status(saved_provider_state(order)) not in FINAL_PROVIDER_STATUSES
        and (
            order.status in (Order.Status.COMPLETED, Order.Status.DELIVERED)
            or saved_provider_status(order) in IN_PROGRESS_PROVIDER_STATUSES
            or provider_reference(order.provider_response)
            or as_dict(order.provider_response).get('provider_reference')
            or as_dict(as_dict(order.provider_response).get('data')).get('provider_reference')
        )
    )


def provider_reference_filter():
    references = Q()
    for field in PROVIDER_REFERENCE_FIELDS:
        for prefix in ('provider_response', 'provider_response__data'):
            path = f'{prefix}__{field}'
            references |= Q(**{f'{path}__isnull': False}) & ~Q(**{f'{path}__in': (None, '')})
    return references


def reported_order_status(order):
    if order.refunded_at:
        return Order.Status.REFUNDED
    confirmed = provider_order_status(saved_provider_state(order))
    if confirmed in FINAL_PROVIDER_STATUSES and is_dataplug(order.provider):
        return PROVIDER_ORDER_STATUSES[confirmed]
    if order.status in FINAL_ORDER_STATUSES and legacy_unconfirmed_order(order):
        saved_status = saved_provider_status(order)
        if saved_status in IN_PROGRESS_PROVIDER_STATUSES:
            return PROVIDER_ORDER_STATUSES[saved_status]
        return Order.Status.UNVERIFIED
    return order.status
