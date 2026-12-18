import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

import requests
from django.db import transaction as db_transaction
from django.utils import timezone

from account.models import Transaction, Wallet

from .delivery_stats import LOOKBACK_HOURS
from .models import NetworkProviderConfig, Order, OrderStatusLog
from .provider_status import (
    DATAPLUG_TRACK_URL,
    FINAL_PROVIDER_STATUSES,
    PROVIDER_ORDER_STATUSES,
    PROVIDER_STATE_KEY,
    as_dict,
    is_dataplug,
    parse_provider_time,
    provider_order_status,
    provider_reference,
    purchase_order_status,
    reported_order_status,
    saved_provider_state,
)

logger = logging.getLogger(__name__)


def _network_key(network):
    return network.strip().lower().replace(' ', '_').replace('-', '_')


def get_provider_for_network(network):
    config = NetworkProviderConfig.objects.filter(
        network__iexact=_network_key(network), is_active=True, provider__is_active=True,
    ).select_related('provider').first()
    return config.provider if config else None


def get_network_key(provider, network):
    key = _network_key(network)
    return as_dict(provider.network_mappings).get(key, key if is_dataplug(provider) else network)


def call_data_service(order):
    provider = order.provider
    phone = order.recipient_phone or (order.customer.phone_number if order.customer_id else None)
    if not phone:
        return False, None, 'The order has no recipient number.'

    payload = {
        'network': get_network_key(provider, order.package.network),
        'phone': phone,
        'recipient_phone': phone,
        'size_gb': float(order.package.size_gb) if is_dataplug(provider) else str(order.package.size_gb),
        'order_reference': str(order.pk),
    }
    try:
        response = requests.post(
            provider.api_url, json=payload, headers={'Authorization': f'Bearer {provider.api_key}'},
            timeout=(3, 15), allow_redirects=False,
        )
    except requests.RequestException as error:
        logger.warning('data.purchase_unconfirmed order=%s error=%s', order.pk, type(error).__name__)
        return None, None, 'Provider submission could not be confirmed. Do not resubmit before checking it.'

    if 400 <= response.status_code < 500 and response.status_code not in (408, 429):
        logger.warning('data.purchase_rejected order=%s http_status=%s', order.pk, response.status_code)
        return False, None, 'The data provider rejected the order.'
    try:
        receipt = as_dict(response.json())
    except ValueError:
        receipt = {}
    if 200 <= response.status_code < 300:
        accepted = receipt.get('success') is True
        if not is_dataplug(provider):
            accepted = accepted or receipt.get('status') == 'success' or receipt.get('code') in (200, 201)
        if accepted and (provider_reference(receipt) or not is_dataplug(provider)):
            data = as_dict(receipt.get('data'))
            keys = ('order_id', 'reference', 'provider_reference', 'status', 'created_at', 'updated_at', 'delivered_at')
            saved = {key: receipt[key] for key in keys if isinstance(receipt.get(key), str)}
            saved['data'] = {key: data[key] for key in keys if isinstance(data.get(key), str)}
            return True, saved, None
        if receipt.get('success') is False:
            return False, None, 'The data provider rejected the order.'

    logger.warning('data.purchase_unconfirmed order=%s http_status=%s', order.pk, response.status_code)
    return None, None, 'Provider submission could not be confirmed. Do not resubmit before checking it.'




# def credit_profits(order):
#     """
#     Credit profits to agent and sub-agent wallets after successful delivery.
#     """
#     from account.models import Transaction, Wallet
    
#     with db_transaction.atomic():
#         # Credit agent profit
#         if order.agent and order.agent_profit > 0:
#             wallet = Wallet.objects.get(user=order.agent)
#             wallet.deposit(order.agent_profit)
            
#             # Create commission transaction
#             Transaction.objects.create(
#                 user=order.agent,
#                 amount=order.agent_profit,
#                 transaction_type=Transaction.TransactionType.COMMISSION,
#                 source=Transaction.Source.DATASELLING,
#                 description=f"Commission from order {order.id[:8]} - {order.package.network} {order.package.size_gb}GB",
#                 metadata={
#                     "order_id": str(order.id),
#                     "customer_id": str(order.customer.id),
#                     "package_id": str(order.package.id),
#                     "source_type": "data_selling"
#                 },
#                 status=Transaction.Status.COMPLETED
#             )
#             logger.info(f"Credited {order.agent_profit} to agent {order.agent.username} for order {order.id}")
        
#         # Credit sub-agent profit
#         if order.sub_agent and order.sub_agent_profit > 0:
#             wallet = Wallet.objects.get(user=order.sub_agent)
#             wallet.deposit(order.sub_agent_profit)
            
#             # Create commission transaction
#             Transaction.objects.create(
#                 user=order.sub_agent,
#                 amount=order.sub_agent_profit,
#                 transaction_type=Transaction.TransactionType.COMMISSION,
#                 source=Transaction.Source.DATASELLING,
#                 description=f"Commission from order {order.id[:8]} - {order.package.network} {order.package.size_gb}GB",
#                 metadata={
#                     "order_id": str(order.id),
#                     "customer_id": str(order.customer.id),
#                     "package_id": str(order.package.id),
#                     "source_type": "data_selling",
#                     "agent_id": str(order.agent.id) if order.agent else None
#                 },
#                 status=Transaction.Status.COMPLETED
#             )
#             logger.info(f"Credited {order.sub_agent_profit} to sub-agent {order.sub_agent.username} for order {order.id}")

def credit_profits(order):
    """
    Credit profits to agent and sub-agent wallets after successful delivery.

    Idempotent: safe to call multiple times for the same order. A
    commission already recorded as COMPLETED for this order+user is
    never credited twice.
    """
    from account.models import Transaction, Wallet

    with db_transaction.atomic():
        # ---- Agent profit ----
        if order.agent and order.agent_profit > 0:
            if _commission_already_credited(order.agent, order.id):
                logger.info(
                    f"Skipping agent commission for order {order.id} — "
                    f"already credited to agent {order.agent_id}"
                )
            else:
                wallet, _ = Wallet.objects.select_for_update().get_or_create(
                    user=order.agent, defaults={'balance': Decimal('0.00')},
                )
                wallet.deposit(order.agent_profit)

                Transaction.objects.create(
                    user=order.agent,
                    amount=order.agent_profit,
                    transaction_type=Transaction.TransactionType.COMMISSION,
                    source=Transaction.Source.DATASELLING,
                    description=f"Commission from order {str(order.id)[:8]} - {order.package.network} {order.package.size_gb}GB",
                    metadata={
                        "order_id": str(order.id),
                        "customer_id": str(order.customer_id) if order.customer_id else None,
                        "guest_phone": order.guest_phone or order.recipient_phone or None,
                        "package_id": str(order.package.id),
                        "source_type": "data_selling",
                    },
                    status=Transaction.Status.COMPLETED,
                )
                logger.info(
                    f"Credited {order.agent_profit} to agent {order.agent.username} "
                    f"for order {order.id}"
                )

        # ---- Sub-agent profit ----
        if order.sub_agent and order.sub_agent_profit > 0:
            if _commission_already_credited(order.sub_agent, order.id):
                logger.info(
                    f"Skipping sub-agent commission for order {order.id} — "
                    f"already credited to sub-agent {order.sub_agent_id}"
                )
            else:
                wallet, _ = Wallet.objects.select_for_update().get_or_create(
                    user=order.sub_agent, defaults={'balance': Decimal('0.00')},
                )
                wallet.deposit(order.sub_agent_profit)

                Transaction.objects.create(
                    user=order.sub_agent,
                    amount=order.sub_agent_profit,
                    transaction_type=Transaction.TransactionType.COMMISSION,
                    source=Transaction.Source.DATASELLING,
                    description=f"Commission from order {str(order.id)[:8]} - {order.package.network} {order.package.size_gb}GB",
                    metadata={
                        "order_id": str(order.id),
                        "customer_id": str(order.customer_id) if order.customer_id else None,
                        "guest_phone": order.guest_phone or order.recipient_phone or None,
                        "package_id": str(order.package.id),
                        "source_type": "data_selling",
                        "agent_id": str(order.agent.id) if order.agent else None,
                    },
                    status=Transaction.Status.COMPLETED,
                )
                logger.info(
                    f"Credited {order.sub_agent_profit} to sub-agent "
                    f"{order.sub_agent.username} for order {order.id}"
                )





def _has_seller_commissions(order):
    return bool((order.agent_id and order.agent_profit > 0) or (order.sub_agent_id and order.sub_agent_profit > 0))


def _has_delivery_confirmation(order):
    reference = provider_reference(order.provider_response)
    state = saved_provider_state(order)
    return bool(reference and state.get('status') == 'delivered' and state.get('confirmed_reference') == reference)


def _set_provider_state(order, state):
    order.delivery_details = {**as_dict(order.delivery_details), PROVIDER_STATE_KEY: state}


def _record_sync_attempt(order):
    _set_provider_state(order, {**saved_provider_state(order), 'checked_at': timezone.now().isoformat()})
    order.save(update_fields=['delivery_details'])


def _try_settle_delivery_commissions(order):
    if not _has_seller_commissions(order) or saved_provider_state(order).get('commissions_settled_at'):
        return False
    try:
        with db_transaction.atomic():
            credit_profits(order)
            _set_provider_state(order, {
                **saved_provider_state(order), 'commissions_settled_at': timezone.now().isoformat(),
            })
            order.save(update_fields=['delivery_details'])
    except Exception:
        logger.exception('data.delivery_commission_failed order=%s', order.pk)
        return False
    return True


def has_pending_delivery_commissions(order):
    return bool(
        not order.refunded_at and order.payment_status == Transaction.Status.COMPLETED
        and order.status == Order.Status.COMPLETED and is_dataplug(order.provider)
        and _has_delivery_confirmation(order) and _has_seller_commissions(order)
        and not saved_provider_state(order).get('commissions_settled_at')
    )


def reconcile_delivery_commissions(order):
    with db_transaction.atomic():
        locked = Order.objects.select_for_update().filter(pk=order.pk).first()
        if not locked or not has_pending_delivery_commissions(locked):
            return False
        _record_sync_attempt(locked)
        return _try_settle_delivery_commissions(locked)


def _apply_provider_status(order, status, data):
    previous_state = saved_provider_state(order)
    previously_confirmed = _has_delivery_confirmation(order)
    now = timezone.now()
    reported_at = parse_provider_time(data.get('updated_at'))
    observed_at = reported_at if reported_at and order.created_at <= reported_at <= now else None
    previous_at = parse_provider_time(previous_state.get('updated_at'))
    stale_nonfinal = status not in FINAL_PROVIDER_STATUSES and observed_at and previous_at and observed_at < previous_at
    if (previously_confirmed and status != 'delivered') or stale_nonfinal:
        _record_sync_attempt(order)
        return

    previous_status = order.status
    order.status = PROVIDER_ORDER_STATUSES[status]
    provider_placed_at = (
        parse_provider_time(data.get('created_at')) or parse_provider_time(previous_state.get('placed_at'))
    )
    if provider_placed_at and not order.created_at <= provider_placed_at <= now:
        provider_placed_at = None
    placed_at = provider_placed_at or order.created_at
    order.delivered_at = None if status != 'delivered' else next((
        timestamp for timestamp in (
            parse_provider_time(data.get('delivered_at')),
            order.delivered_at if previously_confirmed else None,
            observed_at,
        ) if timestamp and placed_at <= timestamp <= now
    ), None)
    order.failure_reason = {
        'failed': 'The data provider could not deliver this order.',
        'refunded': 'The provider refunded the fulfillment. This does not refund the customer payment.',
    }.get(status, '')
    state = {
        'status': status,
        'checked_at': now.isoformat(),
        'updated_at': (observed_at or previous_at).isoformat() if (observed_at or previous_at) else None,
    }
    if provider_placed_at:
        state['placed_at'] = provider_placed_at.isoformat()
    if status == 'delivered':
        state['timing_checked'] = True
        reference = provider_reference(order.provider_response)
        if reference:
            state['confirmed_reference'] = reference
        if previously_confirmed and previous_state.get('commissions_settled_at'):
            state['commissions_settled_at'] = previous_state['commissions_settled_at']
    _set_provider_state(order, state)
    order.save(update_fields=['status', 'delivered_at', 'delivery_details', 'failure_reason', 'updated_at'])
    if previous_status != order.status:
        OrderStatusLog.objects.create(order=order, status=order.status, notes=f'Provider status: {status}')
    if status == 'delivered':
        _try_settle_delivery_commissions(order)


def _submit_paid_order(order, *, retry=False):
    with db_transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if locked.refunded_at or locked.status == Order.Status.REFUNDED:
            return False, 'A refunded order cannot be submitted.'
        if retry:
            if locked.payment_status != Transaction.Status.COMPLETED or locked.status != Order.Status.FAILED:
                return False, 'Only paid, failed orders can be retried.'
            if reported_order_status(locked) != Order.Status.FAILED:
                return False, 'Check the live provider status before retrying this order.'
            locked.retry_count += 1
            locked.last_retry_at = timezone.now()
        else:
            if (
                not locked.transaction_id or locked.transaction_id != order.transaction_id
                or locked.transaction.status != Transaction.Status.COMPLETED
            ):
                return False, 'No verified payment is linked to this order.'
            if locked.payment_status != Transaction.Status.COMPLETED:
                locked.payment_status = Transaction.Status.COMPLETED
                locked.save(update_fields=['payment_status', 'updated_at'])
            if locked.status != Order.Status.PENDING or provider_reference(locked.provider_response):
                order.refresh_from_db()
                return locked.status != Order.Status.FAILED, locked.failure_reason or None

        locked.provider = get_provider_for_network(locked.package.network)
        locked.provider_response = {}
        locked.delivery_details = {
            key: value for key, value in as_dict(locked.delivery_details).items() if key != PROVIDER_STATE_KEY
        }
        locked.delivered_at = None
        locked.status = Order.Status.PROCESSING if locked.provider else Order.Status.FAILED
        locked.failure_reason = '' if locked.provider else 'No active provider is configured for this network.'
        locked.save(update_fields=[
            'provider', 'provider_response', 'delivery_details', 'delivered_at', 'status', 'failure_reason',
            'retry_count', 'last_retry_at', 'updated_at',
        ])
    if not locked.provider_id:
        order.refresh_from_db()
        return False, order.failure_reason

    accepted, receipt, error = call_data_service(locked)
    with db_transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if locked.status == Order.Status.PROCESSING and not locked.refunded_at:
            if accepted:
                locked.provider_response = receipt
                locked.save(update_fields=['provider_response', 'updated_at'])
                status = purchase_order_status(receipt)
                if status:
                    data = as_dict(receipt.get('data')) or receipt
                    _apply_provider_status(locked, status, data)
            else:
                if accepted is False:
                    locked.status = Order.Status.FAILED
                    OrderStatusLog.objects.create(order=locked, status=locked.status, notes=error)
                locked.failure_reason = error
                locked.save(update_fields=['status', 'failure_reason', 'updated_at'])

    order.refresh_from_db()
    return bool(accepted) and order.status not in (Order.Status.FAILED, Order.Status.REFUNDED), order.failure_reason or None


def process_successful_payment(order):
    """Record the verified payment and submit fulfillment once."""
    return _submit_paid_order(order)


def retry_failed_order(order):
    return _submit_paid_order(order, retry=True)


def can_track_order(order, *, repair_timing=False):
    if not (
        not order.refunded_at and order.payment_status == Transaction.Status.COMPLETED
        and is_dataplug(order.provider) and order.provider.api_key and provider_reference(order.provider_response)
    ):
        return False
    state = saved_provider_state(order)
    provider_status = provider_order_status(state)
    return (
        provider_status not in FINAL_PROVIDER_STATUSES
        or order.status != PROVIDER_ORDER_STATUSES[provider_status]
        or (provider_status == 'delivered' and not _has_delivery_confirmation(order) and (
            _has_seller_commissions(order) or order.delivered_at is None
        ))
        or (repair_timing and provider_status == 'delivered' and not state.get('timing_checked') and (
            (order.delivered_at or order.created_at) >= timezone.now() - timedelta(hours=LOOKBACK_HOURS)
        ))
    )


def _fetch_provider_status(source):
    provider_id, api_key, reference = source
    try:
        response = requests.get(
            DATAPLUG_TRACK_URL, params={'reference': reference}, headers={'Authorization': f'Bearer {api_key}'},
            timeout=(2, 4), allow_redirects=False,
        )
        if response.status_code != 200:
            logger.warning('data.tracking_failed provider=%s http_status=%s', provider_id, response.status_code)
            return None
        payload = as_dict(response.json())
    except (requests.RequestException, ValueError) as error:
        logger.warning('data.tracking_failed provider=%s error=%s', provider_id, type(error).__name__)
        return None

    data = as_dict(payload.get('data'))
    if (
        payload.get('success') is not True or not provider_order_status(data)
        or provider_reference(data) != reference
    ):
        logger.warning('data.tracking_invalid_response provider=%s', provider_id)
        return None
    return data


def _save_provider_lookup(order, source, data, *, repair_timing=False):
    provider_id, _api_key, reference = source
    with db_transaction.atomic():
        locked = Order.objects.select_for_update().filter(pk=order.pk).first()
        if not locked:
            return False, None, None, 'The order is no longer available.'
        if locked.provider_id != provider_id or provider_reference(locked.provider_response) != reference:
            return False, None, None, 'The provider reference changed while checking this order.'
        if can_track_order(locked, repair_timing=repair_timing):
            if data is None:
                _record_sync_attempt(locked)
            else:
                _apply_provider_status(locked, data['status'], data)
        if data is None:
            return False, None, None, 'The provider could not confirm the order status.'
        return True, locked.status, {'status': provider_order_status(saved_provider_state(locked))}, None


def refresh_order_statuses(orders, *, repair_timing=False):
    lookups = [
        (order, (order.provider_id, order.provider.api_key, provider_reference(order.provider_response)))
        for order in orders if can_track_order(order, repair_timing=repair_timing)
    ]
    if not lookups:
        return {}
    sources = [source for _order, source in lookups]
    if len(sources) == 1:
        responses = [_fetch_provider_status(sources[0])]
    else:
        with ThreadPoolExecutor(max_workers=5) as executor:
            responses = list(executor.map(_fetch_provider_status, sources))
    return {
        order.pk: _save_provider_lookup(order, source, data, repair_timing=repair_timing)
        for (order, source), data in zip(lookups, responses)
    }


def track_order_status(order):
    return refresh_order_statuses([order]).get(order.pk, (True, order.status, None, None))












def _commission_already_credited(user, order_id):
    """
    True if a COMPLETED COMMISSION transaction for this user + order exists.
    Used to make credit_profits idempotent across Paystack retries.
    Transaction.reference is random, so we dedupe on metadata__order_id.
    """
    return Transaction.objects.filter(
        user=user,
        transaction_type=Transaction.TransactionType.COMMISSION,
        source=Transaction.Source.DATASELLING,
        status=Transaction.Status.COMPLETED,
        metadata__order_id=str(order_id),
    ).exists()




