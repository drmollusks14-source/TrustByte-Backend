from django.shortcuts import render
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response
from rest_framework import status
from django.db import DatabaseError, models
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.http import Http404
from django.utils import timezone
from django.utils.cache import patch_cache_control
import json
import re
from django.conf import settings
from .models import (
    DataPackage, PackagePricing, PriceAuditLog, 
    Order, OrderStatusLog, Recipient
)
from django.db import transaction as db_transaction
from .serializers import (
    DataPackageSerializer, DataPackageCreateSerializer, DataPackageUpdateSerializer,
    PackagePricingSerializer, PackagePricingCreateSerializer, 
    PackagePricingUpdateSerializer, BulkPackagePricingUpdateSerializer,
    OrderSerializer, OrderCreateSerializer, OrderStatusUpdateSerializer,
    OrderListSerializer, OrderSummarySerializer,OrderStatusSerializer,
    RecipientSerializer, RecipientCreateSerializer,
    GuestOrderCreateSerializer, GuestOrderSerializer,
)

from .serializers import OrderSerializer
from .delivery_stats import get_delivery_stats
from .provider_status import FINAL_ORDER_STATUSES, is_dataplug, reported_order_status
from .services import can_track_order, process_successful_payment, refresh_order_statuses, retry_failed_order, track_order_status
from .throttles import GuestCheckoutRateThrottle, OrderTrackingRateThrottle
from .guest_utils import guest_paystack_email, normalize_guest_phone
from account.models import Transaction, Wallet,User,AgentProfile
from account.serializers import TransactionCreateSerializer
from trustbyte.paystack_utils import (
    PaystackAPI,
    calculate_paystack_charge,
    expected_paystack_amount,
    paystack_breakdown_from_transaction,
    paystack_breakdown_payload,
    paystack_fee_metadata,
    paystack_payment_matches_amount,
)
from urllib.parse import urlparse
from django.db.models import Sum, Count, Q

# Create your views here.

import logging
import secrets
from decimal import Decimal
from django.utils.crypto import salted_hmac

logger = logging.getLogger(__name__)


GUEST_TOKEN_HEADER = 'X-Guest-Token'
GUEST_TOKEN_MIN_LENGTH = 32
GUEST_TOKEN_MAX_LENGTH = 256


def _guest_token_from_request(request):
    token = request.headers.get(GUEST_TOKEN_HEADER, '').strip()
    if GUEST_TOKEN_MIN_LENGTH <= len(token) <= GUEST_TOKEN_MAX_LENGTH:
        return token
    return None


def _guest_token_hash(token):
    return salted_hmac(
        'data.guest-order-access',
        token,
        algorithm='sha256',
    ).hexdigest()


def _guest_order_queryset(request):
    token = _guest_token_from_request(request)
    if not token:
        return None
    return Order.objects.filter(
        customer__isnull=True,
        guest_access_token_hash=_guest_token_hash(token),
    )


def _lock_guest_orders(queryset):
    """Lock only Order rows, never nullable tables joined with select_related."""
    return queryset.select_for_update(of=('self',))


def _paystack_payment_matches_order(order, verify_response):
    """Reject a verified reference if Paystack reports the wrong amount/currency."""
    expected = expected_paystack_amount(order.transaction, order.customer_price)
    return paystack_payment_matches_amount(verify_response, expected)


@db_transaction.atomic
def _record_data_payment_status(order, payment, payment_status, **metadata):
    locked_order = Order.objects.select_for_update().get(pk=order.pk)
    if locked_order.transaction_id != payment.pk or locked_order.refunded_at:
        return False
    locked_payment = Transaction.objects.select_for_update().get(pk=payment.pk)
    if payment_status != Transaction.Status.COMPLETED and (
        Transaction.Status.COMPLETED in (locked_order.payment_status, locked_payment.status)
    ):
        return False

    locked_payment.status = payment_status
    locked_payment.metadata = {**(locked_payment.metadata or {}), **metadata}
    locked_payment.save(update_fields=['status', 'metadata', 'updated_at'])
    if locked_order.payment_status != payment_status:
        locked_order.payment_status = payment_status
        locked_order.save(update_fields=['payment_status', 'updated_at'])
    return True


def _evaluate_optional_page(queryset, request, max_page_size=100):
    """Paginate only when a caller explicitly supplies page_size."""
    raw_page_size = request.query_params.get('page_size')
    if raw_page_size is None:
        rows = list(queryset)
        return rows, len(rows), {}

    try:
        page_size = min(max(int(raw_page_size), 1), max_page_size)
        page = max(int(request.query_params.get('page', 1)), 1)
    except (TypeError, ValueError):
        page_size, page = 20, 1

    total_count = queryset.count()
    offset = (page - 1) * page_size
    rows = list(queryset[offset:offset + page_size])
    return rows, total_count, {
        'page': page,
        'page_size': page_size,
        'total_pages': (total_count + page_size - 1) // page_size,
    }


def _storefront_profile(request, context_user):
    profile = getattr(request, 'context_profile', None)
    if profile is None and context_user is not None:
        profile = getattr(context_user, 'agent_profile', None)
    if profile is not None and context_user is not None:
        context_user._storefront_profile = profile
        if profile.parent_agent_id:
            context_user._storefront_parent_user = profile.parent_agent.user
    return profile


def _no_store(response):
    """Keep price-bearing responses out of browser and intermediary caches."""
    response['Cache-Control'] = 'no-store, max-age=0'
    response['Pragma'] = 'no-cache'
    return response


TRACKED_ORDER_LIMIT = 5


def _storefront_order_queryset(request):
    """Keep public order-derived data inside the current storefront boundary."""
    queryset = Order.objects.all()
    context_user = getattr(request, 'context_user', None)
    context_type = getattr(request, 'context_type', None)

    if context_type == User.Role.AGENT and context_user is not None:
        return queryset.filter(agent=context_user, sub_agent__isnull=True)
    if context_type == User.Role.SUB_AGENT and context_user is not None:
        return queryset.filter(sub_agent=context_user)
    return queryset.filter(agent__isnull=True, sub_agent__isnull=True)


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def delivery_stats_view(request):
    context_user = getattr(request, 'context_user', None)
    storefront_key = f'{request.context_type}:{context_user.pk}' if context_user else 'main'
    stats = get_delivery_stats(_storefront_order_queryset(request), storefront_key)
    response = Response({'status': 'success', 'data': stats})
    patch_cache_control(response, private=True, no_cache=True)
    return response


def _recipient_phone_variants(normalized_phone):
    subscriber_number = normalized_phone[1:]
    return {
        normalized_phone,
        subscriber_number,
        f'233{subscriber_number}',
        f'+233{subscriber_number}',
    }


def _customer_safe_tracking_payload(order):
    normalized_phone = normalize_guest_phone(order.recipient_phone)
    masked_phone = (
        f'{normalized_phone[:3]}****{normalized_phone[-3:]}'
        if len(normalized_phone) == 10
        else 'Hidden'
    )
    fulfillment = reported_order_status(order)
    fulfillment_label = dict(Order.Status.choices).get(fulfillment, fulfillment)
    if fulfillment in (Order.Status.COMPLETED, Order.Status.DELIVERED):
        fulfillment_label = 'Delivered'
    elif fulfillment == Order.Status.REFUNDED and not order.refunded_at:
        fulfillment_label = 'Refunded by provider'
    return {
        'reference': str(order.id)[:8].upper(),
        'network': order.package.network,
        'package_size_gb': str(order.package.size_gb),
        'recipient_phone': masked_phone,
        'payment_status': order.payment_status,
        'payment_status_display': (
            'Refunded' if order.refunded_at else 'Paid' if order.payment_status == Transaction.Status.COMPLETED
            else order.get_payment_status_display()
        ),
        'status': fulfillment,
        'status_display': fulfillment_label,
        'created_at': order.created_at,
        'updated_at': order.updated_at,
        'delivered_at': order.delivered_at if fulfillment in (Order.Status.DELIVERED, Order.Status.COMPLETED) else None,
    }


def _refresh_order_status_for_tracking(order, *, live_results=None):
    """Resolve the shipping status independently from the payment status."""
    status_before = reported_order_status(order)
    result = live_results.get(order.pk) if live_results is not None else (
        track_order_status(order) if can_track_order(order) else None
    )
    if result is not None:
        success, _, response_data, error_message = result
        order.refresh_from_db()
        fulfillment = reported_order_status(order)
        return {
            'success': success,
            'provider_called': True,
            'reason': None if success else 'PROVIDER_REFRESH_FAILED',
            'message': (
                'The latest delivery status was retrieved.'
                if success else 'Live delivery status is unavailable. Showing the last known status.'
            ),
            'status_before': status_before,
            'updated_status': fulfillment,
            'status_changed': fulfillment != status_before,
            'provider_response': response_data,
            'error': error_message,
        }

    if order.refunded_at:
        reason, message = 'REFUNDED', 'The order was refunded.'
    elif order.payment_status != Transaction.Status.COMPLETED:
        reason, message = 'PAYMENT_NOT_COMPLETED', 'The order is waiting for payment confirmation.'
    elif status_before == Order.Status.REFUNDED:
        reason, message = 'TERMINAL_STATUS', 'The provider refunded the fulfillment. The customer payment is separate.'
    elif status_before in FINAL_ORDER_STATUSES:
        reason = 'TERMINAL_STATUS'
        if status_before in (Order.Status.DELIVERED, Order.Status.COMPLETED):
            message = 'The order has been delivered.'
        else:
            message = 'The order could not be completed. Please contact support.'
    else:
        reason, message = 'SAVED_STATUS', 'Showing the latest saved delivery status.'
    return {
        'success': True,
        'provider_called': False,
        'reason': reason,
        'message': message,
        'status_before': status_before,
        'updated_status': status_before,
        'status_changed': False,
        'provider_response': None,
        'error': None,
    }


def _can_access_pricing(user, pricing):
    if user.role == User.Role.ADMIN or pricing.user_id == user.id:
        return True
    return (
        user.role == User.Role.AGENT
        and pricing.price_type == PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE
        and AgentProfile.objects.filter(
            user_id=pricing.user_id,
            parent_agent__user=user,
            is_active=True,
        ).exists()
    )


def _can_modify_pricing(user, pricing):
    if user.role == User.Role.ADMIN:
        return True
    if user.role == User.Role.AGENT:
        if pricing.user_id == user.id:
            return pricing.price_type in (
                PackagePricing.PriceType.AGENT_CUSTOMER_PRICE,
                PackagePricing.PriceType.AGENT_SUB_BASE_PRICE,
            )
        return (
            pricing.price_type == PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE
            and AgentProfile.objects.filter(
                user_id=pricing.user_id,
                parent_agent__user=user,
                is_active=True,
            ).exists()
        )
    return (
        user.role == User.Role.SUB_AGENT
        and pricing.user_id == user.id
        and pricing.price_type == PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE
    )

# ==================== RECIPIENT VIEWS ====================
def _registration_commission_already_credited(agent_user, sub_agent_user):
    """
    True if a COMPLETED COMMISSION transaction already exists for this
    agent, sourced from REGISTRATION, for this specific sub-agent.
    Used to make handle_registration_payment idempotent so a Paystack
    webhook retry cannot double-credit the parent agent.
    """
    from account.models import Transaction
    return Transaction.objects.filter(
        user=agent_user,
        transaction_type=Transaction.TransactionType.COMMISSION,
        source=Transaction.Source.REGISTRATION,
        status=Transaction.Status.COMPLETED,
        metadata__sub_agent_id=str(sub_agent_user.id),
    ).exists()

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def recipient_list_create_view(request):
    """List all recipients for current user or create a new one."""

    if request.method == 'GET':
        recipients = Recipient.objects.filter(user=request.user, is_active=True).order_by('-created_at')

        # ============================================================
        # PAGINATION
        # ============================================================
        try:
            page_size = int(request.query_params.get('page_size', 20))
            page = int(request.query_params.get('page', 1))
            if page_size < 1:
                page_size = 20
            if page < 1:
                page = 1
        except ValueError:
            page_size, page = 20, 1

        total_count = recipients.count()
        offset = (page - 1) * page_size
        paginated = recipients[offset:offset + page_size]

        serializer = RecipientSerializer(paginated, many=True)
        total_pages = (total_count + page_size - 1) // page_size if page_size > 0 else 1

        return Response({
            'status': 'success',
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': total_pages,
            'data': serializer.data,
        }, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        serializer = RecipientCreateSerializer(
            data=request.data,
            context={'request': request}
        )

        if serializer.is_valid():
            recipient = serializer.save(user=request.user)
            return Response({
                'status': 'success',
                'message': 'Recipient saved successfully.',
                'data': RecipientSerializer(recipient).data
            }, status=status.HTTP_201_CREATED)

        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def recipient_detail_view(request, recipient_id):
    """Get, update, or delete a specific recipient."""
    
    recipient = get_object_or_404(Recipient, id=recipient_id, user=request.user)
    
    if request.method == 'GET':
        serializer = RecipientSerializer(recipient)
        return Response({
            'status': 'success',
            'data': serializer.data
        }, status=status.HTTP_200_OK)
    
    elif request.method in ['PUT', 'PATCH']:
        serializer = RecipientSerializer(
            recipient,
            data=request.data,
            partial=request.method == 'PATCH'
        )

        if serializer.is_valid():
            serializer.save()
            return Response({
                'status': 'success',
                'message': 'Recipient updated successfully.',
                'data': serializer.data
            }, status=status.HTTP_200_OK)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        recipient.is_active = False
        recipient.save()
        return Response({
            'status': 'success',
            'message': 'Recipient deleted successfully.'
        }, status=status.HTTP_200_OK)




@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def package_list_create_view(request):
    """List all packages with context-aware pricing."""
    
    if request.method == 'GET':
        # ============================================================
        # 🔥 Get context from request (set by middleware)
        # ============================================================
        context_user = getattr(request, 'context_user', None)
        context_type = getattr(request, 'context_type', None)
        context_subdomain = getattr(request, 'context_subdomain', None)
        
        # Log context for debugging
        logger.debug(f"📊 Package list request - Context User: {context_user}, Type: {context_type}, Subdomain: {context_subdomain}")
        
        # Check if user is authenticated AND is admin
        is_admin = request.user.is_authenticated and request.user.role == 'ADMIN'
        
        # Admin sees ALL packages (active + inactive)
        # Non-admin users see only active packages
        if is_admin:
            packages = DataPackage.objects.select_related('created_by').all()
        else:
            packages = DataPackage.objects.select_related('created_by').filter(is_active=True)
        
        # Filter by network
        network = request.query_params.get('network')
        if network:
            packages = packages.filter(network__icontains=network)
        
        packages = packages.order_by('-created_at')
        
        # ============================================================
        # 🔥 Check context for agent/sub-agent pricing
        # ============================================================
        # if context_user and context_type in ['AGENT', 'SUB_AGENT']:
        #     logger.info(f"📊 Returning context-aware pricing for {context_type}: {context_user.username}")
            
        #     data = []
        #     for package in packages:
        #         # Get the full pricing hierarchy
        #         pricing_info = get_package_pricing_hierarchy(package, context_user)
        #         data.append(pricing_info)
            
        #     return Response({
        #         'status': 'success',
        #         'count': len(data),
        #         'context': {
        #             'type': context_type,
        #             'subdomain': context_subdomain,
        #             'user': {
        #                 'id': context_user.id,
        #                 'username': context_user.username,
        #                 'role': context_user.role,
        #                 'shop_name': getattr(context_user, 'agent_profile', None).shop_name if hasattr(context_user, 'agent_profile') and context_user.agent_profile else None,
        #                 'store_url': getattr(context_user, 'agent_profile', None).store_url if hasattr(context_user, 'agent_profile') and context_user.agent_profile else None,
        #             }
        #         },
        #         'data': data
        #     }, status=status.HTTP_200_OK)
        
        if context_user and context_type in ['AGENT', 'SUB_AGENT']:
            logger.info(f"📊 Returning context-aware pricing for {context_type}: {context_user.username}")

            package_list, total_count, page_meta = _evaluate_optional_page(
                packages, request,
            )
            package_ids = [p.id for p in package_list]
            profile = _storefront_profile(request, context_user)

            pricing_user_ids = {context_user.id}
            if context_type == 'SUB_AGENT' and profile and profile.parent_agent_id:
                pricing_user_ids.add(profile.parent_agent.user_id)

            # --- Batch all pricing lookups in ONE query ---
            pricing_qs = PackagePricing.objects.filter(
                package_id__in=package_ids,
            )
            pricing_scope = models.Q(user_id__in=pricing_user_ids)

            # For agents, also fetch pricing for their sub-agents (for the custom price list)
            sub_agents_list = []
            if context_type == 'AGENT':
                sub_agents_list = list(
                    AgentProfile.objects.filter(parent_agent__user=context_user, is_active=True)
                    .select_related('user')
                )
                sub_agent_ids = [s.user_id for s in sub_agents_list]
                if sub_agent_ids:
                    pricing_scope |= models.Q(
                        user_id__in=sub_agent_ids,
                        price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE,
                    )

            pricing_qs = pricing_qs.filter(pricing_scope).only(
                'id', 'package_id', 'user_id', 'price_type', 'price',
            )

            # Build lookup dict
            pricing_lookup = {}
            pricing_id_lookup = {}
            for pp in pricing_qs:
                key = (str(pp.package_id), str(pp.user_id), pp.price_type)
                pricing_lookup[key] = pp.price
                pricing_id_lookup[key] = pp.id

            # Precompute sub-agent map for the hierarchy function
            sub_agents_map = {str(s.user_id): s for s in sub_agents_list}
            include_management = (
                request.user.is_authenticated
                and (
                    request.user.role == User.Role.ADMIN
                    or request.user.id == context_user.id
                )
            )

            data = []
            for package in package_list:
                pricing_info = get_package_pricing_hierarchy(
                    package, context_user,
                    pricing_lookup=pricing_lookup,
                    pricing_id_lookup=pricing_id_lookup,
                    sub_agents_list=sub_agents_list,
                    sub_agents_map=sub_agents_map,
                    include_management=include_management,
                )
                data.append(pricing_info)

            payload = {
                'status': 'success',
                'count': total_count,
                'context': {
                    'type': context_type,
                    'subdomain': context_subdomain,
                    'user': {
                        'id': context_user.id,
                        'username': context_user.username,
                        'role': context_user.role,
                        'shop_name': profile.shop_name if profile else None,
                        'store_url': profile.store_url if profile else None,
                    }
                },
                'data': data
            }
            payload.update(page_meta)
            return _no_store(Response(payload, status=status.HTTP_200_OK))


        # ============================================================
        # Main site - default serializer
        # ============================================================
        logger.info(f"📊 Returning default (main site) pricing")
        package_list, total_count, page_meta = _evaluate_optional_page(
            packages, request,
        )
        serializer = DataPackageSerializer(package_list, many=True)
        payload = {
            'status': 'success',
            'count': total_count,
            'context': {
                'type': 'main_site'
            },
            'data': serializer.data
        }
        payload.update(page_meta)
        return _no_store(Response(payload, status=status.HTTP_200_OK))
    
    elif request.method == 'POST':
        # Check authentication and admin role
        if not request.user.is_authenticated:
            return Response({
                'status': 'error',
                'message': 'Authentication required to create packages.'
            }, status=status.HTTP_401_UNAUTHORIZED)
        
        if request.user.role != 'ADMIN':
            return Response({
                'status': 'error',
                'message': 'Only admins can create packages.'
            }, status=status.HTTP_403_FORBIDDEN)
        
        serializer = DataPackageCreateSerializer(
            data=request.data,
            context={'request': request}
        )
        
        if serializer.is_valid():
            package = serializer.save()
            return Response({
                'status': 'success',
                'message': 'Package created successfully.',
                'data': DataPackageSerializer(package).data
            }, status=status.HTTP_201_CREATED)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)



def get_package_pricing_hierarchy(
    package,
    user,
    pricing_lookup=None,
    pricing_id_lookup=None,
    sub_agents_list=None,
    sub_agents_map=None,
    include_management=False,
):
    """
    Get complete pricing hierarchy for a package for a specific user.
    If pricing_lookup is provided, uses it instead of hitting the DB.
    """
    def _get(user_id, price_type):
        if pricing_lookup is None:
            return PackagePricing.objects.filter(
                package=package, user_id=user_id, price_type=price_type
            ).values_list('price', flat=True).first()
        return pricing_lookup.get((str(package.id), str(user_id), price_type))

    def _get_id(user_id, price_type):
        if not include_management:
            return None
        if pricing_id_lookup is None:
            return PackagePricing.objects.filter(
                package=package, user_id=user_id, price_type=price_type
            ).values_list('id', flat=True).first()
        return pricing_id_lookup.get((str(package.id), str(user_id), price_type))

    result = {
        'id': package.id,
        'network': package.network,
        'size_gb': package.size_gb,
        'base_price_customer': package.base_price_customer,
        'base_price_agent': package.base_price_agent,
        'is_active': package.is_active,
    }

    if user.role == User.Role.AGENT:
        admin_custom_price = _get(user.id, PackagePricing.PriceType.ADMIN_AGENT_CUSTOM)
        agent_customer_price = _get(user.id, PackagePricing.PriceType.AGENT_CUSTOMER_PRICE)
        agent_sub_base_price = _get(user.id, PackagePricing.PriceType.AGENT_SUB_BASE_PRICE)

        result['admin_custom_price'] = admin_custom_price if pricing_lookup is None else admin_custom_price
        result['agent_customer_price'] = agent_customer_price
        result['agent_sub_base_price'] = agent_sub_base_price
        if include_management:
            result['agent_customer_pricing_id'] = _get_id(
                user.id, PackagePricing.PriceType.AGENT_CUSTOMER_PRICE,
            )
            result['agent_sub_base_pricing_id'] = _get_id(
                user.id, PackagePricing.PriceType.AGENT_SUB_BASE_PRICE,
            )

        # Sub-agent custom prices
        if pricing_lookup is not None:
            sub_custom_prices = {
                str(uid): {
                    'username': sub_agents_map[uid].user.username,
                    'price': price,
                    'shop_name': sub_agents_map[uid].shop_name,
                }
                for (pkg_id, uid, pt), price in pricing_lookup.items()
                if pkg_id == str(package.id)
                and pt == PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE
                and uid in (sub_agents_map or {})
            }
        else:
            sub_custom_qs = PackagePricing.objects.filter(
                package=package,
                price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE,
                user__agent_profile__parent_agent__user=user,
            ).select_related('user')
            sub_custom_prices = {
                str(p.user.id): {
                    'username': p.user.username,
                    'price': p.price,
                    'shop_name': getattr(p.user, 'agent_profile', None).shop_name if hasattr(p.user, 'agent_profile') and p.user.agent_profile else None,
                }
                for p in sub_custom_qs
            }

        result['agent_sub_custom_prices'] = sub_custom_prices

        if agent_customer_price:
            result['effective_price'] = agent_customer_price
            result['price_source'] = 'agent_custom'
        elif admin_custom_price:
            result['effective_price'] = admin_custom_price
            result['price_source'] = 'admin_custom'
        else:
            result['effective_price'] = package.base_price_agent
            result['price_source'] = 'base'

        # Sub-agents list
        if sub_agents_list is not None:
            subs = sub_agents_list
        else:
            subs = list(AgentProfile.objects.filter(
                parent_agent__user=user, is_active=True
            ).select_related('user'))

        result['sub_agents'] = [
            {
                'id': s.user.id,
                'username': s.user.username,
                'shop_name': s.shop_name,
                'has_custom_price': str(s.user.id) in sub_custom_prices,
                'custom_price': sub_custom_prices.get(str(s.user.id), {}).get('price') if str(s.user.id) in sub_custom_prices else None,
            }
            for s in subs
        ]

    elif user.role == User.Role.SUB_AGENT:
        parent_agent = getattr(user, '_storefront_parent_user', None)
        if parent_agent is None:
            profile = getattr(user, '_storefront_profile', None)
            if profile is None:
                profile = getattr(user, 'agent_profile', None)
            parent_agent = profile.parent_agent.user if profile and profile.parent_agent else None

        sub_custom = _get(user.id, PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE)
        sub_agent_price = _get(user.id, PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE)

        result['agent_sub_custom_price'] = sub_custom
        result['sub_agent_customer_price'] = sub_agent_price
        if include_management:
            result['agent_sub_custom_pricing_id'] = _get_id(
                user.id, PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE,
            )
            result['sub_agent_customer_pricing_id'] = _get_id(
                user.id, PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE,
            )
            # Backwards-compatible editor field: a sub-agent can only edit
            # their own customer-price override.
            result['pricing_id'] = result['sub_agent_customer_pricing_id']
            result['has_custom_price'] = sub_agent_price is not None
            result['can_edit'] = True

        if parent_agent:
            agent_sub_base = _get(parent_agent.id, PackagePricing.PriceType.AGENT_SUB_BASE_PRICE)
            admin_custom = _get(parent_agent.id, PackagePricing.PriceType.ADMIN_AGENT_CUSTOM)
            result['agent_sub_base_price'] = agent_sub_base
            result['admin_custom_price'] = admin_custom
        else:
            result['agent_sub_base_price'] = None
            result['admin_custom_price'] = None

        if sub_agent_price:
            result['effective_price'] = sub_agent_price
            result['price_source'] = 'sub_agent_custom'
        elif sub_custom:
            result['effective_price'] = sub_custom
            result['price_source'] = 'agent_sub_custom'
        elif result.get('agent_sub_base_price'):
            result['effective_price'] = result['agent_sub_base_price']
            result['price_source'] = 'agent_base'
        elif result.get('admin_custom_price'):
            result['effective_price'] = result['admin_custom_price']
            result['price_source'] = 'admin_custom'
        else:
            result['effective_price'] = package.base_price_agent
            result['price_source'] = 'base'

    return result


def _serialize_pricing_write(pricing):
    """Return the saved row plus the authoritative hierarchy after the write."""
    data = dict(PackagePricingSerializer(pricing).data)
    data['effective_pricing'] = get_package_pricing_hierarchy(
        pricing.package,
        pricing.user,
        include_management=True,
    )
    return data




@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_sub_agent_pricing_detail(request):
    """
    Get complete pricing detail for a specific sub-agent.
    Used by agents to view and manage a sub-agent's prices.
    """
    sub_agent_id = request.query_params.get('sub_agent_id')
    
    if not sub_agent_id:
        return Response({
            'status': 'error',
            'message': 'sub_agent_id query parameter is required.'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    try:
        sub_agent = User.objects.get(id=sub_agent_id, role=User.Role.SUB_AGENT, is_active=True)
    except User.DoesNotExist:
        return Response({
            'status': 'error',
            'message': 'Sub-agent not found.'
        }, status=status.HTTP_404_NOT_FOUND)
    
    # Check if the requesting user is the parent agent or admin
    request_user = request.user
    is_parent_agent = False
    
    if request_user.role == 'ADMIN':
        is_parent_agent = True
    elif request_user.role == 'AGENT':
        # Check if this sub-agent belongs to this agent
        if hasattr(sub_agent, 'agent_profile') and sub_agent.agent_profile:
            parent_agent = sub_agent.agent_profile.parent_agent.user if sub_agent.agent_profile.parent_agent else None
            if parent_agent and parent_agent.id == request_user.id:
                is_parent_agent = True
    
    if not is_parent_agent:
        return Response({
            'status': 'error',
            'message': 'You do not have permission to view this sub-agent\'s pricing.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    # Get all active packages
    packages = list(DataPackage.objects.filter(is_active=True).order_by('network', 'size_gb'))
    package_ids = [p.id for p in packages]

    parent_agent = None
    if hasattr(sub_agent, 'agent_profile') and sub_agent.agent_profile:
        parent_agent = sub_agent.agent_profile.parent_agent.user if sub_agent.agent_profile.parent_agent else None

    # One query for all pricing relevant to this sub-agent
    relevant_users = [sub_agent.id]
    if parent_agent:
        relevant_users.append(parent_agent.id)

    pricing_qs = PackagePricing.objects.filter(
        package_id__in=package_ids,
        user_id__in=relevant_users,
    )

    pricing_lookup = {}
    pricing_id_lookup = {}
    for pp in pricing_qs:
        key = (str(pp.package_id), str(pp.user_id), pp.price_type)
        pricing_lookup[key] = pp.price
        pricing_id_lookup[key] = pp.id

    packages_data = []
    for package in packages:
        agent_sub_base = None
        agent_sub_base_id = None
        if parent_agent:
            agent_sub_base = pricing_lookup.get((str(package.id), str(parent_agent.id), PackagePricing.PriceType.AGENT_SUB_BASE_PRICE))
            agent_sub_base_id = pricing_id_lookup.get((str(package.id), str(parent_agent.id), PackagePricing.PriceType.AGENT_SUB_BASE_PRICE))

        agent_sub_custom = pricing_lookup.get((str(package.id), str(sub_agent.id), PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE))
        sub_agent_price = pricing_lookup.get((str(package.id), str(sub_agent.id), PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE))
        agent_sub_custom_id = pricing_id_lookup.get((str(package.id), str(sub_agent.id), PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE))
        sub_agent_price_id = pricing_id_lookup.get((str(package.id), str(sub_agent.id), PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE))

        if sub_agent_price:
            effective_price = sub_agent_price
            price_source = 'sub_agent_custom'
        elif agent_sub_custom:
            effective_price = agent_sub_custom
            price_source = 'agent_sub_custom'
        elif agent_sub_base:
            effective_price = agent_sub_base
            price_source = 'agent_base'
        else:
            effective_price = package.base_price_agent
            price_source = 'base'

        packages_data.append({
            'id': package.id,
            'network': package.network,
            'size_gb': package.size_gb,
            'base_price_customer': package.base_price_customer,
            'base_price_agent': package.base_price_agent,
            'agent_sub_base_price': agent_sub_base,
            'agent_sub_base_pricing_id': agent_sub_base_id,
            'agent_sub_custom_price': agent_sub_custom,
            'sub_agent_customer_price': sub_agent_price,
            'effective_price': effective_price,
            'price_source': price_source,
            'has_custom_price': agent_sub_custom is not None,
            'pricing_id': agent_sub_custom_id,
            'agent_sub_custom_pricing_id': agent_sub_custom_id,
            'sub_agent_customer_pricing_id': sub_agent_price_id,
            'is_active': package.is_active,
        })
    
    return _no_store(Response({
        'status': 'success',
        'data': {
            'sub_agent': {
                'id': sub_agent.id,
                'username': sub_agent.username,
                'email': sub_agent.email,
                'phone_number': sub_agent.phone_number,
                'first_name': sub_agent.first_name,
                'last_name': sub_agent.last_name,
                'role': sub_agent.role,
                'is_active': sub_agent.is_active,
                'updated_at': sub_agent.updated_at,
                'shop_name': sub_agent.agent_profile.shop_name if hasattr(sub_agent, 'agent_profile') and sub_agent.agent_profile else None,
                'shop_description': sub_agent.agent_profile.shop_description if hasattr(sub_agent, 'agent_profile') and sub_agent.agent_profile else None,
                'store_url': sub_agent.agent_profile.store_url if hasattr(sub_agent, 'agent_profile') and sub_agent.agent_profile else None,
                'wallet_balance': sub_agent.wallet.balance if hasattr(sub_agent, 'wallet') else 0,
            },
            'parent_agent': {
                'id': parent_agent.id if parent_agent else None,
                'username': parent_agent.username if parent_agent else None,
                'shop_name': parent_agent.agent_profile.shop_name if parent_agent and hasattr(parent_agent, 'agent_profile') and parent_agent.agent_profile else None,
            } if parent_agent else None,
            'packages': packages_data
        }
    }, status=status.HTTP_200_OK))




def get_effective_price_for_user(package, user):
    """
    Get the effective price for a user (agent or sub-agent).
    Returns (price, price_source).
    """
    # If user is an AGENT
    if user.role == User.Role.AGENT:
        # 1. Check if admin set custom price for this agent
        admin_custom = PackagePricing.objects.filter(
            package=package,
            user=user,
            price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM
        ).first()
        
        if admin_custom:
            return admin_custom.price, 'admin_custom'
        
        # 2. Check if agent set their own customer price
        agent_price = PackagePricing.objects.filter(
            package=package,
            user=user,
            price_type=PackagePricing.PriceType.AGENT_CUSTOMER_PRICE
        ).first()
        
        if agent_price:
            return agent_price.price, 'agent_custom'
        
        # 3. Fallback to admin's base price for agents
        return package.base_price_agent, 'base'
    
    # If user is a SUB_AGENT
    elif user.role == User.Role.SUB_AGENT:
        # Get parent agent
        agent = None
        if hasattr(user, 'agent_profile') and user.agent_profile:
            agent = user.agent_profile.parent_agent.user if user.agent_profile.parent_agent else None
        
        # 1. Check if agent set custom price for this sub-agent
        sub_custom = PackagePricing.objects.filter(
            package=package,
            user=user,
            price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE
        ).first()
        
        if sub_custom:
            return sub_custom.price, 'agent_sub_custom'
        
        # 2. Check if sub-agent set their own customer price
        sub_agent_price = PackagePricing.objects.filter(
            package=package,
            user=user,
            price_type=PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE
        ).first()
        
        if sub_agent_price:
            return sub_agent_price.price, 'sub_agent_custom'
        
        # 3. Check agent's base price for sub-agents
        if agent:
            agent_sub_base = PackagePricing.objects.filter(
                package=package,
                user=agent,
                price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE
            ).first()
            
            if agent_sub_base:
                return agent_sub_base.price, 'agent_base'
        
        # 4. Check admin's custom price for this sub-agent (direct)
        admin_custom = PackagePricing.objects.filter(
            package=package,
            user=user,
            price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM
        ).first()
        
        if admin_custom:
            return admin_custom.price, 'admin_custom'
        
        # 5. Fallback to admin's base price for agents (or customers)
        if agent:
            return package.base_price_agent, 'base'
        return package.base_price_customer, 'base'
    
    # Default fallback for customers
    return package.base_price_customer, 'base'



@api_view(['GET', 'PUT', 'PATCH'])
@permission_classes([AllowAny])
def package_detail_view(request, package_id):
    """Get or update a specific package with context-aware pricing."""

    if request.method in ['PUT', 'PATCH']:
        if not request.user.is_authenticated:
            return Response({
                'status': 'error',
                'message': 'Authentication required to update packages.',
            }, status=status.HTTP_401_UNAUTHORIZED)
        if request.user.role != User.Role.ADMIN:
            return Response({
                'status': 'error',
                'message': 'Only admins can update packages.',
            }, status=status.HTTP_403_FORBIDDEN)

    package = get_object_or_404(
        DataPackage.objects.select_related('created_by'),
        id=package_id,
    )
    
    if request.method == 'GET':
        # Get context user from middleware
        context_user = getattr(request, 'context_user', None)
        context_type = getattr(request, 'context_type', None)
        
        # Base package data
        data = {
            'id': package.id,
            'network': package.network,
            'size_gb': package.size_gb,
            'base_price_customer': package.base_price_customer,
            'base_price_agent': package.base_price_agent,
            'is_active': package.is_active,
            'created_by': package.created_by.id if package.created_by else None,
            'created_by_username': package.created_by.username if package.created_by else None,
            'created_at': package.created_at,
            'updated_at': package.updated_at,
        }
        
        # If there's a context user (agent or sub-agent), add context-aware pricing
        if context_user and context_type in ['AGENT', 'SUB_AGENT']:
            profile = _storefront_profile(request, context_user)
            pricing_user_ids = {context_user.id}
            if context_type == User.Role.SUB_AGENT and profile and profile.parent_agent_id:
                pricing_user_ids.add(profile.parent_agent.user_id)

            pricing_rows = list(PackagePricing.objects.filter(
                package=package,
                user_id__in=pricing_user_ids,
            ).only('id', 'package_id', 'user_id', 'price_type', 'price'))
            pricing_lookup = {
                (str(row.package_id), str(row.user_id), row.price_type): row.price
                for row in pricing_rows
            }
            pricing_id_lookup = {
                (str(row.package_id), str(row.user_id), row.price_type): row.id
                for row in pricing_rows
            }
            include_management = (
                request.user.is_authenticated
                and (
                    request.user.role == User.Role.ADMIN
                    or request.user.id == context_user.id
                )
            )
            pricing_info = get_package_pricing_hierarchy(
                package,
                context_user,
                pricing_lookup=pricing_lookup,
                pricing_id_lookup=pricing_id_lookup,
                sub_agents_list=[] if context_type == User.Role.AGENT else None,
                sub_agents_map={},
                include_management=include_management,
            )

            data['effective_price'] = pricing_info['effective_price']
            data['price_source'] = pricing_info['price_source']
            data['context'] = {
                'type': context_type,
                'user': {
                    'id': context_user.id,
                    'username': context_user.username,
                    'role': context_user.role,
                }
            }
            
            # If agent, also include sub-agent base price for reference
            if context_type == 'AGENT':
                data['agent_sub_base_price'] = pricing_info['agent_sub_base_price']
                data['agent_customer_price'] = pricing_info['agent_customer_price']
        
        return _no_store(Response({
            'status': 'success',
            'data': data
        }, status=status.HTTP_200_OK))
    
    elif request.method in ['PUT', 'PATCH']:
        serializer = DataPackageUpdateSerializer(
            package,
            data=request.data,
            partial=request.method == 'PATCH'
        )
        
        if serializer.is_valid():
            serializer.save()
            return Response({
                'status': 'success',
                'message': 'Package updated successfully.',
                'data': DataPackageSerializer(package).data
            }, status=status.HTTP_200_OK)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)




# ==================== PACKAGE PRICING VIEWS ====================

# @api_view(['GET'])
# @permission_classes([IsAuthenticated])
# def pricing_list_view(request):
#     """List all price overrides with filters."""
    
#     pricing = PackagePricing.objects.select_related('package', 'user', 'set_by').all()
    
#     # Filter by package
#     package_id = request.query_params.get('package')
#     if package_id:
#         pricing = pricing.filter(package_id=package_id)
    
#     # Filter by user
#     user_id = request.query_params.get('user')
#     if user_id:
#         pricing = pricing.filter(user_id=user_id)
    
#     # Filter by price type
#     price_type = request.query_params.get('price_type')
#     if price_type:
#         pricing = pricing.filter(price_type=price_type)
    
#     # Users can only see their own pricing unless admin
#     if request.user.role != 'ADMIN':
#         pricing = pricing.filter(user=request.user)
    
#     pricing = pricing.order_by('-created_at')
    
#     serializer = PackagePricingSerializer(pricing, many=True)
#     return Response({
#         'status': 'success',
#         'count': pricing.count(),
#         'data': serializer.data
#     }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def pricing_list_view(request):
    """List all price overrides with filters."""

    pricing = PackagePricing.objects.select_related('package', 'user', 'set_by').all()

    # Filter by package
    package_id = request.query_params.get('package')
    if package_id:
        pricing = pricing.filter(package_id=package_id)

    # Filter by user
    user_id = request.query_params.get('user')
    if user_id:
        pricing = pricing.filter(user_id=user_id)

    # Filter by price type
    price_type = request.query_params.get('price_type')
    if price_type:
        pricing = pricing.filter(price_type=price_type)

    # Users can only see their own pricing unless admin
    if request.user.role != 'ADMIN':
        pricing = pricing.filter(user=request.user)

    pricing = pricing.order_by('-created_at')

    # ============================================================
    # PAGINATION
    # ============================================================
    try:
        page_size = int(request.query_params.get('page_size', 50))
        page = int(request.query_params.get('page', 1))
        if page_size < 1:
            page_size = 50
        if page < 1:
            page = 1
    except ValueError:
        page_size, page = 50, 1

    total_count = pricing.count()
    offset = (page - 1) * page_size
    paginated = pricing[offset:offset + page_size]

    serializer = PackagePricingSerializer(paginated, many=True)
    total_pages = (total_count + page_size - 1) // page_size if page_size > 0 else 1

    return _no_store(Response({
        'status': 'success',
        'count': total_count,
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'data': serializer.data,
    }, status=status.HTTP_200_OK))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def pricing_create_view(request):
    """Create a new price override."""
    
    serializer = PackagePricingCreateSerializer(
        data=request.data,
        context={'request': request}
    )
    
    if serializer.is_valid():
        with transaction.atomic():
            pricing = serializer.save(set_by=request.user)
            return _no_store(Response({
                'status': 'success',
                'message': 'Price saved successfully.',
                'data': _serialize_pricing_write(pricing)
            }, status=status.HTTP_201_CREATED))
    return Response({
        'status': 'error',
        'message': 'Validation failed.',
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)





@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def pricing_detail_view(request, pricing_id):
    """Get or update a specific price override."""
    
    pricing = get_object_or_404(PackagePricing, id=pricing_id)
    
    if request.method == 'GET' and not _can_access_pricing(request.user, pricing):
        return Response({
            'status': 'error',
            'message': 'You do not have permission to access this price override.'
        }, status=status.HTTP_403_FORBIDDEN)

    if request.method != 'GET' and not _can_modify_pricing(request.user, pricing):
        return Response({
            'status': 'error',
            'message': 'You do not have permission to modify this price override.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    if request.method == 'GET':
        serializer = PackagePricingSerializer(pricing)
        return _no_store(Response({
            'status': 'success',
            'data': serializer.data
        }, status=status.HTTP_200_OK))
    
    elif request.method in ['PUT', 'PATCH']:
        serializer = PackagePricingUpdateSerializer(
            pricing,
            data=request.data,
            partial=request.method == 'PATCH',
            context={'request': request}
        )
        
        if serializer.is_valid():
            updated_pricing = serializer.save()
            return _no_store(Response({
                'status': 'success',
                'message': 'Price override updated successfully.',
                'data': _serialize_pricing_write(updated_pricing)
            }, status=status.HTTP_200_OK))
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)

    package = pricing.package
    target_user = pricing.user
    deleted_id = pricing.id
    deleted_price_type = pricing.price_type
    pricing.delete()
    effective_pricing = get_package_pricing_hierarchy(
        package,
        target_user,
        include_management=True,
    )
    return _no_store(Response({
        'status': 'success',
        'message': 'Price override removed successfully.',
        'data': {
            'deleted_pricing_id': deleted_id,
            'package': package.id,
            'user': target_user.id,
            'price_type': deleted_price_type,
            'effective_pricing': effective_pricing,
        },
    }, status=status.HTTP_200_OK))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def bulk_pricing_update_view(request):
    """Update multiple price overrides at once."""
    
    # Admin only
    if request.user.role != 'ADMIN':
        return Response({
            'status': 'error',
            'message': 'Only admins can update prices in bulk.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    pricing_ids = request.data.get('pricing_ids', [])
    if not pricing_ids:
        return Response({
            'status': 'error',
            'message': 'pricing_ids is required.'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    # Get all pricing objects
    pricing_objects = PackagePricing.objects.filter(id__in=pricing_ids)
    
    if pricing_objects.count() != len(pricing_ids):
        return Response({
            'status': 'error',
            'message': 'Some pricing IDs were not found.'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    # Prepare data for bulk update
    price = request.data.get('price')
    if not price:
        return Response({
            'status': 'error',
            'message': 'price is required for bulk update.'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    updated = []
    with transaction.atomic():
        for pricing in pricing_objects:
            serializer = PackagePricingUpdateSerializer(
                pricing,
                data={
                    'price': price,
                    'notes': f"Bulk update: {request.data.get('reason', '')}",
                },
                partial=True,
                context={'request': request},
            )
            serializer.is_valid(raise_exception=True)
            updated.append(serializer.save())
    
    serializer = PackagePricingSerializer(updated, many=True)
    return _no_store(Response({
        'status': 'success',
        'message': f'{len(updated)} price overrides updated successfully.',
        'data': serializer.data
    }, status=status.HTTP_200_OK))



@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
@throttle_classes([GuestCheckoutRateThrottle])
def guest_order_list_create_view(request):
    """Create guest orders and list orders belonging to one guest browser token."""
    if request.method == 'GET':
        orders = _guest_order_queryset(request)
        if orders is None:
            return Response({
                'status': 'error',
                'message': f'{GUEST_TOKEN_HEADER} header is required.',
            }, status=status.HTTP_401_UNAUTHORIZED)

        orders = orders.select_related(
            'package', 'agent__agent_profile', 'sub_agent__agent_profile',
        ).order_by('-created_at')
        return Response({
            'status': 'success',
            'count': orders.count(),
            'data': GuestOrderSerializer(orders, many=True).data,
        }, status=status.HTTP_200_OK)

    token = _guest_token_from_request(request) or secrets.token_urlsafe(32)
    serializer = GuestOrderCreateSerializer(
        data=request.data,
        context={
            'request': request,
            'guest_access_token_hash': _guest_token_hash(token),
        },
    )
    if not serializer.is_valid():
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors,
        }, status=status.HTTP_400_BAD_REQUEST)

    order = serializer.save()
    return Response({
        'status': 'success',
        'message': 'Guest order placed successfully.',
        'data': {
            'order': GuestOrderSerializer(order).data,
            'guest_token': token,
            'requires_payment': True,
            'payment_url': f'/data/guest/orders/{order.id}/pay/',
            'can_claim_after_signup': True,
        },
    }, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([AllowAny])
def guest_order_detail_view(request, order_id):
    orders = _guest_order_queryset(request)
    if orders is None:
        return Response({
            'status': 'error',
            'message': f'{GUEST_TOKEN_HEADER} header is required.',
        }, status=status.HTTP_401_UNAUTHORIZED)

    order = get_object_or_404(
        orders.select_related('package', 'agent__agent_profile', 'sub_agent__agent_profile'),
        id=order_id,
    )
    return Response({
        'status': 'success',
        'data': GuestOrderSerializer(order).data,
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def claim_guest_orders_view(request):
    """Attach token-owned guest orders to the matching customer phone."""
    orders = _guest_order_queryset(request)
    if orders is None:
        return Response({
            'status': 'error',
            'message': f'{GUEST_TOKEN_HEADER} header is required.',
        }, status=status.HTTP_400_BAD_REQUEST)

    claimed_ids = []
    account_phone = normalize_guest_phone(request.user.phone_number)
    account_email = (request.user.email or '').strip().lower()
    with transaction.atomic():
        token_orders = list(
            _lock_guest_orders(orders)
            .select_related('transaction')
        )
        for order in token_orders:
            order_phone = normalize_guest_phone(
                order.guest_phone or order.recipient_phone
            )
            phone_matches = bool(account_phone and order_phone == account_phone)
            legacy_email_matches = bool(
                order.guest_email
                and account_email
                and order.guest_email.strip().lower() == account_email
            )
            if not phone_matches and not legacy_email_matches:
                continue

            order.customer = request.user
            order.guest_access_token_hash = None
            order.save(update_fields=['customer', 'guest_access_token_hash', 'updated_at'])
            if order.transaction_id and order.transaction.user_id is None:
                order.transaction.user = request.user
                order.transaction.save(update_fields=['user', 'updated_at'])
            claimed_ids.append(str(order.id))

    return Response({
        'status': 'success',
        'message': 'Guest orders claimed successfully.',
        'data': {'claimed_count': len(claimed_ids), 'order_ids': claimed_ids},
    }, status=status.HTTP_200_OK)


def _orders_visible_to_user(queryset, user):
    """Apply the role ownership boundary used by every data-order report."""
    if user.role == User.Role.ADMIN:
        return queryset
    if user.role == User.Role.AGENT:
        return queryset.filter(
            models.Q(agent=user) |
            models.Q(sub_agent__agent_profile__parent_agent__user=user)
        ).distinct()
    if user.role == User.Role.SUB_AGENT:
        return queryset.filter(sub_agent=user)
    return queryset.filter(customer=user)


def _network_order_filter(network):
    """Match the storefront network group, including named network variants."""
    normalized = re.sub(r'[^a-z0-9]', '', str(network or '').lower())
    aliases = {
        'mtn': ('MTN', 'MTN_EXPRESS'),
        'mtnexpress': ('MTN_EXPRESS',),
        'telecel': ('Telecel',),
        'airteltigo': ('AirtelTigo', 'AT_BIGTIME'),
        'atbigtime': ('AT_BIGTIME',),
    }
    values = aliases.get(normalized)
    if not values:
        return models.Q(package__network__iexact=str(network).strip())

    query = models.Q()
    for value in values:
        query |= models.Q(package__network__iexact=value)
    return query


def _apply_order_report_filters(queryset, request, *, include_status=True):
    """Apply role-safe report filters, optionally excluding the row status filter."""
    status_param = request.query_params.get('status')
    if include_status and status_param and status_param.upper() != 'ALL':
        queryset = queryset.filter(status=status_param.upper())

    network_param = request.query_params.get('network')
    if network_param and network_param.upper() != 'ALL':
        queryset = queryset.filter(_network_order_filter(network_param))

    start_date = request.query_params.get('start_date')
    end_date = request.query_params.get('end_date')
    if start_date:
        queryset = queryset.filter(created_at__date__gte=start_date)
    if end_date:
        queryset = queryset.filter(created_at__date__lte=end_date)

    package_id = request.query_params.get('package')
    if package_id:
        queryset = queryset.filter(package_id=package_id)

    customer_id = request.query_params.get('customer')
    agent_id = request.query_params.get('agent')
    sub_agent_id = request.query_params.get('sub_agent')
    if request.user.role == User.Role.ADMIN:
        if customer_id:
            queryset = queryset.filter(customer_id=customer_id)
        if agent_id:
            queryset = queryset.filter(agent_id=agent_id)
        if sub_agent_id:
            queryset = queryset.filter(sub_agent_id=sub_agent_id)
    elif request.user.role == User.Role.AGENT and sub_agent_id:
        # The visibility filter already restricts this to the agent's tree.
        queryset = queryset.filter(sub_agent_id=sub_agent_id)

    return queryset


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def order_list_create_view(request):
    """List orders or create a new order."""
    
    if request.method == 'GET':
        orders = Order.objects.select_related(
            'customer', 'package', 'agent', 'sub_agent', 'transaction', 'provider'
        ).all()
        
        # ============================================================
        # STEP 1: APPLY ALL FILTERS FIRST
        # ============================================================
        
        visible_orders = _orders_visible_to_user(orders, request.user)

        # The table may be narrowed to one status, but its overview must still
        # show every status within the same owner/network/date/package scope.
        overview_orders = _apply_order_report_filters(
            visible_orders,
            request,
            include_status=False,
        )
        orders = _apply_order_report_filters(visible_orders, request)
        
        # ============================================================
        # STEP 2: GET TOTAL COUNT (Before pagination)
        # ============================================================
        total_count = orders.count()
        
        # ============================================================
        # STEP 3: APPLY PAGINATION
        # ============================================================
        page_size = request.query_params.get('page_size', 10)
        page = request.query_params.get('page', 1)
        
        try:
            page_size = int(page_size)
            page = int(page)
            if page_size < 1:
                page_size = 10
            if page < 1:
                page = 1
        except ValueError:
            page_size = 10
            page = 1
        
        # Apply ordering before pagination
        orders = orders.order_by('-created_at')
        
        # Calculate offset
        offset = (page - 1) * page_size
        paginated_orders = orders[offset:offset + page_size]

        include_overview = str(
            request.query_params.get('include_overview', 'true')
        ).strip().lower() not in {'0', 'false', 'no'}
        if not include_overview:
            serializer = OrderListSerializer(paginated_orders, many=True)
            total_pages = (
                (total_count + page_size - 1) // page_size if page_size > 0 else 1
            )
            return Response({
                'status': 'success',
                'count': total_count,
                'page': page,
                'page_size': page_size,
                'total_pages': total_pages,
                'data': serializer.data,
            }, status=status.HTTP_200_OK)
        
        # ============================================================
        # STEP 4: GENERATE WEEKLY DATA (Using filtered queryset - NOT paginated)
        # ============================================================
        from django.utils import timezone
        import datetime
        from django.db.models import Sum, Q
        from django.db.models.functions import TruncDate
        
        today = timezone.now().date()
        days_since_sunday = (today.weekday() + 1) % 7
        week_start = today - datetime.timedelta(days=days_since_sunday)
        week_end = week_start + datetime.timedelta(days=6)
        
        week_start_dt = timezone.make_aware(datetime.datetime.combine(week_start, datetime.datetime.min.time()))
        week_end_dt = timezone.make_aware(datetime.datetime.combine(week_end, datetime.datetime.max.time()))

        daily_annotations = {
            'count': models.Count('id'),
            'revenue': models.Sum(
                'customer_price',
                filter=models.Q(status=Order.Status.COMPLETED),
            ),
        }
        profit_available = request.user.role in (
            User.Role.AGENT,
            User.Role.SUB_AGENT,
        )
        if request.user.role == User.Role.AGENT:
            daily_annotations['profit'] = models.Sum(
                'agent_profit',
                filter=models.Q(status=Order.Status.COMPLETED),
            )
        elif request.user.role == User.Role.SUB_AGENT:
            daily_annotations['profit'] = models.Sum(
                'sub_agent_profit',
                filter=models.Q(status=Order.Status.COMPLETED),
            )

        # Orders grouped by day from the non-paginated overview queryset.
        orders_by_day_qs = (
            overview_orders
            .filter(created_at__gte=week_start_dt, created_at__lte=week_end_dt)
            .order_by()
            .annotate(_day=TruncDate('created_at'))
            .values('_day')
            .annotate(**daily_annotations)
        )
        orders_by_day = {row['_day']: row for row in orders_by_day_qs}

        # Build the same output shape as before
        weekly_orders = []
        for i in range(7):
            d = week_start + datetime.timedelta(days=i)
            o = orders_by_day.get(d, {'count': 0, 'revenue': 0, 'profit': 0})
            weekly_orders.append({
                'day': d.strftime('%a'),
                'date': d.strftime('%Y-%m-%d'),
                'count': o['count'] or 0,
                'revenue': o['revenue'] or 0,
                'profit': o.get('profit') or 0,
            })

        weekly_summary = {
            'week_start': week_start.strftime('%Y-%m-%d'),
            'week_end': week_end.strftime('%Y-%m-%d'),
            'total_orders': sum(d['count'] for d in weekly_orders),
            'total_revenue': sum(float(d['revenue']) for d in weekly_orders),
            'total_profit': sum(float(d['profit']) for d in weekly_orders),
            'profit_available': profit_available,
            'data': weekly_orders,
        }

        # ---- Status breakdown (1 query) ----
        status_rows = (
            overview_orders
            .order_by()
            .values('status')
            .annotate(
                count=models.Count('id'),
                revenue=models.Sum(
                    'customer_price',
                    filter=models.Q(status=Order.Status.COMPLETED),
                ),
            )
        )
        status_map = {row['status']: row for row in status_rows}

        status_breakdown = {}
        for status_code, status_label in Order.Status.choices:
            row = status_map.get(status_code, {'count': 0, 'revenue': 0})
            status_breakdown[status_code] = {
                'label': status_label,
                'count': row['count'] or 0,
                'revenue': row['revenue'] or 0,
            }
        
        # ============================================================
        # STEP 5: SERIALIZE AND RETURN PAGINATED ORDERS
        # ============================================================
        serializer = OrderListSerializer(paginated_orders, many=True)
        
        total_pages = (total_count + page_size - 1) // page_size if page_size > 0 else 1
        
        return Response({
            'status': 'success',
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': total_pages,
            'data': serializer.data,
            'weekly': weekly_summary,
            'status_breakdown': status_breakdown,
        }, status=status.HTTP_200_OK)
        
    elif request.method == 'POST':
        # ✅ Admin can now create orders too
        serializer = OrderCreateSerializer(
            data=request.data,
            context={'request': request}
        )
        
        if serializer.is_valid():
            with transaction.atomic():
                order = serializer.save()
                
                return Response({
                    'status': 'success',
                    'message': 'Order placed successfully.',
                    'data': {
                        'order': OrderSerializer(order).data,
                        'requires_payment': True,
                        'payment_url': f'/api/data/orders/{order.id}/initiate-payment/'
                    }
                }, status=status.HTTP_201_CREATED)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)




@api_view(['GET', 'PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def order_detail_view(request, order_id):
    """Get or update a specific order."""
    
    order = get_object_or_404(
        Order.objects.select_related(
            'sub_agent__agent_profile__parent_agent__user',
        ),
        id=order_id,
    )
    
    # Check permissions
    if request.user.role == 'ADMIN':
        pass  # Admin can access any order
    elif request.user.role == 'AGENT':
        if order.agent != request.user and not (
            order.sub_agent and order.sub_agent.agent_profile.parent_agent.user == request.user
        ):
            return Response({
                'status': 'error',
                'message': 'You do not have permission to view this order.'
            }, status=status.HTTP_403_FORBIDDEN)
    elif request.user.role == 'SUB_AGENT':
        if order.sub_agent != request.user:
            return Response({
                'status': 'error',
                'message': 'You do not have permission to view this order.'
            }, status=status.HTTP_403_FORBIDDEN)
    else:  # CUSTOMER
        if order.customer != request.user:
            return Response({
                'status': 'error',
                'message': 'You do not have permission to view this order.'
            }, status=status.HTTP_403_FORBIDDEN)
    
    if request.method == 'GET':
        serializer = OrderSerializer(order)
        return Response({
            'status': 'success',
            'data': serializer.data
        }, status=status.HTTP_200_OK)
    
    elif request.method in ['PUT', 'PATCH']:
        # Only admins can update orders
        if request.user.role != 'ADMIN':
            return Response({
                'status': 'error',
                'message': 'Only admins can update orders.'
            }, status=status.HTTP_403_FORBIDDEN)
        
        with db_transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), pk=order.pk)
            serializer = OrderSerializer(order, data=request.data, partial=request.method == 'PATCH')
            if serializer.is_valid():
                serializer.save()
                return Response({
                    'status': 'success',
                    'message': 'Order updated successfully.',
                    'data': serializer.data
                }, status=status.HTTP_200_OK)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def order_status_update_view(request, order_id):
    """Update order status."""
    
    order = get_object_or_404(Order, id=order_id)
    
    # Check permissions
    if request.user.role == 'ADMIN':
        pass  # Admin can update any order
    elif request.user.role == 'AGENT':
        if order.agent != request.user and not (
            order.sub_agent and order.sub_agent.agent_profile.parent_agent.user == request.user
        ):
            return Response({
                'status': 'error',
                'message': 'You do not have permission to update this order.'
            }, status=status.HTTP_403_FORBIDDEN)
    elif request.user.role == 'SUB_AGENT':
        if order.sub_agent != request.user:
            return Response({
                'status': 'error',
                'message': 'You do not have permission to update this order.'
            }, status=status.HTTP_403_FORBIDDEN)
    else:
        return Response({
            'status': 'error',
            'message': 'Customers cannot update order status.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    serializer = OrderStatusUpdateSerializer(
        data=request.data,
        context={'request': request}
    )
    
    if serializer.is_valid():
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), pk=order.pk)
            if is_dataplug(order.provider):
                return Response({
                    'status': 'error',
                    'message': 'Delivery status is managed by the data provider.',
                }, status=status.HTTP_409_CONFLICT)
            order = serializer.update(order, serializer.validated_data)
            
            # If order is delivered, credit profits to wallets
            if order.status == Order.Status.DELIVERED:
                # This will be handled by a signal or separate process
                # For now, we just log it
                logger.info(f"Order {order.id} delivered. Agent profit: {order.agent_profit}, Sub-agent profit: {order.sub_agent_profit}")
            
            return Response({
                'status': 'success',
                'message': f'Order status updated to {order.get_status_display()}.',
                'data': OrderSerializer(order).data
            }, status=status.HTTP_200_OK)
    
    return Response({
        'status': 'error',
        'message': 'Validation failed.',
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)


# ==================== ORDER STATISTICS VIEWS ====================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def order_summary_view(request):
    """Get order summary statistics."""
    
    orders = _orders_visible_to_user(Order.objects.all(), request.user)
    orders = _apply_order_report_filters(orders, request)
    user = request.user

    # Profit exists only for sellers whose assigned base is their cost.
    # Admin customer and agent-base prices are independent business values.
    profit_field = None
    if user.role == User.Role.AGENT:
        profit_field = 'agent_profit'
    elif user.role == User.Role.SUB_AGENT:
        profit_field = 'sub_agent_profit'

    aggregate_fields = {
        'total_orders': models.Count('id'),
        'total_revenue': models.Sum(
            'customer_price',
            filter=models.Q(status=Order.Status.COMPLETED),
        ),
        'pending_orders': models.Count(
            'id', filter=models.Q(status=Order.Status.PENDING),
        ),
        'processing_orders': models.Count(
            'id', filter=models.Q(status=Order.Status.PROCESSING),
        ),
        'delivered_orders': models.Count(
            'id', filter=models.Q(status=Order.Status.DELIVERED),
        ),
        'completed_orders': models.Count(
            'id', filter=models.Q(status=Order.Status.COMPLETED),
        ),
        'failed_orders': models.Count(
            'id', filter=models.Q(status=Order.Status.FAILED),
        ),
    }
    if profit_field:
        aggregate_fields['total_profit'] = models.Sum(
            profit_field,
            filter=models.Q(status=Order.Status.COMPLETED),
        )

    totals = orders.aggregate(**aggregate_fields)
    stats = {
        **totals,
        'total_revenue': totals['total_revenue'] or 0,
        'profit_available': bool(profit_field),
        'total_profit': (totals.get('total_profit') or 0) if profit_field else None,
    }
    serializer = OrderSummarySerializer(stats)
    return Response({
        'status': 'success',
        'data': serializer.data,
    }, status=status.HTTP_200_OK)

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def order_status_logs_view(request, order_id):
    """Get status logs for a specific order."""
    
    order = get_object_or_404(Order, id=order_id)
    
    # Check permissions
    if request.user.role == 'ADMIN':
        pass
    elif request.user.role == 'AGENT':
        if order.agent != request.user and not (
            order.sub_agent and order.sub_agent.agent_profile.parent_agent.user == request.user
        ):
            return Response({
                'status': 'error',
                'message': 'You do not have permission to view this order.'
            }, status=status.HTTP_403_FORBIDDEN)
    elif request.user.role == 'SUB_AGENT':
        if order.sub_agent != request.user:
            return Response({
                'status': 'error',
                'message': 'You do not have permission to view this order.'
            }, status=status.HTTP_403_FORBIDDEN)
    else:
        if order.customer != request.user:
            return Response({
                'status': 'error',
                'message': 'You do not have permission to view this order.'
            }, status=status.HTTP_403_FORBIDDEN)
    
    logs = order.status_logs.all().order_by('created_at')
    
    data = [{
        'status': log.status,
        'status_display': log.get_status_display(),
        'notes': log.notes,
        'changed_by': log.changed_by.username if log.changed_by else 'System',
        'created_at': log.created_at
    } for log in logs]
    
    return Response({
        'status': 'success',
        'data': data
    }, status=status.HTTP_200_OK)








def get_frontend_url(request):
    """
    Get the frontend URL from the request context.
    This works for both main site and subdomains.
    """
    protocol = 'https' if request.is_secure() else 'http'
    
    # ✅ First try: Get from Referer header
    referer = request.headers.get('Referer', '')
    if referer:
        parsed = urlparse(referer)
        if parsed.netloc:
            frontend_url = f"{parsed.scheme}://{parsed.netloc}"
            logger.info(f"🔵 Frontend URL from Referer: {frontend_url}")
            return frontend_url
        else:
            logger.warning(f"⚠️ Invalid Referer header: {referer}")
    
    # ✅ Second try: Get from Host header
    host = request.get_host().split(':')[0]
    main_domain = getattr(settings, 'MAIN_DOMAIN', settings.DOMAIN_NAME)
    shop_domain = getattr(settings, 'SHOP_DOMAIN', main_domain)
    
    logger.debug(f"🔵 Host: {host}, Shop Domain: {shop_domain}, Main Domain: {main_domain}")
    
    if host.endswith(f'.{shop_domain}') and host != shop_domain:
        frontend_url = f"{protocol}://{host}"
        logger.info(f"🔵 Frontend URL from shop subdomain: {frontend_url}")
        return frontend_url
    
    if host == main_domain or host == f'www.{main_domain}':
        frontend_url = f"{protocol}://{host}"
        logger.info(f"🔵 Frontend URL from main domain: {frontend_url}")
        return frontend_url
    
    # ✅ Third try: Use settings fallback
    frontend_url = getattr(settings, 'FRONTEND_URL', f'https://{main_domain}')
    logger.warning(f"⚠️ No frontend URL detected, using fallback: {frontend_url}")
    return frontend_url


def get_callback_url(request, path='orders'):
    """
    Get the full callback URL for a specific path.
    """
    frontend_url = get_frontend_url(request)
    callback_url = f"{frontend_url}/{path.lstrip('/')}"
    logger.info(f"🔵 Generated callback URL: {callback_url}")
    return callback_url


def _mark_guest_payment_initialization_failed(
    order_id,
    error_message,
    *,
    event_id,
):
    """Make an interrupted guest payment retryable without hiding DB errors."""
    try:
        with transaction.atomic():
            order = (
                _lock_guest_orders(Order.objects.all())
                .select_related('transaction')
                .filter(id=order_id, customer__isnull=True)
                .first()
            )
            if not order or not order.transaction_id:
                logger.warning(
                    'guest_payment.failure_state_missing event_id=%s order_id=%s',
                    event_id,
                    order_id,
                )
                return

            payment_transaction = order.transaction
            if Transaction.Status.COMPLETED in (order.payment_status, payment_transaction.status):
                return
            metadata = dict(payment_transaction.metadata or {})
            if not metadata.get('payment_initializing'):
                logger.warning(
                    'guest_payment.failure_state_not_initializing '
                    'event_id=%s order_id=%s transaction_id=%s',
                    event_id,
                    order_id,
                    payment_transaction.id,
                )
                return

            metadata.pop('payment_initializing', None)
            metadata['initialization_error'] = str(error_message)[:500]
            metadata['initialization_event_id'] = event_id
            payment_transaction.metadata = metadata
            payment_transaction.status = Transaction.Status.FAILED
            payment_transaction.save(
                update_fields=['status', 'metadata', 'updated_at']
            )

            order.payment_status = Transaction.Status.FAILED
            order.save(update_fields=['payment_status', 'updated_at'])

        logger.warning(
            'guest_payment.failure_state_saved event_id=%s order_id=%s '
            'transaction_id=%s',
            event_id,
            order_id,
            payment_transaction.id,
        )
    except Exception:
        logger.exception(
            'guest_payment.failure_state_error event_id=%s order_id=%s',
            event_id,
            order_id,
        )


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([GuestCheckoutRateThrottle])
def initiate_guest_payment(request, order_id):
    event_id = secrets.token_hex(6)
    logger.info(
        'guest_payment.start event_id=%s order_id=%s host=%s token_present=%s',
        event_id,
        order_id,
        request.META.get('HTTP_HOST', '').split(':')[0],
        bool(request.headers.get(GUEST_TOKEN_HEADER)),
    )

    try:
        return _initiate_guest_payment(request, order_id, event_id)
    except Http404:
        raise
    except DatabaseError:
        logger.exception(
            'guest_payment.database_error event_id=%s order_id=%s',
            event_id,
            order_id,
        )
        _mark_guest_payment_initialization_failed(
            order_id,
            'Database error during payment initialization.',
            event_id=event_id,
        )
        return Response({
            'status': 'error',
            'message': 'Payment could not be started right now. Please try again.',
            'error_id': event_id,
        }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except Exception:
        logger.exception(
            'guest_payment.unhandled_error event_id=%s order_id=%s',
            event_id,
            order_id,
        )
        _mark_guest_payment_initialization_failed(
            order_id,
            'Unexpected error during payment initialization.',
            event_id=event_id,
        )
        return Response({
            'status': 'error',
            'message': 'Payment could not be started right now. Please try again.',
            'error_id': event_id,
        }, status=status.HTTP_502_BAD_GATEWAY)


def _initiate_guest_payment(request, order_id, event_id):
    orders = _guest_order_queryset(request)
    if orders is None:
        logger.warning(
            'guest_payment.missing_token event_id=%s order_id=%s',
            event_id,
            order_id,
        )
        return Response({
            'status': 'error',
            'message': f'{GUEST_TOKEN_HEADER} header is required.',
        }, status=status.HTTP_401_UNAUTHORIZED)

    reference = (
        f"DATA-G-{order_id.hex[:8]}-"
        f"{timezone.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}"
    )
    callback_url = get_callback_url(request, f'orders?guest_order={order_id}')

    with transaction.atomic():
        order = get_object_or_404(
            _lock_guest_orders(orders).select_related(
                'package', 'transaction'
            ),
            id=order_id,
        )
        logger.info(
            'guest_payment.order_locked event_id=%s order_id=%s status=%s '
            'payment_status=%s transaction_id=%s',
            event_id,
            order.id,
            order.status,
            order.payment_status,
            order.transaction_id,
        )
        if order.status != Order.Status.PENDING:
            return Response({
                'status': 'error',
                'message': f'Order cannot be paid for. Current status: {order.status}',
            }, status=status.HTTP_400_BAD_REQUEST)
        if order.payment_status == Transaction.Status.COMPLETED:
            return Response({
                'status': 'error',
                'message': 'Order already paid for.',
            }, status=status.HTTP_400_BAD_REQUEST)

        existing_metadata = order.transaction.metadata if order.transaction_id else {}
        authorization_url = (existing_metadata or {}).get('paystack_authorization_url')
        if (
            order.transaction_id
            and order.transaction.status == Transaction.Status.PENDING
            and authorization_url
        ):
            logger.info(
                'guest_payment.reusing_authorization event_id=%s order_id=%s '
                'transaction_id=%s',
                event_id,
                order.id,
                order.transaction_id,
            )
            return Response({
                'status': 'success',
                'message': 'Payment already initiated.',
                'data': {
                    'authorization_url': authorization_url,
                    'reference': existing_metadata.get('paystack_reference'),
                    'access_code': existing_metadata.get('paystack_access_code'),
                    'transaction_id': str(order.transaction_id),
                    'callback_url': existing_metadata.get('callback_url'),
                    'payment_breakdown': paystack_breakdown_payload(
                        paystack_breakdown_from_transaction(
                            order.transaction,
                            order.customer_price,
                        )
                    ),
                },
            }, status=status.HTTP_200_OK)
        if order.transaction_id and order.transaction.status == Transaction.Status.PENDING:
            return Response({
                'status': 'error',
                'message': 'Payment initialization is already in progress. Please try again shortly.',
            }, status=status.HTTP_409_CONFLICT)

        payment_breakdown = calculate_paystack_charge(order.customer_price)
        payment_transaction = Transaction.objects.create(
            user=None,
            amount=payment_breakdown['total_amount'],
            transaction_type=Transaction.TransactionType.PURCHASE,
            source=Transaction.Source.DATASELLING,
            description=f'Data purchase - {order.package.network} {order.package.size_gb}GB',
            metadata={
                'order_id': str(order.id),
                'package_id': str(order.package_id),
                'package_name': f'{order.package.network} {order.package.size_gb}GB',
                'guest_checkout': True,
                'guest_phone': order.guest_phone or order.recipient_phone,
                'paystack_uses_placeholder_email': True,
                'paystack_reference': reference,
                'payment_initializing': True,
                'callback_url': callback_url,
                **paystack_fee_metadata(payment_breakdown),
            },
            status=Transaction.Status.PENDING,
        )
        order.transaction = payment_transaction
        order.payment_status = Transaction.Status.PENDING
        order.save(update_fields=['transaction', 'payment_status', 'updated_at'])

    logger.info(
        'guest_payment.transaction_created event_id=%s order_id=%s '
        'transaction_id=%s amount=%s reference=%s',
        event_id,
        order.id,
        payment_transaction.id,
        payment_breakdown['total_amount'],
        reference,
    )

    try:
        logger.info(
            'guest_payment.provider_start event_id=%s order_id=%s reference=%s',
            event_id,
            order.id,
            reference,
        )
        response = PaystackAPI().initialize_transaction(
            email=guest_paystack_email(order.id),
            amount=payment_breakdown['total_amount'],
            reference=reference,
            callback_url=callback_url,
        )
    except Exception as exc:
        logger.exception(
            'guest_payment.provider_error event_id=%s order_id=%s reference=%s',
            event_id,
            order.id,
            reference,
        )
        _mark_guest_payment_initialization_failed(
            order.id,
            exc,
            event_id=event_id,
        )
        return Response({
            'status': 'error',
            'message': 'Payment initialization failed. Please try again.',
            'error_id': event_id,
        }, status=status.HTTP_502_BAD_GATEWAY)

    if not isinstance(response, dict):
        logger.error(
            'guest_payment.invalid_provider_response event_id=%s order_id=%s '
            'response_type=%s',
            event_id,
            order.id,
            type(response).__name__,
        )
        _mark_guest_payment_initialization_failed(
            order.id,
            'Invalid response from payment provider.',
            event_id=event_id,
        )
        return Response({
            'status': 'error',
            'message': 'Payment initialization failed. Please try again.',
            'error_id': event_id,
        }, status=status.HTTP_502_BAD_GATEWAY)

    if not response.get('status'):
        error_message = response.get('message', 'Payment initialization failed')
        logger.error(
            'guest_payment.provider_rejected event_id=%s order_id=%s '
            'reference=%s message=%s',
            event_id,
            order.id,
            reference,
            error_message,
        )
        _mark_guest_payment_initialization_failed(
            order.id,
            error_message,
            event_id=event_id,
        )
        return Response({
            'status': 'error',
            'message': 'Payment initialization failed. Please try again.',
            'detail': error_message,
            'error_id': event_id,
        }, status=status.HTTP_400_BAD_REQUEST)

    response_data = response.get('data', {})
    if (
        not isinstance(response_data, dict)
        or not response_data.get('authorization_url')
        or not response_data.get('access_code')
    ):
        error_message = 'Paystack did not return complete payment details.'
        logger.error(
            'guest_payment.incomplete_provider_response event_id=%s order_id=%s '
            'reference=%s has_data_object=%s',
            event_id,
            order.id,
            reference,
            isinstance(response_data, dict),
        )
        _mark_guest_payment_initialization_failed(
            order.id,
            error_message,
            event_id=event_id,
        )
        return Response({
            'status': 'error',
            'message': 'Payment initialization failed. Please try again.',
            'error_id': event_id,
        }, status=status.HTTP_502_BAD_GATEWAY)

    payment_transaction.metadata.pop('payment_initializing', None)
    payment_transaction.metadata.update({
        'paystack_authorization_url': response_data.get('authorization_url'),
        'paystack_access_code': response_data.get('access_code'),
    })
    payment_transaction.save(update_fields=['metadata', 'updated_at'])

    logger.info(
        'guest_payment.complete event_id=%s order_id=%s transaction_id=%s '
        'reference=%s',
        event_id,
        order.id,
        payment_transaction.id,
        reference,
    )

    return Response({
        'status': 'success',
        'message': 'Payment initiated successfully.',
        'data': {
            'authorization_url': response_data.get('authorization_url'),
            'reference': reference,
            'access_code': response_data.get('access_code'),
            'transaction_id': str(payment_transaction.id),
            'callback_url': callback_url,
            'payment_breakdown': paystack_breakdown_payload(payment_breakdown),
        },
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def initiate_payment(request, order_id):
    """
    Initiate Paystack payment for an order.
    """
    logger.info(f"🟡 Initiate payment called for order: {order_id}")
    
    order = get_object_or_404(Order, id=order_id, customer=request.user)
    logger.info(f"🟡 Order found: {order.id}, Status: {order.status}, Amount: {order.customer_price}")
    
    # Check if order can be paid for
    if order.status not in [Order.Status.PENDING]:
        logger.warning(f"⚠️ Order cannot be paid. Current status: {order.status}")
        return Response({
            'status': 'error',
            'message': f'Order cannot be paid for. Current status: {order.status}'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    # Check if payment already initiated
    if order.payment_status == Transaction.Status.COMPLETED:
        logger.warning(f"⚠️ Order already paid. Payment status: {order.payment_status}")
        return Response({
            'status': 'error',
            'message': 'Order already paid for.'
        }, status=status.HTTP_400_BAD_REQUEST)

    payment_breakdown = calculate_paystack_charge(order.customer_price)
    
    # Create transaction record
    transaction_data = {
        'user': request.user.id,
        'amount': payment_breakdown['total_amount'],
        'transaction_type': Transaction.TransactionType.PURCHASE,
        'source': Transaction.Source.DATASELLING,
        'description': f'Data purchase - {order.package.network} {order.package.size_gb}GB',
        'metadata': {
            'order_id': str(order.id),
            'package_id': str(order.package.id),
            'package_name': f"{order.package.network} {order.package.size_gb}GB",
            **paystack_fee_metadata(payment_breakdown),
        },
        'status': Transaction.Status.PENDING
    }
    
    logger.info(f"🟡 Creating transaction for amount: {order.customer_price}")
    
    tx_serializer = TransactionCreateSerializer(data=transaction_data)
    if not tx_serializer.is_valid():
        logger.error(f"❌ Transaction creation failed: {tx_serializer.errors}")
        return Response({
            'status': 'error',
            'message': 'Failed to create transaction.',
            'errors': tx_serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)
    
    transaction = tx_serializer.save()
    logger.info(f" Transaction created: {transaction.id}")
    
    # Link transaction to order
    order.transaction = transaction
    order.payment_status = Transaction.Status.PENDING
    order.save(update_fields=['transaction', 'payment_status'])
    logger.info(f" Order linked to transaction: {order.id} -> {transaction.id}")
    
    # Initialize Paystack payment
    paystack = PaystackAPI()
    
    try:
        # Generate unique reference
        reference = f"DATA-{order.id.hex[:8]}-{timezone.now().strftime('%Y%m%d%H%M%S')}"
        logger.info(f" Generating Paystack reference: {reference}")
        
        # ✅ Get callback URL
        callback_url = get_callback_url(request, 'orders')
        logger.info(f" Using callback URL: {callback_url}")

        transaction.metadata.update({
            'paystack_reference': reference,
            'callback_url': callback_url,
        })
        transaction.save(update_fields=['metadata', 'updated_at'])
        
        # Log request details
        logger.info(f" Paystack request - Email: {request.user.email}, Amount: {float(order.customer_price)}, Reference: {reference}")
        
        response = paystack.initialize_transaction(
            email=request.user.email,
            amount=payment_breakdown['total_amount'],
            reference=reference,
            callback_url=callback_url
        )
        
        # Log Paystack response
        logger.info(f"🟡 Paystack response status: {response.get('status')}")
        logger.info(f"🟡 Paystack response message: {response.get('message')}")
        
        if response.get('status'):
            # Store paystack reference in transaction metadata
            transaction.metadata['paystack_authorization_url'] = response['data']['authorization_url']
            transaction.metadata['paystack_access_code'] = response['data']['access_code']
            transaction.save(update_fields=['metadata', 'updated_at'])
            
            logger.info(f"✅ Payment initiated successfully for order: {order.id}")
            
            return Response({
                'status': 'success',
                'message': 'Payment initiated successfully.',
                'data': {
                    'authorization_url': response['data']['authorization_url'],
                    'reference': reference,
                    'access_code': response['data']['access_code'],
                    'transaction_id': str(transaction.id),
                    'callback_url': callback_url,
                    'payment_breakdown': paystack_breakdown_payload(payment_breakdown),
                }
            }, status=status.HTTP_200_OK)
        else:
            # Payment initialization failed
            error_msg = response.get('message', 'Payment initialization failed')
            logger.error(f"❌ Paystack payment initialization failed: {error_msg}")
            
            _record_data_payment_status(
                order, transaction, Transaction.Status.FAILED, payment_failure_reason=error_msg,
            )
            
            return Response({
                'status': 'error',
                'message': 'Payment initialization failed.',
                'detail': error_msg
            }, status=status.HTTP_400_BAD_REQUEST)
            
    except Exception as e:
        logger.error(f"❌ Payment initiation error for order {order.id}: {str(e)}")
        logger.error(f"❌ Exception details: {e.__class__.__name__}: {e}")
        import traceback
        logger.error(f"❌ Traceback: {traceback.format_exc()}")
        
        _record_data_payment_status(
            order, transaction, Transaction.Status.FAILED, payment_failure_reason='Payment initialization failed.',
        )
        
        return Response({
            'status': 'error',
            'message': 'Payment initiation failed.',
            'detail': str(e)
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([AllowAny])
def paystack_webhook(request):
    """
    Handle Paystack webhook for payment confirmation.

    Always returns 200 for well-formed events so Paystack never enters a
    retry loop due to a bug on our side. Unrecoverable errors are logged
    and picked up by the reconciliation job.
    """
    payload = request.body
    signature = request.headers.get('x-paystack-signature')

    paystack = PaystackAPI()
    if not paystack.verify_webhook(payload, signature):
        logger.error("Invalid webhook signature")
        return Response(
            {'status': 'error', 'message': 'Invalid signature'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as e:
        logger.error(f"Invalid webhook payload: {e}")
        return Response(
            {'status': 'error', 'message': 'Invalid payload'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    event = data.get('event')
    event_data = data.get('data', {})
    logger.info(
        f"Paystack webhook received: {event} for reference: "
        f"{event_data.get('reference')}"
    )

    if event != 'charge.success':
        return Response({'status': 'success', 'message': 'Webhook received'}, status=200)

    reference = event_data.get('reference')
    if not reference:
        logger.error("Webhook missing reference")
        return Response({'status': 'success', 'message': 'Ignored'}, status=200)

    try:
        transaction = Transaction.objects.get(
            metadata__paystack_reference=reference
        )
    except Transaction.DoesNotExist:
        # Orphaned payment: Paystack charged, no matching transaction row.
        # Return 200 so Paystack stops retrying. Reconcile manually.
        logger.exception(
            f"ORPHANED PAYMENT: no Transaction row for reference {reference}. "
            f"Amount paid={event_data.get('amount')}, email={event_data.get('customer', {}).get('email')}. "
            f"MANUAL RECONCILIATION REQUIRED."
        )
        return Response({'status': 'success', 'message': 'Ignored'}, status=200)
    except Transaction.MultipleObjectsReturned:
        logger.exception(
            f"DUPLICATE Transaction rows for reference {reference}. "
            f"MANUAL RECONCILIATION REQUIRED."
        )
        return Response({'status': 'success', 'message': 'Ignored'}, status=200)

    try:
        # Registration fee
        if transaction.transaction_type == Transaction.TransactionType.REGISTRATION_FEE:
            return handle_registration_payment(transaction, reference, paystack, data)

        # Service-specific payment branches
        payment_type = (transaction.metadata or {}).get('payment_type')
        if payment_type == 'UTILITY_PAYMENT':
            from .utility_views import process_utility_webhook_payment
            success, error = process_utility_webhook_payment(
                transaction, reference, paystack, data
            )
            return Response(
                {
                    'status': 'success' if success else 'error',
                    'message': (
                        'Utility payment processed successfully'
                        if success else error
                    ),
                },
                status=200,
            )

        # ---- Data order path ----
        order_id = (transaction.metadata or {}).get('order_id')
        if not order_id:
            logger.error(f"Order ID missing from metadata for transaction {transaction.id}")
            return Response({'status': 'success', 'message': 'Ignored'}, status=200)

        try:
            order = Order.objects.get(id=order_id, transaction_id=transaction.pk)
        except Order.DoesNotExist:
            logger.warning(
                'data.payment_reference_not_current order=%s transaction=%s; requires reconciliation',
                order_id, transaction.pk,
            )
            return Response({'status': 'success', 'message': 'Ignored'}, status=200)

        verify_response = paystack.verify_transaction(reference)
        if not verify_response.get('status'):
            logger.warning('data.payment_verification_unavailable order=%s reference=%s', order.pk, reference)
            return Response({'status': 'error', 'message': 'Verification failed'}, status=200)

        paystack_status = verify_response.get('data', {}).get('status')
        if paystack_status != 'success':
            if paystack_status == 'failed':
                _record_data_payment_status(
                    order, transaction, Transaction.Status.FAILED, paystack_verify_response=verify_response,
                )
            return Response({'status': 'success', 'message': 'Payment not confirmed'}, status=200)

        payment_matches, mismatch_error = _paystack_payment_matches_order(order, verify_response)
        if not payment_matches:
            logger.error(
                'PAYMENT MISMATCH for order %s and reference %s: %s',
                order.id,
                reference,
                mismatch_error,
            )
            _record_data_payment_status(
                order, transaction, Transaction.Status.FAILED,
                paystack_verify_response=verify_response, payment_mismatch_error=mismatch_error,
            )
            return Response({'status': 'error', 'message': 'Payment mismatch'}, status=200)

        if not _record_data_payment_status(
            order, transaction, Transaction.Status.COMPLETED,
            paystack_verify_response=verify_response, paystack_webhook_data=data,
        ):
            return Response({'status': 'success', 'message': 'Ignored'}, status=200)

        success, error = process_successful_payment(order)
        if success:
            return Response({'status': 'success', 'message': 'Payment processed successfully'}, status=200)
        return Response(
            {'status': 'error', 'message': 'Payment processed; delivery requires attention', 'detail': error},
            status=200,
        )

    except Exception:
        # Catch-all: never let a bug 500 the webhook and trigger retries.
        logger.exception(
            f"UNHANDLED webhook error for reference {reference}. "
            f"Returning 200 to suppress Paystack retry. "
            f"MANUAL RECONCILIATION REQUIRED."
        )
        return Response({'status': 'success', 'message': 'Acknowledged'}, status=200)


def handle_registration_payment(transaction_obj, reference, paystack, webhook_data):
    """Handle registration fee payment confirmation from webhook."""
    from account.models import AgentRegistrationFee, SiteSettings
    from decimal import Decimal
    
    verify_response = paystack.verify_transaction(reference)
    
    if not verify_response.get('status'):
        transaction_obj.status = Transaction.Status.FAILED
        transaction_obj.save(update_fields=['status'])
        logger.error(f"Registration payment verification failed: {verify_response}")
        return Response({
            'status': 'error',
            'message': 'Transaction verification failed'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    if verify_response.get('data', {}).get('status') == 'success':
        # ✅ Update transaction to COMPLETED
        transaction_obj.status = Transaction.Status.COMPLETED
        transaction_obj.metadata['paystack_verify_response'] = verify_response
        transaction_obj.metadata['paystack_webhook_data'] = webhook_data
        transaction_obj.save(update_fields=['status', 'metadata'])
        
        # ✅ Get user and profile
        user = transaction_obj.user
        profile = getattr(user, 'agent_profile', None)
        
        if not profile:
            logger.error(f"Agent profile not found for user {user.id}")
            return Response({
                'status': 'error',
                'message': 'User profile not found'
            }, status=status.HTTP_404_NOT_FOUND)
        
        # ✅ Activate user
        profile.registration_fee_paid = True
        profile.registration_fee_paid_at = timezone.now()
        profile.registration_fee_amount = transaction_obj.amount
        profile.save(update_fields=['registration_fee_paid', 'registration_fee_paid_at', 'registration_fee_amount'])
        
        activated = User.objects.filter(pk=user.pk, is_suspended=False).update(is_active=True)
        
        # # ============================================================
        # # ✅ CALCULATE AND CREDIT AGENT PROFIT (if sub-agent)
        # # ============================================================
        # if user.role == User.Role.SUB_AGENT and profile.parent_agent:
        #     parent_agent = profile.parent_agent.user
            
        #     # ✅ Get the base fee (admin's base for sub-agents)
        #     base_fee = SiteSettings.get_sub_agent_fee()
            
        #     # ✅ Get the amount paid
        #     paid_amount = transaction_obj.amount
            
        #     # ✅ Check if parent agent has set a custom fee
        #     agent_fee_record = AgentRegistrationFee.objects.filter(agent=parent_agent).first()
            
        #     if agent_fee_record:
        #         # ✅ Parent agent set a custom fee
        #         custom_fee = agent_fee_record.fee
                
        #         # ✅ Calculate profit (custom_fee - base_fee)
        #         profit = custom_fee - base_fee
                
        #         if profit > 0:
        #             # ✅ Credit profit to parent agent's wallet
        #             parent_wallet = getattr(parent_agent, 'wallet', None)
        #             if parent_wallet:
        #                 parent_wallet.deposit(profit)
                        
        #                 # ✅ Create commission transaction
        #                 Transaction.objects.create(
        #                     user=parent_agent,
        #                     amount=profit,
        #                     transaction_type=Transaction.TransactionType.COMMISSION,
        #                     source=Transaction.Source.REGISTRATION,
        #                     description=f'Registration fee profit from sub-agent {user.username}',
        #                     metadata={
        #                         'sub_agent_id': str(user.id),
        #                         'sub_agent_username': user.username,
        #                         'total_paid': str(paid_amount),
        #                         'base_fee': str(base_fee),
        #                         'custom_fee': str(custom_fee),
        #                         'profit': str(profit),
        #                     },
        #                     status=Transaction.Status.COMPLETED
        #                 )
                        
        #                 logger.info(f"Credited {profit} GHS to agent {parent_agent.username} for sub-agent {user.username}")
            
        #     # ✅ Create admin transaction for the base fee
        #     admin_user = User.objects.filter(role=User.Role.ADMIN).first()
        #     if admin_user:
        #         admin_wallet = getattr(admin_user, 'wallet', None)
        #         if admin_wallet:
        #             admin_wallet.deposit(base_fee)
                    
        #             Transaction.objects.create(
        #                 user=admin_user,
        #                 amount=base_fee,
        #                 transaction_type=Transaction.TransactionType.REGISTRATION_FEE,
        #                 source=Transaction.Source.REGISTRATION,
        #                 description=f'Registration fee (admin share) - Sub-agent {user.username}',
        #                 metadata={
        #                     'sub_agent_id': str(user.id),
        #                     'sub_agent_username': user.username,
        #                     'total_paid': str(paid_amount),
        #                     'base_fee': str(base_fee),
        #                 },
        #                 status=Transaction.Status.COMPLETED
        #             )
        
        
        #         # ============================================================
        
        
        
        # ✅ CALCULATE AND CREDIT AGENT PROFIT (if sub-agent)
        # ============================================================
        if user.role == User.Role.SUB_AGENT and profile.parent_agent:
            parent_agent = profile.parent_agent.user

            base_fee = SiteSettings.get_sub_agent_fee()
            paid_amount = transaction_obj.amount

            agent_fee_record = AgentRegistrationFee.objects.filter(agent=parent_agent).first()

            if agent_fee_record:
                custom_fee = agent_fee_record.fee
                profit = custom_fee - base_fee

                if profit > 0:
                    if _registration_commission_already_credited(parent_agent, user):
                        logger.info(
                            f"[registration] Skipping agent commission for "
                            f"sub-agent {user.id} — already credited to "
                            f"agent {parent_agent.id}"
                        )
                    else:
                        parent_wallet = getattr(parent_agent, 'wallet', None)
                        if parent_wallet:
                            parent_wallet.deposit(profit)

                            Transaction.objects.create(
                                user=parent_agent,
                                amount=profit,
                                transaction_type=Transaction.TransactionType.COMMISSION,
                                source=Transaction.Source.REGISTRATION,
                                description=f'Registration fee profit from sub-agent {user.username}',
                                metadata={
                                    'sub_agent_id': str(user.id),
                                    'sub_agent_username': user.username,
                                    'total_paid': str(paid_amount),
                                    'base_fee': str(base_fee),
                                    'custom_fee': str(custom_fee),
                                    'profit': str(profit),
                                },
                                status=Transaction.Status.COMPLETED
                            )
                            logger.info(
                                f"[registration] Credited {profit} GHS to agent "
                                f"{parent_agent.username} for sub-agent {user.username}"
                            )

            # Admin share (also idempotent — same sub_agent_id guard)
            admin_user = User.objects.filter(role=User.Role.ADMIN).first()
            if admin_user:
                already_paid_admin = Transaction.objects.filter(
                    user=admin_user,
                    transaction_type=Transaction.TransactionType.REGISTRATION_FEE,
                    source=Transaction.Source.REGISTRATION,
                    status=Transaction.Status.COMPLETED,
                    metadata__sub_agent_id=str(user.id),
                ).exists()
                if not already_paid_admin:
                    admin_wallet = getattr(admin_user, 'wallet', None)
                    if admin_wallet:
                        admin_wallet.deposit(base_fee)

                        Transaction.objects.create(
                            user=admin_user,
                            amount=base_fee,
                            transaction_type=Transaction.TransactionType.REGISTRATION_FEE,
                            source=Transaction.Source.REGISTRATION,
                            description=f'Registration fee (admin share) - Sub-agent {user.username}',
                            metadata={
                                'sub_agent_id': str(user.id),
                                'sub_agent_username': user.username,
                                'total_paid': str(paid_amount),
                                'base_fee': str(base_fee),
                            },
                            status=Transaction.Status.COMPLETED
                        )
                        logger.info(
                            f"[registration] Credited {base_fee} GHS admin share "
                            f"for sub-agent {user.username}"
                        )
                else:
                    logger.info(
                        f"[registration] Skipping admin share for sub-agent "
                        f"{user.id} — already credited"
                    )
        
        
        logger.info(f"Registration complete for user {user.id}")
        
        return Response({
            'status': 'success',
            'message': 'Registration complete. Account activated.' if activated else 'Registration complete. Account remains inactive.',
            'data': {
                'user_id': str(user.id),
                'shop_url': profile.store_url,
            }
        }, status=status.HTTP_200_OK)
    else:
        transaction_obj.status = Transaction.Status.FAILED
        transaction_obj.save(update_fields=['status'])
        
        logger.error(f"Registration payment failed: {verify_response}")
        
        return Response({
            'status': 'error',
            'message': 'Payment verification failed'
        }, status=status.HTTP_400_BAD_REQUEST)



@api_view(['POST'])
@permission_classes([IsAuthenticated])
def retry_order(request, order_id):
    """
    Admin retry a failed order.
    """
    # Admin only
    if request.user.role != 'ADMIN':
        return Response({
            'status': 'error',
            'message': 'Only admins can retry orders.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    order = get_object_or_404(Order, id=order_id)
    
    success, error = retry_failed_order(order)
    if not success:
        return Response({
            'status': 'error',
            'message': error or 'The order could not be retried.',
            'data': OrderSerializer(order).data,
        }, status=status.HTTP_400_BAD_REQUEST)
    return Response({
        'status': 'success',
        'message': 'Order retry submitted. Check its delivery status for confirmation.',
        'data': OrderSerializer(order).data,
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@transaction.atomic
def refund_order(request, order_id):
    """
    Admin refund a failed order to user's wallet.
    """
    # Admin only
    if request.user.role != 'ADMIN':
        return Response({
            'status': 'error',
            'message': 'Only admins can refund orders.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    order = get_object_or_404(Order.objects.select_for_update(), id=order_id)

    if order.customer_id is None:
        return Response({
            'status': 'error',
            'message': (
                'Guest payments cannot be refunded to a wallet. '
                'Refund this Paystack transaction through the payment provider.'
            ),
        }, status=status.HTTP_400_BAD_REQUEST)
    
    # Check if already refunded
    if order.refunded_at:
        return Response({
            'status': 'error',
            'message': 'Order has already been refunded.'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    # Check if payment was successful
    if order.payment_status != Transaction.Status.COMPLETED:
        return Response({
            'status': 'error',
            'message': 'Order payment was not successful. Cannot refund.'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    # Check if there's a transaction
    if not order.transaction:
        return Response({
            'status': 'error',
            'message': 'No transaction found for this order.'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    with transaction.atomic():
        # Create refund transaction
        refund_data = {
            'user': order.customer.id,
            'amount': order.customer_price,
            'transaction_type': Transaction.TransactionType.REFUND,
            'source': Transaction.Source.DATASELLING,
            'description': f'Refund for order {str(order.id)[:8]} - {order.package.network} {order.package.size_gb}GB',
            'metadata': {
                'original_order_id': str(order.id),
                'original_transaction_id': str(order.transaction.id),
                'refunded_by': str(request.user.id),
                'package_id': str(order.package.id),
                'reason': request.data.get('reason', 'Admin initiated refund')
            },
            'status': Transaction.Status.COMPLETED
        }
        
        refund_serializer = TransactionCreateSerializer(data=refund_data)
        if not refund_serializer.is_valid():
            return Response({
                'status': 'error',
                'message': 'Failed to create refund transaction.',
                'errors': refund_serializer.errors
            }, status=status.HTTP_400_BAD_REQUEST)
        
        refund = refund_serializer.save()
        
        # Add money back to user's wallet
        wallet = Wallet.objects.select_for_update().get(user=order.customer)
        wallet.deposit(order.customer_price)
        
        # Update order
        order.refunded_at = timezone.now()
        order.status = Order.Status.REFUNDED
        order.failure_reason = f"Refunded by admin. Reason: {request.data.get('reason', 'No reason provided')}"
        order.save(update_fields=['refunded_at', 'status', 'failure_reason', 'updated_at'])
        
        # Update original transaction
        order.transaction.metadata['refunded'] = True
        order.transaction.metadata['refund_transaction_id'] = str(refund.id)
        order.transaction.metadata['refunded_at'] = str(order.refunded_at)
        order.transaction.save(update_fields=['metadata'])
    
    return Response({
        'status': 'success',
        'message': 'Order refunded successfully.',
        'data': {
            'refund_transaction_id': str(refund.id),
            'refunded_amount': str(order.customer_price),
            'refunded_at': order.refunded_at
        }
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([AllowAny])
def verify_guest_payment(request, order_id):
    orders = _guest_order_queryset(request)
    if orders is None:
        return Response({
            'status': 'error',
            'message': f'{GUEST_TOKEN_HEADER} header is required.',
        }, status=status.HTTP_401_UNAUTHORIZED)

    order = get_object_or_404(
        orders.select_related('package', 'transaction', 'agent__agent_profile', 'sub_agent__agent_profile'),
        id=order_id,
    )
    if order.payment_status == Transaction.Status.COMPLETED:
        if order.status == Order.Status.PENDING and not order.refunded_at:
            process_successful_payment(order)
        return Response({
            'status': 'success',
            'data': GuestOrderSerializer(order).data,
        }, status=status.HTTP_200_OK)
    if not order.transaction_id:
        return Response({
            'status': 'success',
            'data': GuestOrderSerializer(order).data,
            'message': 'Payment has not been initiated.',
        }, status=status.HTTP_200_OK)

    reference = (order.transaction.metadata or {}).get('paystack_reference')
    if not reference:
        return Response({
            'status': 'success',
            'data': GuestOrderSerializer(order).data,
            'message': 'Payment reference is not available yet.',
        }, status=status.HTTP_200_OK)

    verify_response = PaystackAPI().verify_transaction(reference)
    if not verify_response.get('status'):
        return Response({
            'status': 'error',
            'message': 'Could not verify payment at this time.',
        }, status=status.HTTP_502_BAD_GATEWAY)

    if verify_response.get('data', {}).get('status') != 'success':
        return Response({
            'status': 'success',
            'data': GuestOrderSerializer(order).data,
            'message': 'Payment not yet completed.',
        }, status=status.HTTP_200_OK)

    payment_matches, mismatch_error = _paystack_payment_matches_order(order, verify_response)
    if not payment_matches:
        logger.error('Guest payment mismatch for order %s: %s', order.id, mismatch_error)
        return Response({
            'status': 'error',
            'message': mismatch_error,
        }, status=status.HTTP_400_BAD_REQUEST)

    if not _record_data_payment_status(
        order, order.transaction, Transaction.Status.COMPLETED, paystack_verify_response=verify_response,
    ):
        order.refresh_from_db()
        return Response({'status': 'success', 'data': GuestOrderSerializer(order).data}, status=status.HTTP_200_OK)

    success, error = process_successful_payment(order)
    order.refresh_from_db()
    if not success:
        return Response({
            'status': 'error',
            'message': 'Payment succeeded, but the data order requires attention.',
            'detail': error,
            'data': GuestOrderSerializer(order).data,
        }, status=status.HTTP_400_BAD_REQUEST)

    return Response({
        'status': 'success',
        'message': 'Payment verified successfully.',
        'data': GuestOrderSerializer(order).data,
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def verify_payment(request, order_id):
    """
    Verify payment status for an order.
    """
    order = get_object_or_404(Order, id=order_id)
    
    # Check permissions
    if request.user.role != 'ADMIN' and order.customer_id != request.user.id:
        return Response({
            'status': 'error',
            'message': 'You do not have permission to view this order.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    if order.payment_status == Transaction.Status.COMPLETED:
        if order.status == Order.Status.PENDING and not order.refunded_at:
            process_successful_payment(order)
        return Response({
            'status': 'success',
            'data': {
                'payment_status': order.payment_status,
                'order_status': reported_order_status(order),
                'amount': order.customer_price
            }
        }, status=status.HTTP_200_OK)
    
    # If transaction exists and has paystack reference, verify with Paystack
    if order.transaction and order.transaction.metadata.get('paystack_reference'):
        paystack = PaystackAPI()
        reference = order.transaction.metadata['paystack_reference']
        
        verify_response = paystack.verify_transaction(reference)
        
        if verify_response.get('status'):
            paystack_status = verify_response.get('data', {}).get('status')
            
            if paystack_status == 'success':
                payment_matches, mismatch_error = _paystack_payment_matches_order(
                    order,
                    verify_response,
                )
                if not payment_matches:
                    logger.error(
                        'Authenticated payment mismatch for order %s: %s',
                        order.id,
                        mismatch_error,
                    )
                    _record_data_payment_status(
                        order, order.transaction, Transaction.Status.FAILED,
                        paystack_verify_response=verify_response, payment_mismatch_error=mismatch_error,
                    )
                    return Response({
                        'status': 'error',
                        'message': mismatch_error,
                    }, status=status.HTTP_400_BAD_REQUEST)

                recorded = _record_data_payment_status(
                    order, order.transaction, Transaction.Status.COMPLETED, paystack_verify_response=verify_response,
                )
                if recorded:
                    process_successful_payment(order)
                order.refresh_from_db()
                
                return Response({
                    'status': 'success',
                    'data': {
                        'payment_status': order.payment_status,
                        'order_status': reported_order_status(order),
                        'amount': order.customer_price,
                        'verified': order.payment_status == Transaction.Status.COMPLETED,
                    }
                }, status=status.HTTP_200_OK)
            else:
                return Response({
                    'status': 'success',
                    'data': {
                        'payment_status': order.payment_status,
                        'order_status': reported_order_status(order),
                        'amount': order.customer_price,
                        'verified': False,
                        'message': 'Payment not yet completed'
                    }
                }, status=status.HTTP_200_OK)
    
    return Response({
        'status': 'success',
        'data': {
            'payment_status': order.payment_status,
            'order_status': reported_order_status(order),
            'amount': order.customer_price
        }
    }, status=status.HTTP_200_OK)










# @api_view(['GET'])
# @permission_classes([IsAuthenticated])
# def order_track_status_view(request, order_id):
#     """
#     Track the live status of an order from the data service provider.
#     """
#     order = get_object_or_404(Order, id=order_id)

#     paystack = PaystackAPI()
    
#     # Check permissions
#     if request.user.role == 'ADMIN':
#         pass  # Admin can track any order
#     elif request.user.role == 'AGENT':
#         if order.agent != request.user and (order.sub_agent and order.sub_agent.agent_profile.parent_agent.user != request.user):
#             return Response({
#                 'status': 'error',
#                 'message': 'You do not have permission to track this order.'
#             }, status=status.HTTP_403_FORBIDDEN)
#     elif request.user.role == 'SUB_AGENT':
#         if order.sub_agent != request.user:
#             return Response({
#                 'status': 'error',
#                 'message': 'You do not have permission to track this order.'
#             }, status=status.HTTP_403_FORBIDDEN)
#     else:  # CUSTOMER
#         if order.customer != request.user:
#             return Response({
#                 'status': 'error',
#                 'message': 'You do not have permission to track this order.'
#             }, status=status.HTTP_403_FORBIDDEN)
    
#     # Check if order can be tracked
#     if order.status == Order.Status.COMPLETED:
#         return Response({
#             'status': 'success',
#             'message': 'Order already completed.',
#             'data': OrderStatusSerializer(order).data,
#             'tracking': {
#                 'can_track': False,
#                 'reason': 'Order already completed'
#             }
#         }, status=status.HTTP_200_OK)
    
#     if order.status == Order.Status.FAILED:
#         return Response({
#             'status': 'success',
#             'message': 'Order failed. Cannot track.',
#             'data': OrderStatusSerializer(order).data,
#             'tracking': {
#                 'can_track': False,
#                 'reason': 'Order failed'
#             }
#         }, status=status.HTTP_200_OK)
    
#     # Track order status from provider
#     success, updated_status, response_data, error_msg = track_order_status(order)
    
#     if success:
#         # Get updated order
#         order.refresh_from_db()
        
#         return Response({
#             'status': 'success',
#             'message': 'Order status retrieved successfully.',
#             'data': OrderStatusSerializer(order).data,
#             'tracking': {
#                 'can_track': True,
#                 'provider_response': response_data,
#                 'updated_status': updated_status,
#                 'status_changed': updated_status != order.status,
#             }
#         }, status=status.HTTP_200_OK)
#     else:
#         return Response({
#             'status': 'error',
#             'message': 'Failed to track order status.',
#             'detail': error_msg,
#             'data': OrderStatusSerializer(order).data,
#         }, status=status.HTTP_400_BAD_REQUEST)
    

@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([OrderTrackingRateThrottle])
def recent_order_track_status_view(request):
    """Return up to five of the recipient's newest orders on this storefront."""
    event_id = secrets.token_hex(6)
    normalized_phone = normalize_guest_phone(request.data.get('recipient_phone'))
    if len(normalized_phone) != 10 or not normalized_phone.startswith('0'):
        return _no_store(Response({
            'status': 'error',
            'message': 'Enter a valid Ghana phone number.',
            'errors': {
                'recipient_phone': ['Enter a valid 10-digit Ghana phone number.'],
            },
        }, status=status.HTTP_400_BAD_REQUEST))

    orders = list(
        _storefront_order_queryset(request).select_related('package', 'provider')
        .filter(recipient_phone__in=_recipient_phone_variants(normalized_phone))
        .order_by('-created_at', '-pk')[:TRACKED_ORDER_LIMIT]
    )

    storefront = getattr(request, 'context_subdomain', None) or 'main'
    if not orders:
        logger.info(
            'recent_order_tracking.not_found event_id=%s storefront=%s',
            event_id,
            storefront,
        )
        return _no_store(Response({
            'status': 'error',
            'message': 'No orders were found for this number on this store.',
        }, status=status.HTTP_404_NOT_FOUND))

    live_results = refresh_order_statuses(orders)
    tracked_orders = []
    for index, order in enumerate(orders):
        tracking_result = _refresh_order_status_for_tracking(order, live_results=live_results)
        if index == 0 or tracking_result['provider_called']:
            logger.info(
                'recent_order_tracking.result event_id=%s order_id=%s storefront=%s '
                'provider_called=%s refresh_success=%s status_before=%s status_after=%s',
                event_id, order.id, storefront, tracking_result['provider_called'],
                tracking_result['success'], tracking_result['status_before'], order.status,
            )
        provider_called = tracking_result['provider_called']
        tracked_orders.append({
            'message': tracking_result['message'],
            'data': _customer_safe_tracking_payload(order),
            'tracking': {
                'source': 'provider' if provider_called and tracking_result['success'] else 'database',
                'provider_called': provider_called,
                'live_refresh_failed': provider_called and not tracking_result['success'],
                'reason': tracking_result['reason'],
                'status_changed': tracking_result['status_changed'],
            },
        })

    return _no_store(Response({
        'status': 'success',
        **tracked_orders[0],
        'orders': tracked_orders,
    }, status=status.HTTP_200_OK))


@api_view(['GET'])
@permission_classes([AllowAny])
def guest_order_track_status_view(request, order_id):
    orders = _guest_order_queryset(request)
    if orders is None:
        return Response({
            'status': 'error',
            'message': f'{GUEST_TOKEN_HEADER} header is required.',
        }, status=status.HTTP_401_UNAUTHORIZED)

    order = get_object_or_404(
        orders.select_related('package', 'agent__agent_profile', 'sub_agent__agent_profile'),
        id=order_id,
    )
    serialized_order = lambda: GuestOrderSerializer(order).data

    tracking_result = _refresh_order_status_for_tracking(order)
    if not tracking_result['success']:
        return Response({
            'status': 'error',
            'message': 'Failed to retrieve the latest order status.',
            'detail': tracking_result['error'],
            'data': serialized_order(),
        }, status=status.HTTP_400_BAD_REQUEST)

    return Response({
        'status': 'success',
        'message': tracking_result['message'],
        'data': serialized_order(),
        'tracking': {
            'can_track': tracking_result['provider_called'],
            'reason': tracking_result['reason'],
            'updated_status': tracking_result['updated_status'],
            'status_changed': tracking_result['status_changed'],
        },
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def order_track_status_view(request, order_id):
    """
    Track the live status of an order from the data service provider.
    """
    logger.info(
        f"[track] Request from user={request.user.id} (role={request.user.role}) "
        f"for order={order_id}"
    )

    order = get_object_or_404(Order, id=order_id)

    # ---- Permission checks ----
    if request.user.role == 'ADMIN':
        logger.debug(f"[track] Admin {request.user.id} accessing order {order_id}")
        pass  # Admin can track any order
    elif request.user.role == 'AGENT':
        owns_order = order.agent_id == request.user.id
        if not owns_order and order.sub_agent_id:
            sub_agent_profile = getattr(order.sub_agent, 'agent_profile', None)
            owns_order = bool(
                sub_agent_profile
                and sub_agent_profile.parent_agent_id
                and sub_agent_profile.parent_agent.user_id == request.user.id
            )
        if not owns_order:
            logger.warning(
                f"[track] DENIED: agent {request.user.id} tried to track "
                f"order {order_id} (agent={order.agent_id}, sub_agent={order.sub_agent_id})"
            )
            return Response({
                'status': 'error',
                'message': 'You do not have permission to track this order.'
            }, status=status.HTTP_403_FORBIDDEN)
        logger.debug(f"[track] Agent {request.user.id} authorized for order {order_id}")
    elif request.user.role == 'SUB_AGENT':
        if order.sub_agent != request.user:
            logger.warning(
                f"[track] DENIED: sub-agent {request.user.id} tried to track "
                f"order {order_id} (sub_agent={order.sub_agent_id})"
            )
            return Response({
                'status': 'error',
                'message': 'You do not have permission to track this order.'
            }, status=status.HTTP_403_FORBIDDEN)
        logger.debug(f"[track] Sub-agent {request.user.id} authorized for order {order_id}")
    else:  # CUSTOMER
        if order.customer != request.user:
            logger.warning(
                f"[track] DENIED: customer {request.user.id} tried to track "
                f"order {order_id} (customer={order.customer_id})"
            )
            return Response({
                'status': 'error',
                'message': 'You do not have permission to track this order.'
            }, status=status.HTTP_403_FORBIDDEN)
        logger.debug(f"[track] Customer {request.user.id} authorized for order {order_id}")

    tracking = _refresh_order_status_for_tracking(order)
    payload = {
        'status': 'success' if tracking['success'] else 'error',
        'message': tracking['message'],
        'data': OrderStatusSerializer(order).data,
        'tracking': {
            'can_track': tracking['provider_called'],
            'reason': tracking['reason'],
            'updated_status': tracking['updated_status'],
            'status_changed': tracking['status_changed'],
        },
    }
    if not tracking['success']:
        payload['detail'] = tracking['error']
    return _no_store(Response(payload, status=status.HTTP_200_OK if tracking['success'] else status.HTTP_400_BAD_REQUEST))
