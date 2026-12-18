from rest_framework import serializers
from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.core.validators import EmailValidator
from django.db import transaction as db_transaction
from urllib.parse import urlparse
from .models import User, AgentProfile, Wallet, SiteSettings,Transaction,Notice,WithdrawalRequest
import re


import logging

logger = logging.getLogger(__name__)


def _is_official_whatsapp_url(value):
    parsed = urlparse(value or '')
    hostname = (parsed.hostname or '').lower()
    is_whatsapp_host = (
        hostname == 'whatsapp.com'
        or hostname.endswith('.whatsapp.com')
        or hostname == 'wa.me'
        or hostname.endswith('.wa.me')
    )
    return parsed.scheme == 'https' and is_whatsapp_host




class SiteSettingsSerializer(serializers.ModelSerializer):
    """Serializer for private site settings managed by administrators."""
    
    updated_by_username = serializers.CharField(source='updated_by.username', read_only=True, default=None)
    
    class Meta:
        model = SiteSettings
        fields = [
            'id',
            'agent_registration_fee',
            'sub_agent_registration_fee',
            'whatsapp_url',
            'ussd_code',
            'ussd_access_code',
            'customer_inactivity_days',
            'updated_by',
            'updated_by_username',
            'updated_at',
        ]
        read_only_fields = ['id', 'updated_by', 'updated_at']
    
    def validate_agent_registration_fee(self, value):
        if value < 0:
            raise serializers.ValidationError("Agent registration fee cannot be negative.")
        return value
    
    def validate_sub_agent_registration_fee(self, value):
        if value < 0:
            raise serializers.ValidationError("Sub-agent registration fee cannot be negative.")
        return value

    def validate_whatsapp_url(self, value):
        if not _is_official_whatsapp_url(value):
            raise serializers.ValidationError(
                "Enter a valid HTTPS WhatsApp link (whatsapp.com or wa.me)."
            )
        return value

    def validate_ussd_code(self, value):
        normalized = re.sub(r'\s+', '', value or '')
        if normalized and not re.fullmatch(r'\*(?:\d+\*)*\d+#', normalized):
            raise serializers.ValidationError(
                "Enter a valid USSD code such as *123# or *123*456#."
            )
        return normalized

    def validate_ussd_access_code(self, value):
        return (value or '').strip()

    def validate_customer_inactivity_days(self, value):
        if value < 1 or value > 3650:
            raise serializers.ValidationError(
                "Inactive time limit must be between 1 and 3650 days."
            )
        return value

    def validate(self, attrs):
        instance = self.instance
        ussd_code = attrs.get(
            'ussd_code',
            getattr(instance, 'ussd_code', '') if instance else '',
        )
        access_code = attrs.get(
            'ussd_access_code',
            getattr(instance, 'ussd_access_code', '') if instance else '',
        )

        if bool(ussd_code) != bool(access_code):
            raise serializers.ValidationError({
                'ussd_access_code': (
                    'The USSD code and access code must be configured together.'
                ),
            })
        return attrs
    
    def update(self, instance, validated_data):
        """Update settings and track who updated them."""
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            validated_data['updated_by'] = request.user
        return super().update(instance, validated_data)





class UserSerializer(serializers.ModelSerializer):
    """Base User serializer with role and basic info."""
    
    class Meta:
        model = User
        fields = [
            'id', 'username', 'email', 'phone_number', 
            'first_name', 'last_name', 'role', 
            'is_active', 'date_joined'
        ]
        read_only_fields = ['id', 'is_active', 'date_joined']


class UserStatusSerializer(serializers.Serializer):
    is_active = serializers.BooleanField()


class AgentProfileSerializer(serializers.ModelSerializer):
    """Serializer for Agent and Sub-Agent profiles."""
    
    user_id = serializers.UUIDField(source='user.id', read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    role = serializers.CharField(source='user.role', read_only=True)
    parent_agent_name = serializers.CharField(
        source='parent_agent.shop_name', 
        read_only=True,
        default=None
    )
    
    class Meta:
        model = AgentProfile
        fields = [
            'id', 'user_id', 'username', 'role',
            'shop_name', 'shop_description', 'store_url',
            'parent_agent', 'parent_agent_name',
            'is_active', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'store_url']


class WalletSerializer(serializers.ModelSerializer):
    """Serializer for user wallet."""
    
    user_id = serializers.UUIDField(source='user.id', read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    
    class Meta:
        model = Wallet
        fields = ['id', 'user_id', 'username', 'balance', 'created_at', 'updated_at']
        read_only_fields = ['id', 'balance', 'created_at', 'updated_at']












class TransactionSerializer(serializers.ModelSerializer):
    """Serializer for transactions."""
    
    user_id = serializers.SerializerMethodField()
    username = serializers.SerializerMethodField()
    
    class Meta:
        model = Transaction
        fields = [
            'id', 'user_id', 'username', 'amount', 
            'transaction_type', 'source', 'reference',
            'description', 'metadata', 'status',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def get_user_id(self, obj):
        return str(obj.user_id) if obj.user_id else None

    def get_username(self, obj):
        return obj.user.username if obj.user else None

class TransactionCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating transactions."""
    
    class Meta:
        model = Transaction
        fields = [
            'user', 'amount', 'transaction_type', 
            'source', 'description', 'metadata'
        ]
        extra_kwargs = {
            'user': {'required': True, 'allow_null': False},
        }
    
    def validate(self, data):
        user = data.get('user')
        amount = data.get('amount')
        transaction_type = data.get('transaction_type')
        
        # ✅ Allow REGISTRATION_FEE without wallet check
        if transaction_type == Transaction.TransactionType.REGISTRATION_FEE:
            # Registration fee doesn't need wallet balance check
            pass
        elif transaction_type in [Transaction.TransactionType.WITHDRAWAL,]:
            wallet = Wallet.objects.get(user=user)
            if wallet.balance < amount:
                raise serializers.ValidationError(
                    f"Insufficient balance. Available: ${wallet.balance}"
                )
        
        if amount <= 0:
            raise serializers.ValidationError("Amount must be greater than zero.")
        
        return data
    
    def create(self, validated_data):
        """Create transaction with reference and initial status."""
        validated_data['reference'] = f"TXN-{uuid.uuid4().hex[:12].upper()}"
        
        transaction_type = validated_data.get('transaction_type')
        
        # Set status based on transaction type
        if transaction_type == Transaction.TransactionType.DEPOSIT:
            validated_data['status'] = Transaction.Status.COMPLETED
        elif transaction_type == Transaction.TransactionType.WITHDRAWAL:
            validated_data['status'] = Transaction.Status.COMPLETED
        elif transaction_type == Transaction.TransactionType.PURCHASE:
            validated_data['status'] = Transaction.Status.PENDING
        elif transaction_type == Transaction.TransactionType.REFUND:
            validated_data['status'] = Transaction.Status.COMPLETED
        elif transaction_type == Transaction.TransactionType.COMMISSION:
            validated_data['status'] = Transaction.Status.COMPLETED
        else:
            validated_data['status'] = Transaction.Status.PENDING
        
        user = validated_data.get('user')
        amount = validated_data.get('amount')
        
        with db_transaction.atomic():
            transaction = super().create(validated_data)
            
            # Only update wallet for COMPLETED transactions
            if transaction.status == Transaction.Status.COMPLETED:
                if transaction_type == Transaction.TransactionType.WITHDRAWAL:
                    wallet = Wallet.objects.get(user=user)
                    wallet.withdraw(amount)
                elif transaction_type == Transaction.TransactionType.DEPOSIT:
                    wallet = Wallet.objects.get(user=user)
                    wallet.deposit(amount)
                elif transaction_type == Transaction.TransactionType.REFUND:
                    wallet = Wallet.objects.get(user=user)
                    wallet.deposit(amount)
                elif transaction_type == Transaction.TransactionType.COMMISSION:
                    wallet = Wallet.objects.get(user=user)
                    wallet.deposit(amount)
            
            return transaction
  

class RegisterSerializer(serializers.ModelSerializer):
    """Serializer for user registration."""
    
    password = serializers.CharField(
        write_only=True,
        required=True,
        validators=[validate_password]
    )
    password_confirm = serializers.CharField(write_only=True, required=True)
    shop_url = serializers.CharField(required=False, allow_blank=True)
    
    class Meta:
        model = User
        fields = [
            'username', 'email', 'phone_number', 
            'password', 'password_confirm',
            'first_name', 'last_name', 'role', 'shop_url'
        ]
    
    def validate(self, data):
        """Validate registration data."""
        # Check password match
        if data['password'] != data['password_confirm']:
            raise serializers.ValidationError({"password_confirm": "Passwords don't match."})
        
        # Phone number format validation (basic)
        phone = data.get('phone_number')
        if not re.match(r'^\+?1?\d{9,15}$', phone):
            raise serializers.ValidationError(
                {"phone_number": "Phone number must be in international format."}
            )
        
        # Email validation
        EmailValidator()(data['email'])
        
        # ✅ Case-insensitive username check
        username = data.get('username')
        if User.objects.filter(username__iexact=username).exists():
            raise serializers.ValidationError({"username": "Username already exists."})
        
        # ✅ Case-insensitive email check
        email = data.get('email')
        if User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError({"email": "Email already exists."})
        
        # Phone number check (already unique)
        if User.objects.filter(phone_number=data['phone_number']).exists():
            raise serializers.ValidationError({"phone_number": "Phone number already exists."})
        
        # ✅ Validate shop_url for agents and sub-agents
        role = data.get('role')
        shop_url = data.get('shop_url', '').strip().lower()
        
        if role in [User.Role.AGENT, User.Role.SUB_AGENT]:
            if not shop_url:
                raise serializers.ValidationError(
                    {"shop_url": "Shop URL is required for agents and sub-agents."}
                )
            
            # Validate shop_url format (only letters, numbers, hyphens)
            if not re.match(r'^[a-z0-9-]+$', shop_url):
                raise serializers.ValidationError(
                    {"shop_url": "Shop URL can only contain lowercase letters, numbers, and hyphens."}
                )
            
            # ✅ Check if shop_url is unique
            if AgentProfile.objects.filter(store_url=shop_url).exists():
                raise serializers.ValidationError(
                    {"shop_url": "This shop URL is already taken. Please choose another."}
                )
            
            # Store the cleaned shop_url
            data['shop_url'] = shop_url
        else:
            # Remove shop_url if not agent/sub-agent
            data.pop('shop_url', None)
        
        return data
    
    # def create(self, validated_data):
    #     """Create user with wallet."""
    #     validated_data.pop('password_confirm')
    #     password = validated_data.pop('password')
    #     shop_url = validated_data.pop('shop_url', None)
        
    #     validated_data['username'] = validated_data['username'].lower()
    #     validated_data['email'] = validated_data['email'].lower()
        
    #     role = validated_data.get('role')
    #     is_agent_or_sub_agent = role in [User.Role.AGENT, User.Role.SUB_AGENT]
        
    #     # ✅ Get parent agent context (if sub-agent is being created)
    #     # This could come from request context or from the agent creating the sub-agent
    #     parent_agent = None
        
    #     # If this is a sub-agent registration, check if there's a context agent
    #     if role == User.Role.SUB_AGENT:
    #         request = self.context.get('request')
    #         if request:
    #             # Check if user is registering through an agent's site
    #             context_user = getattr(request, 'context_user', None)
    #             if context_user and context_user.role == User.Role.AGENT:
    #                 parent_agent = context_user
    #             # OR check if parent_agent_id was passed in request
    #             parent_agent_id = self.context.get('parent_agent_id')
    #             if parent_agent_id:
    #                 try:
    #                     parent_agent = User.objects.get(id=parent_agent_id, role=User.Role.AGENT)
    #                 except User.DoesNotExist:
    #                     pass
        
    #     # ✅ If agent/sub-agent, set is_active=False until fee is paid
    #     if is_agent_or_sub_agent:
    #         validated_data['is_active'] = False
    #     else:
    #         validated_data['is_active'] = True
        
    #     with db_transaction.atomic():
    #         user = User.objects.create_user(**validated_data)
    #         user.set_password(password)
    #         user.save()
            
    #         Wallet.objects.create(user=user, balance=0.00)
            
    #         if is_agent_or_sub_agent:
    #             # ✅ Get registration fee amount
    #             from account.models import SiteSettings, AgentRegistrationFee
                
    #             if role == User.Role.AGENT:
    #                 # Agent fee is always the admin base fee
    #                 fee = SiteSettings.get_agent_fee()
    #                 parent_agent = None  # Agents don't have parent agents
                    
    #             else:  # SUB_AGENT
    #                 # ✅ Check if there's an agent registration fee override
    #                 if parent_agent:
    #                     agent_fee = AgentRegistrationFee.objects.filter(agent=parent_agent).first()
    #                     if agent_fee:
    #                         fee = agent_fee.fee  # Use agent's custom fee
    #                     else:
    #                         fee = SiteSettings.get_sub_agent_fee()  # Use admin base fee
    #                 else:
    #                     fee = SiteSettings.get_sub_agent_fee()
                
    #             AgentProfile.objects.create(
    #                 user=user,
    #                 shop_name=validated_data.get('shop_name', f"{user.username}'s Shop"),
    #                 shop_description="",
    #                 store_url=shop_url,
    #                 parent_agent=parent_agent.agent_profile if parent_agent else None,
    #                 registration_fee_paid=False,
    #                 registration_fee_amount=fee,
    #             )
            
    #         return user

    
    def create(self, validated_data):
        """Create user with wallet."""
        validated_data.pop('password_confirm')
        password = validated_data.pop('password')
        shop_url = validated_data.pop('shop_url', None)

        validated_data['username'] = validated_data['username'].lower()
        validated_data['email'] = validated_data['email'].lower()

        role = validated_data.get('role')
        is_agent_or_sub_agent = role in [User.Role.AGENT, User.Role.SUB_AGENT]

        # Get parent agent context (if sub-agent is being created)
        parent_agent = None
        if role == User.Role.SUB_AGENT:
            request = self.context.get('request')
            if request:
                context_user = getattr(request, 'context_user', None)
                if context_user and context_user.role == User.Role.AGENT:
                    parent_agent = context_user
                parent_agent_id = self.context.get('parent_agent_id')
                if parent_agent_id:
                    try:
                        parent_agent = User.objects.get(id=parent_agent_id, role=User.Role.AGENT)
                    except User.DoesNotExist:
                        pass

        # Determine fee BEFORE creating the user, so we know whether to
        # activate immediately (fee==0) or wait for payment.
        fee = None
        if is_agent_or_sub_agent:
            from account.models import SiteSettings, AgentRegistrationFee
            from decimal import Decimal as _D

            if role == User.Role.AGENT:
                fee = SiteSettings.get_agent_fee()
                parent_agent = None  # Agents don't have parent agents
            else:  # SUB_AGENT
                if parent_agent:
                    agent_fee = AgentRegistrationFee.objects.filter(agent=parent_agent).first()
                    fee = agent_fee.fee if agent_fee else SiteSettings.get_sub_agent_fee()
                else:
                    fee = SiteSettings.get_sub_agent_fee()

            fee = _D(str(fee)) if fee is not None else _D('0.00')

        fee_is_zero = is_agent_or_sub_agent and fee <= 0

        # Agents/sub-agents with a fee stay inactive until paid.
        # If fee == 0, activate immediately — no payment, no webhook.
        if is_agent_or_sub_agent and not fee_is_zero:
            validated_data['is_active'] = False
        else:
            validated_data['is_active'] = True
        

        with db_transaction.atomic():
            user = User.objects.create_user(**validated_data)
            user.set_password(password)
            user.save()

            Wallet.objects.create(user=user, balance=0.00)

            if is_agent_or_sub_agent:
                AgentProfile.objects.create(
                    user=user,
                    shop_name=validated_data.get('shop_name', f"{user.username}'s Shop"),
                    shop_description="",
                    store_url=shop_url,
                    parent_agent=parent_agent.agent_profile if parent_agent else None,
                    registration_fee_paid=fee_is_zero,          # ✅ auto-paid when 0
                    registration_fee_paid_at=(
                        __import__('django.utils', fromlist=['timezone']).timezone.now()
                        if fee_is_zero else None
                    ),
                    registration_fee_amount=fee,
                )

            return user



# class LoginSerializer(serializers.Serializer):
#     """Serializer for user login."""
    
#     username = serializers.CharField(required=False)
#     email = serializers.EmailField(required=False)
#     phone_number = serializers.CharField(required=False)
#     password = serializers.CharField(write_only=True, required=True)
    
#     def validate(self, data):
#         """Authenticate user using username, email, or phone."""
#         username = data.get('username')
#         email = data.get('email')
#         phone_number = data.get('phone_number')
#         password = data.get('password')
        
#         # Ensure at least one identifier is provided
#         if not any([username, email, phone_number]):
#             raise serializers.ValidationError(
#                 "Please provide username, email, or phone number."
#             )
        
#         # Find user by identifier
#         user = None
#         if username:
#             try:
#                 # ✅ Case-insensitive username lookup
#                 user = User.objects.get(username__iexact=username)
#             except User.DoesNotExist:
#                 pass
        
#         if not user and email:
#             try:
#                 # ✅ Case-insensitive email lookup
#                 user = User.objects.get(email__iexact=email)
#             except User.DoesNotExist:
#                 pass
        
#         if not user and phone_number:
#             try:
#                 user = User.objects.get(phone_number=phone_number)
#             except User.DoesNotExist:
#                 pass
        
#         if not user:
#             raise serializers.ValidationError("User not found.")
        
#         # Authenticate
#         auth_user = authenticate(username=user.username, password=password)
#         if not auth_user:
#             raise serializers.ValidationError("Invalid credentials.")
        
#         if not auth_user.is_active:
#             raise serializers.ValidationError("User account is inactive.")
        
#         # Update last login
#         user.last_login = timezone.now()
#         user.save(update_fields=['last_login'])
        
#         data['user'] = auth_user
#         return data

class LoginSerializer(serializers.Serializer):
    """Serializer for user login."""

    username = serializers.CharField(required=False)
    email = serializers.EmailField(required=False)
    phone_number = serializers.CharField(required=False)
    password = serializers.CharField(write_only=True, required=True)

    def validate(self, data):
        """Authenticate user using username, email, or phone."""
        username = data.get('username')
        email = data.get('email')
        phone_number = data.get('phone_number')
        password = data.get('password')

        if not any([username, email, phone_number]):
            raise serializers.ValidationError(
                "Please provide username, email, or phone number."
            )

        # ---- 1. Find user ----
        user = None
        if username:
            try:
                user = User.objects.get(username__iexact=username)
            except User.DoesNotExist:
                pass

        if not user and email:
            try:
                user = User.objects.get(email__iexact=email)
            except User.DoesNotExist:
                pass

        if not user and phone_number:
            try:
                user = User.objects.get(phone_number=phone_number)
            except User.DoesNotExist:
                pass

        if not user:
            raise serializers.ValidationError("User not found.")

        # ---- 2. Verify password directly ----
        # Do NOT use authenticate() here: Django's ModelBackend returns
        # None for is_active=False users even when the password is correct,
        # so the unpaid-agent branch below would never fire.
        if not user.check_password(password):
            raise serializers.ValidationError("Invalid credentials.")

        if user.is_suspended:
            raise serializers.ValidationError("User account is inactive.")

        # ---- 3. Unpaid agent check (password already verified) ----
        if not user.is_active:
            profile = getattr(user, 'agent_profile', None)
            if (
                user.role in (User.Role.AGENT, User.Role.SUB_AGENT)
                and profile is not None
                and not profile.registration_fee_paid
            ):
                raise serializers.ValidationError({
                    "code": "REGISTRATION_INCOMPLETE",
                    "message": (
                        "Your agent registration is incomplete. "
                        "Please complete payment to activate your account."
                    ),
                    "data": {
                        "user_id": str(user.id),
                        "role": user.role,
                    },
                })
            # Inactive for any other reason.
            raise serializers.ValidationError("User account is inactive.")

        # ---- 4. Success ----
        user.last_login = timezone.now()
        user.save(update_fields=['last_login'])

        data['user'] = user
        return data

class UserProfileSerializer(serializers.ModelSerializer):
    """Detailed user profile with wallet and agent profile."""
    
    wallet = WalletSerializer(read_only=True)
    agent_profile = AgentProfileSerializer(read_only=True)
    
    class Meta:
        model = User
        fields = [
            'id', 'username', 'email', 'phone_number',
            'first_name', 'last_name', 'role',
            'is_active', 'date_joined', 'last_login',
            'wallet', 'agent_profile'
        ]
        read_only_fields = ['id', 'is_active', 'date_joined', 'last_login']


class ChangePasswordSerializer(serializers.Serializer):
    """Serializer for password change."""
    
    old_password = serializers.CharField(write_only=True, required=True)
    new_password = serializers.CharField(
        write_only=True, 
        required=True,
        validators=[validate_password]
    )
    new_password_confirm = serializers.CharField(write_only=True, required=True)
    
    def validate(self, data):
        if data['new_password'] != data['new_password_confirm']:
            raise serializers.ValidationError(
                {"new_password_confirm": "Passwords don't match."}
            )
        return data


class PasswordResetRequestSerializer(serializers.Serializer):
    """Validate a password-reset email without exposing account state."""

    email = serializers.EmailField(max_length=254)

    def validate_email(self, value):
        return value.strip().lower()


class PasswordResetConfirmSerializer(serializers.Serializer):
    """Validate the token payload and matching replacement passwords."""

    uid = serializers.CharField(write_only=True)
    token = serializers.CharField(write_only=True)
    new_password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
    )
    new_password_confirm = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
    )

    def validate(self, data):
        if data['new_password'] != data['new_password_confirm']:
            raise serializers.ValidationError({
                'new_password_confirm': "Passwords don't match."
            })
        return data


class UserRoleUpdateSerializer(serializers.Serializer):
    """Serializer for updating user role."""
    
    role = serializers.ChoiceField(choices=User.Role.choices)
    
    def validate_role(self, value):
        """Validate role change."""
        # Admin can assign any role
        return value









# account/serializers.py

class NoticeSerializer(serializers.ModelSerializer):
    """Serializer for notices."""
    
    created_by_username = serializers.CharField(source='created_by.username', read_only=True)
    priority_label = serializers.CharField(source='get_priority_display', read_only=True)
    target_label = serializers.CharField(source='get_target_display', read_only=True)
    popup_type_label = serializers.CharField(source='get_popup_type_display', read_only=True)
    
    class Meta:
        model = Notice
        fields = [
            'id',
            'title',
            'message',
            'priority',
            'priority_label',
            'target',
            'target_label',
            'is_active',
            'is_displayed',
            'display_order',
            'popup_type',
            'popup_type_label',
            'link_text',
            'link_url',
            'created_by',
            'created_by_username',
            'created_at',
            'updated_at',
            'expires_at',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']

    def validate(self, attrs):
        instance = self.instance
        popup_type = attrs.get(
            'popup_type',
            getattr(instance, 'popup_type', Notice.PopupType.STANDARD),
        )
        priority = attrs.get(
            'priority',
            getattr(instance, 'priority', Notice.Priority.LOW),
        )
        link_url = attrs.get(
            'link_url',
            getattr(instance, 'link_url', '') if instance else '',
        )
        errors = {}
        if popup_type == Notice.PopupType.WHATSAPP_CHANNEL:
            if priority != Notice.Priority.URGENT:
                errors['priority'] = (
                    'WhatsApp channel notices must be enabled as popup alerts.'
                )
            if not link_url:
                errors['link_url'] = 'A WhatsApp channel link is required.'
            elif not _is_official_whatsapp_url(link_url):
                errors['link_url'] = (
                    'Enter a valid HTTPS WhatsApp link (whatsapp.com or wa.me).'
                )
            attrs['link_text'] = 'Join WhatsApp channel'

        if errors:
            raise serializers.ValidationError(errors)
        return attrs

















# account/serializers.py

class WithdrawalRequestSerializer(serializers.ModelSerializer):
    """Serializer for withdrawal requests."""
    
    username = serializers.CharField(source='user.username', read_only=True)
    user_email = serializers.CharField(source='user.email', read_only=True)
    user_role = serializers.CharField(source='user.role', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    processed_by_username = serializers.CharField(source='processed_by.username', read_only=True, default=None)
    wallet_balance = serializers.SerializerMethodField()
    wallet_updated_at = serializers.SerializerMethodField()
    balance_covers_request = serializers.SerializerMethodField()
    balance_after_payout = serializers.SerializerMethodField()
    
    class Meta:
        model = WithdrawalRequest
        fields = [
            'id',
            'user',
            'username',
            'user_email',
            'user_role',
            'amount',
            'status',
            'status_label',
            'bank_name',
            'account_number',
            'account_name',
            'mobile_money_network',
            'mobile_money_number',
            'payment_method',
            'notes',
            'admin_notes',
            'requested_at',
            'processed_at',
            'completed_at',
            'processed_by',
            'processed_by_username',
            'transaction',
            'wallet_balance',
            'wallet_updated_at',
            'balance_covers_request',
            'balance_after_payout',
        ]
        read_only_fields = ['id', 'user', 'status', 'requested_at', 'processed_at', 'completed_at', 'processed_by', 'transaction']

    @staticmethod
    def _wallet_for(obj):
        try:
            return obj.user.wallet
        except Wallet.DoesNotExist:
            return None

    def get_wallet_balance(self, obj):
        wallet = self._wallet_for(obj)
        return wallet.balance if wallet else None

    def get_wallet_updated_at(self, obj):
        wallet = self._wallet_for(obj)
        return wallet.updated_at if wallet else None

    def get_balance_covers_request(self, obj):
        wallet = self._wallet_for(obj)
        return bool(wallet and wallet.balance >= obj.amount)

    def get_balance_after_payout(self, obj):
        wallet = self._wallet_for(obj)
        if not wallet:
            return None
        return wallet.balance - obj.amount


class WithdrawalRequestCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating withdrawal requests."""
    
    class Meta:
        model = WithdrawalRequest
        fields = [
            'amount',
            'bank_name',
            'account_number',
            'account_name',
            'mobile_money_network',
            'mobile_money_number',
            'payment_method',
            'notes',
        ]
    
    def validate(self, data):
        user = self.context.get('request').user
        amount = data.get('amount')

        active_request = WithdrawalRequest.objects.filter(
            user=user,
            status__in=WithdrawalRequest.ACTIVE_STATUSES,
        ).order_by('-requested_at').first()
        if active_request:
            raise serializers.ValidationError({
                'non_field_errors': [
                    'You already have an active withdrawal request. '
                    'Please wait for it to be completed, failed, or cancelled before requesting again.'
                ],
                'active_request_id': [str(active_request.id)],
            })
        
        # ✅ Check minimum withdrawal amount
        if amount < 30:
            raise serializers.ValidationError(
                f"Minimum withdrawal amount is 30 GHS. You requested {amount} GHS."
            )
        
        # ✅ Check wallet balance
        wallet = getattr(user, 'wallet', None)
        if not wallet:
            raise serializers.ValidationError("User does not have a wallet.")
        
        if wallet.balance < amount:
            raise serializers.ValidationError(
                f"Insufficient balance. Available: {wallet.balance} GHS, Requested: {amount} GHS"
            )
        
        # ✅ Validate payment method details
        payment_method = data.get('payment_method')
        
        if payment_method == 'BANK':
            if not data.get('bank_name'):
                raise serializers.ValidationError({"bank_name": "Bank name is required for bank transfers."})
            if not data.get('account_number'):
                raise serializers.ValidationError({"account_number": "Account number is required for bank transfers."})
            if not data.get('account_name'):
                raise serializers.ValidationError({"account_name": "Account name is required for bank transfers."})
        
        elif payment_method == 'MOBILE_MONEY':
            if not data.get('mobile_money_network'):
                raise serializers.ValidationError({"mobile_money_network": "Mobile money network is required."})
            if not data.get('mobile_money_number'):
                raise serializers.ValidationError({"mobile_money_number": "Mobile money number is required."})
        
        return data
    
    def create(self, validated_data):
        request = self.context.get('request')
        user = request.user

        # Lock the user's wallet row so simultaneous requests from separate
        # tabs/devices cannot both pass the active-request and balance checks.
        with db_transaction.atomic():
            try:
                wallet = Wallet.objects.select_for_update().get(user=user)
            except Wallet.DoesNotExist:
                raise serializers.ValidationError('User does not have a wallet.')

            active_request = WithdrawalRequest.objects.filter(
                user=user,
                status__in=WithdrawalRequest.ACTIVE_STATUSES,
            ).order_by('-requested_at').first()
            if active_request:
                raise serializers.ValidationError({
                    'non_field_errors': [
                        'You already have an active withdrawal request. '
                        'Please wait for it to be completed, failed, or cancelled before requesting again.'
                    ],
                    'active_request_id': [str(active_request.id)],
                })

            amount = validated_data['amount']
            if wallet.balance < amount:
                raise serializers.ValidationError({
                    'amount': [
                        f'Insufficient balance. Available: {wallet.balance} GHS, '
                        f'Requested: {amount} GHS'
                    ]
                })

            withdrawal = WithdrawalRequest.objects.create(
                user=user,
                status=WithdrawalRequest.Status.PENDING,
                **validated_data
            )
        
        logger.info(f"Withdrawal request created for {user.username}: {withdrawal.amount} GHS")
        
        return withdrawal


class WithdrawalRequestUpdateSerializer(serializers.ModelSerializer):
    """Serializer for admin updating withdrawal requests."""
    
    class Meta:
        model = WithdrawalRequest
        fields = ['status', 'admin_notes']
    
    def validate(self, data):
        new_status = data.get('status')
        instance = self.instance

        if instance.status in {
            WithdrawalRequest.Status.COMPLETED,
            WithdrawalRequest.Status.FAILED,
            WithdrawalRequest.Status.CANCELLED,
        }:
            raise serializers.ValidationError(
                f'Cannot update a {instance.get_status_display().lower()} withdrawal.'
            )

        if not new_status or new_status == instance.status:
            return data

        allowed_transitions = {
            WithdrawalRequest.Status.PENDING: {
                WithdrawalRequest.Status.PROCESSING,
                WithdrawalRequest.Status.COMPLETED,
                WithdrawalRequest.Status.FAILED,
                WithdrawalRequest.Status.CANCELLED,
            },
            WithdrawalRequest.Status.PROCESSING: {
                WithdrawalRequest.Status.COMPLETED,
                WithdrawalRequest.Status.FAILED,
                WithdrawalRequest.Status.CANCELLED,
            },
        }

        if new_status not in allowed_transitions.get(instance.status, set()):
            raise serializers.ValidationError({
                'status': [
                    f'Cannot change a {instance.get_status_display().lower()} '
                    f'withdrawal to {dict(WithdrawalRequest.Status.choices).get(new_status, new_status)}.'
                ]
            })
        
        return data










# Import at bottom to avoid circular imports
import uuid
from django.utils import timezone









