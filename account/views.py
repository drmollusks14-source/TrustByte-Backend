from django.shortcuts import render
from hashlib import sha256
from urllib.parse import urlencode, urlsplit

# Create your views here.
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from django.contrib.auth import logout
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from decimal import Decimal
from django.db.models import Sum,Q
from django.shortcuts import get_object_or_404
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from .models import User, AgentProfile, Wallet, Transaction,SiteSettings,Notice,WithdrawalRequest
from .serializers import (
    RegisterSerializer, LoginSerializer, UserSerializer, UserStatusSerializer,
    UserProfileSerializer, AgentProfileSerializer, WalletSerializer,
    TransactionSerializer, TransactionCreateSerializer,NoticeSerializer,
    ChangePasswordSerializer, PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer, UserRoleUpdateSerializer,SiteSettingsSerializer,
    WithdrawalRequestCreateSerializer,WithdrawalRequestSerializer,WithdrawalRequestUpdateSerializer
)
import re
from django.db import transaction as db_transaction
from django.utils import timezone
import logging
from django.conf import settings
from data.models import Order, UtilityOrder
from trustbyte.paystack_utils import PaystackAPI
from django.db.models import Sum, Count, Q
logger = logging.getLogger(__name__)


# ==================== AUTHENTICATION VIEWS ====================


def get_shop_domain(user, request):
    """
    Get the shop domain for a user.
    Returns the full URL for the shop's subdomain.
    """
    protocol = 'https' if request.is_secure() else 'http'

    # Get the main domain from settings
    main_domain = getattr(settings, 'MAIN_DOMAIN', settings.DOMAIN_NAME)
    shop_domain = getattr(settings, 'SHOP_DOMAIN', main_domain)
    
    # Check if user has an agent profile with store_url
    profile = getattr(user, 'agent_profile', None)
    
    if profile and profile.store_url:
        # ✅ User has a shop URL - use their subdomain
        return f"{protocol}://{profile.store_url}.{shop_domain}"
    else:
        # ✅ Fallback to main site
        return f"{protocol}://{main_domain}"



from django.core.cache import cache  # add at top of views.py if not present


def _client_ip(request):
    """Best-effort client IP for throttling."""
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    if xff:
        return xff.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '0.0.0.0')


PASSWORD_RESET_RESPONSE_MESSAGE = (
    'If an active account exists for that email, a password reset link has '
    'been sent.'
)


def _increment_rate_limit(cache_key, timeout):
    """Increment a short-lived cache counter and return its current value."""
    if cache.add(cache_key, 1, timeout=timeout):
        return 1
    try:
        return cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=timeout)
        return 1


def _password_reset_request_is_throttled(request, email):
    """Rate-limit by both requester IP and a non-reversible email digest."""
    window = max(60, int(getattr(settings, 'PASSWORD_RESET_RATE_WINDOW', 900)))
    ip_limit = max(1, int(getattr(settings, 'PASSWORD_RESET_IP_RATE_LIMIT', 10)))
    email_limit = max(1, int(getattr(settings, 'PASSWORD_RESET_EMAIL_RATE_LIMIT', 3)))
    email_digest = sha256(email.encode('utf-8')).hexdigest()

    ip_count = _increment_rate_limit(
        f'password-reset:ip:{_client_ip(request)}',
        window,
    )
    email_count = _increment_rate_limit(
        f'password-reset:email:{email_digest}',
        window,
    )
    return ip_count > ip_limit or email_count > email_limit


def _send_password_reset_email(user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    reset_page = settings.PASSWORD_RESET_FRONTEND_URL
    separator = '&' if '?' in reset_page else '?'
    reset_url = f'{reset_page}{separator}{urlencode({"uid": uid, "token": token})}'
    timeout_seconds = int(getattr(settings, 'PASSWORD_RESET_TIMEOUT', 3600))
    context = {
        'display_name': user.first_name or user.username,
        'reset_url': reset_url,
        'timeout_minutes': max(1, timeout_seconds // 60),
    }
    text_body = render_to_string(
        'account/emails/password_reset_email.txt',
        context,
    )
    html_body = render_to_string(
        'account/emails/password_reset_email.html',
        context,
    )
    message = EmailMultiAlternatives(
        subject=f"Reset your {getattr(settings, 'SITE_NAME', 'TrustByte')} password",
        body=text_body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[user.email],
    )
    message.attach_alternative(html_body, 'text/html')
    message.send(fail_silently=False)


@api_view(['POST'])
@permission_classes([AllowAny])
def register_view(request):
    """Register a new user and initiate payment."""

    logger.info(
        f"[register] incoming request: email={request.data.get('email')!r} "
        f"role={request.data.get('role')!r} username={request.data.get('username')!r}"
    )

    serializer = RegisterSerializer(data=request.data, context={'request': request})
    if not serializer.is_valid():
        logger.warning(f"[register] validation failed: {serializer.errors}")
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        with transaction.atomic():
            user = serializer.save()
            logger.info(f"[register] user created: id={user.id} role={user.role}")

            profile = getattr(user, 'agent_profile', None)
            logger.info(
                f"[register] profile: {profile.id if profile else None} "
                f"fee_paid={getattr(profile, 'registration_fee_paid', None)} "
                f"fee_amount={getattr(profile, 'registration_fee_amount', None)!r}"
            )

            requires_fee = profile and not profile.registration_fee_paid
            authorization_url = None
            callback_url = None
            frontend_url = None
            fee_amount = None

            if requires_fee:
                fee_amount = profile.registration_fee_amount

                # ✅ Guard: fee must be a positive number
                if fee_amount is None or fee_amount <= 0:
                    logger.error(
                        f"[register] INVALID FEE for user {user.id}: "
                        f"registration_fee_amount={fee_amount!r} "
                        f"(profile={profile.id}, role={user.role}). "
                        f"Check SiteSettings / AgentRegistrationFee configuration."
                    )
                    raise ValueError(
                        f"Registration fee is not configured correctly "
                        f"(got {fee_amount!r}). Please contact support."
                    )

                logger.info(f"[register] fee required: {fee_amount} for user {user.id}")

                transaction_data = {
                    'user': user.id,
                    'amount': fee_amount,
                    'transaction_type': Transaction.TransactionType.REGISTRATION_FEE,
                    'source': Transaction.Source.REGISTRATION,
                    'description': f'Registration fee - {user.role}',
                    'metadata': {
                        'user_id': str(user.id),
                        'role': user.role,
                        'profile_id': str(profile.id),
                        'shop_url': profile.store_url,
                    },
                    'status': Transaction.Status.PENDING
                }

                tx_serializer = TransactionCreateSerializer(data=transaction_data)
                if not tx_serializer.is_valid():
                    logger.error(
                        f"[register] transaction serializer invalid: {tx_serializer.errors}"
                    )
                    raise Exception(
                        f"Failed to create transaction: {tx_serializer.errors}"
                    )
                payment_transaction = tx_serializer.save()
                logger.info(
                    f"[register] transaction created: id={payment_transaction.id} "
                    f"amount={payment_transaction.amount}"
                )

                frontend_url = get_shop_domain(user, request)
                callback_url = f"{frontend_url}/registration/complete"
                logger.info(f"[register] callback_url={callback_url}")

                paystack = PaystackAPI()
                payment_reference = (
                    f"REG-{user.id.hex[:8]}-"
                    f"{timezone.now().strftime('%Y%m%d%H%M%S')}"
                )

                logger.info(
                    f"[register] initializing Paystack: "
                    f"email={user.email} amount={float(fee_amount)} ref={payment_reference}"
                )
                paystack_response = paystack.initialize_transaction(
                    email=user.email,
                    amount=float(fee_amount),
                    reference=payment_reference,
                    callback_url=callback_url
                )
                logger.info(
                    f"[register] Paystack response: status="
                    f"{paystack_response.get('status')} message="
                    f"{paystack_response.get('message')}"
                )

                if paystack_response.get('status'):
                    payment_transaction.metadata['paystack_reference'] = payment_reference
                    payment_transaction.metadata['paystack_authorization_url'] = (
                        paystack_response['data']['authorization_url']
                    )
                    payment_transaction.metadata['callback_url'] = callback_url
                    payment_transaction.save(update_fields=['metadata'])
                    authorization_url = paystack_response['data']['authorization_url']
                    logger.info(
                        f"[register] Paystack init OK for user {user.id}; "
                        f"authorization_url set"
                    )
                else:
                    payment_transaction.status = Transaction.Status.FAILED
                    payment_transaction.save(update_fields=['status'])
                    logger.error(
                        f"[register] Paystack init FAILED for user {user.id}: "
                        f"{paystack_response.get('message')}"
                    )

            response_data = {
                'user_id': str(user.id),
                'role': user.role,
                'shop_url': profile.store_url if profile else None,
                'registration': {
                    'requires_fee': requires_fee,
                    'fee_amount': str(fee_amount) if requires_fee else None,
                    'authorization_url': authorization_url,
                    'callback_url': callback_url,
                    'dashboard_url': f"{frontend_url}/dashboard" if frontend_url else None,
                    'is_active': user.is_active,
                    'is_fully_registered': False,
                }
            }

            logger.info(
                f"[register] SUCCESS user={user.id} role={user.role} "
                f"requires_fee={requires_fee} fee={fee_amount}"
            )
            return Response({
                'status': 'success',
                'message': 'Account created.' + (
                    ' Please complete payment to activate.'
                    if requires_fee else ' Registration complete.'
                ),
                'data': response_data
            }, status=status.HTTP_201_CREATED)

    except ValueError as e:
        # Config error (e.g. zero fee) — atomic block already rolled back the user.
        logger.exception(f"[register] CONFIG ERROR: {e}")
        return Response({
            'status': 'error',
            'message': str(e),
            'detail': str(e),
        }, status=status.HTTP_400_BAD_REQUEST)

    except Exception as e:
        logger.exception(f"[register] UNEXPECTED ERROR: {e}")
        return Response({
            'status': 'error',
            'message': 'Registration failed. Please try again.',
            'detail': str(e)
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)



@api_view(['POST'])
@permission_classes([IsAuthenticated])
def become_agent_view(request):
    """
    Upgrade an existing CUSTOMER user to AGENT.

    - Rejects if user is already AGENT, SUB_AGENT, or ADMIN.
    - Requires shop_url (unique).
    - Creates AgentProfile, sets role=AGENT.
    - If admin-configured agent fee is 0: activates immediately, no Paystack.
    - If fee > 0: user stays inactive until Paystack payment + webhook.
    """
    user = request.user
    logger.info(
        f"[become_agent] request from user={user.id} "
        f"role={user.role} email={user.email}"
    )

    # ---- Guard: role ----
    if user.role == User.Role.ADMIN:
        logger.warning(f"[become_agent] DENIED: admin {user.id} tried to upgrade")
        return Response(
            {'status': 'error', 'message': 'Admins cannot become agents.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if user.role in (User.Role.AGENT, User.Role.SUB_AGENT):
        logger.warning(
            f"[become_agent] DENIED: user {user.id} already role={user.role}"
        )
        return Response(
            {'status': 'error', 'message': f'User is already a {user.role}.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if getattr(user, 'agent_profile', None):
        logger.error(
            f"[become_agent] INCONSISTENT STATE: user {user.id} role={user.role} "
            f"but has an agent_profile already"
        )
        return Response(
            {'status': 'error', 'message': 'An agent profile already exists for this user.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # ---- Validate input ----
    shop_url = (request.data.get('shop_url') or '').strip().lower()
    if not shop_url:
        return Response(
            {'status': 'error',
             'message': 'shop_url is required.',
             'errors': {'shop_url': ['Shop URL is required.']}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not re.match(r'^[a-z0-9-]+$', shop_url):
        return Response(
            {'status': 'error',
             'message': 'Invalid shop_url format.',
             'errors': {'shop_url': ['Only lowercase letters, numbers, and hyphens.']}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if AgentProfile.objects.filter(store_url=shop_url).exists():
        return Response(
            {'status': 'error',
             'message': 'This shop URL is already taken.',
             'errors': {'shop_url': ['Shop URL already taken.']}},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Optional profile updates from the request
    new_first_name = (request.data.get('first_name') or '').strip()
    new_last_name = (request.data.get('last_name') or '').strip()
    new_phone = (request.data.get('phone_number') or '').strip()
    shop_name = (request.data.get('shop_name') or '').strip() or f"{user.username}'s Shop"
    shop_description = (request.data.get('shop_description') or '').strip()

    if new_phone and new_phone != user.phone_number:
        if User.objects.filter(phone_number=new_phone).exclude(pk=user.pk).exists():
            return Response(
                {'status': 'error',
                 'message': 'Phone number already in use.',
                 'errors': {'phone_number': ['Phone number already in use.']}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    # ---- Compute fee ----
    from decimal import Decimal as _D

    fee = SiteSettings.get_agent_fee()
    fee = _D(str(fee)) if fee is not None else _D('0.00')
    fee_is_zero = fee <= 0

    logger.info(
        f"[become_agent] user={user.id} fee={fee} fee_is_zero={fee_is_zero}"
    )

    try:
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=user.pk)
            if not user.is_active:
                return Response({'status': 'error', 'message': 'User account is inactive.'}, status=status.HTTP_403_FORBIDDEN)
            # Update user fields
            if new_first_name:
                user.first_name = new_first_name
            if new_last_name:
                user.last_name = new_last_name
            if new_phone:
                user.phone_number = new_phone

            user.role = User.Role.AGENT
            if fee_is_zero:
                user.is_active = True
            else:
                user.is_active = False
            user.save()

            # Create profile
            profile = AgentProfile.objects.create(
                user=user,
                shop_name=shop_name,
                shop_description=shop_description,
                store_url=shop_url,
                parent_agent=None,
                registration_fee_paid=fee_is_zero,
                registration_fee_paid_at=timezone.now() if fee_is_zero else None,
                registration_fee_amount=fee,
            )
            logger.info(
                f"[become_agent] profile created id={profile.id} "
                f"store_url={shop_url} paid={fee_is_zero}"
            )

            # Zero fee → fully done, no payment, no webhook
            if fee_is_zero:
                logger.info(
                    f"[become_agent] ZERO FEE: user {user.id} activated immediately as AGENT"
                )
                return Response({
                    'status': 'success',
                    'message': 'You are now an agent.',
                    'data': {
                        'user_id': str(user.id),
                        'role': user.role,
                        'shop_url': profile.store_url,
                        'registration': {
                            'requires_fee': False,
                            'fee_amount': '0',
                            'authorization_url': None,
                            'callback_url': None,
                            'is_active': True,
                            'is_fully_registered': True,
                        },
                    },
                }, status=status.HTTP_200_OK)

            # Fee > 0 → create transaction, init Paystack, return auth URL
            transaction_data = {
                'user': user.id,
                'amount': fee,
                'transaction_type': Transaction.TransactionType.REGISTRATION_FEE,
                'source': Transaction.Source.REGISTRATION,
                'description': f'Agent upgrade fee - {user.username}',
                'metadata': {
                    'user_id': str(user.id),
                    'role': user.role,
                    'profile_id': str(profile.id),
                    'shop_url': profile.store_url,
                    'upgrade': True,
                },
                'status': Transaction.Status.PENDING,
            }
            tx_serializer = TransactionCreateSerializer(data=transaction_data)
            if not tx_serializer.is_valid():
                logger.error(
                    f"[become_agent] transaction serializer invalid: {tx_serializer.errors}"
                )
                raise ValueError(f"Failed to create transaction: {tx_serializer.errors}")

            payment_transaction = tx_serializer.save()
            logger.info(
                f"[become_agent] transaction created id={payment_transaction.id} "
                f"amount={payment_transaction.amount}"
            )

            frontend_url = get_shop_domain(user, request)
            callback_url = f"{frontend_url}/registration/complete"
            payment_reference = (
                f"REG-{user.id.hex[:8]}-"
                f"{timezone.now().strftime('%Y%m%d%H%M%S')}"
            )

            paystack = PaystackAPI()
            logger.info(
                f"[become_agent] initializing Paystack: email={user.email} "
                f"amount={float(fee)} ref={payment_reference}"
            )
            paystack_response = paystack.initialize_transaction(
                email=user.email,
                amount=float(fee),
                reference=payment_reference,
                callback_url=callback_url,
            )
            logger.info(
                f"[become_agent] Paystack response: status="
                f"{paystack_response.get('status')} message="
                f"{paystack_response.get('message')}"
            )

            if not paystack_response.get('status'):
                payment_transaction.status = Transaction.Status.FAILED
                payment_transaction.save(update_fields=['status'])
                logger.error(
                    f"[become_agent] Paystack init FAILED for user {user.id}: "
                    f"{paystack_response.get('message')}"
                )
                raise ValueError(
                    f"Payment initialization failed: {paystack_response.get('message')}"
                )

            payment_transaction.metadata['paystack_reference'] = payment_reference
            payment_transaction.metadata['paystack_authorization_url'] = (
                paystack_response['data']['authorization_url']
            )
            payment_transaction.metadata['callback_url'] = callback_url
            payment_transaction.save(update_fields=['metadata'])

            return Response({
                'status': 'success',
                'message': 'Account upgraded. Please complete payment to activate.',
                'data': {
                    'user_id': str(user.id),
                    'role': user.role,
                    'shop_url': profile.store_url,
                    'registration': {
                        'requires_fee': True,
                        'fee_amount': str(fee),
                        'authorization_url': paystack_response['data']['authorization_url'],
                        'reference': payment_reference,
                        'transaction_id': str(payment_transaction.id),
                        'callback_url': callback_url,
                        'is_active': False,
                        'is_fully_registered': False,
                    },
                },
            }, status=status.HTTP_200_OK)

    except ValueError as e:
        logger.exception(f"[become_agent] CONFIG ERROR for user {user.id}: {e}")
        return Response(
            {'status': 'error', 'message': str(e), 'detail': str(e)},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as e:
        logger.exception(f"[become_agent] UNEXPECTED ERROR for user {user.id}: {e}")
        return Response(
            {'status': 'error',
             'message': 'Agent upgrade failed. Please try again.',
             'detail': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


# @api_view(['POST'])
# @permission_classes([AllowAny])
# def login_view(request):
#     """
#     Login user with username, email, or phone number.
#     Returns JWT tokens.
#     """
#     serializer = LoginSerializer(data=request.data)
#     if serializer.is_valid():
#         user = serializer.validated_data['user']
        
#         # Generate JWT tokens
#         refresh = RefreshToken.for_user(user)
        
#         return Response({
#             'status': 'success',
#             'message': 'Login successful.',
#             'data': {
#                 'user': UserProfileSerializer(user).data,
#                 'tokens': {
#                     'refresh': str(refresh),
#                     'access': str(refresh.access_token),
#                 }
#             }
#         }, status=status.HTTP_200_OK)
    
#     return Response({
#         'status': 'error',
#         'message': 'Login failed.',
#         'errors': serializer.errors
#     }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([AllowAny])
def login_view(request):
    """
    Login user with username, email, or phone number.
    Returns JWT tokens.
    """
    serializer = LoginSerializer(data=request.data)

    if serializer.is_valid():
        user = serializer.validated_data['user']
        logger.info(f"[login] SUCCESS user={user.id} role={user.role}")

        refresh = RefreshToken.for_user(user)

        return Response({
            'status': 'success',
            'message': 'Login successful.',
            'data': {
                'user': UserProfileSerializer(user).data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                }
            }
        }, status=status.HTTP_200_OK)

    # ---- Diagnostic: dump exactly what DRF produced ----
    errors = serializer.errors
    logger.warning(
        f"[login] FAILED raw_errors={errors!r} "
        f"type={type(errors).__name__}"
    )

    # Detect the special registration-incomplete case.
    # DRF wraps values in lists, so the shape we expect is:
    #   {"code": ["REGISTRATION_INCOMPLETE"],
    #    "message": ["..."],
    #    "data": [{"user_id": "...", "role": "..."}]}
    is_registration_incomplete = (
        isinstance(errors, dict)
        and 'code' in errors
        and (
            errors.get('code') == ['REGISTRATION_INCOMPLETE']
            or errors.get('code') == 'REGISTRATION_INCOMPLETE'
        )
    )

    logger.info(
        f"[login] branch_check: "
        f"is_dict={isinstance(errors, dict)} "
        f"has_code={'code' in errors if isinstance(errors, dict) else False} "
        f"code_value={errors.get('code') if isinstance(errors, dict) else None!r} "
        f"→ registration_incomplete={is_registration_incomplete}"
    )

    if is_registration_incomplete:
        def _first(v):
            if isinstance(v, list) and v:
                return v[0]
            return v

        msg = _first(errors.get('message'))
        inner = _first(errors.get('data'))

        logger.info(
            f"[login] REGISTRATION_INCOMPLETE branch firing: "
            f"inner={inner!r}"
        )

        return Response({
            'status': 'error',
            'code': 'REGISTRATION_INCOMPLETE',
            'message': msg or (
                'Your agent registration is incomplete. '
                'Please complete payment to activate your account.'
            ),
            'data': inner if isinstance(inner, dict) else {},
        }, status=status.HTTP_403_FORBIDDEN)

    # ---- Everything else: generic 400 ----
    logger.info(f"[login] generic 400 branch firing")

    return Response({
        'status': 'error',
        'message': 'Login failed.',
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([AllowAny])
def password_reset_request_view(request):
    """Email a one-time reset link while keeping account existence private."""
    serializer = PasswordResetRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'status': 'error',
            'message': 'Enter a valid email address.',
            'errors': serializer.errors,
        }, status=status.HTTP_400_BAD_REQUEST)

    email = serializer.validated_data['email']
    if _password_reset_request_is_throttled(request, email):
        return Response({
            'status': 'error',
            'message': 'Too many reset requests. Please try again later.',
        }, status=status.HTTP_429_TOO_MANY_REQUESTS)

    user = User.objects.filter(
        email__iexact=email,
        is_active=True,
    ).first()
    if user and user.has_usable_password():
        try:
            _send_password_reset_email(user)
            logger.info(
                '[password_reset_request] reset email sent user_id=%s',
                user.id,
            )
        except Exception:
            # Keep the public response generic so provider failures do not
            # reveal whether an email belongs to an account.
            logger.exception(
                '[password_reset_request] email delivery failed user_id=%s',
                user.id,
            )

    response = Response({
        'status': 'success',
        'message': PASSWORD_RESET_RESPONSE_MESSAGE,
    }, status=status.HTTP_200_OK)
    response['Cache-Control'] = 'no-store'
    return response


@api_view(['POST'])
@permission_classes([AllowAny])
def password_reset_confirm_view(request):
    """Replace a password after validating Django's signed reset token."""
    serializer = PasswordResetConfirmSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors,
        }, status=status.HTTP_400_BAD_REQUEST)

    invalid_response = {
        'status': 'error',
        'message': 'This password reset link is invalid or has expired.',
    }
    try:
        user_id = force_str(
            urlsafe_base64_decode(serializer.validated_data['uid'])
        )
        user = User.objects.get(pk=user_id, is_active=True)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        return Response(invalid_response, status=status.HTTP_400_BAD_REQUEST)

    token = serializer.validated_data['token']
    if not default_token_generator.check_token(user, token):
        return Response(invalid_response, status=status.HTTP_400_BAD_REQUEST)

    try:
        validate_password(
            serializer.validated_data['new_password'],
            user=user,
        )
    except ValidationError as exc:
        return Response({
            'status': 'error',
            'message': 'Choose a stronger password.',
            'errors': {'new_password': list(exc.messages)},
        }, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        if (
            not locked_user.is_active
            or not default_token_generator.check_token(locked_user, token)
        ):
            return Response(
                invalid_response,
                status=status.HTTP_400_BAD_REQUEST,
            )

        locked_user.set_password(serializer.validated_data['new_password'])
        locked_user.save(update_fields=['password', 'updated_at'])

        # Existing refresh tokens should not survive an account-recovery event.
        for outstanding_token in OutstandingToken.objects.filter(user=locked_user):
            BlacklistedToken.objects.get_or_create(token=outstanding_token)

    logger.info(
        '[password_reset_confirm] password reset completed user_id=%s',
        user.id,
    )
    response = Response({
        'status': 'success',
        'message': 'Your password has been reset successfully.',
    }, status=status.HTTP_200_OK)
    response['Cache-Control'] = 'no-store'
    return response


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logout_view(request):
    """
    Logout user by blacklisting the refresh token.
    """
    try:
        refresh_token = request.data.get('refresh')
        if not refresh_token:
            return Response({
                'status': 'error',
                'message': 'Refresh token is required.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        token = RefreshToken(refresh_token)
        token.blacklist()
        
        return Response({
            'status': 'success',
            'message': 'Logged out successfully.'
        }, status=status.HTTP_200_OK)
    except Exception as e:
        logger.error(f"Logout error: {str(e)}")
        return Response({
            'status': 'error',
            'message': 'Invalid or expired token.'
        }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def refresh_token_view(request):
    """
    Refresh access token using refresh token.
    """
    try:
        refresh_token = request.data.get('refresh')
        if not refresh_token:
            return Response({
                'status': 'error',
                'message': 'Refresh token is required.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        refresh = RefreshToken(refresh_token)
        
        return Response({
            'status': 'success',
            'data': {
                'access': str(refresh.access_token),
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        logger.error(f"Token refresh error: {str(e)}")
        return Response({
            'status': 'error',
            'message': 'Invalid or expired refresh token.'
        }, status=status.HTTP_400_BAD_REQUEST)
    












# @api_view(['POST'])
# @permission_classes([IsAuthenticated])  # ✅ User must be active to retry
# def initiate_registration_payment(request):
#     """Retry payment for registration fee."""
    
#     user = request.user
#     profile = getattr(user, 'agent_profile', None)
    
#     if not profile:
#         return Response({
#             'status': 'error',
#             'message': 'User is not an agent or sub-agent.'
#         }, status=status.HTTP_400_BAD_REQUEST)
    
#     if profile.registration_fee_paid:
#         return Response({
#             'status': 'error',
#             'message': 'Registration fee already paid.'
#         }, status=status.HTTP_400_BAD_REQUEST)
    
#     fee_amount = profile.registration_fee_amount or SiteSettings.get_agent_fee()
    
#     # Check for existing pending transaction
#     pending_tx = Transaction.objects.filter(
#         user=user,
#         transaction_type=Transaction.TransactionType.REGISTRATION_FEE,
#         status=Transaction.Status.PENDING
#     ).first()
    
#     if pending_tx:
#         # Reuse pending transaction or create new reference
#         payment_reference = f"REG-{user.id.hex[:8]}-{timezone.now().strftime('%Y%m%d%H%M%S')}"
#         pending_tx.metadata['retry_reference'] = payment_reference
#         pending_tx.save(update_fields=['metadata'])
#         transaction_obj = pending_tx
#     else:
#         # Create new transaction
#         transaction_data = {
#             'user': user.id,
#             'amount': fee_amount,
#             'transaction_type': Transaction.TransactionType.REGISTRATION_FEE,
#             'source': Transaction.Source.REGISTRATION,
#             'description': f'Registration fee - {user.role} (retry)',
#             'metadata': {
#                 'user_id': str(user.id),
#                 'role': user.role,
#                 'profile_id': str(profile.id),
#                 'is_retry': True,
#             },
#             'status': Transaction.Status.PENDING
#         }
        
#         tx_serializer = TransactionCreateSerializer(data=transaction_data)
#         if not tx_serializer.is_valid():
#             return Response({
#                 'status': 'error',
#                 'message': 'Failed to create transaction.',
#                 'errors': tx_serializer.errors
#             }, status=status.HTTP_400_BAD_REQUEST)
        
#         transaction_obj = tx_serializer.save()
#         payment_reference = f"REG-{user.id.hex[:8]}-{timezone.now().strftime('%Y%m%d%H%M%S')}"
    
#     # Initiate Paystack
#     paystack = PaystackAPI()
#     frontend_url = get_shop_domain(user, request)
#     callback_url = f"{frontend_url}/registration/complete"
    
#     paystack_response = paystack.initialize_transaction(
#         email=user.email,
#         amount=float(fee_amount),
#         reference=payment_reference,
#         callback_url=callback_url
#     )
    
#     if paystack_response.get('status'):
#         transaction_obj.metadata['paystack_reference'] = payment_reference
#         transaction_obj.metadata['paystack_authorization_url'] = paystack_response['data']['authorization_url']
#         transaction_obj.metadata['callback_url'] = callback_url
#         transaction_obj.save(update_fields=['metadata'])
        
#         return Response({
#             'status': 'success',
#             'message': 'Payment initiated successfully.',
#             'data': {
#                 'authorization_url': paystack_response['data']['authorization_url'],
#                 'reference': payment_reference,
#                 'transaction_id': str(transaction_obj.id),
#                 'amount': str(fee_amount),
#                 'callback_url': callback_url,
#             }
#         }, status=status.HTTP_200_OK)
#     else:
#         transaction_obj.status = Transaction.Status.FAILED
#         transaction_obj.save(update_fields=['status'])
        
#         return Response({
#             'status': 'error',
#             'message': 'Payment initialization failed.',
#             'detail': paystack_response.get('message')
#         }, status=status.HTTP_400_BAD_REQUEST)




@api_view(['POST'])
@permission_classes([AllowAny])
def initiate_registration_payment(request):
    """
    Initiate (or retry) registration fee payment.

    Access:
    - If the caller is authenticated (Bearer token), that user is used.
    - Otherwise, request body must contain {"user_id": "<uuid>"}.
      This is the "activate" page path — the user hasn't logged in yet
      because their account is still unpaid/inactive.
    """
    # ---- Resolve the user ----
    if request.user and request.user.is_authenticated:
        user = request.user
        logger.info(
            f"[retry_payment] authenticated request from user={user.id} "
            f"role={user.role}"
        )
    else:
        user_id = request.data.get('user_id')
        if not user_id:
            logger.warning(
                "[retry_payment] unauthenticated request missing user_id"
            )
            return Response({
                'status': 'error',
                'message': 'user_id is required.'
            }, status=status.HTTP_400_BAD_REQUEST)

        try:
            user = User.objects.get(id=user_id)
        except (User.DoesNotExist, ValidationError):
            logger.warning(
                f"[retry_payment] user_id={user_id!r} not found or invalid"
            )
            return Response({
                'status': 'error',
                'message': 'User not found.'
            }, status=status.HTTP_404_NOT_FOUND)

        # ---- IP throttle (only for unauthenticated calls) ----
        ip = _client_ip(request)
        cache_key = f"payinit:{ip}"
        count = cache.get(cache_key, 0)
        if count >= 10:
            logger.warning(
                f"[retry_payment] THROTTLED ip={ip} count={count} "
                f"attempted user_id={user_id}"
            )
            return Response({
                'status': 'error',
                'message': 'Too many payment initiations. Please try again in a minute.'
            }, status=status.HTTP_429_TOO_MANY_REQUESTS)
        cache.set(cache_key, count + 1, 60)

        logger.info(
            f"[retry_payment] unauthenticated request for user={user.id} "
            f"role={user.role} ip={ip}"
        )

    if user.is_suspended:
        return Response({'status': 'error', 'message': 'User account is inactive.'}, status=status.HTTP_403_FORBIDDEN)

    # ---- Role / profile checks ----
    if user.role not in (User.Role.AGENT, User.Role.SUB_AGENT):
        logger.warning(
            f"[retry_payment] user {user.id} role={user.role} not allowed"
        )
        return Response({
            'status': 'error',
            'message': 'User is not an agent or sub-agent.'
        }, status=status.HTTP_400_BAD_REQUEST)

    profile = getattr(user, 'agent_profile', None)
    if not profile:
        logger.warning(f"[retry_payment] user {user.id} has no agent_profile")
        return Response({
            'status': 'error',
            'message': 'User is not an agent or sub-agent.'
        }, status=status.HTTP_400_BAD_REQUEST)

    if profile.registration_fee_paid:
        logger.info(f"[retry_payment] user {user.id} already paid — no-op")
        return Response({
            'status': 'error',
            'message': 'Registration fee already paid.'
        }, status=status.HTTP_400_BAD_REQUEST)

    # ---- Resolve fee ----
    fee_amount = profile.registration_fee_amount
    if fee_amount is None:
        if user.role == User.Role.AGENT:
            fee_amount = SiteSettings.get_agent_fee()
        else:
            fee_amount = SiteSettings.get_sub_agent_fee()

    logger.info(
        f"[retry_payment] user={user.id} role={user.role} "
        f"fee_amount={fee_amount!r}"
    )

    # ---- Zero-fee: activate immediately, no Paystack ----
    if fee_amount is None or fee_amount <= 0:
        logger.warning(
            f"[retry_payment] ZERO/INVALID fee for user {user.id} "
            f"(got {fee_amount!r}); activating immediately"
        )
        with db_transaction.atomic():
            profile.registration_fee_paid = True
            profile.registration_fee_paid_at = timezone.now()
            profile.registration_fee_amount = fee_amount or 0
            profile.save(update_fields=[
                'registration_fee_paid',
                'registration_fee_paid_at',
                'registration_fee_amount',
            ])
            # Activate the user — this is the whole point of zero-fee:
            # they become active without any payment.
            activated = User.objects.filter(pk=user.pk, is_suspended=False).update(is_active=True)
        return Response({
            'status': 'success',
            'message': 'Registration fee is zero — account activated.' if activated else 'Registration fee is zero. Account remains inactive.',
            'data': {
                'authorization_url': None,
                'reference': None,
                'transaction_id': None,
                'amount': '0',
                'callback_url': None,
                'already_paid': True,
                'zero_fee': True,
            },
        }, status=status.HTTP_200_OK)

    # ---- Find existing pending transaction ----
    pending_tx = Transaction.objects.filter(
        user=user,
        transaction_type=Transaction.TransactionType.REGISTRATION_FEE,
        status=Transaction.Status.PENDING,
    ).first()

    # ---- Double-payment guard: verify existing reference on Paystack ----
    if pending_tx:
        old_ref = (pending_tx.metadata or {}).get('paystack_reference')
        if old_ref:
            logger.info(
                f"[retry_payment] user {user.id} has pending tx "
                f"{pending_tx.id} with old_ref={old_ref}; verifying"
            )
            try:
                verify = PaystackAPI().verify_transaction(old_ref)
            except Exception as e:
                logger.exception(
                    f"[retry_payment] verify of {old_ref} failed for user "
                    f"{user.id}: {e}"
                )
                verify = {}

            if (
                verify.get('status')
                and verify.get('data', {}).get('status') == 'success'
            ):
                logger.info(
                    f"[retry_payment] user {user.id} ALREADY PAID with old ref "
                    f"{old_ref}; returning existing state (no new charge)"
                )
                return Response({
                    'status': 'success',
                    'message': 'Payment already completed. Please check your account.',
                    'data': {
                        'authorization_url': None,
                        'reference': old_ref,
                        'transaction_id': str(pending_tx.id),
                        'amount': str(pending_tx.amount),
                        'callback_url': None,
                        'already_paid': True,
                        'zero_fee': False,
                    },
                }, status=status.HTTP_200_OK)

    # ---- Prepare the transaction row ----
    payment_reference = (
        f"REG-{user.id.hex[:8]}-"
        f"{timezone.now().strftime('%Y%m%d%H%M%S')}"
    )

    if pending_tx:
        # Reuse existing pending transaction; preserve old reference in
        # metadata for audit, then rotate the active reference.
        metadata = dict(pending_tx.metadata or {})
        old_ref = metadata.pop('paystack_reference', None)
        if old_ref:
            history = metadata.get('previous_references', [])
            history.append({
                'reference': old_ref,
                'superseded_at': timezone.now().isoformat(),
            })
            metadata['previous_references'] = history
        metadata['paystack_reference'] = payment_reference
        metadata['retry_at'] = timezone.now().isoformat()
        metadata['is_retry'] = True
        pending_tx.metadata = metadata
        pending_tx.save(update_fields=['metadata'])
        transaction_obj = pending_tx
        logger.info(
            f"[retry_payment] reusing pending tx {transaction_obj.id} for user "
            f"{user.id}, new ref={payment_reference}"
        )
    else:
        transaction_data = {
            'user': user.id,
            'amount': fee_amount,
            'transaction_type': Transaction.TransactionType.REGISTRATION_FEE,
            'source': Transaction.Source.REGISTRATION,
            'description': f'Registration fee - {user.role} (retry)',
            'metadata': {
                'user_id': str(user.id),
                'role': user.role,
                'profile_id': str(profile.id),
                'is_retry': True,
                'paystack_reference': payment_reference,
            },
            'status': Transaction.Status.PENDING,
        }
        tx_serializer = TransactionCreateSerializer(data=transaction_data)
        if not tx_serializer.is_valid():
            logger.error(
                f"[retry_payment] transaction serializer invalid for user "
                f"{user.id}: {tx_serializer.errors}"
            )
            return Response({
                'status': 'error',
                'message': 'Failed to create transaction.',
                'errors': tx_serializer.errors,
            }, status=status.HTTP_400_BAD_REQUEST)
        transaction_obj = tx_serializer.save()
        logger.info(
            f"[retry_payment] created new tx {transaction_obj.id} for user "
            f"{user.id}, ref={payment_reference}"
        )

    # ---- Initiate Paystack ----
    paystack = PaystackAPI()
    frontend_url = get_shop_domain(user, request)
    callback_url = f"{frontend_url}/registration/complete"

    logger.info(
        f"[retry_payment] initializing Paystack: user={user.id} "
        f"email={user.email} amount={float(fee_amount)} ref={payment_reference} "
        f"callback={callback_url}"
    )
    paystack_response = paystack.initialize_transaction(
        email=user.email,
        amount=float(fee_amount),
        reference=payment_reference,
        callback_url=callback_url,
    )
    logger.info(
        f"[retry_payment] Paystack response: status="
        f"{paystack_response.get('status')} message="
        f"{paystack_response.get('message')}"
    )

    if paystack_response.get('status'):
        transaction_obj.metadata['paystack_reference'] = payment_reference
        transaction_obj.metadata['paystack_authorization_url'] = (
            paystack_response['data']['authorization_url']
        )
        transaction_obj.metadata['callback_url'] = callback_url
        transaction_obj.save(update_fields=['metadata'])
        logger.info(
            f"[retry_payment] OK user={user.id} tx={transaction_obj.id} "
            f"ref={payment_reference}"
        )
        return Response({
            'status': 'success',
            'message': 'Payment initiated successfully.',
            'data': {
                'authorization_url': paystack_response['data']['authorization_url'],
                'reference': payment_reference,
                'transaction_id': str(transaction_obj.id),
                'amount': str(fee_amount),
                'callback_url': callback_url,
                'already_paid': False,
                'zero_fee': False,
            },
        }, status=status.HTTP_200_OK)

    # ---- Paystack init failed ----
    transaction_obj.status = Transaction.Status.FAILED
    transaction_obj.save(update_fields=['status'])
    logger.error(
        f"[retry_payment] Paystack init FAILED for user {user.id}: "
        f"{paystack_response.get('message')}"
    )
    return Response({
        'status': 'error',
        'message': 'Payment initialization failed.',
        'detail': paystack_response.get('message'),
    }, status=status.HTTP_400_BAD_REQUEST)



@api_view(['GET'])
@permission_classes([AllowAny])
def registration_status(request):
    """Check registration status and return tokens if complete."""
    
    user_id = request.query_params.get('user_id')
    
    if not user_id:
        return Response({
            'status': 'error',
            'message': 'user_id is required'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return Response({
            'status': 'error',
            'message': 'User not found'
        }, status=status.HTTP_404_NOT_FOUND)
    
    profile = getattr(user, 'agent_profile', None)
    
    # Check if registration is complete
    if profile and profile.registration_fee_paid and user.is_active:
        # ✅ Generate tokens NOW (user is active)
        refresh = RefreshToken.for_user(user)
        
        return Response({
            'status': 'success',
            'is_complete': True,
            'data': {
                'user': UserSerializer(user).data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                },
                'shop_url': profile.store_url,
                'dashboard_url': (
                    f"https://{profile.store_url}."
                    f"{getattr(settings, 'SHOP_DOMAIN', settings.DOMAIN_NAME)}/dashboard"
                    if profile.store_url else None
                ),
            }
        })
    else:
        return Response({
            'status': 'success',
            'is_complete': False,
            'message': 'Registration pending. Please complete payment.'
        })



@api_view(['GET', 'PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def manage_sub_agent_registration_fee(request):
    """
    Agent can set or update the registration fee for their sub-agents.
    """
    user = request.user
    
    # Only agents can manage this
    if user.role != User.Role.AGENT:
        return Response({
            'status': 'error',
            'message': 'Only agents can manage sub-agent registration fees.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    # Get current settings
    from account.models import AgentRegistrationFee, SiteSettings
    
    # ✅ GET: Get current fee
    if request.method == 'GET':
        agent_fee = AgentRegistrationFee.objects.filter(agent=user).first()
        
        return Response({
            'status': 'success',
            'data': {
                'current_fee': str(agent_fee.fee) if agent_fee else None,
                'base_fee': str(SiteSettings.get_sub_agent_fee()),
                'is_custom': agent_fee is not None,
                'profit': str(agent_fee.fee - SiteSettings.get_sub_agent_fee()) if agent_fee else "0.00",
            }
        }, status=status.HTTP_200_OK)
    
    # ✅ PUT/PATCH: Update or create fee
    elif request.method in ['PUT', 'PATCH']:
        fee = request.data.get('fee')
        
        if not fee:
            return Response({
                'status': 'error',
                'message': 'Fee is required.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        base_fee = SiteSettings.get_sub_agent_fee()
        
        # ✅ Validate: Fee cannot be less than base fee
        if Decimal(fee) < Decimal(base_fee):
            return Response({
                'status': 'error',
                'message': f'Fee cannot be less than the base fee (${base_fee}).'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        # ✅ Create or update
        agent_fee, created = AgentRegistrationFee.objects.update_or_create(
            agent=user,
            defaults={'fee': Decimal(fee)}
        )
        
        return Response({
            'status': 'success',
            'message': f'Registration fee {"created" if created else "updated"} successfully.',
            'data': {
                'fee': str(agent_fee.fee),
                'base_fee': str(base_fee),
                'profit': str(agent_fee.fee - base_fee),
                'is_custom': True,
            }
        }, status=status.HTTP_200_OK)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def reset_sub_agent_registration_fee(request):
    """
    Agent can reset the registration fee to base (remove custom fee).
    """
    user = request.user
    
    if user.role != User.Role.AGENT:
        return Response({
            'status': 'error',
            'message': 'Only agents can manage sub-agent registration fees.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    from account.models import AgentRegistrationFee
    
    deleted = AgentRegistrationFee.objects.filter(agent=user).delete()
    
    return Response({
        'status': 'success',
        'message': 'Custom fee removed. Sub-agents will now use the base fee.',
        'data': {
            'base_fee': str(SiteSettings.get_sub_agent_fee()),
        }
    }, status=status.HTTP_200_OK)












@api_view(['GET', 'PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def manage_registration_fees(request):
    """
    List and update private site settings.
    - GET: Get current settings
    - PUT/PATCH: Update settings (admin only)
    """
    
    # ============================================================
    # GET: Retrieve current fees
    # ============================================================
    if request.method == 'GET':
        cache_key = SiteSettings.CACHE_KEY
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            return Response({
                'status': 'success',
                'data': cached_data,
            }, status=status.HTTP_200_OK)

        settings_obj = SiteSettings.get_settings()
        serializer = SiteSettingsSerializer(settings_obj, context={'request': request})
        serialized_data = dict(serializer.data)
        cache.set(
            cache_key,
            serialized_data,
            getattr(settings, 'SITE_SETTINGS_CACHE_TTL', 300),
        )
        return Response({
            'status': 'success',
            'data': serialized_data
        }, status=status.HTTP_200_OK)
    
    # ============================================================
    # PUT/PATCH: Update fees (admin only)
    # ============================================================
    elif request.method in ['PUT', 'PATCH']:
        # Admin only
        if request.user.role != User.Role.ADMIN:
            return Response({
                'status': 'error',
                'message': 'Only admins can update site settings.'
            }, status=status.HTTP_403_FORBIDDEN)
        
        settings_obj = SiteSettings.get_settings()
        serializer = SiteSettingsSerializer(
            settings_obj,
            data=request.data,
            partial=request.method == 'PATCH',
            context={'request': request}
        )
        
        if serializer.is_valid():
            serializer.save()
            serialized_data = dict(serializer.data)
            cache.set(
                SiteSettings.CACHE_KEY,
                serialized_data,
                getattr(settings, 'SITE_SETTINGS_CACHE_TTL', 300),
            )
            return Response({
                'status': 'success',
                'message': 'Site settings updated successfully.',
                'data': serialized_data
            }, status=status.HTTP_200_OK)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_public_site_settings(request):
    """Return the small, safe subset of site settings used publicly."""
    cached_data = cache.get(SiteSettings.PUBLIC_CACHE_KEY)
    if cached_data is None:
        settings_obj = SiteSettings.get_settings()
        cached_data = {
            'whatsapp_url': settings_obj.whatsapp_url,
            'ussd_code': settings_obj.ussd_code,
            'ussd_access_code': settings_obj.ussd_access_code,
        }
        cache.set(
            SiteSettings.PUBLIC_CACHE_KEY,
            cached_data,
            getattr(settings, 'SITE_SETTINGS_CACHE_TTL', 300),
        )

    origin = request.headers.get('Origin')
    try:
        origin_host = urlsplit(origin).hostname if origin else None
    except ValueError:
        origin_host = None
    main_domain = getattr(settings, 'MAIN_DOMAIN', settings.DOMAIN_NAME)
    shop_domain = getattr(settings, 'SHOP_DOMAIN', main_domain)
    main_hosts = {
        main_domain,
        f'www.{main_domain}',
        'localhost',
        '127.0.0.1',
        '::1',
        'lvh.me',
        'www.lvh.me',
    }
    request_host = request.get_host().partition(':')[0].lower()
    storefront = (
        getattr(request, 'context_subdomain', None)
        or request.headers.get('X-Subdomain', '').strip()
        or (
            request_host not in main_hosts
            and request_host.endswith((f'.{shop_domain}', '.lvh.me'))
        )
    )
    public_data = cached_data if not storefront and (not origin or origin_host in main_hosts) else {
        'whatsapp_url': cached_data['whatsapp_url'],
    }
    response = Response({
        'status': 'success',
        'data': public_data,
    }, status=status.HTTP_200_OK)
    patch_vary_headers(response, ('X-Subdomain', 'Origin'))
    patch_cache_control(response, private=True, no_cache=True)
    return response






# ==================== USER VIEWS ====================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_current_user_view(request):
    """
    Get current authenticated user's profile.
    """
    user = request.user
    serializer = UserProfileSerializer(user)
    return Response({
        'status': 'success',
        'data': serializer.data
    }, status=status.HTTP_200_OK)


# @api_view(['GET'])
# @permission_classes([IsAuthenticated])
# def get_users_view(request):
#     """
#     Get all users (filtered by role if provided).
#     Query params: ?role=AGENT&is_active=true
#     """
#     users = User.objects.all()
    
#     # Filter by role
#     role = request.query_params.get('role')
#     if role:
#         users = users.filter(role=role)
    
#     # Filter by active status
#     is_active = request.query_params.get('is_active')
#     if is_active is not None:
#         users = users.filter(is_active=is_active.lower() == 'true')
    
#     # Order by date joined
#     users = users.order_by('-date_joined')
    
#     serializer = UserSerializer(users, many=True)
#     return Response({
#         'status': 'success',
#         'count': users.count(),
#         'data': serializer.data
#     }, status=status.HTTP_200_OK)


def _order_counts_for_page(user_ids):
    """Return per-user order totals using one aggregate query per order source."""
    counts = {
        'customer': {},
        'agent': {},
        'sub_agent': {},
    }
    if not user_ids:
        return counts

    user_id_set = set(user_ids)
    attribution_fields = (
        ('customer', 'customer_id'),
        ('agent', 'agent_id'),
        ('sub_agent', 'sub_agent_id'),
    )

    for model in (Order, UtilityOrder):
        rows = (
            model.objects
            .filter(
                Q(customer_id__in=user_id_set)
                | Q(agent_id__in=user_id_set)
                | Q(sub_agent_id__in=user_id_set)
            )
            .values('customer_id', 'agent_id', 'sub_agent_id')
            .annotate(total=Count('id'))
            .order_by()
        )
        for row in rows:
            total = row['total']
            for bucket, field in attribution_fields:
                user_id = row[field]
                if user_id in user_id_set:
                    counts[bucket][user_id] = counts[bucket].get(user_id, 0) + total

    return counts


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_users_view(request):
    """
    Get all users (filtered by role if provided).
    Query params: ?role=AGENT&is_active=true&search=jane&page=1&page_size=10
    """
    if request.user.role != User.Role.ADMIN:
        return Response({'status': 'error', 'message': 'Only admins can list users.'}, status=status.HTTP_403_FORBIDDEN)

    users = User.objects.only(
        'id',
        'username',
        'email',
        'phone_number',
        'first_name',
        'last_name',
        'role',
        'is_active',
        'date_joined',
    )
    
    # Filter by role
    role = request.query_params.get('role')
    if role in User.Role.values:
        users = users.filter(role=role)
    
    # Filter by active status
    is_active = request.query_params.get('is_active')
    if is_active and is_active.lower() in {'true', 'false'}:
        users = users.filter(is_active=is_active.lower() == 'true')
    
    # Apply every free-text token to the complete queryset. This preserves
    # searches such as "Jane Doe" while allowing matches across name, email,
    # username, and phone number before pagination is applied.
    search = (request.query_params.get('search') or '').strip()
    if search:
        for term in search.split()[:8]:
            users = users.filter(
                Q(username__icontains=term) |
                Q(email__icontains=term) |
                Q(phone_number__icontains=term) |
                Q(first_name__icontains=term) |
                Q(last_name__icontains=term)
            )
    
    # ============================================================
    # GET TOTAL COUNT (Before pagination)
    # ============================================================
    total_count = users.count()
    
    # ============================================================
    # APPLY PAGINATION
    # ============================================================
    page_size = request.query_params.get('page_size', 10)
    page = request.query_params.get('page', 1)
    
    try:
        page_size = int(page_size)
        page = int(page)
        if page_size < 1:
            page_size = 10
        page_size = min(page_size, 100)
        if page < 1:
            page = 1
    except ValueError:
        page_size = 10
        page = 1
    
    # Apply ordering before pagination
    requested_ordering = request.query_params.get('ordering', '-date_joined')
    allowed_ordering = {
        'username',
        'email',
        'first_name',
        'last_name',
        'role',
        'is_active',
        'date_joined',
    }
    ordering_field = requested_ordering.lstrip('-')
    ordering = (
        requested_ordering
        if ordering_field in allowed_ordering
        else '-date_joined'
    )
    users = users.order_by(ordering, 'id')
    
    # Calculate offset
    offset = (page - 1) * page_size
    paginated_users = users[offset:offset + page_size]
    
    # ============================================================
    # SERIALIZE AND RETURN
    # ============================================================
    page_users = list(paginated_users)
    serialized_users = UserSerializer(page_users, many=True).data
    order_counts = _order_counts_for_page([user.id for user in page_users])
    for user, user_data in zip(page_users, serialized_users):
        if user.role == User.Role.AGENT:
            bucket = 'agent'
        elif user.role == User.Role.SUB_AGENT:
            bucket = 'sub_agent'
        else:
            bucket = 'customer'
        user_data['order_count'] = order_counts[bucket].get(user.id, 0)
    
    total_pages = (total_count + page_size - 1) // page_size if page_size > 0 else 1
    
    # ✅ Role breakdown (for admin dashboard)
    role_breakdown = None
    if request.user.role == 'ADMIN':
        role_breakdown = {role_choice: 0 for role_choice, _ in User.Role.choices}
        role_breakdown.update({
            row['role']: row['total']
            for row in User.objects.values('role').annotate(total=Count('id'))
        })
    
    return Response({
        'status': 'success',
        'count': total_count,
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'data': serialized_users,
        'role_breakdown': role_breakdown,
    }, status=status.HTTP_200_OK)



@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_user_detail_view(request, user_id):
    """
    Get user details by ID.
    """
    user = get_object_or_404(User, id=user_id)
    serializer = UserProfileSerializer(user)
    return Response({
        'status': 'success',
        'data': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
@db_transaction.atomic
def update_user_view(request, user_id):
    """
    Update user details.
    Only admin can update other users. Users can update themselves.
    """
    user = get_object_or_404(User.objects.select_for_update(), id=user_id)
    
    # Check permissions
    if request.user.id != user.id and request.user.role != User.Role.ADMIN:
        return Response({
            'status': 'error',
            'message': 'You do not have permission to update this user.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    if request.user.role != User.Role.ADMIN and 'role' in request.data:
        return Response({'status': 'error', 'message': 'Only admins can change user roles.'}, status=status.HTTP_403_FORBIDDEN)

    serializer = UserSerializer(user, data=request.data, partial=request.method == 'PATCH')
    if serializer.is_valid():
        serializer.save()
        return Response({
            'status': 'success',
            'message': 'User updated successfully.',
            'data': serializer.data
        }, status=status.HTTP_200_OK)
    
    return Response({
        'status': 'error',
        'message': 'Validation failed.',
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
@db_transaction.atomic
def update_user_status_view(request, user_id):
    if request.user.role != User.Role.ADMIN:
        return Response({'status': 'error', 'message': 'Only admins can change account status.'}, status=status.HTTP_403_FORBIDDEN)

    serializer = UserStatusSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    reactivate = serializer.validated_data['is_active']
    user = get_object_or_404(User.objects.select_for_update(), id=user_id)
    if not reactivate and user.pk == request.user.pk:
        return Response({'status': 'error', 'message': 'You cannot deactivate your own account.'}, status=status.HTTP_400_BAD_REQUEST)
    if user.is_superuser and not request.user.is_superuser:
        return Response({'status': 'error', 'message': 'Only a superuser can change this account status.'}, status=status.HTTP_403_FORBIDDEN)

    profile = getattr(user, 'agent_profile', None)
    pending_registration = reactivate and user.role in (User.Role.AGENT, User.Role.SUB_AGENT) and (
        profile and not profile.registration_fee_paid
    )
    user.is_suspended = not reactivate
    user.is_active = reactivate and not pending_registration
    user.save(update_fields=['is_suspended', 'is_active', 'updated_at'])

    storefront_keys = {f'subdomain_context_{user.username.lower()}'}
    if profile and profile.store_url:
        storefront_keys.add(f'subdomain_context_{profile.store_url.lower()}')
    db_transaction.on_commit(lambda: cache.delete_many(storefront_keys))

    if pending_registration:
        message = 'Registration restored. The account still needs to complete its registration payment.'
    else:
        message = 'User reactivated.' if reactivate else 'User deactivated.'
    return Response({'status': 'success', 'message': message, 'data': UserSerializer(user).data})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def change_password_view(request):
    """
    Change user password.
    """
    serializer = ChangePasswordSerializer(data=request.data)
    if serializer.is_valid():
        user = request.user
        
        # Check old password
        if not user.check_password(serializer.validated_data['old_password']):
            return Response({
                'status': 'error',
                'message': 'Current password is incorrect.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        # Set new password
        user.set_password(serializer.validated_data['new_password'])
        user.save()
        
        return Response({
            'status': 'success',
            'message': 'Password changed successfully.'
        }, status=status.HTTP_200_OK)
    
    return Response({
        'status': 'error',
        'message': 'Validation failed.',
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def update_user_role_view(request, user_id):
    """
    Update user role. Admin only.
    """
    if request.user.role != User.Role.ADMIN:
        return Response({
            'status': 'error',
            'message': 'Only admins can update user roles.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    user = get_object_or_404(User, id=user_id)
    serializer = UserRoleUpdateSerializer(data=request.data)
    
    if serializer.is_valid():
        old_role = user.role
        new_role = serializer.validated_data['role']
        
        with transaction.atomic():
            user.role = new_role
            user.save()
            
            # Handle agent profile creation/deletion based on role
            if new_role in [User.Role.AGENT, User.Role.SUB_AGENT]:
                if not hasattr(user, 'agent_profile'):
                    AgentProfile.objects.create(
                        user=user,
                        shop_name=f"{user.username}'s Shop"
                    )
            else:
                if hasattr(user, 'agent_profile'):
                    user.agent_profile.delete()
        
        return Response({
            'status': 'success',
            'message': f"User role changed from {old_role} to {new_role}.",
            'data': UserSerializer(user).data
        }, status=status.HTTP_200_OK)
    
    return Response({
        'status': 'error',
        'message': 'Validation failed.',
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)


# ==================== AGENT PROFILE VIEWS ====================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_agent_profiles_view(request):
    """
    Get all agent profiles.
    Query params: ?is_active=true
    """
    profiles = AgentProfile.objects.select_related('user', 'parent_agent').all()
    
    # Filter by active status
    is_active = request.query_params.get('is_active')
    if is_active is not None:
        profiles = profiles.filter(is_active=is_active.lower() == 'true')
    
    # Filter by parent agent (for sub-agents)
    parent_agent = request.query_params.get('parent_agent')
    if parent_agent:
        profiles = profiles.filter(parent_agent__user_id=parent_agent)
    
    # Filter by type (agent or sub-agent)
    role = request.query_params.get('role')
    if role == 'AGENT':
        profiles = profiles.filter(user__role=User.Role.AGENT)
    elif role == 'SUB_AGENT':
        profiles = profiles.filter(user__role=User.Role.SUB_AGENT)
    
    profiles = profiles.order_by('-created_at')
    
    serializer = AgentProfileSerializer(profiles, many=True)
    return Response({
        'status': 'success',
        'count': profiles.count(),
        'data': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_agent_profile_detail_view(request, profile_id):
    """
    Get agent profile by ID.
    """
    profile = get_object_or_404(AgentProfile, id=profile_id)
    serializer = AgentProfileSerializer(profile)
    return Response({
        'status': 'success',
        'data': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def update_agent_profile_view(request, profile_id):
    """
    Update agent profile.
    Only the agent/sub-agent or admin can update.
    """
    profile = get_object_or_404(AgentProfile, id=profile_id)
    
    # Check permissions
    if request.user.id != profile.user.id and request.user.role != User.Role.ADMIN:
        return Response({
            'status': 'error',
            'message': 'You do not have permission to update this profile.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    serializer = AgentProfileSerializer(
        profile, 
        data=request.data, 
        partial=request.method == 'PATCH'
    )
    if serializer.is_valid():
        serializer.save()
        return Response({
            'status': 'success',
            'message': 'Profile updated successfully.',
            'data': serializer.data
        }, status=status.HTTP_200_OK)
    
    return Response({
        'status': 'error',
        'message': 'Validation failed.',
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)



@api_view(['GET'])
@permission_classes([AllowAny])
def get_agent_sub_agents_view(request, agent_id):
    """
    Get all sub-agents under a specific agent.
    """
    # Check if user has permission
    if request.user.role != 'ADMIN' and request.user.id != agent_id:
        return Response({
            'status': 'error',
            'message': 'You do not have permission to view this agent\'s sub-agents.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    # Get the agent
    agent = get_object_or_404(User, id=agent_id, role=User.Role.AGENT)
    
    # Get agent profile
    try:
        agent_profile = AgentProfile.objects.get(user=agent)
    except AgentProfile.DoesNotExist:
        return Response({
            'status': 'error',
            'message': 'Agent profile not found.'
        }, status=status.HTTP_404_NOT_FOUND)
    
    # Get all sub-agents
    sub_agents = AgentProfile.objects.filter(
        parent_agent=agent_profile,
        is_active=True
    ).select_related('user')
    
    # Filter by active status
    is_active = request.query_params.get('is_active')
    if is_active is not None:
        sub_agents = sub_agents.filter(is_active=is_active.lower() == 'true')
    
    # Search by username, email, or shop_name
    search = request.query_params.get('search')
    if search:
        sub_agents = sub_agents.filter(
            Q(user__username__icontains=search) |
            Q(user__email__icontains=search) |
            Q(shop_name__icontains=search)
        )
    
    sub_agents = sub_agents.order_by('-created_at')
    
    # Build response
    data = []
    for profile in sub_agents:
        data.append({
            'id': profile.id,
            'user_id': profile.user.id,
            'username': profile.user.username,
            'email': profile.user.email,
            'phone_number': profile.user.phone_number,
            'first_name': profile.user.first_name,
            'last_name': profile.user.last_name,
            'role': profile.user.role,
            'shop_name': profile.shop_name,
            'store_url': profile.store_url,
            'is_active': profile.is_active,
            'created_at': profile.created_at,
            'joined_days': (timezone.now() - profile.created_at).days
        })
    
    return Response({
        'status': 'success',
        'count': len(data),
        'data': {
            'agent': {
                'id': agent.id,
                'username': agent.username,
                'email': agent.email,
                'phone_number': agent.phone_number,
                'shop_name': agent_profile.shop_name,
                'store_url': agent_profile.store_url
            },
            'sub_agents': data
        }
    }, status=status.HTTP_200_OK)






# @api_view(['POST'])
# @permission_classes([AllowAny])
# def become_sub_agent_view(request, agent_id):
#     """
#     Become a sub-agent under a specific agent.
#     Creates user account (inactive), generates JWT, and initiates payment in one call.
#     """
#     from account.models import SiteSettings, AgentRegistrationFee
#     from trustbyte.paystack_utils import PaystackAPI
    
#     # Check if the agent exists
#     agent = get_object_or_404(User, id=agent_id, role=User.Role.AGENT)
    
#     try:
#         agent_profile = AgentProfile.objects.get(user=agent)
#     except AgentProfile.DoesNotExist:
#         return Response({
#             'status': 'error',
#             'message': 'Agent profile not found.'
#         }, status=status.HTTP_404_NOT_FOUND)
    
#     if not agent_profile.is_active:
#         return Response({
#             'status': 'error',
#             'message': 'This agent is currently inactive.'
#         }, status=status.HTTP_400_BAD_REQUEST)
    
#     # ============================================================
#     # SCENARIO 1: User is already logged in
#     # ============================================================
#     if request.user.is_authenticated:
#         user = request.user
        
#         if user.role == User.Role.AGENT:
#             return Response({
#                 'status': 'error',
#                 'message': 'You are already an agent. Agents cannot become sub-agents.'
#             }, status=status.HTTP_400_BAD_REQUEST)
        
#         if AgentProfile.objects.filter(user=user, parent_agent=agent_profile).exists():
#             return Response({
#                 'status': 'error',
#                 'message': 'You are already a sub-agent under this agent.'
#             }, status=status.HTTP_400_BAD_REQUEST)
        
#         if AgentProfile.objects.filter(user=user, parent_agent__isnull=False).exists():
#             return Response({
#                 'status': 'error',
#                 'message': 'You are already a sub-agent under another agent.'
#             }, status=status.HTTP_400_BAD_REQUEST)
        
#         user.role = User.Role.SUB_AGENT
#         user.save(update_fields=['role'])
        
#         agent_fee = AgentRegistrationFee.objects.filter(agent=agent).first()
#         fee = agent_fee.fee if agent_fee else SiteSettings.get_sub_agent_fee()
        
#         shop_name = request.data.get('shop_name', f"{user.username}'s Shop")
        
#         with transaction.atomic():
#             profile = AgentProfile.objects.create(
#                 user=user,
#                 parent_agent=agent_profile,
#                 shop_name=shop_name,
#                 shop_description=request.data.get('shop_description', ''),
#                 store_url='',
#                 registration_fee_paid=False,
#                 registration_fee_amount=fee,
#             )
            
#             if fee > 0:
#                 return initiate_sub_agent_payment(request, user, profile, fee, agent)
#             else:
#                 profile.registration_fee_paid = True
#                 profile.save()
#                 user.is_fully_registered = True
#                 user.save()
                
#                 # ✅ Get shop domain for redirect
#                 frontend_url = get_shop_domain(user, request)
                
#                 return Response({
#                     'status': 'success',
#                     'message': f'You are now a sub-agent under {agent.username}.',
#                     'data': {
#                         'user': UserSerializer(user).data,
#                         'agent_profile': AgentProfileSerializer(profile).data,
#                         'registration': {
#                             'requires_fee': False,
#                             'authorization_url': None,
#                             'shop_url': profile.store_url,
#                             'dashboard_url': f"{frontend_url}/dashboard",
#                             'is_active': user.is_active,
#                             'is_fully_registered': True,
#                         }
#                     }
#                 }, status=status.HTTP_201_CREATED)
    
#     # ============================================================
#     # SCENARIO 2: New user (not logged in)
#     # ============================================================
#     elif request.data.get('username') and request.data.get('email') and request.data.get('password'):
#         shop_url = request.data.get('shop_url', '').strip().lower()
        
#         registration_data = {
#             'username': request.data.get('username'),
#             'email': request.data.get('email'),
#             'phone_number': request.data.get('phone_number'),
#             'password': request.data.get('password'),
#             'password_confirm': request.data.get('password_confirm'),
#             'first_name': request.data.get('first_name', ''),
#             'last_name': request.data.get('last_name', ''),
#             'role': User.Role.SUB_AGENT,
#             'shop_url': shop_url,
#         }
        
#         serializer = RegisterSerializer(data=registration_data, context={'request': request})
        
#         if serializer.is_valid():
#             with transaction.atomic():
#                 user = serializer.save()
                
#                 agent_fee = AgentRegistrationFee.objects.filter(agent=agent).first()
#                 fee = agent_fee.fee if agent_fee else SiteSettings.get_sub_agent_fee()
                
#                 profile = user.agent_profile
#                 profile.parent_agent = agent_profile
#                 profile.registration_fee_paid = False
#                 profile.registration_fee_amount = fee
#                 profile.save()
                
#                 refresh = RefreshToken.for_user(user)
#                 access_token = str(refresh.access_token)
                
#                 if fee > 0:
#                     return initiate_sub_agent_payment_for_new_user(
#                         request, user, profile, fee, agent, refresh, access_token
#                     )
#                 else:
#                     profile.registration_fee_paid = True
#                     profile.save()
#                     user.is_fully_registered = True
#                     user.save()
                    
#                     frontend_url = get_shop_domain(user, request)
                    
#                     return Response({
#                         'status': 'success',
#                         'message': f'Account created successfully. You are now a sub-agent under {agent.username}.',
#                         'data': {
#                             'user': UserSerializer(user).data,
#                             'wallet': WalletSerializer(user.wallet).data,
#                             'agent_profile': AgentProfileSerializer(profile).data,
#                             'tokens': {
#                                 'refresh': str(refresh),
#                                 'access': access_token,
#                             },
#                             'registration': {
#                                 'requires_fee': False,
#                                 'authorization_url': None,
#                                 'shop_url': profile.store_url,
#                                 'dashboard_url': f"{frontend_url}/dashboard",
#                                 'is_active': user.is_active,
#                                 'is_fully_registered': True,
#                             }
#                         }
#                     }, status=status.HTTP_201_CREATED)
        
#         return Response({
#             'status': 'error',
#             'message': 'Validation failed.',
#             'errors': serializer.errors
#         }, status=status.HTTP_400_BAD_REQUEST)
    
#     else:
#         return Response({
#             'status': 'error',
#             'message': 'Please provide username, email, and password to create a new account.'
#         }, status=status.HTTP_400_BAD_REQUEST)




@api_view(['POST'])
@permission_classes([AllowAny])
def become_sub_agent_view(request, agent_id):
    """
    Become a sub-agent under a specific agent.
    Creates user account (inactive), initiates payment, returns authorization URL.
    """
    from account.models import SiteSettings, AgentRegistrationFee
    from trustbyte.paystack_utils import PaystackAPI
    
    # Check if the agent exists
    agent = get_object_or_404(User, id=agent_id, role=User.Role.AGENT)
    
    try:
        agent_profile = AgentProfile.objects.get(user=agent)
    except AgentProfile.DoesNotExist:
        return Response({
            'status': 'error',
            'message': 'Agent profile not found.'
        }, status=status.HTTP_404_NOT_FOUND)
    
    if not agent_profile.is_active:
        return Response({
            'status': 'error',
            'message': 'This agent is currently inactive.'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    # ============================================================
    # SCENARIO 1: User is already logged in
    # ============================================================
    if request.user.is_authenticated:
        user = request.user
        
        if user.role == User.Role.AGENT:
            return Response({
                'status': 'error',
                'message': 'You are already an agent. Agents cannot become sub-agents.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        if AgentProfile.objects.filter(user=user, parent_agent=agent_profile).exists():
            return Response({
                'status': 'error',
                'message': 'You are already a sub-agent under this agent.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        if AgentProfile.objects.filter(user=user, parent_agent__isnull=False).exists():
            return Response({
                'status': 'error',
                'message': 'You are already a sub-agent under another agent.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        user.role = User.Role.SUB_AGENT
        user.save(update_fields=['role'])
        
        agent_fee = AgentRegistrationFee.objects.filter(agent=agent).first()
        fee = agent_fee.fee if agent_fee else SiteSettings.get_sub_agent_fee()
        
        shop_name = request.data.get('shop_name', f"{user.username}'s Shop")
        
        with transaction.atomic():
            profile = AgentProfile.objects.create(
                user=user,
                parent_agent=agent_profile,
                shop_name=shop_name,
                shop_description=request.data.get('shop_description', ''),
                store_url='',
                registration_fee_paid=False,
                registration_fee_amount=fee,
            )
            
            if fee > 0:
                return initiate_sub_agent_payment(request, user, profile, fee, agent)
            else:
                profile.registration_fee_paid = True
                profile.save()
                user.is_fully_registered = True
                user.save()
                
                frontend_url = get_shop_domain(user, request)
                
                return Response({
                    'status': 'success',
                    'message': f'You are now a sub-agent under {agent.username}.',
                    'data': {
                        'user': UserSerializer(user).data,
                        'agent_profile': AgentProfileSerializer(profile).data,
                        'registration': {
                            'requires_fee': False,
                            'authorization_url': None,
                            'shop_url': profile.store_url,
                            'dashboard_url': f"{frontend_url}/dashboard",
                            'is_active': user.is_active,
                            'is_fully_registered': True,
                        }
                    }
                }, status=status.HTTP_201_CREATED)
    
    # ============================================================
    # SCENARIO 2: New user (not logged in) - ✅ CORRECTED
    # ============================================================
    elif request.data.get('username') and request.data.get('email') and request.data.get('password'):
        shop_url = request.data.get('shop_url', '').strip().lower()
        
        registration_data = {
            'username': request.data.get('username'),
            'email': request.data.get('email'),
            'phone_number': request.data.get('phone_number'),
            'password': request.data.get('password'),
            'password_confirm': request.data.get('password_confirm'),
            'first_name': request.data.get('first_name', ''),
            'last_name': request.data.get('last_name', ''),
            'role': User.Role.SUB_AGENT,
            'shop_url': shop_url,
        }
        
        serializer = RegisterSerializer(data=registration_data, context={'request': request})
        
        if serializer.is_valid():
            with transaction.atomic():
                user = serializer.save()
                
                agent_fee = AgentRegistrationFee.objects.filter(agent=agent).first()
                fee = agent_fee.fee if agent_fee else SiteSettings.get_sub_agent_fee()
                
                profile = user.agent_profile
                profile.parent_agent = agent_profile
                profile.registration_fee_paid = False
                profile.registration_fee_amount = fee
                profile.save()
                
                # ✅ Determine if fee is required
                requires_fee = fee > 0
                authorization_url = None
                callback_url = None
                payment_reference = None
                
                if requires_fee:
                    # ✅ Create transaction (PENDING)
                    transaction_data = {
                        'user': user.id,
                        'amount': fee,
                        'transaction_type': Transaction.TransactionType.REGISTRATION_FEE,
                        'source': Transaction.Source.REGISTRATION,
                        'description': f'Registration fee - Sub-Agent under {agent.username}',
                        'metadata': {
                            'user_id': str(user.id),
                            'role': user.role,
                            'profile_id': str(profile.id),
                            'shop_url': profile.store_url,
                            'agent_id': str(agent.id),
                        },
                        'status': Transaction.Status.PENDING
                    }
                    
                    tx_serializer = TransactionCreateSerializer(data=transaction_data)
                    if not tx_serializer.is_valid():
                        raise Exception("Failed to create transaction")
                    
                    payment_transaction = tx_serializer.save()
                    
                    # ✅ Initiate Paystack
                    paystack = PaystackAPI()
                    payment_reference = f"REG-{user.id.hex[:8]}-{timezone.now().strftime('%Y%m%d%H%M%S')}"
                    
                    frontend_url = get_shop_domain(user, request)
                    callback_url = f"{frontend_url}/registration/complete"
                    
                    paystack_response = paystack.initialize_transaction(
                        email=user.email,
                        amount=float(fee),
                        reference=payment_reference,
                        callback_url=callback_url
                    )
                    
                    if paystack_response.get('status'):
                        payment_transaction.metadata['paystack_reference'] = payment_reference
                        payment_transaction.metadata['paystack_authorization_url'] = paystack_response['data']['authorization_url']
                        payment_transaction.metadata['callback_url'] = callback_url
                        payment_transaction.save(update_fields=['metadata'])
                        
                        authorization_url = paystack_response['data']['authorization_url']
                    else:
                        payment_transaction.status = Transaction.Status.FAILED
                        payment_transaction.save(update_fields=['status'])
                        logger.error(f"Payment initiation failed: {paystack_response.get('message')}")
                
                if requires_fee and authorization_url:
                    return Response({
                        'status': 'success',
                        'message': 'Account created. Please complete payment to activate sub-agent features.',
                        'data': {
                            'user_id': str(user.id),
                            'role': user.role,
                            'shop_url': profile.store_url,
                            'registration': {
                                'requires_fee': True,
                                'fee_amount': str(fee),
                                'authorization_url': authorization_url,
                                'payment_reference': payment_reference,
                                'callback_url': callback_url,
                                'dashboard_url': f"{frontend_url}/dashboard",
                                'is_active': user.is_active,
                                'is_fully_registered': False,
                            }
                        }
                    }, status=status.HTTP_201_CREATED)
                else:
                    # No fee required - activate immediately
                    profile.registration_fee_paid = True
                    profile.save()
                    user.is_fully_registered = True
                    user.save()
                    
                    frontend_url = get_shop_domain(user, request)
                    
                    return Response({
                        'status': 'success',
                        'message': f'Account created successfully. You are now a sub-agent under {agent.username}.',
                        'data': {
                            'user_id': str(user.id),
                            'role': user.role,
                            'shop_url': profile.store_url,
                            'registration': {
                                'requires_fee': False,
                                'authorization_url': None,
                                'dashboard_url': f"{frontend_url}/dashboard",
                                'is_active': user.is_active,
                                'is_fully_registered': True,
                            }
                        }
                    }, status=status.HTTP_201_CREATED)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)
    
    else:
        return Response({
            'status': 'error',
            'message': 'Please provide username, email, and password to create a new account.'
        }, status=status.HTTP_400_BAD_REQUEST)


def initiate_sub_agent_payment(request, user, profile, fee_amount, agent):
    """Initiate payment for existing user becoming sub-agent."""
    from trustbyte.paystack_utils import PaystackAPI
    from urllib.parse import urlparse
    
    # ✅ Get shop domain for callback
    frontend_url = get_shop_domain(user, request)
    
    # Create transaction record
    transaction_data = {
        'user': user.id,
        'amount': fee_amount,
        'transaction_type': Transaction.TransactionType.REGISTRATION_FEE,
        'source': Transaction.Source.REGISTRATION,
        'description': f'Registration fee - Sub-Agent under {agent.username}',
        'metadata': {
            'user_id': str(user.id),
            'role': user.role,
            'profile_id': str(profile.id),
            'shop_url': profile.store_url,
            'agent_id': str(agent.id),
        },
        'status': Transaction.Status.PENDING
    }
    
    tx_serializer = TransactionCreateSerializer(data=transaction_data)
    if not tx_serializer.is_valid():
        return Response({
            'status': 'error',
            'message': 'Failed to create transaction.',
            'errors': tx_serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)
    
    payment_transaction = tx_serializer.save()
    
    # Initialize Paystack
    paystack = PaystackAPI()
    payment_reference = f"REG-{user.id.hex[:8]}-{timezone.now().strftime('%Y%m%d%H%M%S')}"
    
    # ✅ Build callback URL - user's own shop + /registration/complete
    callback_url = f"{frontend_url}/registration/complete"
    
    paystack_response = paystack.initialize_transaction(
        email=user.email,
        amount=float(fee_amount),
        reference=payment_reference,
        callback_url=callback_url
    )
    
    if paystack_response.get('status'):
        payment_transaction.metadata['paystack_reference'] = payment_reference
        payment_transaction.metadata['paystack_authorization_url'] = paystack_response['data']['authorization_url']
        payment_transaction.metadata['paystack_access_code'] = paystack_response['data']['access_code']
        payment_transaction.metadata['callback_url'] = callback_url
        payment_transaction.save(update_fields=['metadata'])
        
        authorization_url = paystack_response['data']['authorization_url']
    else:
        payment_transaction.status = Transaction.Status.FAILED
        payment_transaction.save(update_fields=['status'])
        authorization_url = None
        
        logger.error(f"Payment initiation failed for user {user.id}: {paystack_response.get('message')}")
    
    return Response({
        'status': 'success',
        'message': 'Sub-agent profile created. Please complete payment to activate features.',
        'data': {
            'user': UserSerializer(user).data,
            'agent_profile': AgentProfileSerializer(profile).data,
            'registration': {
                'requires_fee': True,
                'fee_amount': str(fee_amount),
                'authorization_url': authorization_url,
                'payment_reference': payment_reference,
                'callback_url': callback_url,
                'shop_url': profile.store_url,
                'dashboard_url': f"{frontend_url}/dashboard",
                'is_active': user.is_active,
                'is_fully_registered': False,
            }
        }
    }, status=status.HTTP_201_CREATED)


def initiate_sub_agent_payment_for_new_user(request, user, profile, fee_amount, agent, refresh, access_token):
    """Initiate payment for new user becoming sub-agent."""
    from trustbyte.paystack_utils import PaystackAPI
    
    # ✅ Get shop domain for callback
    frontend_url = get_shop_domain(user, request)
    
    # Create transaction record
    transaction_data = {
        'user': user.id,
        'amount': fee_amount,
        'transaction_type': Transaction.TransactionType.REGISTRATION_FEE,
        'source': Transaction.Source.REGISTRATION,
        'description': f'Registration fee - Sub-Agent under {agent.username}',
        'metadata': {
            'user_id': str(user.id),
            'role': user.role,
            'profile_id': str(profile.id),
            'shop_url': profile.store_url,
            'agent_id': str(agent.id),
        },
        'status': Transaction.Status.PENDING
    }
    
    tx_serializer = TransactionCreateSerializer(data=transaction_data)
    if not tx_serializer.is_valid():
        return Response({
            'status': 'error',
            'message': 'Failed to create transaction.',
            'errors': tx_serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)
    
    payment_transaction = tx_serializer.save()
    
    # Initialize Paystack
    paystack = PaystackAPI()
    payment_reference = f"REG-{user.id.hex[:8]}-{timezone.now().strftime('%Y%m%d%H%M%S')}"
    
    # ✅ Build callback URL - user's own shop + /registration/complete
    callback_url = f"{frontend_url}/registration/complete"
    
    paystack_response = paystack.initialize_transaction(
        email=user.email,
        amount=float(fee_amount),
        reference=payment_reference,
        callback_url=callback_url
    )
    
    if paystack_response.get('status'):
        payment_transaction.metadata['paystack_reference'] = payment_reference
        payment_transaction.metadata['paystack_authorization_url'] = paystack_response['data']['authorization_url']
        payment_transaction.metadata['paystack_access_code'] = paystack_response['data']['access_code']
        payment_transaction.metadata['callback_url'] = callback_url
        payment_transaction.save(update_fields=['metadata'])
        
        authorization_url = paystack_response['data']['authorization_url']
    else:
        payment_transaction.status = Transaction.Status.FAILED
        payment_transaction.save(update_fields=['status'])
        authorization_url = None
        
        logger.error(f"Payment initiation failed for user {user.id}: {paystack_response.get('message')}")
    
    return Response({
        'status': 'success',
        'message': 'Account created successfully. Please complete payment to activate sub-agent features.',
        'data': {
            'user': UserSerializer(user).data,
            'wallet': WalletSerializer(user.wallet).data,
            'agent_profile': AgentProfileSerializer(profile).data,
            'tokens': {
                'refresh': str(refresh),
                'access': access_token,
            },
            'registration': {
                'requires_fee': True,
                'fee_amount': str(fee_amount),
                'authorization_url': authorization_url,
                'payment_reference': payment_reference,
                'callback_url': callback_url,
                'shop_url': profile.store_url,
                'dashboard_url': f"{frontend_url}/dashboard",
                'is_active': user.is_active,
                'is_fully_registered': False,
            }
        }
    }, status=status.HTTP_201_CREATED)





@api_view(['GET'])
@permission_classes([AllowAny])  # Allow public access for agent check
def get_agent_by_store_url(request):
    """
    Check if an agent or sub-agent exists by store_url.
    Query param: ?store_url=agent1
    """
    store_url = request.query_params.get('store_url')
    
    if not store_url:
        return Response({
            'status': 'error',
            'message': 'store_url query parameter is required.'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    try:
        # Try to find by store_url (AGENT or SUB_AGENT)
        agent_profile = AgentProfile.objects.select_related('user').get(
            store_url=store_url,
            is_active=True,
            user__is_active=True,
            user__role__in=[User.Role.AGENT, User.Role.SUB_AGENT]  # ✅ Include both
        )
        
        return Response({
            'status': 'success',
            'exists': True,
            'data': {
                'agent': UserSerializer(agent_profile.user).data,
                'profile': AgentProfileSerializer(agent_profile).data
            }
        }, status=status.HTTP_200_OK)
        
    except AgentProfile.DoesNotExist:
        print(f'profile not found by store_url: {store_url}')
        return Response({
            'status': 'success',
            'exists': False,
            'data': None
        }, status=status.HTTP_200_OK)



@api_view(['GET'])
@permission_classes([AllowAny])
def get_agent_from_host(request):
    """
    Get agent details from the request host/subdomain.
    This is useful for frontend to detect which agent's site they're on.
    """
    host = request.get_host().split(':')[0]
    domain = settings.DOMAIN_NAME
    
    # Check if it's a subdomain
    if host.endswith(f'.{domain}') and host != domain and host != f'www.{domain}':
        subdomain = host.replace(f'.{domain}', '')
        
        try:
            agent_profile = AgentProfile.objects.select_related('user').get(
                store_url=subdomain,
                is_active=True,
                user__is_active=True,
                user__role=User.Role.AGENT
            )
            
            return Response({
                'status': 'success',
                'exists': True,
                'data': {
                    'agent': UserSerializer(agent_profile.user).data,
                    'profile': AgentProfileSerializer(agent_profile).data,
                    'subdomain': subdomain
                }
            }, status=status.HTTP_200_OK)
            
        except AgentProfile.DoesNotExist:
            print(f'profile not found for subdomain: {subdomain}')
            return Response({
                'status': 'error',
                'message': 'No agent found for this subdomain.'
            }, status=status.HTTP_404_NOT_FOUND)
    
    # Main site or invalid subdomain
    return Response({
        'status': 'error',
        'message': 'This is not an agent subdomain.'
    }, status=status.HTTP_404_NOT_FOUND)




# ==================== WALLET VIEWS ====================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_wallet_view(request):
    """
    Get current user's wallet.
    """
    wallet = get_object_or_404(Wallet, user=request.user)
    serializer = WalletSerializer(wallet)
    return Response({
        'status': 'success',
        'data': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_user_wallet_view(request, user_id):
    """
    Get wallet by user ID. Admin only.
    """
    if request.user.role != User.Role.ADMIN:
        return Response({
            'status': 'error',
            'message': 'Only admins can view other users\' wallets.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    wallet = get_object_or_404(Wallet, user__id=user_id)
    serializer = WalletSerializer(wallet)
    return Response({
        'status': 'success',
        'data': serializer.data
    }, status=status.HTTP_200_OK)


# ==================== TRANSACTION VIEWS ====================


# @api_view(['GET'])
# @permission_classes([IsAuthenticated])
# def get_transactions_view(request):
#     """
#     Get all transactions for current user.
#     Admins can view all transactions or filter by user.
#     Query params: ?type=DEPOSIT&source=UTILITIES&status=COMPLETED&user={user_id}&page=1&page_size=10
#     """
#     # ============================================================
#     # STEP 1: START WITH BASE QUERYSET
#     # ============================================================
    
#     # Admin can see all transactions, others see only their own
#     if request.user.role == User.Role.ADMIN:
#         transactions = Transaction.objects.select_related('user').all()
#     else:
#         transactions = Transaction.objects.select_related('user').filter(user=request.user)
    
#     # ============================================================
#     # STEP 2: APPLY FILTERS
#     # ============================================================
    
#     # ✅ Filter by specific user (admin only)
#     user_id = request.query_params.get('user')
#     if user_id and request.user.role == User.Role.ADMIN:
#         transactions = transactions.filter(user_id=user_id)
    
#     # Filter by transaction type
#     tx_type = request.query_params.get('type')
#     if tx_type:
#         transactions = transactions.filter(transaction_type=tx_type)
    
#     # Filter by source
#     source = request.query_params.get('source')
#     if source:
#         transactions = transactions.filter(source=source)
    
#     # Filter by status
#     status_param = request.query_params.get('status')
#     if status_param:
#         transactions = transactions.filter(status=status_param)
    
#     # Filter by date range
#     start_date = request.query_params.get('start_date')
#     end_date = request.query_params.get('end_date')
#     if start_date:
#         transactions = transactions.filter(created_at__gte=start_date)
#     if end_date:
#         transactions = transactions.filter(created_at__lte=end_date)
    
#     # ============================================================
#     # STEP 3: GET TOTAL COUNT (Before pagination)
#     # ============================================================
#     total_count = transactions.count()
    
#     # ============================================================
#     # STEP 4: APPLY PAGINATION
#     # ============================================================
#     page_size = request.query_params.get('page_size', 10)
#     page = request.query_params.get('page', 1)
    
#     try:
#         page_size = int(page_size)
#         page = int(page)
#         if page_size < 1:
#             page_size = 10
#         if page < 1:
#             page = 1
#     except ValueError:
#         page_size = 10
#         page = 1
    
#     # Apply ordering before pagination
#     transactions = transactions.order_by('-created_at')
    
#     # Calculate offset
#     offset = (page - 1) * page_size
#     paginated_transactions = transactions[offset:offset + page_size]
    
#     # ============================================================
#     # STEP 5: GENERATE WEEKLY DATA (Using filtered queryset - NOT paginated)
#     # ============================================================
#     from django.utils import timezone
#     import datetime
#     from django.db.models import Sum, Q
    
#     today = timezone.now().date()
#     days_since_sunday = (today.weekday() + 1) % 7
#     week_start = today - datetime.timedelta(days=days_since_sunday)
#     week_end = week_start + datetime.timedelta(days=6)
    
#     week_days = []
#     for i in range(7):
#         day = week_start + datetime.timedelta(days=i)
#         week_days.append({
#             'date': day,
#             'day_short': day.strftime('%a'),
#             'date_str': day.strftime('%Y-%m-%d'),
#         })
    
#     # ✅ Weekly transactions from the FILTERED queryset (not paginated)
#     weekly_transactions = []
#     for day in week_days:
#         day_start = timezone.make_aware(datetime.datetime.combine(day['date'], datetime.datetime.min.time()))
#         day_end = timezone.make_aware(datetime.datetime.combine(day['date'], datetime.datetime.max.time()))
        
#         day_txns = transactions.filter(
#             created_at__gte=day_start,
#             created_at__lte=day_end
#         )
        
#         weekly_transactions.append({
#             'day': day['day_short'],
#             'date': day['date_str'],
#             'count': day_txns.count(),
#             'total_amount': day_txns.aggregate(total=Sum('amount'))['total'] or 0,
#             'deposits': day_txns.filter(transaction_type=Transaction.TransactionType.DEPOSIT).aggregate(total=Sum('amount'))['total'] or 0,
#             'withdrawals': day_txns.filter(transaction_type=Transaction.TransactionType.WITHDRAWAL).aggregate(total=Sum('amount'))['total'] or 0,
#             'purchases': day_txns.filter(transaction_type=Transaction.TransactionType.PURCHASE).aggregate(total=Sum('amount'))['total'] or 0,
#             'commissions': day_txns.filter(transaction_type=Transaction.TransactionType.COMMISSION).aggregate(total=Sum('amount'))['total'] or 0,
#         })
    
#     weekly_summary = {
#         'week_start': week_start.strftime('%Y-%m-%d'),
#         'week_end': week_end.strftime('%Y-%m-%d'),
#         'total_transactions': sum(d['count'] for d in weekly_transactions),
#         'total_amount': sum(float(d['total_amount']) for d in weekly_transactions),
#         'data': weekly_transactions,
#     }
    
#     # ✅ Transaction type breakdown from FILTERED queryset (not paginated)
#     type_breakdown = {}
#     for tx_code, tx_label in Transaction.TransactionType.choices:
#         type_breakdown[tx_code] = {
#             'label': tx_label,
#             'count': transactions.filter(transaction_type=tx_code).count(),
#             'total': transactions.filter(transaction_type=tx_code).aggregate(total=Sum('amount'))['total'] or 0,
#         }
    
#     # ✅ Source breakdown from FILTERED queryset (not paginated)
#     source_breakdown = {}
#     for src_code, src_label in Transaction.Source.choices:
#         source_breakdown[src_code] = {
#             'label': src_label,
#             'count': transactions.filter(source=src_code).count(),
#             'total': transactions.filter(source=src_code).aggregate(total=Sum('amount'))['total'] or 0,
#         }
    
#     # ✅ Status breakdown from FILTERED queryset (not paginated)
#     status_breakdown = {}
#     for st_code, st_label in Transaction.Status.choices:
#         status_breakdown[st_code] = {
#             'label': st_label,
#             'count': transactions.filter(status=st_code).count(),
#             'total': transactions.filter(status=st_code).aggregate(total=Sum('amount'))['total'] or 0,
#         }
    
#     # ============================================================
#     # STEP 6: SERIALIZE AND RETURN PAGINATED TRANSACTIONS
#     # ============================================================
#     serializer = TransactionSerializer(paginated_transactions, many=True)
    
#     total_pages = (total_count + page_size - 1) // page_size if page_size > 0 else 1
    
#     return Response({
#         'status': 'success',
#         'count': total_count,
#         'page': page,
#         'page_size': page_size,
#         'total_pages': total_pages,
#         'data': serializer.data,
#         'weekly': weekly_summary,
#         'type_breakdown': type_breakdown,
#         'source_breakdown': source_breakdown,
#         'status_breakdown': status_breakdown,
#     }, status=status.HTTP_200_OK)

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_transactions_view(request):
    """
    Get all transactions for current user.
    Admins can view all transactions or filter by user.
    Query params: ?type=DEPOSIT&source=UTILITIES&status=COMPLETED&user={user_id}&page=1&page_size=20
    """
    from django.utils import timezone
    from django.db.models import Sum, Count, Q
    from django.db.models.functions import TruncDate
    import datetime

    # ============================================================
    # STEP 1: START WITH BASE QUERYSET
    # ============================================================
    if request.user.role == User.Role.ADMIN:
        transactions = Transaction.objects.select_related('user').all()
    else:
        transactions = Transaction.objects.select_related('user').filter(user=request.user)

    # ============================================================
    # STEP 2: APPLY FILTERS (unchanged)
    # ============================================================
    user_id = request.query_params.get('user')
    if user_id and request.user.role == User.Role.ADMIN:
        transactions = transactions.filter(user_id=user_id)

    tx_type = request.query_params.get('type')
    if tx_type:
        transactions = transactions.filter(transaction_type=tx_type)

    source = request.query_params.get('source')
    if source:
        transactions = transactions.filter(source=source)

    status_param = request.query_params.get('status')
    if status_param:
        transactions = transactions.filter(status=status_param)

    start_date = request.query_params.get('start_date')
    end_date = request.query_params.get('end_date')
    if start_date:
        transactions = transactions.filter(created_at__gte=start_date)
    if end_date:
        transactions = transactions.filter(created_at__lte=end_date)

    # ============================================================
    # STEP 3: TOTAL COUNT
    # ============================================================
    total_count = transactions.count()

    # ============================================================
    # STEP 4: PAGINATION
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

    transactions = transactions.order_by('-created_at')
    offset = (page - 1) * page_size
    paginated_transactions = transactions[offset:offset + page_size]

    # ============================================================
    # STEP 5: WEEK CALCULATION
    # ============================================================
    today = timezone.now().date()
    days_since_sunday = (today.weekday() + 1) % 7
    week_start = today - datetime.timedelta(days=days_since_sunday)
    week_end = week_start + datetime.timedelta(days=6)

    week_start_dt = timezone.make_aware(datetime.datetime.combine(week_start, datetime.datetime.min.time()))
    week_end_dt = timezone.make_aware(datetime.datetime.combine(week_end, datetime.datetime.max.time()))

    # ============================================================
    # STEP 6: WEEKLY DATA (grouped by day — 1 query)
    # ============================================================
    weekly_qs = (
        transactions
        .filter(created_at__gte=week_start_dt, created_at__lte=week_end_dt)
        .annotate(_day=TruncDate('created_at'))
        .values('_day')
        .annotate(
            count=Count('id'),
            total_amount=Sum('amount'),
            deposits=Sum('amount', filter=Q(transaction_type=Transaction.TransactionType.DEPOSIT)),
            withdrawals=Sum('amount', filter=Q(transaction_type=Transaction.TransactionType.WITHDRAWAL)),
            purchases=Sum('amount', filter=Q(transaction_type=Transaction.TransactionType.PURCHASE)),
            commissions=Sum('amount', filter=Q(transaction_type=Transaction.TransactionType.COMMISSION)),
        )
    )
    weekly_map = {row['_day']: row for row in weekly_qs}

    weekly_transactions = []
    for i in range(7):
        d = week_start + datetime.timedelta(days=i)
        row = weekly_map.get(d, {})
        weekly_transactions.append({
            'day': d.strftime('%a'),
            'date': d.strftime('%Y-%m-%d'),
            'count': row.get('count', 0) or 0,
            'total_amount': row.get('total_amount', 0) or 0,
            'deposits': row.get('deposits', 0) or 0,
            'withdrawals': row.get('withdrawals', 0) or 0,
            'purchases': row.get('purchases', 0) or 0,
            'commissions': row.get('commissions', 0) or 0,
        })

    weekly_summary = {
        'week_start': week_start.strftime('%Y-%m-%d'),
        'week_end': week_end.strftime('%Y-%m-%d'),
        'total_transactions': sum(d['count'] for d in weekly_transactions),
        'total_amount': sum(float(d['total_amount']) for d in weekly_transactions),
        'data': weekly_transactions,
    }

    # ============================================================
    # STEP 7: BREAKDOWNS (3 queries total)
    # ============================================================
    def _breakdown(field_name, choices):
        rows = transactions.values(field_name).annotate(
            count=Count('id'),
            total=Sum('amount'),
        )
        mapping = {row[field_name]: row for row in rows}
        out = {}
        for code, label in choices:
            row = mapping.get(code, {})
            out[code] = {
                'label': label,
                'count': row.get('count', 0) or 0,
                'total': row.get('total', 0) or 0,
            }
        return out

    type_breakdown = _breakdown('transaction_type', Transaction.TransactionType.choices)
    source_breakdown = _breakdown('source', Transaction.Source.choices)
    status_breakdown = _breakdown('status', Transaction.Status.choices)

    # ============================================================
    # STEP 8: SERIALIZE + RETURN
    # ============================================================
    serializer = TransactionSerializer(paginated_transactions, many=True)
    total_pages = (total_count + page_size - 1) // page_size if page_size > 0 else 1

    return Response({
        'status': 'success',
        'count': total_count,
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'data': serializer.data,
        'weekly': weekly_summary,
        'type_breakdown': type_breakdown,
        'source_breakdown': source_breakdown,
        'status_breakdown': status_breakdown,
    }, status=status.HTTP_200_OK)

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_transaction_detail_view(request, transaction_id):
    """
    Get transaction by ID.
    Users can view their own transactions. Admins can view all.
    """
    transaction = get_object_or_404(Transaction, id=transaction_id)
    
    # Check permissions
    if request.user.role != User.Role.ADMIN and transaction.user_id != request.user.id:
        return Response({
            'status': 'error',
            'message': 'You do not have permission to view this transaction.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    serializer = TransactionSerializer(transaction)
    return Response({
        'status': 'success',
        'data': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_transaction_view(request):
    """
    Create a new transaction.
    Users can create transactions for themselves.
    Admins can create transactions for any user.
    """
    data = request.data.copy()
    
    # If user is not admin, force the transaction to be for themselves
    if request.user.role != User.Role.ADMIN:
        data['user'] = request.user.id
    else:
        # Admin can specify user, but it's required
        if 'user' not in data:
            return Response({
                'status': 'error',
                'message': 'User is required for admin transactions.'
            }, status=status.HTTP_400_BAD_REQUEST)
    
    serializer = TransactionCreateSerializer(data=data)
    if serializer.is_valid():
        try:
            with transaction.atomic():
                tx = serializer.save()
                return Response({
                    'status': 'success',
                    'message': 'Transaction created successfully.',
                    'data': TransactionSerializer(tx).data
                }, status=status.HTTP_201_CREATED)
        except Exception as e:
            logger.error(f"Transaction creation error: {str(e)}")
            return Response({
                'status': 'error',
                'message': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)
    
    return Response({
        'status': 'error',
        'message': 'Validation failed.',
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_wallet_transactions_view(request):
    """
    Get transaction summary for current user's wallet.
    Returns total deposits, withdrawals, purchases, and commissions.
    """
    user = request.user
    transactions = Transaction.objects.filter(user=user, status=Transaction.Status.COMPLETED)
    
    # Calculate totals
    total_deposits = transactions.filter(
        transaction_type=Transaction.TransactionType.DEPOSIT
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    total_withdrawals = transactions.filter(
        transaction_type=Transaction.TransactionType.WITHDRAWAL
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    total_purchases = transactions.filter(
        transaction_type=Transaction.TransactionType.PURCHASE
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    total_commissions = transactions.filter(
        transaction_type=Transaction.TransactionType.COMMISSION
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    # Get recent transactions
    recent = transactions.order_by('-created_at')[:10]
    
    return Response({
        'status': 'success',
        'data': {
            'summary': {
                'total_deposits': total_deposits,
                'total_withdrawals': total_withdrawals,
                'total_purchases': total_purchases,
                'total_commissions': total_commissions,
                'current_balance': user.wallet.balance,
            },
            'recent_transactions': TransactionSerializer(recent, many=True).data
        }
    }, status=status.HTTP_200_OK)


# ==================== DASHBOARD STATS VIEW ====================
# @api_view(['GET'])
# @permission_classes([IsAuthenticated])
# def get_dashboard_stats_view(request):
#     """
#     Get dashboard statistics for current user.
#     Different stats for admin, agent, and customer.
#     """
#     user = request.user
    
#     # Get or create wallet if it doesn't exist
#     wallet, created = Wallet.objects.get_or_create(user=user)
#     if created:
#         wallet.balance = 0.00
#         wallet.save()
    
#     stats = {
#         'user': {
#             'id': user.id,
#             'username': user.username,
#             'role': user.role,
#         },
#         'wallet_balance': wallet.balance,
#         'total_transactions': Transaction.objects.filter(user=user).count(),
#     }
    
#     # Admin stats
#     if user.role == User.Role.ADMIN:
#         stats['admin'] = {
#             'total_users': User.objects.count(),
#             'total_agents': User.objects.filter(role=User.Role.AGENT).count(),
#             'total_sub_agents': User.objects.filter(role=User.Role.SUB_AGENT).count(),
#             'total_customers': User.objects.filter(role=User.Role.CUSTOMER).count(),
#             'total_transactions': Transaction.objects.count(),
#             'total_revenue': Transaction.objects.filter(
#                 status=Transaction.Status.COMPLETED,
#                 transaction_type=Transaction.TransactionType.PURCHASE
#             ).aggregate(total=Sum('amount'))['total'] or 0,
#         }
    
#     # Agent stats
#     elif user.role == User.Role.AGENT:
#         sub_agents = AgentProfile.objects.filter(parent_agent__user=user)
#         stats['agent'] = {
#             'total_sub_agents': sub_agents.count(),
#             'shop_name': user.agent_profile.shop_name if hasattr(user, 'agent_profile') and user.agent_profile else None,
#             'store_url': user.agent_profile.store_url if hasattr(user, 'agent_profile') and user.agent_profile else None,
#             'transactions_from_shop': Transaction.objects.filter(
#                 user=user,
#                 source__in=[Transaction.Source.DATASELLING, Transaction.Source.UTILITIES]
#             ).count(),
#         }
    
#     # Customer stats
#     elif user.role == User.Role.CUSTOMER:
#         stats['customer'] = {
#             'total_purchases': Transaction.objects.filter(
#                 user=user,
#                 transaction_type=Transaction.TransactionType.PURCHASE
#             ).count(),
#         }
    
#     return Response({
#         'status': 'success',
#         'data': stats
#     }, status=status.HTTP_200_OK)




# ==================== DASHBOARD STATS VIEW ====================
def _optimized_dashboard_stats_response(request):
    """Build dashboard charts with grouped aggregates instead of per-day queries."""
    import datetime

    from django.db.models import Count, Q, Sum
    from django.db.models.functions import TruncDate

    user = request.user
    wallet, _ = Wallet.objects.get_or_create(user=user)

    today = timezone.now().date()
    week_start = today - datetime.timedelta(days=(today.weekday() + 1) % 7)
    week_end = week_start + datetime.timedelta(days=6)
    current_timezone = timezone.get_current_timezone()
    week_start_dt = timezone.make_aware(
        datetime.datetime.combine(week_start, datetime.time.min),
        current_timezone,
    )
    next_week_start_dt = week_start_dt + datetime.timedelta(days=7)
    week_days = [
        {
            'date': week_start + datetime.timedelta(days=index),
            'day_short': (week_start + datetime.timedelta(days=index)).strftime('%a'),
            'date_str': (week_start + datetime.timedelta(days=index)).strftime('%Y-%m-%d'),
        }
        for index in range(7)
    ]

    def weekly_series(rows, value_key, value_cast=float):
        values = {row['day']: row.get(value_key) or 0 for row in rows}
        return [
            {
                'day': day['day_short'],
                'date': day['date_str'],
                'value': value_cast(values.get(day['date'], 0)),
            }
            for day in week_days
        ]

    stats = {
        'user': {
            'id': user.id,
            'username': user.username,
            'role': user.role,
        },
        'wallet_balance': wallet.balance,
        'total_transactions': 0,
    }

    if user.role == User.Role.ADMIN:
        user_totals = User.objects.aggregate(
            total_users=Count('id'),
            total_agents=Count('id', filter=Q(role=User.Role.AGENT)),
            total_sub_agents=Count('id', filter=Q(role=User.Role.SUB_AGENT)),
            total_customers=Count('id', filter=Q(role=User.Role.CUSTOMER)),
        )
        transaction_totals = Transaction.objects.aggregate(
            user_transactions=Count('id', filter=Q(user=user)),
            total_transactions=Count('id'),
        )
        order_totals = Order.objects.aggregate(
            total_orders=Count('id'),
            total_revenue=Sum(
                'customer_price', filter=Q(status=Order.Status.COMPLETED),
            ),
            pending_orders=Count('id', filter=Q(status=Order.Status.PENDING)),
            processing_orders=Count('id', filter=Q(status=Order.Status.PROCESSING)),
            delivered_orders=Count('id', filter=Q(status=Order.Status.DELIVERED)),
            completed_orders=Count('id', filter=Q(status=Order.Status.COMPLETED)),
            failed_orders=Count('id', filter=Q(status=Order.Status.FAILED)),
        )
        order_rows = list(
            Order.objects.filter(
                created_at__gte=week_start_dt,
                created_at__lt=next_week_start_dt,
            )
            .annotate(day=TruncDate('created_at', tzinfo=current_timezone))
            .values('day')
            .annotate(
                value=Count('id'),
                revenue=Sum(
                    'customer_price', filter=Q(status=Order.Status.COMPLETED),
                ),
            )
            .order_by()
        )
        new_user_rows = list(
            User.objects.filter(
                date_joined__gte=week_start_dt,
                date_joined__lt=next_week_start_dt,
            )
            .annotate(day=TruncDate('date_joined', tzinfo=current_timezone))
            .values('day')
            .annotate(value=Count('id'))
            .order_by()
        )

        weekly_revenue = weekly_series(order_rows, 'revenue')
        weekly_orders = weekly_series(order_rows, 'value', int)
        weekly_users = weekly_series(new_user_rows, 'value', int)
        stats['total_transactions'] = transaction_totals['user_transactions']
        stats['admin'] = {
            **user_totals,
            'total_transactions': transaction_totals['total_transactions'],
            **order_totals,
            'total_revenue': order_totals['total_revenue'] or 0,
            'profit_available': False,
            'weekly': {
                'week_start': week_start.strftime('%Y-%m-%d'),
                'week_end': week_end.strftime('%Y-%m-%d'),
                'revenue': weekly_revenue,
                'orders': weekly_orders,
                'new_users': weekly_users,
                'summary': {
                    'total_revenue': sum(row['value'] for row in weekly_revenue),
                    'total_orders': sum(row['value'] for row in weekly_orders),
                    'total_new_users': sum(row['value'] for row in weekly_users),
                },
            },
        }

    elif user.role == User.Role.AGENT:
        profile_stats = (
            AgentProfile.objects.filter(user=user)
            .annotate(total_sub_agents=Count('sub_agents'))
            .values('shop_name', 'store_url', 'total_sub_agents')
            .first()
        )
        agent_orders = Order.objects.filter(
            Q(agent=user) | Q(sub_agent__agent_profile__parent_agent__user=user)
        ).distinct()
        transaction_totals = Transaction.objects.filter(user=user).aggregate(
            total_transactions=Count('id'),
            transactions_from_shop=Count(
                'id',
                filter=Q(
                    transaction_type=Transaction.TransactionType.COMMISSION,
                    status=Transaction.Status.COMPLETED,
                    source=Transaction.Source.DATASELLING,
                ),
            ),
        )
        order_totals = agent_orders.aggregate(
            total_orders=Count('id'),
            total_revenue=Sum(
                'customer_price',
                filter=Q(status=Order.Status.COMPLETED),
            ),
            total_profit=Sum(
                'agent_profit', filter=Q(status=Order.Status.COMPLETED),
            ),
            pending_orders=Count('id', filter=Q(status=Order.Status.PENDING)),
            processing_orders=Count('id', filter=Q(status=Order.Status.PROCESSING)),
            delivered_orders=Count('id', filter=Q(status=Order.Status.DELIVERED)),
            completed_orders=Count('id', filter=Q(status=Order.Status.COMPLETED)),
            failed_orders=Count('id', filter=Q(status=Order.Status.FAILED)),
        )
        order_rows = list(
            agent_orders.filter(
                created_at__gte=week_start_dt,
                created_at__lt=next_week_start_dt,
            )
            .annotate(day=TruncDate('created_at', tzinfo=current_timezone))
            .values('day')
            .annotate(
                orders=Count('id'),
                revenue=Sum(
                    'customer_price',
                    filter=Q(status=Order.Status.COMPLETED),
                ),
                profit=Sum(
                    'agent_profit', filter=Q(status=Order.Status.COMPLETED),
                ),
            )
            .order_by()
        )
        weekly_revenue = weekly_series(order_rows, 'revenue')
        weekly_profit = weekly_series(order_rows, 'profit')
        weekly_orders = weekly_series(order_rows, 'orders', int)
        stats['total_transactions'] = transaction_totals['total_transactions']
        stats['agent'] = {
            'total_sub_agents': profile_stats['total_sub_agents'] if profile_stats else 0,
            'shop_name': profile_stats['shop_name'] if profile_stats else None,
            'store_url': profile_stats['store_url'] if profile_stats else None,
            'transactions_from_shop': transaction_totals['transactions_from_shop'],
            **order_totals,
            'total_revenue': order_totals['total_revenue'] or 0,
            'total_profit': order_totals['total_profit'] or 0,
            'profit_available': True,
            'weekly': {
                'week_start': week_start.strftime('%Y-%m-%d'),
                'week_end': week_end.strftime('%Y-%m-%d'),
                'revenue': weekly_revenue,
                'profit': weekly_profit,
                'orders': weekly_orders,
                'summary': {
                    'total_revenue': sum(row['value'] for row in weekly_revenue),
                    'total_profit': sum(row['value'] for row in weekly_profit),
                    'total_orders': sum(row['value'] for row in weekly_orders),
                },
            },
        }

    elif user.role == User.Role.SUB_AGENT:
        profile_stats = (
            AgentProfile.objects.filter(user=user)
            .values(
                'shop_name',
                'store_url',
                'parent_agent__shop_name',
                'parent_agent__user__username',
            )
            .first()
        )
        sub_agent_orders = Order.objects.filter(sub_agent=user)
        transaction_totals = Transaction.objects.filter(user=user).aggregate(
            total_transactions=Count('id'),
            transactions_from_shop=Count(
                'id',
                filter=Q(
                    transaction_type=Transaction.TransactionType.COMMISSION,
                    status=Transaction.Status.COMPLETED,
                    source=Transaction.Source.DATASELLING,
                ),
            ),
        )
        order_totals = sub_agent_orders.aggregate(
            total_orders=Count('id'),
            total_revenue=Sum(
                'customer_price',
                filter=Q(status=Order.Status.COMPLETED),
            ),
            total_profit=Sum(
                'sub_agent_profit', filter=Q(status=Order.Status.COMPLETED),
            ),
            pending_orders=Count('id', filter=Q(status=Order.Status.PENDING)),
            processing_orders=Count('id', filter=Q(status=Order.Status.PROCESSING)),
            delivered_orders=Count('id', filter=Q(status=Order.Status.DELIVERED)),
            completed_orders=Count('id', filter=Q(status=Order.Status.COMPLETED)),
            failed_orders=Count('id', filter=Q(status=Order.Status.FAILED)),
        )
        order_rows = list(
            sub_agent_orders.filter(
                created_at__gte=week_start_dt,
                created_at__lt=next_week_start_dt,
            )
            .annotate(day=TruncDate('created_at', tzinfo=current_timezone))
            .values('day')
            .annotate(
                orders=Count('id'),
                revenue=Sum(
                    'customer_price',
                    filter=Q(status=Order.Status.COMPLETED),
                ),
                profit=Sum(
                    'sub_agent_profit', filter=Q(status=Order.Status.COMPLETED),
                ),
            )
            .order_by()
        )
        weekly_revenue = weekly_series(order_rows, 'revenue')
        weekly_profit = weekly_series(order_rows, 'profit')
        weekly_orders = weekly_series(order_rows, 'orders', int)
        parent_agent = None
        if profile_stats:
            parent_agent = (
                profile_stats['parent_agent__shop_name']
                or profile_stats['parent_agent__user__username']
            )
        stats['total_transactions'] = transaction_totals['total_transactions']
        stats['sub_agent'] = {
            'shop_name': profile_stats['shop_name'] if profile_stats else None,
            'store_url': profile_stats['store_url'] if profile_stats else None,
            'parent_agent': parent_agent,
            'transactions_from_shop': transaction_totals['transactions_from_shop'],
            **order_totals,
            'total_revenue': order_totals['total_revenue'] or 0,
            'total_profit': order_totals['total_profit'] or 0,
            'profit_available': True,
            'weekly': {
                'week_start': week_start.strftime('%Y-%m-%d'),
                'week_end': week_end.strftime('%Y-%m-%d'),
                'revenue': weekly_revenue,
                'profit': weekly_profit,
                'orders': weekly_orders,
                'summary': {
                    'total_revenue': sum(row['value'] for row in weekly_revenue),
                    'total_profit': sum(row['value'] for row in weekly_profit),
                    'total_orders': sum(row['value'] for row in weekly_orders),
                },
            },
        }

    elif user.role == User.Role.CUSTOMER:
        customer_orders = Order.objects.filter(customer=user)
        transaction_totals = Transaction.objects.filter(user=user).aggregate(
            total_transactions=Count('id'),
            total_purchases=Count(
                'id',
                filter=Q(transaction_type=Transaction.TransactionType.PURCHASE),
            ),
        )
        order_totals = customer_orders.aggregate(
            total_orders=Count('id'),
            total_spent=Sum(
                'customer_price',
                filter=Q(status=Order.Status.COMPLETED),
            ),
        )
        order_rows = list(
            customer_orders.filter(
                created_at__gte=week_start_dt,
                created_at__lt=next_week_start_dt,
            )
            .annotate(day=TruncDate('created_at', tzinfo=current_timezone))
            .values('day')
            .annotate(
                orders=Count('id'),
                spending=Sum(
                    'customer_price',
                    filter=Q(status=Order.Status.COMPLETED),
                ),
            )
            .order_by()
        )
        weekly_spending = weekly_series(order_rows, 'spending')
        weekly_orders = weekly_series(order_rows, 'orders', int)
        stats['total_transactions'] = transaction_totals['total_transactions']
        stats['customer'] = {
            'total_purchases': transaction_totals['total_purchases'],
            'total_spent': order_totals['total_spent'] or 0,
            'total_orders': order_totals['total_orders'],
            'weekly': {
                'week_start': week_start.strftime('%Y-%m-%d'),
                'week_end': week_end.strftime('%Y-%m-%d'),
                'spending': weekly_spending,
                'orders': weekly_orders,
                'summary': {
                    'total_spending': sum(row['value'] for row in weekly_spending),
                    'total_orders': sum(row['value'] for row in weekly_orders),
                },
            },
        }

    else:
        stats['total_transactions'] = Transaction.objects.filter(user=user).count()

    return Response({'status': 'success', 'data': stats}, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_dashboard_stats_view(request):
    """
    Get dashboard statistics for current user.
    Different stats for admin, agent, and customer.
    Includes weekly data for graphs.
    """
    return _optimized_dashboard_stats_response(request)


# account/views.py

# ============================================================
# NOTICE VIEWS - Admin
# ============================================================

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def notice_list_create_view(request):
    """
    List all notices (admin) or active notices (users).
    Admin can create new notices.
    """
    
    # ✅ GET: List notices
    if request.method == 'GET':
        # Admin sees all notices
        if request.user.role == User.Role.ADMIN:
            notices = Notice.objects.all().order_by('-created_at')
            serializer = NoticeSerializer(notices, many=True)
            return Response({
                'status': 'success',
                'count': notices.count(),
                'data': serializer.data
            }, status=status.HTTP_200_OK)
        
        # Regular users see only active displayed notices
        else:
            notices = Notice.get_active_notices(request.user)
            serializer = NoticeSerializer(notices, many=True)
            return Response({
                'status': 'success',
                'count': notices.count(),
                'data': serializer.data
            }, status=status.HTTP_200_OK)
    
    # ✅ POST: Create notice (admin only)
    elif request.method == 'POST':
        if request.user.role != User.Role.ADMIN:
            return Response({
                'status': 'error',
                'message': 'Only admins can create notices.'
            }, status=status.HTTP_403_FORBIDDEN)
        
        serializer = NoticeSerializer(data=request.data)
        if serializer.is_valid():
            notice = serializer.save(created_by=request.user)
            return Response({
                'status': 'success',
                'message': 'Notice created successfully.',
                'data': NoticeSerializer(notice).data
            }, status=status.HTTP_201_CREATED)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def notice_detail_view(request, notice_id):
    """Get, update, or delete a notice (admin only for update/delete)."""
    
    notice = get_object_or_404(Notice, id=notice_id)
    
    # ✅ GET: Anyone can view
    if request.method == 'GET':
        serializer = NoticeSerializer(notice)
        return Response({
            'status': 'success',
            'data': serializer.data
        }, status=status.HTTP_200_OK)
    
    # ✅ PUT/PATCH/DELETE: Admin only
    if request.user.role != User.Role.ADMIN:
        return Response({
            'status': 'error',
            'message': 'Only admins can modify notices.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    if request.method in ['PUT', 'PATCH']:
        serializer = NoticeSerializer(
            notice,
            data=request.data,
            partial=request.method == 'PATCH'
        )
        if serializer.is_valid():
            serializer.save()
            return Response({
                'status': 'success',
                'message': 'Notice updated successfully.',
                'data': serializer.data
            }, status=status.HTTP_200_OK)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)
    
    elif request.method == 'DELETE':
        notice.delete()
        return Response({
            'status': 'success',
            'message': 'Notice deleted successfully.'
        }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def toggle_notice_display(request, notice_id):
    """
    Toggle notice display status (admin only).
    """
    if request.user.role != User.Role.ADMIN:
        return Response({
            'status': 'error',
            'message': 'Only admins can toggle notice display.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    notice = get_object_or_404(Notice, id=notice_id)
    notice.is_displayed = not notice.is_displayed
    notice.save()
    
    return Response({
        'status': 'success',
        'message': f"Notice {'displayed' if notice.is_displayed else 'hidden'} successfully.",
        'data': {
            'id': str(notice.id),
            'is_displayed': notice.is_displayed,
        }
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([AllowAny])  # ✅ Allow anyone to view
def get_active_notices_view(request):
    """
    Get active notices for the current user or public.
    Anyone can view active notices.
    """
    # ✅ If authenticated, pass user for role-based filtering
    user = request.user if request.user.is_authenticated else None
    notices = Notice.get_active_notices(user)
    serializer = NoticeSerializer(notices, many=True)
    
    return Response({
        'status': 'success',
        'count': notices.count(),
        'data': serializer.data
    }, status=status.HTTP_200_OK)

















# account/views.py

# ============================================================
# WITHDRAWAL VIEWS
# ============================================================

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def withdrawal_list_create_view(request):
    """
    List withdrawal requests or create a new one.
    - GET: List requests (admin: all, users: their own)
    - POST: Create a new withdrawal request
    """
    
    # ============================================================
    # GET - List withdrawals
    # ============================================================
    if request.method == 'GET':
        # Admin sees all, others see their own
        if request.user.role == User.Role.ADMIN:
            withdrawals = WithdrawalRequest.objects.select_related(
                'user', 'user__wallet', 'processed_by'
            ).all()
            
            # Filter by user
            user_id = request.query_params.get('user')
            if user_id:
                withdrawals = withdrawals.filter(user_id=user_id)
            
            # Filter by state
            state = request.query_params.get('status')
            if state:
                withdrawals = withdrawals.filter(status=state)
            
            # Filter by date range
            start_date = request.query_params.get('start_date')
            end_date = request.query_params.get('end_date')
            if start_date:
                withdrawals = withdrawals.filter(requested_at__gte=start_date)
            if end_date:
                withdrawals = withdrawals.filter(requested_at__lte=end_date)
        
        else:
            # Agents and sub-agents see only their own
            withdrawals = WithdrawalRequest.objects.select_related(
                'user', 'user__wallet', 'processed_by'
            ).filter(user=request.user)
        
        withdrawals = withdrawals.order_by('-requested_at')
        
        serializer = WithdrawalRequestSerializer(withdrawals, many=True)
        return Response({
            'status': 'success',
            'count': withdrawals.count(),
            'data': serializer.data
        }, status=status.HTTP_200_OK)
    
    # ============================================================
    # POST - Create withdrawal request
    # ============================================================
    elif request.method == 'POST':
        # Only agents and sub-agents can request withdrawals
        if request.user.role not in [User.Role.AGENT, User.Role.SUB_AGENT]:
            return Response({
                'status': 'error',
                'message': 'Only agents and sub-agents can request withdrawals.'
            }, status=status.HTTP_403_FORBIDDEN)
        
        serializer = WithdrawalRequestCreateSerializer(
            data=request.data,
            context={'request': request}
        )
        
        if serializer.is_valid():
            try:
                withdrawal = serializer.save()
            except DRFValidationError as exc:
                return Response({
                    'status': 'error',
                    'message': 'Withdrawal request could not be created.',
                    'errors': exc.detail,
                }, status=status.HTTP_400_BAD_REQUEST)
            return Response({
                'status': 'success',
                'message': 'Withdrawal request submitted successfully.',
                'data': WithdrawalRequestSerializer(withdrawal).data
            }, status=status.HTTP_201_CREATED)
        
        return Response({
            'status': 'error',
            'message': 'Validation failed.',
            'errors': serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def withdrawal_detail_view(request, withdrawal_id):
    """
    Get a specific withdrawal request.
    """
    withdrawal = get_object_or_404(
        WithdrawalRequest.objects.select_related('user', 'user__wallet', 'processed_by'),
        id=withdrawal_id,
    )
    
    # Check permissions
    if request.user.role != User.Role.ADMIN and withdrawal.user.id != request.user.id:
        return Response({
            'status': 'error',
            'message': 'You do not have permission to view this withdrawal request.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    serializer = WithdrawalRequestSerializer(withdrawal)
    return Response({
        'status': 'success',
        'data': serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def withdrawal_admin_update_view(request, withdrawal_id):
    """
    Admin update withdrawal status (process, complete, cancel, fail).
    """
    # Admin only
    if request.user.role != User.Role.ADMIN:
        return Response({
            'status': 'error',
            'message': 'Only admins can update withdrawal requests.'
        }, status=status.HTTP_403_FORBIDDEN)
    
    with db_transaction.atomic():
        withdrawal = get_object_or_404(
            WithdrawalRequest.objects.select_for_update(of=('self',)).select_related(
                'user', 'processed_by'
            ),
            id=withdrawal_id,
        )

        # Validate again after obtaining the row lock. This prevents two
        # administrators from completing the same request concurrently.
        serializer = WithdrawalRequestUpdateSerializer(
            withdrawal,
            data=request.data,
            partial=request.method == 'PATCH'
        )

        if not serializer.is_valid():
            return Response({
                'status': 'error',
                'message': 'Validation failed.',
                'errors': serializer.errors
            }, status=status.HTTP_400_BAD_REQUEST)

        new_status = serializer.validated_data.get('status', withdrawal.status)
        old_status = withdrawal.status
        now = timezone.now()

        if new_status == WithdrawalRequest.Status.PROCESSING:
            withdrawal.processed_at = withdrawal.processed_at or now
            withdrawal.processed_by = request.user

        elif new_status == WithdrawalRequest.Status.COMPLETED:
            if withdrawal.transaction_id:
                return Response({
                    'status': 'error',
                    'message': 'This withdrawal already has a payout transaction.'
                }, status=status.HTTP_400_BAD_REQUEST)

            try:
                wallet = Wallet.objects.select_for_update().get(user=withdrawal.user)
            except Wallet.DoesNotExist:
                return Response({
                    'status': 'error',
                    'message': 'User does not have a wallet.'
                }, status=status.HTTP_400_BAD_REQUEST)

            if wallet.balance < withdrawal.amount:
                return Response({
                    'status': 'error',
                    'message': (
                        f'Insufficient balance. Available: {wallet.balance} GHS, '
                        f'Requested: {withdrawal.amount} GHS.'
                    )
                }, status=status.HTTP_400_BAD_REQUEST)

            try:
                wallet.withdraw(withdrawal.amount)
            except ValidationError as exc:
                return Response({
                    'status': 'error',
                    'message': '; '.join(exc.messages)
                }, status=status.HTTP_400_BAD_REQUEST)

            withdrawal_transaction = Transaction.objects.create(
                user=withdrawal.user,
                amount=withdrawal.amount,
                transaction_type=Transaction.TransactionType.WITHDRAWAL,
                source=Transaction.Source.WALLET,
                description=(
                    f"Withdrawal request {str(withdrawal.id)[:8]} - "
                    f"{withdrawal.payment_method}"
                ),
                metadata={
                    'withdrawal_id': str(withdrawal.id),
                    'payment_method': withdrawal.payment_method,
                    'bank_name': withdrawal.bank_name,
                    'mobile_money_network': withdrawal.mobile_money_network,
                    'processed_by': str(request.user.id),
                    'balance_before': str(wallet.balance + withdrawal.amount),
                    'balance_after': str(wallet.balance),
                },
                status=Transaction.Status.COMPLETED
            )
            withdrawal.transaction = withdrawal_transaction
            withdrawal.processed_at = withdrawal.processed_at or now
            withdrawal.completed_at = now
            withdrawal.processed_by = request.user

        elif new_status in [
            WithdrawalRequest.Status.FAILED,
            WithdrawalRequest.Status.CANCELLED,
        ]:
            withdrawal.processed_at = withdrawal.processed_at or now
            withdrawal.processed_by = request.user

        withdrawal.status = new_status
        withdrawal.admin_notes = serializer.validated_data.get(
            'admin_notes', withdrawal.admin_notes
        )
        withdrawal.save()

        logger.info(
            f"Withdrawal {withdrawal.id} status updated: {old_status} → "
            f"{new_status} by {request.user.username}"
        )

        return Response({
            'status': 'success',
            'message': f'Withdrawal request {new_status.lower()} successfully.',
            'data': WithdrawalRequestSerializer(withdrawal).data
        }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def withdrawal_summary_view(request):
    """
    Get withdrawal summary for the current user or admin.
    """
    if request.user.role == User.Role.ADMIN:
        # Admin summary
        total_pending = WithdrawalRequest.objects.filter(status=WithdrawalRequest.Status.PENDING).count()
        total_processing = WithdrawalRequest.objects.filter(status=WithdrawalRequest.Status.PROCESSING).count()
        total_completed = WithdrawalRequest.objects.filter(status=WithdrawalRequest.Status.COMPLETED).count()
        total_failed = WithdrawalRequest.objects.filter(status=WithdrawalRequest.Status.FAILED).count()
        total_cancelled = WithdrawalRequest.objects.filter(status=WithdrawalRequest.Status.CANCELLED).count()
        total_amount_pending = WithdrawalRequest.objects.filter(
            status=WithdrawalRequest.Status.PENDING
        ).aggregate(total=Sum('amount'))['total'] or 0
        
        return Response({
            'status': 'success',
            'data': {
                'total_pending': total_pending,
                'total_processing': total_processing,
                'total_completed': total_completed,
                'total_failed': total_failed,
                'total_cancelled': total_cancelled,
                'total_amount_pending': total_amount_pending,
            }
        }, status=status.HTTP_200_OK)
    
    else:
        # User summary
        user_withdrawals = WithdrawalRequest.objects.filter(user=request.user)
        total_requests = user_withdrawals.count()
        total_pending = user_withdrawals.filter(status=WithdrawalRequest.Status.PENDING).count()
        total_processing = user_withdrawals.filter(status=WithdrawalRequest.Status.PROCESSING).count()
        total_completed = user_withdrawals.filter(status=WithdrawalRequest.Status.COMPLETED).count()
        total_failed = user_withdrawals.filter(status=WithdrawalRequest.Status.FAILED).count()
        total_amount = user_withdrawals.filter(
            status=WithdrawalRequest.Status.COMPLETED
        ).aggregate(total=Sum('amount'))['total'] or 0
        active_requests = user_withdrawals.filter(
            status__in=WithdrawalRequest.ACTIVE_STATUSES
        )
        pending_amount = active_requests.aggregate(
            total=Sum('amount')
        )['total'] or 0
        active_request = active_requests.order_by('-requested_at').first()
        
        wallet = getattr(request.user, 'wallet', None)
        
        return Response({
            'status': 'success',
            'data': {
                'total_requests': total_requests,
                'total_pending': total_pending,
                'total_processing': total_processing,
                'total_completed': total_completed,
                'total_failed': total_failed,
                'total_withdrawn': total_amount,
                'pending_amount': pending_amount,
                'wallet_balance': wallet.balance if wallet else 0,
                'has_active_request': active_request is not None,
                'active_request': (
                    WithdrawalRequestSerializer(active_request).data
                    if active_request else None
                ),
            }
        }, status=status.HTTP_200_OK)



        

































@api_view(['GET'])
@permission_classes([IsAuthenticated])
def agent_sub_agents_view(request):
    """Get all sub-agents under the authenticated agent."""

    if request.user.role != User.Role.AGENT:
        return Response({
            'status': 'error',
            'message': 'Only agents can view their sub-agents.'
        }, status=status.HTTP_403_FORBIDDEN)

    # Agent's own profile
    agent_profile = getattr(request.user, 'agent_profile', None)
    if not agent_profile:
        return Response({
            'status': 'success',
            'count': 0,
            'data': {'sub_agents': []}
        }, status=status.HTTP_200_OK)

    profiles = (
        AgentProfile.objects
        .filter(parent_agent=agent_profile, is_active=True)
        .select_related('user')
        .order_by('-created_at')
    )

    user_ids = [p.user_id for p in profiles]

    # Aggregate completed data sales per sub-agent.
    from data.models import Order as DataOrder

    data_sales = (
        DataOrder.objects
        .filter(sub_agent_id__in=user_ids, status=DataOrder.Status.COMPLETED)
        .values('sub_agent_id')
        .annotate(count=Count('id'), revenue=Sum('customer_price'))
    )
    data_map = {row['sub_agent_id']: row for row in data_sales}

    sub_agents = []
    for p in profiles:
        u = p.user
        d = data_map.get(u.id, {})
        sub_agents.append({
            'user_id': str(u.id),
            'username': u.username,
            'full_name': f"{u.first_name} {u.last_name}".strip(),
            'email': u.email,
            'phone_number': u.phone_number,
            'is_active': u.is_active,
            'date_joined': u.date_joined,
            'total_sales': d.get('count') or 0,
            'total_revenue': str(d.get('revenue') or 0),
        })

    return Response({
        'status': 'success',
        'count': len(sub_agents),
        'data': {'sub_agents': sub_agents}
    }, status=status.HTTP_200_OK)
