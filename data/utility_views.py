import logging
import secrets

from django.db import transaction as db_transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from account.models import Transaction
from trustbyte.paystack_utils import (
    PaystackAPI,
    calculate_paystack_charge,
    expected_paystack_amount,
    paystack_breakdown_from_transaction,
    paystack_breakdown_payload,
    paystack_fee_metadata,
    paystack_payment_matches_amount,
)
from .guest_utils import guest_paystack_email
from .models import UtilityOrder, UtilityProviderConfig
from .throttles import UtilityServiceRateThrottle
from .utility_serializers import (
    UtilityLookupSerializer,
    UtilityOrderCreateSerializer,
    UtilityOrderSerializer,
)
from .utility_services import (
    UtilityProviderError,
    lookup_utility_account,
    process_utility_payment,
)


logger = logging.getLogger(__name__)
GUEST_TOKEN_HEADER = 'X-Guest-Token'


def _guest_token(request):
    token = request.headers.get(GUEST_TOKEN_HEADER, '').strip()
    return token if 32 <= len(token) <= 256 else None


def _guest_token_hash(token):
    return salted_hmac(
        'data.guest-order-access',
        token,
        algorithm='sha256',
    ).hexdigest()


def _utility_orders_for_request(request):
    token = _guest_token(request)
    if request.user.is_authenticated:
        ownership = Q(customer=request.user)
        if token:
            ownership |= Q(
                customer__isnull=True,
                guest_access_token_hash=_guest_token_hash(token),
            )
        return UtilityOrder.objects.filter(ownership)
    if not token:
        return None
    return UtilityOrder.objects.filter(
        customer__isnull=True,
        guest_access_token_hash=_guest_token_hash(token),
    )


def _provider_error_response(exc, *, lookup=False):
    if exc.http_status == 400:
        response_status = status.HTTP_400_BAD_REQUEST
    elif exc.http_status in (401, 402, 403):
        response_status = status.HTTP_503_SERVICE_UNAVAILABLE
    elif exc.retryable or (exc.http_status and exc.http_status >= 500):
        response_status = status.HTTP_502_BAD_GATEWAY
    else:
        response_status = status.HTTP_503_SERVICE_UNAVAILABLE
    message = str(exc)
    if exc.http_status in (401, 402, 403):
        message = 'This utility service is temporarily unavailable.'
    return Response({
        'status': 'error',
        'message': message,
        'code': 'UTILITY_LOOKUP_FAILED' if lookup else 'UTILITY_PROVIDER_FAILED',
    }, status=response_status)


@api_view(['GET'])
@permission_classes([AllowAny])
def utility_service_list(request):
    enabled = set(
        UtilityProviderConfig.objects.filter(
            is_active=True,
            provider__is_active=True,
        ).values_list('service_type', flat=True)
    )
    services = [
        {
            'service_type': service_type,
            'label': label,
            'enabled': service_type in enabled,
            'requires_phone_number': service_type == UtilityProviderConfig.ServiceType.ECG,
            'recipient_label': {
                'ecg': 'Meter number',
                'gotv': 'IUC number',
                'dstv': 'Smart card number',
                'startimes': 'Smart card number',
                'water': 'GWCL account number',
            }[service_type],
            'maximum_amount': '5000.00',
        }
        for service_type, label in UtilityProviderConfig.ServiceType.choices
    ]
    response = Response({'status': 'success', 'data': services})
    response['Cache-Control'] = 'public, max-age=300'
    return response


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([UtilityServiceRateThrottle])
def utility_lookup(request):
    serializer = UtilityLookupSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'status': 'error',
            'message': 'Check the account details and try again.',
            'errors': serializer.errors,
        }, status=status.HTTP_400_BAD_REQUEST)
    try:
        result = lookup_utility_account(**serializer.validated_data)
    except UtilityProviderError as exc:
        return _provider_error_response(exc, lookup=True)
    return Response({'status': 'success', 'data': result})


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
@throttle_classes([UtilityServiceRateThrottle])
def utility_order_list_create(request):
    if request.method == 'GET':
        orders = _utility_orders_for_request(request)
        if orders is None:
            return Response({
                'status': 'error',
                'message': f'{GUEST_TOKEN_HEADER} header is required.',
            }, status=status.HTTP_401_UNAUTHORIZED)
        orders = orders.select_related(
            'agent__agent_profile', 'sub_agent__agent_profile',
        ).order_by('-created_at')[:50]
        return Response({
            'status': 'success',
            'data': UtilityOrderSerializer(orders, many=True).data,
        })

    serializer = UtilityOrderCreateSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'status': 'error',
            'message': 'Check the order details and try again.',
            'errors': serializer.errors,
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        lookup_data = lookup_utility_account(
            serializer.validated_data['service_type'],
            serializer.validated_data['recipient'],
        )
    except UtilityProviderError as exc:
        return _provider_error_response(exc, lookup=True)

    token = None
    context = {'request': request, 'lookup_data': lookup_data}
    if not request.user.is_authenticated:
        token = _guest_token(request) or secrets.token_urlsafe(32)
        context['guest_access_token_hash'] = _guest_token_hash(token)
    serializer.context.update(context)
    with db_transaction.atomic():
        order = serializer.save()
    return Response({
        'status': 'success',
        'message': 'Utility order created. Continue to secure payment.',
        'data': {
            'order': UtilityOrderSerializer(order).data,
            'guest_token': token,
            'payment_url': f'/data/utility-orders/{order.id}/pay/',
        },
    }, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([AllowAny])
def utility_order_detail(request, order_id):
    orders = _utility_orders_for_request(request)
    if orders is None:
        return Response({
            'status': 'error',
            'message': f'{GUEST_TOKEN_HEADER} header is required.',
        }, status=status.HTTP_401_UNAUTHORIZED)
    order = get_object_or_404(
        orders.select_related('agent__agent_profile', 'sub_agent__agent_profile'),
        id=order_id,
    )
    return Response({'status': 'success', 'data': UtilityOrderSerializer(order).data})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([UtilityServiceRateThrottle])
def initiate_utility_payment(request, order_id):
    orders = _utility_orders_for_request(request)
    if orders is None:
        return Response({
            'status': 'error',
            'message': f'{GUEST_TOKEN_HEADER} header is required.',
        }, status=status.HTTP_401_UNAUTHORIZED)

    with db_transaction.atomic():
        order = get_object_or_404(
            orders.select_for_update(of=('self',)).select_related('transaction'),
            id=order_id,
        )
        if order.status != UtilityOrder.Status.PENDING:
            return Response({
                'status': 'error',
                'message': f'This order cannot be paid in its current {order.status.lower()} state.',
            }, status=status.HTTP_400_BAD_REQUEST)

        existing_metadata = order.transaction.metadata if order.transaction_id else {}
        authorization_url = (existing_metadata or {}).get('paystack_authorization_url')
        if (
            order.transaction_id
            and order.transaction.status == Transaction.Status.PENDING
            and authorization_url
        ):
            return Response({
                'status': 'success',
                'message': 'Payment already initiated.',
                'data': {
                    'authorization_url': authorization_url,
                    'reference': existing_metadata.get('paystack_reference'),
                    'access_code': existing_metadata.get('paystack_access_code'),
                    'payment_breakdown': paystack_breakdown_payload(
                        paystack_breakdown_from_transaction(order.transaction, order.amount)
                    ),
                },
            })
        if order.transaction_id and order.transaction.status == Transaction.Status.PENDING:
            return Response({
                'status': 'error',
                'message': 'Payment initialization is already in progress.',
            }, status=status.HTTP_409_CONFLICT)

        breakdown = calculate_paystack_charge(order.amount)
        reference = (
            f'UTILITY-{order.id.hex[:8]}-'
            f'{timezone.now().strftime("%Y%m%d%H%M%S")}-{secrets.token_hex(3)}'
        )
        from .views import get_callback_url
        callback_url = get_callback_url(request, f'utilities?utility_order={order.id}')
        payment_transaction = Transaction.objects.create(
            user=order.customer,
            amount=breakdown['total_amount'],
            transaction_type=Transaction.TransactionType.PURCHASE,
            source=Transaction.Source.UTILITIES,
            description=f'{order.get_service_type_display()} payment',
            metadata={
                'payment_type': 'UTILITY_PAYMENT',
                'utility_order_id': str(order.id),
                'paystack_reference': reference,
                'callback_url': callback_url,
                'payment_initializing': True,
                **paystack_fee_metadata(breakdown),
            },
            status=Transaction.Status.PENDING,
        )
        order.transaction = payment_transaction
        order.payment_status = Transaction.Status.PENDING
        order.save(update_fields=['transaction', 'payment_status', 'updated_at'])

    email = (
        (order.customer.email or '').strip()
        if order.customer_id else ''
    ) or guest_paystack_email(order.id)
    try:
        response = PaystackAPI().initialize_transaction(
            email=email,
            amount=breakdown['total_amount'],
            reference=reference,
            callback_url=callback_url,
        )
        if not isinstance(response, dict):
            raise ValueError('Paystack returned invalid payment details.')
        response_data = response.get('data')
        if (
            not response.get('status')
            or not isinstance(response_data, dict)
            or not response_data.get('authorization_url')
            or not response_data.get('access_code')
        ):
            raise ValueError(response.get('message') or 'Paystack returned incomplete payment details.')
    except Exception:
        logger.exception('utility.payment_initialize_failed order_id=%s', order.id)
        with db_transaction.atomic():
            payment_transaction.status = Transaction.Status.FAILED
            payment_transaction.metadata.pop('payment_initializing', None)
            payment_transaction.save(update_fields=['status', 'metadata', 'updated_at'])
            UtilityOrder.objects.filter(id=order.id).update(
                payment_status=Transaction.Status.FAILED,
            )
        return Response({
            'status': 'error',
            'message': 'Payment could not be started. Please try again.',
        }, status=status.HTTP_502_BAD_GATEWAY)

    payment_transaction.metadata.pop('payment_initializing', None)
    payment_transaction.metadata.update({
        'paystack_authorization_url': response_data['authorization_url'],
        'paystack_access_code': response_data['access_code'],
    })
    payment_transaction.save(update_fields=['metadata', 'updated_at'])
    return Response({
        'status': 'success',
        'data': {
            'authorization_url': response_data['authorization_url'],
            'reference': reference,
            'access_code': response_data['access_code'],
            'payment_breakdown': paystack_breakdown_payload(breakdown),
        },
    })


def _payment_matches_order(order, verify_response):
    expected = expected_paystack_amount(order.transaction, order.amount)
    return paystack_payment_matches_amount(verify_response, expected)


def process_utility_webhook_payment(payment_transaction, reference, paystack, webhook_data):
    order = payment_transaction.utility_orders.select_related('transaction').first()
    if not order:
        return False, 'Utility order not found.'
    verify_response = paystack.verify_transaction(reference)
    if not verify_response.get('status') or verify_response.get('data', {}).get('status') != 'success':
        return False, 'Utility payment verification failed.'
    matches, error = _payment_matches_order(order, verify_response)
    if not matches:
        logger.error('utility.payment_mismatch order_id=%s error=%s', order.id, error)
        return False, error

    with db_transaction.atomic():
        locked_transaction = Transaction.objects.select_for_update().get(id=payment_transaction.id)
        locked_transaction.status = Transaction.Status.COMPLETED
        locked_transaction.metadata['paystack_verify_response'] = verify_response
        locked_transaction.metadata['paystack_webhook_data'] = webhook_data
        locked_transaction.save(update_fields=['status', 'metadata', 'updated_at'])
        UtilityOrder.objects.filter(id=order.id).update(
            payment_status=Transaction.Status.COMPLETED,
            paid_at=timezone.now(),
        )
    success, process_error, _ = process_utility_payment(order.id)
    return success, process_error


@api_view(['GET'])
@permission_classes([AllowAny])
def verify_utility_payment(request, order_id):
    orders = _utility_orders_for_request(request)
    if orders is None:
        return Response({
            'status': 'error',
            'message': f'{GUEST_TOKEN_HEADER} header is required.',
        }, status=status.HTTP_401_UNAUTHORIZED)
    order = get_object_or_404(orders.select_related('transaction'), id=order_id)
    if not order.transaction_id:
        return Response({
            'status': 'success',
            'message': 'Payment has not been initiated.',
            'data': UtilityOrderSerializer(order).data,
        })

    if order.transaction.status != Transaction.Status.COMPLETED:
        reference = (order.transaction.metadata or {}).get('paystack_reference')
        if not reference:
            return Response({
                'status': 'success',
                'message': 'Payment is still being prepared.',
                'data': UtilityOrderSerializer(order).data,
            })
        verify_response = PaystackAPI().verify_transaction(reference)
        if not verify_response.get('status'):
            return Response({
                'status': 'error',
                'message': 'Payment could not be verified right now.',
            }, status=status.HTTP_502_BAD_GATEWAY)
        if verify_response.get('data', {}).get('status') != 'success':
            return Response({
                'status': 'success',
                'message': 'Payment has not completed yet.',
                'data': UtilityOrderSerializer(order).data,
            })
        matches, error = _payment_matches_order(order, verify_response)
        if not matches:
            return Response({'status': 'error', 'message': error}, status=status.HTTP_400_BAD_REQUEST)
        with db_transaction.atomic():
            locked_transaction = Transaction.objects.select_for_update().get(id=order.transaction_id)
            locked_transaction.status = Transaction.Status.COMPLETED
            locked_transaction.metadata['paystack_verify_response'] = verify_response
            locked_transaction.save(update_fields=['status', 'metadata', 'updated_at'])
            UtilityOrder.objects.filter(id=order.id).update(
                payment_status=Transaction.Status.COMPLETED,
                paid_at=timezone.now(),
            )

    success, process_error, order = process_utility_payment(order.id)
    order.refresh_from_db()
    response_status = status.HTTP_200_OK
    message = 'Utility payment completed successfully.'
    if not success and order.status == UtilityOrder.Status.PROCESSING:
        message = 'Payment received. Your utility purchase is still being confirmed.'
    elif not success:
        message = process_error or 'The utility purchase needs attention.'
    return Response({
        'status': 'success' if success or order.status == UtilityOrder.Status.PROCESSING else 'error',
        'message': message,
        'data': UtilityOrderSerializer(order).data,
    }, status=response_status)
