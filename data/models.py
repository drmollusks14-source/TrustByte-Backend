# dataselling/models.py

from django.db import models
from django.core.validators import MaxValueValidator, MinValueValidator
from django.conf import settings
from account.models import Transaction
from decimal import Decimal
import uuid


class DataPackage(models.Model):
    """Digital data package for sale."""
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    network = models.CharField(max_length=100, db_index=True)
    size_gb = models.DecimalField(max_digits=5, decimal_places=2)
    
    # Admin global prices
    base_price_customer = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0.01)]
    )
    base_price_agent = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0.01)]
    )
    
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_packages'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'data_packages'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['network']),
            models.Index(fields=['is_active']),
            models.Index(fields=['created_at']),
        ]
    
    def __str__(self):
        return f"{self.network} - {self.size_gb} GB"


class PackagePricing(models.Model):
    """Price overrides for agents and sub-agents."""
    
    class PriceType(models.TextChoices):
        ADMIN_AGENT_CUSTOM = 'ADMIN_AGENT_CUSTOM', 'Admin Custom Price for Agent'
        AGENT_CUSTOMER_PRICE = 'AGENT_CUSTOMER_PRICE', "Agent's Customer Price"
        AGENT_SUB_BASE_PRICE = 'AGENT_SUB_BASE_PRICE', "Agent's Base Price for Sub-Agents"
        AGENT_SUB_CUSTOM_PRICE = 'AGENT_SUB_CUSTOM_PRICE', "Agent's Custom Price for Sub-Agent"
        SUB_AGENT_CUSTOMER_PRICE = 'SUB_AGENT_CUSTOMER_PRICE', "Sub-Agent's Customer Price"
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    package = models.ForeignKey(
        DataPackage,
        on_delete=models.CASCADE,
        related_name='pricing_overrides'
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='package_pricing'
    )
    set_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='set_package_pricing'
    )
    
    price_type = models.CharField(max_length=30, choices=PriceType.choices, db_index=True)
    price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))] 
    )
    notes = models.TextField(blank=True) 
    
    # Audit
    previous_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'package_pricing'
        indexes = [
            models.Index(fields=['package', 'user']),
            models.Index(fields=['price_type']),
            models.Index(fields=['created_at']),
            models.Index(fields=['package', 'price_type']),
            models.Index(fields=['user', 'price_type']),
            models.Index(fields=['package', 'user', 'price_type']),
        ]
        unique_together = [['package', 'user', 'price_type']]
    
    def __str__(self):
        return f"{self.package.network} - {self.user.username} - {self.price_type}: ${self.price}"


class PriceAuditLog(models.Model):
    """Minimal audit log for price changes."""
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    pricing = models.ForeignKey(
        PackagePricing,
        on_delete=models.CASCADE,
        related_name='audit_logs'
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='price_audits'
    )
    old_price = models.DecimalField(max_digits=10, decimal_places=2)
    new_price = models.DecimalField(max_digits=10, decimal_places=2)
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'price_audit_logs'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['pricing', 'created_at']),
        ]
    
    def __str__(self):
        return f"{self.pricing} - ${self.old_price} → ${self.new_price}"
    



class Recipient(models.Model):
    """Saved recipients for easy purchasing (family, friends, etc.)."""
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='saved_recipients'
    )
    name = models.CharField(max_length=100)
    phone_number = models.CharField(max_length=20)
    network = models.CharField(max_length=100, blank=True)  # Optional: MTN, Vodafone, etc.

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'recipients'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'created_at']),
            models.Index(fields=['user', 'phone_number']),
            models.Index(fields=['is_active']),
            models.Index(fields=['user', 'is_active', 'created_at']),
        ]
        # Ensure a user doesn't save the same phone number twice
        unique_together = [['user', 'phone_number']]
    
    def __str__(self):
        return f"{self.name} - {self.phone_number} ({self.user.username})"
    





class Order(models.Model):
    """Customer order for a data package."""
    
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        PROCESSING = 'PROCESSING', 'Processing'
        WAITING = 'WAITING', 'Waiting'
        UNVERIFIED = 'UNVERIFIED', 'Unverified'
        DELIVERED = 'DELIVERED', 'Delivered'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'
        REFUNDED = 'REFUNDED', 'Refunded'
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    # Relationships
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='data_orders',
        null=True,
        blank=True,
    )
    package = models.ForeignKey(
        DataPackage,
        on_delete=models.PROTECT,
        related_name='orders'
    )
    agent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agent_data_orders'
    )
    sub_agent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sub_agent_data_orders'
    )
    recipient = models.ForeignKey(
        Recipient,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders'
    )
    
    # Recipient details (denormalized for history)
    recipient_name = models.CharField(max_length=100, blank=True)
    recipient_phone = models.CharField(max_length=20, blank=True)

    # Guest checkout identity. The raw access token is returned once to the
    # browser; only its keyed hash is stored here.
    guest_name = models.CharField(max_length=100, null=True, blank=True)
    guest_email = models.EmailField(null=True, blank=True)
    guest_phone = models.CharField(max_length=20, null=True, blank=True)
    guest_access_token_hash = models.CharField(max_length=64, null=True, blank=True)
    
    # Pricing
    customer_price = models.DecimalField(max_digits=10, decimal_places=2)
    agent_base_price = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    sub_agent_base_price = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    
    # Profits
    agent_profit = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    sub_agent_profit = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    
    # Transaction link
    transaction = models.ForeignKey(
        'account.Transaction',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='data_orders'
    )
    
    # Status
    status = models.CharField(
        max_length=20, 
        choices=Status.choices, 
        default=Status.PENDING,
        db_index=True
    )
    
    # Payment status (mirrored from Transaction for quick access)
    payment_status = models.CharField(
        max_length=20,
        choices=Transaction.Status.choices,
        default=Transaction.Status.PENDING,
        db_index=True
    )
    
    # Provider details
    provider = models.ForeignKey(
        'DataServiceProvider',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders'
    )
    provider_response = models.JSONField(default=dict, blank=True)
    
    # Admin retry/refund tracking
    retry_count = models.PositiveIntegerField(default=0)
    last_retry_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    
    # Delivery
    delivery_details = models.JSONField(default=dict, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    
    # Metadata
    metadata = models.JSONField(default=dict, blank=True)
    failure_reason = models.TextField(blank=True)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'data_orders'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['customer', 'created_at']),
            models.Index(fields=['agent']),
            models.Index(fields=['sub_agent']),
            models.Index(fields=['status']),
            models.Index(fields=['payment_status']),
            models.Index(fields=['package']),
            models.Index(fields=['created_at']),
            models.Index(fields=['agent', 'status', 'created_at']),
            models.Index(fields=['sub_agent', 'status', 'created_at']),
            models.Index(fields=['customer', 'status', 'created_at']),
            models.Index(fields=['guest_access_token_hash', 'created_at']),
            models.Index(fields=['payment_status', 'created_at']),
            models.Index(fields=['agent', 'created_at']),
            models.Index(fields=['sub_agent', 'created_at']),
        ]
    
    def __str__(self):
        customer_label = (
            self.customer.username
            if self.customer
            else self.guest_phone or self.guest_email or 'Guest'
        )
        return f"Order {self.id} - {customer_label} - {self.package.network} {self.package.size_gb}GB"
    






class OrderStatusLog(models.Model):
    """Track order status changes."""
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='status_logs'
    )
    status = models.CharField(max_length=20, choices=Order.Status.choices)
    notes = models.TextField(blank=True)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='order_status_changes'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'order_status_logs'
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['order', 'created_at']),
            models.Index(fields=['order', 'status']),
        ]
    
    def __str__(self):
        return f"{self.order.id} - {self.status} at {self.created_at}"











class DataServiceProvider(models.Model):
    """Data service provider configuration."""
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, unique=True, db_index=True)
    api_url = models.URLField(max_length=500)
    api_key = models.CharField(max_length=500)  # Django's encryption will handle this
    
    # Example: {"mtn": "mtn", "telecel": "TELECEL", "airteltigo": "AIRTELTIGO_ISHARE"}
    network_mappings = models.JSONField(default=dict, help_text="Example: {\"mtn\": \"mtn\", \"telecel\": \"TELECEL\", \"airteltigo\": \"AIRTELTIGO_ISHARE\"}")
    
    # Example: {"timeout": 30, "retry_count": 3}
    settings = models.JSONField(default=dict, blank=True)
    
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'data_service_providers'
        ordering = ['name']
        indexes = [
            models.Index(fields=['name']),
            models.Index(fields=['is_active']),
        ]
    
    def __str__(self):
        return f"{self.name} ({'Active' if self.is_active else 'Inactive'})"
    





class NetworkProviderConfig(models.Model):
    """Assign which provider handles which network."""
    
    class Network(models.TextChoices):
        MTN = 'mtn', 'MTN'
        TELECEL = 'telecel', 'Telecel'
        AIRTELTIGO = 'airteltigo', 'AirtelTigo'
        MTN_MASHUP = 'mtn_mashup', 'MTN Mashup'
        MASHUP = 'mashup', 'Mashup'
        AT_BIGTIME = 'at_bigtime', 'AirtelTigo BigTime'
        MTN_EXPRESS = 'mtn_express', 'MTN Express'
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    network = models.CharField(max_length=50, choices=Network.choices, unique=True, db_index=True)
    provider = models.ForeignKey(
        DataServiceProvider,
        on_delete=models.PROTECT,
        related_name='network_configs'
    )


    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'network_provider_configs'
        ordering = ['network']
        indexes = [
            models.Index(fields=['network']),
            models.Index(fields=['provider']),
            models.Index(fields=['is_active']),
        ]
    
    def __str__(self):
        return f"{self.network} → {self.provider.name}"
    
    def get_network_key(self):
        """Get the network key to use for this provider."""

        return self.provider.network_mappings.get(self.network, self.network)


class UtilityProviderConfig(models.Model):
    """Assign each utility service to an independently configurable provider."""

    class ServiceType(models.TextChoices):
        ECG = 'ecg', 'ECG prepaid electricity'
        GOTV = 'gotv', 'GOtv'
        DSTV = 'dstv', 'DSTV'
        STARTIMES = 'startimes', 'StarTimes'
        WATER = 'water', 'Ghana Water'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service_type = models.CharField(
        max_length=20,
        choices=ServiceType.choices,
        unique=True,
        db_index=True,
    )
    provider = models.ForeignKey(
        DataServiceProvider,
        on_delete=models.PROTECT,
        related_name='utility_configs',
    )
    endpoint_url = models.URLField(max_length=500)
    provider_service_type = models.CharField(
        max_length=50,
        blank=True,
        help_text='Provider-specific service key. Defaults to service_type.',
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'utility_provider_configs'
        ordering = ['service_type']
        indexes = [
            models.Index(fields=['service_type', 'is_active']),
            models.Index(fields=['provider']),
        ]

    def __str__(self):
        return f'{self.get_service_type_display()} → {self.provider.name}'

    def get_service_key(self):
        return self.provider_service_type or self.service_type


class UtilityOrder(models.Model):
    """A customer payment for electricity, TV, or water service."""

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending payment'
        PROCESSING = 'PROCESSING', 'Processing'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'
        REFUND_REQUIRED = 'REFUND_REQUIRED', 'Refund required'
        REFUNDED = 'REFUNDED', 'Refunded'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='utility_orders',
    )
    agent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agent_utility_orders',
    )
    sub_agent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sub_agent_utility_orders',
    )
    service_type = models.CharField(
        max_length=20,
        choices=UtilityProviderConfig.ServiceType.choices,
        db_index=True,
    )
    recipient = models.CharField(max_length=100)
    phone_number = models.CharField(max_length=20, blank=True)
    customer_name = models.CharField(max_length=200)
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal('0.01')),
            MaxValueValidator(Decimal('5000.00')),
        ],
    )
    guest_name = models.CharField(max_length=100, blank=True)
    guest_access_token_hash = models.CharField(max_length=64, null=True, blank=True)
    transaction = models.ForeignKey(
        'account.Transaction',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='utility_orders',
    )
    payment_status = models.CharField(
        max_length=20,
        choices=Transaction.Status.choices,
        default=Transaction.Status.PENDING,
        db_index=True,
    )
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    provider = models.ForeignKey(
        DataServiceProvider,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='utility_orders',
    )
    provider_reference = models.CharField(max_length=200, blank=True, db_index=True)
    provider_response = models.JSONField(default=dict, blank=True)
    commission_rate = models.DecimalField(
        max_digits=8,
        decimal_places=6,
        default=Decimal('0.000000'),
    )
    commission_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    provider_attempt_count = models.PositiveIntegerField(default=0)
    last_provider_attempt_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
 
    class Meta:
        db_table = 'utility_orders'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['customer', 'created_at']),
            models.Index(fields=['guest_access_token_hash', 'created_at']),
            models.Index(fields=['agent', 'created_at']),
            models.Index(fields=['sub_agent', 'created_at']),
            models.Index(fields=['service_type', 'status', 'created_at']),
            models.Index(fields=['payment_status', 'created_at']),
        ]

    def __str__(self):
        return f'{self.get_service_type_display()} {self.recipient} - {self.status}'
