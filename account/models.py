from django.db import models
from django.contrib.auth.models import AbstractUser
from django.core.validators import MinValueValidator
from django.utils.text import slugify
from django.core.exceptions import ValidationError
from django.core.cache import cache
import uuid
from decimal import Decimal
# Create your models here.


   
class User(AbstractUser):
    """Custom User model with role-based authentication."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    class Role(models.TextChoices):
        ADMIN = 'ADMIN', 'Admin'
        AGENT = 'AGENT', 'Agent'
        SUB_AGENT = 'SUB_AGENT', 'Sub Agent'
        CUSTOMER = 'CUSTOMER', 'Customer'
    
    # Override email to make it required and unique
    email = models.EmailField(unique=True)
    phone_number = models.CharField(max_length=20, unique=True)
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.CUSTOMER)
    
    # Track when user becomes active/inactive
    is_active = models.BooleanField(default=True)
    is_suspended = models.BooleanField(default=False, editable=False)
    date_joined = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    # Required fields for AbstractUser
    USERNAME_FIELD = 'username'
    REQUIRED_FIELDS = ['email', 'phone_number']
    
    class Meta:
        db_table = 'users'
        indexes = [
            models.Index(fields=['email']),
            models.Index(fields=['phone_number']),
            models.Index(fields=['role']),
        ]
    
    def __str__(self):
        return f"{self.username} ({self.role})"
    
    def clean(self):
        super().clean()
        if not self.username:
            raise ValidationError({'username': 'Username is required.'})
        if not self.email:
            raise ValidationError({'email': 'Email is required.'})
        if not self.phone_number:
            raise ValidationError({'phone_number': 'Phone number is required.'})


class AgentProfile(models.Model):
    """Profile for agents and sub-agents."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    user = models.OneToOneField(
        User, 
        on_delete=models.CASCADE, 
        related_name='agent_profile'
    )
    shop_name = models.CharField(max_length=100, db_index=True)
    shop_description = models.TextField(blank=True)
    store_url = models.SlugField(
        max_length=100, 
        unique=True, 
        blank=True,
        help_text="Auto-generated from shop_name if not provided"
    )
    parent_agent = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sub_agents',
        limit_choices_to={'user__role': User.Role.AGENT},
        help_text="Only required for sub-agents. Must be an Agent."
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    registration_fee_paid = models.BooleanField(default=False)
    registration_fee_paid_at = models.DateTimeField(null=True, blank=True)
    registration_fee_amount = models.DecimalField(  
        max_digits=10, 
        decimal_places=2, 
        null=True, 
        blank=True,
        help_text="The registration fee amount paid or required"
    )
    
    class Meta:
        db_table = 'agent_profiles'
        indexes = [
            models.Index(fields=['shop_name']),
            models.Index(fields=['store_url']),
            models.Index(fields=['parent_agent']),
            models.Index(fields=['is_active']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'parent_agent'],
                condition=models.Q(parent_agent__isnull=False),
                name='unique_subagent_per_agent'
            )
        ]
    
    def __str__(self):
        return f"{self.shop_name} - {self.user.username}"
    
    def save(self, *args, **kwargs):
        """Auto-generate store_url if not provided."""
        if not self.store_url:
            base_slug = slugify(self.shop_name)
            # Ensure uniqueness
            unique_slug = base_slug
            counter = 1
            while AgentProfile.objects.filter(store_url=unique_slug).exclude(pk=self.pk).exists():
                unique_slug = f"{base_slug}-{counter}"
                counter += 1
            self.store_url = unique_slug
        
        # Validation: Sub-agents must have a parent_agent
        if self.user.role == User.Role.SUB_AGENT and not self.parent_agent:
            raise ValidationError({"parent_agent": "Sub-agents must have a parent agent."})
        
        # Validation: Agents cannot have a parent_agent
        if self.user.role == User.Role.AGENT and self.parent_agent:
            raise ValidationError({"parent_agent": "Agents cannot have a parent agent."})
        
        # Validation: Only AGENT or SUB_AGENT can have a profile
        if self.user.role not in [User.Role.AGENT, User.Role.SUB_AGENT]:
            raise ValidationError({"user": "Only Agents and Sub-agents can have a profile."})
        
        super().save(*args, **kwargs)
    
    @property
    def is_agent(self):
        return self.user.role == User.Role.AGENT
    
    @property
    def is_sub_agent(self):
        return self.user.role == User.Role.SUB_AGENT




class AgentRegistrationFee(models.Model):
    """
    Agent-specific registration fee for sub-agents.
    Agents can increase the base fee to earn profit.
    """
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='sub_agent_registration_fees',
        limit_choices_to={'role': User.Role.AGENT}
    )
    fee = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="The registration fee this agent charges for sub-agents"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'agent_registration_fees'
        indexes = [
            models.Index(fields=['agent']),
        ]
        # Only one fee per agent
        unique_together = ['agent']
    
    def __str__(self):
        return f"{self.agent.username} - Sub-Agent Fee: {self.fee}"




class SiteSettings(models.Model):
    """Site-wide configurable settings."""

    CACHE_KEY = 'account:site-settings:private:v3'
    PUBLIC_CACHE_KEY = 'account:site-settings:public:v2'
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    # Registration fees
    agent_registration_fee = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        default=20.00,
        help_text="Registration fee for new agents"
    )
    sub_agent_registration_fee = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        default=15.00,
        help_text="Registration fee for new sub-agents"
    )

    whatsapp_url = models.URLField(
        max_length=500,
        default='https://chat.whatsapp.com/LTaaIBgg7Hb7TRuLOyZDw7',
        help_text="Destination used by the site's floating WhatsApp button",
    )

    ussd_code = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text="Public USSD code customers can dial to buy, for example *123#",
    )
    ussd_access_code = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text="Access code customers enter after dialing the configured USSD code",
    )

    customer_inactivity_days = models.PositiveIntegerField(
        default=14,
        validators=[MinValueValidator(1)],
        help_text=(
            "A customer is inactive when their most recent qualifying order "
            "is older than this number of days"
        ),
    )
    
    # Timestamps
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_settings'
    )
    
    class Meta:
        db_table = 'site_settings'
        verbose_name = 'Site Setting'
        verbose_name_plural = 'Site Settings'
    
    def __str__(self):
        return f"Site Settings (Agent: {self.agent_registration_fee}, Sub-Agent: {self.sub_agent_registration_fee})"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        cache.delete_many([self.CACHE_KEY, self.PUBLIC_CACHE_KEY])

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        cache.delete_many([self.CACHE_KEY, self.PUBLIC_CACHE_KEY])
        return result
    
    @classmethod
    def get_settings(cls):
        """Get or create site settings singleton."""
        settings, _ = cls.objects.select_related('updated_by').get_or_create(id=1)
        return settings
    
    @classmethod
    def get_agent_fee(cls):
        return cls.get_settings().agent_registration_fee
    
    @classmethod
    def get_sub_agent_fee(cls):
        return cls.get_settings().sub_agent_registration_fee


    

class Wallet(models.Model):
    """User wallet for financial balance."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='wallet'
    )
    balance = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0.00,
        validators=[MinValueValidator(Decimal('0.01'))]
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'wallets'
        indexes = [
            models.Index(fields=['balance']),
        ]
    
    def __str__(self):
        return f"{self.user.username} - ${self.balance}"
    
    def deposit(self, amount):
        """Add amount to wallet."""
        if amount <= 0:
            raise ValidationError("Deposit amount must be positive.")
        self.balance += amount
        self.save(update_fields=['balance', 'updated_at'])
        return self.balance
    
    def withdraw(self, amount):
        """Subtract amount from wallet."""
        if amount <= 0:
            raise ValidationError("Withdrawal amount must be positive.")
        if self.balance < amount:
            raise ValidationError("Insufficient balance.")
        self.balance -= amount
        self.save(update_fields=['balance', 'updated_at'])
        return self.balance
    
    def has_sufficient_balance(self, amount):
        """Check if wallet has enough balance."""
        return self.balance >= amount


class Transaction(models.Model):
    """Track all financial transactions."""
    
    class TransactionType(models.TextChoices):
        DEPOSIT = 'DEPOSIT', 'Deposit'
        WITHDRAWAL = 'WITHDRAWAL', 'Withdrawal'
        PURCHASE = 'PURCHASE', 'Purchase'
        REFUND = 'REFUND', 'Refund'
        COMMISSION = 'COMMISSION', 'Commission'
        TRANSFER = 'TRANSFER', 'Transfer'
        REGISTRATION_FEE = 'REGISTRATION_FEE', 'Registration Fee'
    
    class Source(models.TextChoices):
        DATASELLING = 'DATASELLING', 'Data Selling'
        UTILITIES = 'UTILITIES', 'Utilities'
        WALLET = 'WALLET', 'Wallet'
        REGISTRATION = 'REGISTRATION', 'Registration'
    
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'
        CANCELLED = 'CANCELLED', 'Cancelled'
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='transactions',
        null=True,
        blank=True,
    )
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))]
    )
    transaction_type = models.CharField(max_length=20, choices=TransactionType.choices)
    source = models.CharField(max_length=20, choices=Source.choices)
    reference = models.CharField(max_length=100, unique=True, db_index=True)
    description = models.CharField(max_length=255, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'transactions'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'created_at']),
            models.Index(fields=['reference']),
            models.Index(fields=['status']),
            models.Index(fields=['transaction_type']),
            models.Index(fields=['source']),
            models.Index(fields=['user', 'source']),
            models.Index(fields=['user', 'status']),
        ]
    
    def __str__(self):
        user_label = self.user.username if self.user else 'Guest'
        return f"{self.reference} - {user_label} - ${self.amount}"
    
    def save(self, *args, **kwargs):
        """Auto-generate reference if not provided."""
        if not self.reference:
            self.reference = f"TXN-{uuid.uuid4().hex[:12].upper()}"
        super().save(*args, **kwargs)
    
    @property
    def is_completed(self):
        return self.status == self.Status.COMPLETED
    
    @property
    def is_pending(self):
        return self.status == self.Status.PENDING














class Notice(models.Model):
    """System notices for users."""
    
    class Priority(models.TextChoices):
        LOW = 'LOW', 'Low'
        MEDIUM = 'MEDIUM', 'Medium'
        HIGH = 'HIGH', 'High'
        URGENT = 'URGENT', 'Urgent'
    
    class Target(models.TextChoices):
        ALL = 'ALL', 'All Users'
        AGENTS = 'AGENTS', 'Agents Only'
        SUB_AGENTS = 'SUB_AGENTS', 'Sub-Agents Only'
        CUSTOMERS = 'CUSTOMERS', 'Customers Only'
        AGENTS_AND_SUB = 'AGENTS_AND_SUB', 'Agents & Sub-Agents'

    class PopupType(models.TextChoices):
        STANDARD = 'STANDARD', 'Standard'
        WHATSAPP_CHANNEL = 'WHATSAPP_CHANNEL', 'WhatsApp Channel'
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    # Content
    title = models.CharField(max_length=200)
    message = models.TextField()
    priority = models.CharField(max_length=10, choices=Priority.choices, default=Priority.LOW)
    target = models.CharField(max_length=20, choices=Target.choices, default=Target.ALL)
    
    # Display settings
    is_active = models.BooleanField(default=True)
    is_displayed = models.BooleanField(default=False)  # Admin sets this to show/hide
    display_order = models.PositiveIntegerField(default=0)  # Order on page
    popup_type = models.CharField(
        max_length=20,
        choices=PopupType.choices,
        default=PopupType.STANDARD,
    )
    
    # Optional: link
    link_text = models.CharField(max_length=100, blank=True)
    link_url = models.URLField(blank=True)
    
    # Timestamps
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_notices'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        db_table = 'notices'
        ordering = ['-display_order', '-created_at']
        indexes = [
            models.Index(fields=['is_active']),
            models.Index(fields=['is_displayed']),
            models.Index(fields=['target']),
            models.Index(fields=['created_at']),
        ]
    
    def __str__(self):
        return f"{self.title} ({self.get_target_display()})"
    
    @classmethod
    def get_active_notices(cls, user=None):
        """Get active notices for a user."""
        from django.utils import timezone
        from django.db import models
        
        queryset = cls.objects.filter(
            is_active=True,
            is_displayed=True
        )
        
        # Filter by expiration
        queryset = queryset.filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gte=timezone.now())
        )
        
        # ✅ If no user, return all notices (for unauthenticated users)
        if not user:
            return queryset.filter(target=Notice.Target.ALL)
        
        # ✅ Filter by target based on user role
        if user.role == User.Role.ADMIN:
            queryset = queryset.filter(target__in=[Notice.Target.ALL])
        elif user.role == User.Role.AGENT:
            queryset = queryset.filter(
                target__in=[Notice.Target.ALL, Notice.Target.AGENTS, Notice.Target.AGENTS_AND_SUB]
            )
        elif user.role == User.Role.SUB_AGENT:
            queryset = queryset.filter(
                target__in=[Notice.Target.ALL, Notice.Target.SUB_AGENTS, Notice.Target.AGENTS_AND_SUB]
            )
        else:  # CUSTOMER
            queryset = queryset.filter(
                target__in=[Notice.Target.ALL, Notice.Target.CUSTOMERS]
            )
        
        return queryset.order_by('display_order', '-created_at')



    





class WithdrawalRequest(models.Model):
    """Withdrawal requests from agents and sub-agents."""
    
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        PROCESSING = 'PROCESSING', 'Processing'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'
        CANCELLED = 'CANCELLED', 'Cancelled'

    ACTIVE_STATUSES = (Status.PENDING, Status.PROCESSING)
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    # Relationships
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='withdrawal_requests'
    )
    
    # Amount
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('30.00'))]  # ✅ Minimum 30 GHS
    )
    
    # Status
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True
    )
    
    # Withdrawal details
    bank_name = models.CharField(max_length=100, blank=True)
    account_number = models.CharField(max_length=50, blank=True)
    account_name = models.CharField(max_length=200, blank=True)
    mobile_money_network = models.CharField(max_length=50, blank=True)  # MTN, Telecel, AirtelTigo
    mobile_money_number = models.CharField(max_length=20, blank=True)
    payment_method = models.CharField(max_length=20, choices=[
        ('BANK', 'Bank Transfer'),
        ('MOBILE_MONEY', 'Mobile Money'),
    ], default='MOBILE_MONEY')
    
    # Notes
    notes = models.TextField(blank=True)
    admin_notes = models.TextField(blank=True)
    
    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    requested_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    
    # Audit
    processed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='processed_withdrawals'
    )
    
    # Transaction link
    transaction = models.ForeignKey(
        'Transaction',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='withdrawal_requests'
    )
    
    class Meta:
        db_table = 'withdrawal_requests'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'status']),
            models.Index(fields=['status']),
            models.Index(fields=['created_at']),
        ]
    
    def __str__(self):
        return f"{self.user.username} - ${self.amount} - {self.status}"
