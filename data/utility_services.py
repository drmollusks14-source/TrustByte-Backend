import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

import requests
from django.db import transaction
from django.utils import timezone

from account.models import Transaction
from .models import UtilityOrder, UtilityProviderConfig


logger = logging.getLogger(__name__)


class UtilityProviderError(Exception):
    def __init__(self, message, *, http_status=None, payload=None, retryable=False):
        super().__init__(message)
        self.http_status = http_status
        self.payload = payload if isinstance(payload, dict) else {}
        self.retryable = retryable


def get_utility_config(service_type):
    return UtilityProviderConfig.objects.select_related('provider').filter(
        service_type=service_type,
        is_active=True,
        provider__is_active=True,
    ).first()


def _provider_timeout(config):
    raw_timeout = (config.provider.settings or {}).get('timeout', 20)
    try:
        return min(max(float(raw_timeout), 3.0), 45.0)
    except (TypeError, ValueError):
        return 20.0


def _provider_headers(config, *, idempotency_key=None):
    headers = {
        'Content-Type': 'application/json',
    }
    auth_header = str(
        (config.provider.settings or {}).get('utility_auth_header', 'x-api-key')
    ).strip().lower()
    if auth_header == 'authorization':
        headers['Authorization'] = f'Bearer {config.provider.api_key}'
    else:
        headers['x-api-key'] = config.provider.api_key
    if idempotency_key:
        headers['idempotency-key'] = idempotency_key
    return headers


def _post_to_provider(config, payload, *, idempotency_key=None):
    try:
        response = requests.post(
            config.endpoint_url,
            json=payload,
            headers=_provider_headers(config, idempotency_key=idempotency_key),
            timeout=_provider_timeout(config),
        )
    except requests.Timeout as exc:
        raise UtilityProviderError(
            'The utility provider did not respond in time.',
            retryable=True,
        ) from exc
    except requests.RequestException as exc:
        raise UtilityProviderError(
            'The utility provider is temporarily unavailable.',
            retryable=True,
        ) from exc

    try:
        body = response.json()
    except ValueError as exc:
        raise UtilityProviderError(
            'The utility provider returned an invalid response.',
            http_status=response.status_code,
            retryable=response.status_code >= 500,
        ) from exc

    if not isinstance(body, dict):
        raise UtilityProviderError(
            'The utility provider returned an invalid response.',
            http_status=response.status_code,
            retryable=response.status_code >= 500,
        )

    if not response.ok or body.get('success') is False:
        message = body.get('error') or body.get('message') or 'Utility provider request failed.'
        raise UtilityProviderError(
            str(message)[:500],
            http_status=response.status_code,
            payload=body,
            retryable=response.status_code >= 500 and response.status_code != 502,
        )
    return body


def lookup_utility_account(service_type, recipient):
    config = get_utility_config(service_type)
    if not config:
        raise UtilityProviderError('This utility service is not currently available.')

    body = _post_to_provider(config, {
        'action': 'lookup',
        'service_type': config.get_service_key(),
        'recipient': recipient,
    })
    customer_name = str(body.get('customer_name') or '').strip()
    if not customer_name:
        raise UtilityProviderError('The utility provider could not verify this account.')
    return {
        'service_type': service_type,
        'recipient': recipient,
        'customer_name': customer_name,
        'detail': body.get('detail'),
    }


def _decimal(value, default='0'):
    try:
        return Decimal(str(value)).quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)


def _rate_decimal(value):
    try:
        return Decimal(str(value)).quantize(Decimal('0.000001'))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal('0.000000')


def _safe_purchase_response(body):
    purchase = body.get('purchase') if isinstance(body.get('purchase'), dict) else {}
    return {
        'success': bool(body.get('success')),
        'purchase': {
            key: purchase.get(key)
            for key in (
                'id', 'service_type', 'recipient', 'amount', 'status',
                'provider_reference', 'commission_rate', 'commission_amount',
                'created_at',
            )
            if purchase.get(key) is not None
        },
    }


def purchase_utility(order):
    config = get_utility_config(order.service_type)
    if not config:
        raise UtilityProviderError('This utility service is not currently available.')

    payload = {
        'action': 'purchase',
        'service_type': config.get_service_key(),
        'recipient': order.recipient,
        'amount': float(order.amount),
    }
    if order.service_type == UtilityProviderConfig.ServiceType.ECG:
        payload['phone_number'] = order.phone_number

    body = _post_to_provider(
        config,
        payload,
        idempotency_key=f'utility-{order.id}',
    )
    purchase = body.get('purchase') if isinstance(body.get('purchase'), dict) else {}
    if not purchase or not purchase.get('id'):
        raise UtilityProviderError('The utility provider returned an incomplete purchase response.')
    returned_recipient = str(purchase.get('recipient') or '').strip()
    if returned_recipient and returned_recipient != order.recipient:
        raise UtilityProviderError('The utility provider returned a different recipient.')
    if purchase.get('amount') is not None and _decimal(purchase.get('amount')) != order.amount:
        raise UtilityProviderError('The utility provider returned a different purchase amount.')
    returned_service = str(purchase.get('service_type') or '').strip().lower()
    if returned_service and returned_service not in {
        order.service_type,
        config.get_service_key().lower(),
    }:
        raise UtilityProviderError('The utility provider returned a different service type.')
    returned_status = str(purchase.get('status') or '').strip().lower()
    if returned_status and returned_status not in {'completed', 'success', 'successful'}:
        raise UtilityProviderError(
            'The utility provider has not confirmed completion yet.',
            retryable=True,
        )
    return config, purchase, _safe_purchase_response(body)


def process_utility_payment(order_id):
    """Fulfil a paid utility order with a stable provider idempotency key."""
    with transaction.atomic():
        order = UtilityOrder.objects.select_for_update().select_related('transaction').get(id=order_id)
        if order.status == UtilityOrder.Status.COMPLETED:
            return True, None, order
        if order.status in (
            UtilityOrder.Status.REFUND_REQUIRED,
            UtilityOrder.Status.REFUNDED,
        ):
            return False, order.failure_reason or 'This order requires a refund.', order
        if not order.transaction_id or order.transaction.status != Transaction.Status.COMPLETED:
            return False, 'Payment has not been confirmed.', order

        if (
            order.status == UtilityOrder.Status.PROCESSING
            and order.last_provider_attempt_at
            and timezone.now() - order.last_provider_attempt_at < timedelta(seconds=30)
        ):
            return False, 'The utility purchase is still being confirmed.', order

        order.payment_status = Transaction.Status.COMPLETED
        order.status = UtilityOrder.Status.PROCESSING
        order.paid_at = order.paid_at or timezone.now()
        order.provider_attempt_count += 1
        order.last_provider_attempt_at = timezone.now()
        order.failure_reason = ''
        order.save(update_fields=[
            'payment_status', 'status', 'paid_at', 'provider_attempt_count',
            'last_provider_attempt_at', 'failure_reason', 'updated_at',
        ])

    try:
        config, purchase, safe_response = purchase_utility(order)
    except UtilityProviderError as exc:
        public_error = str(exc)
        if not exc.retryable:
            public_error = (
                'The utility provider could not complete this purchase. '
                'A refund is required.'
            )
        logger.warning(
            'utility.purchase_failed order_id=%s service_type=%s http_status=%s retryable=%s',
            order.id,
            order.service_type,
            exc.http_status,
            exc.retryable,
        )
        with transaction.atomic():
            locked = UtilityOrder.objects.select_for_update().get(id=order.id)
            locked.failure_reason = public_error
            locked.provider_response = {
                'success': False,
                'http_status': exc.http_status,
                'error': public_error,
            }
            if not exc.retryable:
                locked.status = UtilityOrder.Status.REFUND_REQUIRED
            locked.save(update_fields=[
                'failure_reason', 'provider_response', 'status', 'updated_at',
            ])
        return False, public_error, locked

    with transaction.atomic():
        locked = UtilityOrder.objects.select_for_update().get(id=order.id)
        if locked.status == UtilityOrder.Status.COMPLETED:
            return True, None, locked
        locked.provider = config.provider
        locked.provider_reference = str(
            purchase.get('provider_reference') or purchase.get('id') or ''
        )[:200]
        locked.provider_response = safe_response
        locked.commission_rate = _rate_decimal(purchase.get('commission_rate'))
        locked.commission_amount = _decimal(purchase.get('commission_amount'))
        locked.status = UtilityOrder.Status.COMPLETED
        locked.failure_reason = ''
        locked.completed_at = timezone.now()
        locked.save(update_fields=[
            'provider', 'provider_reference', 'provider_response',
            'commission_rate', 'commission_amount', 'status',
            'failure_reason', 'completed_at', 'updated_at',
        ])
    logger.info(
        'utility.purchase_completed order_id=%s service_type=%s provider_id=%s',
        locked.id,
        locked.service_type,
        locked.provider_id,
    )
    return True, None, locked
