from rest_framework import serializers
from django.db import transaction
from django.core.validators import MinValueValidator
from decimal import Decimal
from .models import (
    DataPackage, 
    PackagePricing, 
    PriceAuditLog, 
    Order, 
    OrderStatusLog,
    Recipient
)
from account.models import User,AgentProfile,Transaction
from .guest_utils import normalize_guest_phone
from .provider_status import (
    DATAPLUG_MANAGED_ORDER_FIELDS, is_dataplug, provider_reference, reported_order_status, saved_provider_status,
)


def _agent_package_cost(package, agent):
    """Return the authoritative amount an agent pays for a package."""
    return PackagePricing.objects.filter(
        package=package,
        user=agent,
        price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM,
    ).values_list('price', flat=True).first() or package.base_price_agent


def validate_package_pricing_assignment(*, package, user, price_type, price, request_user):
    """Validate a pricing write against the same hierarchy used at checkout."""
    price = Decimal(str(price))

    if price <= 0:
        raise serializers.ValidationError("Price must be greater than zero.")

    if price_type == PackagePricing.PriceType.ADMIN_AGENT_CUSTOM:
        if request_user.role != User.Role.ADMIN:
            raise serializers.ValidationError("Only admin can set custom prices for agents.")

    elif price_type == PackagePricing.PriceType.AGENT_CUSTOMER_PRICE:
        min_price = Decimal(str(_agent_package_cost(package, user)))
        if price < min_price:
            raise serializers.ValidationError(
                f"Price cannot be below the admin price for this agent (${min_price})"
            )
        if request_user.id != user.id and request_user.role != User.Role.ADMIN:
            raise serializers.ValidationError("You can only set your own customer price.")
        if user.role != User.Role.AGENT:
            raise serializers.ValidationError("Only agents can set customer prices.")

    elif price_type == PackagePricing.PriceType.AGENT_SUB_BASE_PRICE:
        min_price = Decimal(str(_agent_package_cost(package, user)))
        if price < min_price:
            raise serializers.ValidationError(
                f"Price cannot be below the admin price for this agent (${min_price})"
            )
        if request_user.id != user.id and request_user.role != User.Role.ADMIN:
            raise serializers.ValidationError("You can only set prices for yourself.")
        if user.role != User.Role.AGENT:
            raise serializers.ValidationError("Only agents can set sub-agent base prices.")

    elif price_type == PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE:
        if request_user.role not in (User.Role.AGENT, User.Role.ADMIN):
            raise serializers.ValidationError("Only agents can set custom sub-agent prices.")

        sub_agent_profile = AgentProfile.objects.filter(
            user=user,
            is_active=True,
        ).select_related('parent_agent__user').first()
        if not sub_agent_profile or not sub_agent_profile.parent_agent_id:
            raise serializers.ValidationError("This sub-agent has no active parent agent.")

        owner_agent = sub_agent_profile.parent_agent.user
        if request_user.role == User.Role.AGENT and owner_agent.id != request_user.id:
            raise serializers.ValidationError("You can only set prices for your sub-agents.")

        agent_base = PackagePricing.objects.filter(
            package=package,
            user=owner_agent,
            price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE,
        ).values_list('price', flat=True).first()
        min_price = Decimal(str(
            agent_base if agent_base is not None
            else _agent_package_cost(package, owner_agent)
        ))
        if price < min_price:
            raise serializers.ValidationError(
                f"Price cannot be below the agent's base price for sub-agents (${min_price})"
            )

    elif price_type == PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE:
        profile = getattr(user, 'agent_profile', None)
        agent = profile.parent_agent.user if profile and profile.parent_agent_id else None
        if not agent:
            raise serializers.ValidationError("Sub-agent has no parent agent.")

        sub_base = PackagePricing.objects.filter(
            package=package,
            user=user,
            price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE,
        ).values_list('price', flat=True).first()
        if sub_base is None:
            sub_base = PackagePricing.objects.filter(
                package=package,
                user=agent,
                price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE,
            ).values_list('price', flat=True).first()
        min_price = Decimal(str(
            sub_base if sub_base is not None else _agent_package_cost(package, agent)
        ))

        if price < min_price:
            raise serializers.ValidationError(
                f"Price cannot be below your agent's base price (${min_price})"
            )
        if request_user.id != user.id and request_user.role != User.Role.ADMIN:
            raise serializers.ValidationError("You can only set your own customer price.")
        if user.role != User.Role.SUB_AGENT:
            raise serializers.ValidationError("Only sub-agents can set customer prices.")

    else:
        raise serializers.ValidationError("Unsupported price type.")

    return price


def calculate_storefront_order_pricing(package, request):
    """Return the server-authoritative customer price and profit split."""
    context_user = getattr(request, 'context_user', None)
    context_type = getattr(request, 'context_type', None)

    zero = Decimal('0.00')
    result = {
        'customer_price': package.base_price_customer,
        'agent': None,
        'sub_agent': None,
        'agent_base_price': package.base_price_customer,
        'sub_agent_base_price': zero,
        'agent_profit': zero,
        'sub_agent_profit': zero,
        'source_context': 'main_site',
    }

    if not context_user or context_type not in (User.Role.AGENT, User.Role.SUB_AGENT):
        return result

    if context_type == User.Role.AGENT:
        prices = {
            row.price_type: row.price
            for row in PackagePricing.objects.filter(
                package=package,
                user=context_user,
                price_type__in=(
                    PackagePricing.PriceType.ADMIN_AGENT_CUSTOM,
                    PackagePricing.PriceType.AGENT_CUSTOMER_PRICE,
                ),
            ).only('price_type', 'price')
        }
        agent_base = prices.get(
            PackagePricing.PriceType.ADMIN_AGENT_CUSTOM,
            package.base_price_agent,
        )
        customer_price = prices.get(
            PackagePricing.PriceType.AGENT_CUSTOMER_PRICE,
            agent_base,
        )
        result.update({
            'customer_price': customer_price,
            'agent': context_user,
            'agent_base_price': agent_base,
            'agent_profit': customer_price - agent_base,
            'source_context': 'agent_site',
        })
        return result

    profile = getattr(request, 'context_profile', None)
    if profile is None:
        profile = getattr(context_user, 'agent_profile', None)
    parent_agent = profile.parent_agent.user if profile and profile.parent_agent_id else None
    if parent_agent is None:
        raise serializers.ValidationError('This sub-agent store has no parent agent.')

    rows = PackagePricing.objects.filter(
        package=package,
        user_id__in=(context_user.id, parent_agent.id),
        price_type__in=(
            PackagePricing.PriceType.ADMIN_AGENT_CUSTOM,
            PackagePricing.PriceType.AGENT_SUB_BASE_PRICE,
            PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE,
            PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE,
        ),
    ).only('user_id', 'price_type', 'price')
    prices = {(row.user_id, row.price_type): row.price for row in rows}

    agent_base = prices.get(
        (parent_agent.id, PackagePricing.PriceType.ADMIN_AGENT_CUSTOM),
        package.base_price_agent,
    )
    sub_agent_base = prices.get(
        (context_user.id, PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE),
    ) or prices.get(
        (parent_agent.id, PackagePricing.PriceType.AGENT_SUB_BASE_PRICE),
    ) or agent_base
    customer_price = prices.get(
        (context_user.id, PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE),
        sub_agent_base,
    )

    result.update({
        'customer_price': customer_price,
        'agent': parent_agent,
        'sub_agent': context_user,
        'agent_base_price': agent_base,
        'sub_agent_base_price': sub_agent_base,
        'agent_profit': sub_agent_base - agent_base,
        'sub_agent_profit': customer_price - sub_agent_base,
        'source_context': 'sub_agent_site',
    })
    return result


# ==================== RECIPIENT SERIALIZERS ====================

class RecipientSerializer(serializers.ModelSerializer):
    """Serializer for saved recipients."""
    
    user_id = serializers.UUIDField(source='user.id', read_only=True)
    
    class Meta:
        model = Recipient
        fields = [
            'id', 'user_id', 'name', 'phone_number', 
            'network', 'is_active', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'user_id', 'created_at', 'updated_at']


class RecipientCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating recipients."""
    
    class Meta:
        model = Recipient
        fields = ['name', 'phone_number', 'network']
    
    def validate(self, data):
        # Check if user already has this phone number saved
        user = self.context.get('request').user
        if Recipient.objects.filter(user=user, phone_number=data['phone_number']).exists():
            raise serializers.ValidationError(
                {"phone_number": "You already have this phone number saved."}
            )
        return data


# ==================== DATA PACKAGE SERIALIZERS ====================

class DataPackageSerializer(serializers.ModelSerializer):
    """Serializer for data packages."""
    
    created_by_username = serializers.CharField(source='created_by.username', read_only=True)
    
    class Meta:
        model = DataPackage
        fields = [
            'id', 'network', 'size_gb', 
            'base_price_customer', 'base_price_agent',
            'is_active', 'created_by', 'created_by_username',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']


class DataPackageCreateSerializer(serializers.ModelSerializer):
    """Serializer for admin creating data packages."""
    
    class Meta:
        model = DataPackage
        fields = [
            'network', 'size_gb', 
            'base_price_customer', 'base_price_agent'
        ]
    

    
    def create(self, validated_data):
        validated_data['created_by'] = self.context.get('request').user
        return super().create(validated_data)


class DataPackageUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating data packages."""
    
    class Meta:
        model = DataPackage
        fields = [
            'network', 'size_gb', 
            'base_price_customer', 'base_price_agent',
            'is_active'
        ]




# ==================== PACKAGE PRICING SERIALIZERS ====================

class PackagePricingSerializer(serializers.ModelSerializer):
    """Serializer for package pricing overrides."""
    
    package_name = serializers.CharField(source='package.network', read_only=True)
    package_size = serializers.DecimalField(source='package.size_gb', read_only=True,max_digits=10,decimal_places=2,)
    username = serializers.CharField(source='user.username', read_only=True)
    set_by_username = serializers.CharField(source='set_by.username', read_only=True)
    
    class Meta:
        model = PackagePricing
        fields = [
            'id', 'package', 'package_name', 'package_size',
            'user', 'username', 'set_by', 'set_by_username',
            'price_type', 'price', 'notes',
            'previous_price', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'previous_price', 'created_at', 'updated_at']



class PackagePricingCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating or updating price overrides."""
    
    class Meta:
        model = PackagePricing
        fields = ['package', 'user', 'price_type', 'price', 'notes']
        validators = []
    
    def validate_price(self, value):
        from decimal import Decimal
        try:
            return Decimal(str(value))
        except:
            raise serializers.ValidationError("Price must be a valid number.")
    
    def validate(self, data):
        data['price'] = validate_package_pricing_assignment(
            package=data['package'],
            user=data['user'],
            price_type=data['price_type'],
            price=data['price'],
            request_user=self.context.get('request').user,
        )
        return data
    

    def create(self, validated_data):
        # Get previous price BEFORE update_or_create (proper audit)
        old_price = None
        existing = PackagePricing.objects.filter(
            package=validated_data['package'],
            user=validated_data['user'],
            price_type=validated_data['price_type'],
        ).first()
        if existing:
            old_price = existing.price

        pricing, created = PackagePricing.objects.update_or_create(
            package=validated_data['package'],
            user=validated_data['user'],
            price_type=validated_data['price_type'],
            defaults={
                'price': validated_data['price'],
                'notes': validated_data.get('notes', ''),
                'set_by': self.context.get('request').user,
                'previous_price': old_price,
            }
        )

        if not created and old_price is not None:
            PriceAuditLog.objects.create(
                pricing=pricing,
                changed_by=self.context.get('request').user,
                old_price=old_price,
                new_price=pricing.price,
                reason=validated_data.get('notes', ''),
            )

        return pricing

    


class PackagePricingUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating price overrides."""
    
    class Meta:
        model = PackagePricing
        fields = ['price', 'notes']

    def validate(self, data):
        price = data.get('price', self.instance.price)
        data['price'] = validate_package_pricing_assignment(
            package=self.instance.package,
            user=self.instance.user,
            price_type=self.instance.price_type,
            price=price,
            request_user=self.context.get('request').user,
        )
        return data
    
    def update(self, instance, validated_data):
        request_user = self.context.get('request').user
        old_price = instance.price
        new_price = validated_data.get('price', instance.price)
        
        # Store old price for audit
        validated_data['previous_price'] = old_price
        
        # Update the instance
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        
        # Create audit log
        if new_price != old_price:
            PriceAuditLog.objects.create(
                pricing=instance,
                changed_by=request_user,
                old_price=old_price,
                new_price=new_price,
                reason=validated_data.get('notes', '')
            )
        
        return instance


class BulkPackagePricingUpdateSerializer(serializers.Serializer):
    """Serializer for updating multiple package prices at once."""
    
    prices = PackagePricingUpdateSerializer(many=True)
    
    def update(self, instances, validated_data):
        updated = []
        for instance, data in zip(instances, validated_data.get('prices', [])):
            serializer = PackagePricingUpdateSerializer(
                instance, 
                data=data, 
                context=self.context
            )
            if serializer.is_valid(raise_exception=True):
                updated.append(serializer.save())
        return updated






class FulfillmentStatusMixin:
    def to_representation(self, instance):
        data = super().to_representation(instance)
        fulfillment = reported_order_status(instance)
        data['status'] = fulfillment
        if 'status_display' in data:
            data['status_display'] = dict(Order.Status.choices).get(fulfillment, fulfillment)
        if fulfillment not in (Order.Status.DELIVERED, Order.Status.COMPLETED) and 'delivered_at' in data:
            data['delivered_at'] = None
        return data


class OrderSerializer(FulfillmentStatusMixin, serializers.ModelSerializer):
    """Base Order serializer with expected and actual profit."""
    
    customer_username = serializers.SerializerMethodField()
    is_guest = serializers.SerializerMethodField()
    package_name = serializers.CharField(source='package.network', read_only=True)
    package_size = serializers.DecimalField(source='package.size_gb', max_digits=5, decimal_places=2, read_only=True)
    agent_username = serializers.CharField(source='agent.username', read_only=True, default=None)
    sub_agent_username = serializers.CharField(source='sub_agent.username', read_only=True, default=None)
    
    # ✅ Actual profit from commission transaction (if any)
    actual_agent_profit = serializers.SerializerMethodField()
    actual_sub_agent_profit = serializers.SerializerMethodField()
    
    class Meta:
        model = Order
        fields = [
            'id', 'customer', 'customer_username', 'is_guest',
            'guest_name', 'guest_email', 'guest_phone',
            'package', 'package_name', 'package_size',
            'agent', 'agent_username',
            'sub_agent', 'sub_agent_username',
            'customer_price', 'agent_base_price', 'sub_agent_base_price',
            'agent_profit',  # Expected profit (calculated at order creation)
            'sub_agent_profit',  # Expected profit (calculated at order creation)
            'actual_agent_profit',  # ✅ Actual profit from transaction
            'actual_sub_agent_profit',  # ✅ Actual profit from transaction
            'transaction', 'status', 'payment_status',
            'delivery_details', 'delivered_at',
            'metadata', 'failure_reason',
            'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'guest_name', 'guest_email', 'guest_phone', 'delivery_details',
            'created_at', 'updated_at',
        ]

    def get_extra_kwargs(self):
        kwargs = super().get_extra_kwargs()
        if isinstance(self.instance, Order) and is_dataplug(self.instance.provider):
            for name in DATAPLUG_MANAGED_ORDER_FIELDS:
                kwargs.setdefault(name, {})['read_only'] = True
        return kwargs

    def get_customer_username(self, obj):
        return obj.customer.username if obj.customer else None

    def get_is_guest(self, obj):
        return obj.customer_id is None
    
    def get_actual_agent_profit(self, obj):
        """Get actual agent profit from commission transaction."""
        if obj.agent and obj.transaction:
            # Find the commission transaction for this order
            commission = Transaction.objects.filter(
                user=obj.agent,
                transaction_type=Transaction.TransactionType.COMMISSION,
                metadata__order_id=str(obj.id),
                status=Transaction.Status.COMPLETED
            ).first()
            if commission:
                return commission.amount
        return None
    
    def get_actual_sub_agent_profit(self, obj):
        """Get actual sub-agent profit from commission transaction."""
        if obj.sub_agent and obj.transaction:
            commission = Transaction.objects.filter(
                user=obj.sub_agent,
                transaction_type=Transaction.TransactionType.COMMISSION,
                metadata__order_id=str(obj.id),
                status=Transaction.Status.COMPLETED
            ).first()
            if commission:
                return commission.amount
        return None



class OrderCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating orders with context-aware agent/sub-agent detection."""
    
    recipient_id = serializers.UUIDField(required=False, allow_null=True)
    recipient_name = serializers.CharField(required=False, allow_blank=True)
    recipient_phone = serializers.CharField(required=False, allow_blank=True)
    
    class Meta:
        model = Order
        fields = [
            'package', 'customer_price',
            'recipient_id', 'recipient_name', 'recipient_phone',
            'metadata'
        ]
    
    def validate(self, data):
        package = data['package']
        customer_price = data['customer_price']
        request = self.context.get('request')
        customer = request.user
        
        # Get context from middleware
        context_user = getattr(request, 'context_user', None)
        context_type = getattr(request, 'context_type', None)
        
        recipient_id = data.get('recipient_id')
        
        # Validate recipient if provided
        if recipient_id:
            try:
                recipient = Recipient.objects.get(id=recipient_id, user=customer)
                data['recipient'] = recipient
            except Recipient.DoesNotExist:
                raise serializers.ValidationError(
                    {"recipient_id": "Recipient not found or does not belong to you."}
                )
        
        # Initialize variables
        agent = None
        sub_agent = None
        agent_base_price = None
        sub_agent_base_price = None
        agent_profit = 0.00
        sub_agent_profit = 0.00
        source_context = 'main_site'
        
        # ============================================================
        # DETERMINE AGENT/SUB-AGENT BASED ON USER ROLE + CONTEXT
        # ============================================================
        
        # CASE 1: User is an AGENT
        if customer.role == User.Role.AGENT:
            agent = customer
            source_context = 'agent_self'
            
            # Agent's cost is admin's base price for agents
            agent_base_price = package.base_price_agent
            
            # Check if admin set custom price for this agent
            admin_agent_custom = PackagePricing.objects.filter(
                package=package,
                user=agent,
                price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM
            ).first()
            
            if admin_agent_custom:
                agent_base_price = admin_agent_custom.price
            
            # Agent profit = customer_price - agent_base_price
            agent_profit = customer_price - agent_base_price
        
        # CASE 2: User is a SUB_AGENT
        elif customer.role == User.Role.SUB_AGENT:
            sub_agent = customer
            source_context = 'sub_agent_self'
            
            # Get parent agent
            agent = customer.agent_profile.parent_agent.user if hasattr(customer, 'agent_profile') and customer.agent_profile else None
            
            if not agent:
                raise serializers.ValidationError("Sub-agent has no parent agent.")
            
            # Get sub-agent's base price from agent
            sub_agent_custom = PackagePricing.objects.filter(
                package=package,
                user=sub_agent,
                price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE
            ).first()
            
            if sub_agent_custom:
                sub_agent_base_price = sub_agent_custom.price
            else:
                # Check agent's general sub-agent base price
                agent_sub_base = PackagePricing.objects.filter(
                    package=package,
                    user=agent,
                    price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE
                ).first()
                
                sub_agent_base_price = agent_sub_base.price if agent_sub_base else package.base_price_agent
            
            # Agent's base price (admin's price for agent)
            agent_base_price = package.base_price_agent
            
            # Check if admin set custom price for agent
            admin_agent_custom = PackagePricing.objects.filter(
                package=package,
                user=agent,
                price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM
            ).first()
            
            if admin_agent_custom:
                agent_base_price = admin_agent_custom.price
            
            # Calculate profits
            sub_agent_profit = customer_price - sub_agent_base_price
            agent_profit = sub_agent_base_price - agent_base_price
        
        # CASE 3: User is a CUSTOMER
        elif customer.role == User.Role.CUSTOMER:
            
            # Check if customer is buying from an agent's site (context)
            if context_type == 'AGENT' and context_user:
                # Customer buying from an agent's site
                agent = context_user
                source_context = 'agent_site'
                
                # Agent's cost is admin's base price for agents
                agent_base_price = package.base_price_agent
                
                # Check if admin set custom price for this agent
                admin_agent_custom = PackagePricing.objects.filter(
                    package=package,
                    user=agent,
                    price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM
                ).first()
                
                if admin_agent_custom:
                    agent_base_price = admin_agent_custom.price
                
                # Agent profit = customer_price - agent_base_price
                agent_profit = customer_price - agent_base_price
                
            elif context_type == 'SUB_AGENT' and context_user:
                # Customer buying from a sub-agent's site
                sub_agent = context_user
                source_context = 'sub_agent_site'
                
                # Get parent agent
                agent = sub_agent.agent_profile.parent_agent.user if hasattr(sub_agent, 'agent_profile') and sub_agent.agent_profile else None
                
                if not agent:
                    raise serializers.ValidationError("Sub-agent has no parent agent.")
                
                # Get sub-agent's base price from agent
                sub_agent_custom = PackagePricing.objects.filter(
                    package=package,
                    user=sub_agent,
                    price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE
                ).first()
                
                if sub_agent_custom:
                    sub_agent_base_price = sub_agent_custom.price
                else:
                    # Check agent's general sub-agent base price
                    agent_sub_base = PackagePricing.objects.filter(
                        package=package,
                        user=agent,
                        price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE
                    ).first()
                    
                    sub_agent_base_price = agent_sub_base.price if agent_sub_base else package.base_price_agent
                
                # Agent's base price (admin's price for agent)
                agent_base_price = package.base_price_agent
                
                # Check if admin set custom price for agent
                admin_agent_custom = PackagePricing.objects.filter(
                    package=package,
                    user=agent,
                    price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM
                ).first()
                
                if admin_agent_custom:
                    agent_base_price = admin_agent_custom.price
                
                # Calculate profits
                sub_agent_profit = customer_price - sub_agent_base_price
                agent_profit = sub_agent_base_price - agent_base_price
                
            else:
                # Customer buying from main site - no agent/sub-agent
                source_context = 'main_site'
                agent_base_price = package.base_price_customer
                # No profits
        
        # CASE 4: User is ADMIN
        elif customer.role == User.Role.ADMIN:
            # Admin buying - no agent/sub-agent involved
            source_context = 'admin_purchase'
            agent_base_price = package.base_price_customer
            
            # ✅ Admin can also buy from agent/sub-agent context
            if context_type == 'AGENT' and context_user:
                agent = context_user
                source_context = 'admin_agent_site'
                agent_base_price = package.base_price_agent
                
                # Check if admin set custom price for this agent
                admin_agent_custom = PackagePricing.objects.filter(
                    package=package,
                    user=agent,
                    price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM
                ).first()
                
                if admin_agent_custom:
                    agent_base_price = admin_agent_custom.price
                
                agent_profit = customer_price - agent_base_price
            
            elif context_type == 'SUB_AGENT' and context_user:
                sub_agent = context_user
                source_context = 'admin_sub_agent_site'
                
                agent = sub_agent.agent_profile.parent_agent.user if hasattr(sub_agent, 'agent_profile') and sub_agent.agent_profile else None
                
                if not agent:
                    raise serializers.ValidationError("Sub-agent has no parent agent.")
                
                # Get sub-agent's base price
                sub_agent_custom = PackagePricing.objects.filter(
                    package=package,
                    user=sub_agent,
                    price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE
                ).first()
                
                if sub_agent_custom:
                    sub_agent_base_price = sub_agent_custom.price
                else:
                    agent_sub_base = PackagePricing.objects.filter(
                        package=package,
                        user=agent,
                        price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE
                    ).first()
                    sub_agent_base_price = agent_sub_base.price if agent_sub_base else package.base_price_agent
                
                agent_base_price = package.base_price_agent
                
                admin_agent_custom = PackagePricing.objects.filter(
                    package=package,
                    user=agent,
                    price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM
                ).first()
                
                if admin_agent_custom:
                    agent_base_price = admin_agent_custom.price
                
                sub_agent_profit = customer_price - sub_agent_base_price
                agent_profit = sub_agent_base_price - agent_base_price
        
        
        # Store calculated values
        data['agent'] = agent
        data['sub_agent'] = sub_agent
        data['agent_base_price'] = agent_base_price or 0.00
        data['sub_agent_base_price'] = sub_agent_base_price or 0.00
        data['agent_profit'] = agent_profit or 0.00
        data['sub_agent_profit'] = sub_agent_profit or 0.00
        
        # Store source context in metadata
        metadata = data.get('metadata', {})
        metadata['source_context'] = source_context
        if context_user:
            metadata['context_user_id'] = str(context_user.id)
            metadata['context_user_role'] = context_user.role
        data['metadata'] = metadata
        
        return data
    
    def create(self, validated_data):
        request_user = self.context.get('request').user
        
        # Extract recipient data
        recipient_id = validated_data.pop('recipient_id', None)
        recipient_name = validated_data.pop('recipient_name', '')
        recipient_phone = validated_data.pop('recipient_phone', '')
        recipient = validated_data.pop('recipient', None)
        
        # If recipient is provided, use their details
        if recipient:
            recipient_name = recipient.name
            recipient_phone = recipient.phone_number
        
        # Set recipient details on order
        validated_data['recipient_name'] = recipient_name
        validated_data['recipient_phone'] = recipient_phone
        
        # Set default status
        validated_data['status'] = Order.Status.PENDING
        validated_data['customer'] = request_user
        
        # Create order with transaction
        with transaction.atomic():
            order = Order.objects.create(**validated_data)
            
            # Create order status log
            OrderStatusLog.objects.create(
                order=order,
                status=Order.Status.PENDING,
                notes="Order placed",
                changed_by=request_user
            )
            
            return order
 

class GuestOrderCreateSerializer(serializers.ModelSerializer):
    """Create a guest data order using server-calculated storefront pricing."""

    guest_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    recipient_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    recipient_phone = serializers.CharField(required=True, allow_blank=False, max_length=20)

    class Meta:
        model = Order
        fields = [
            'package', 'guest_name', 'recipient_name', 'recipient_phone',
        ]
        extra_kwargs = {
            'package': {'queryset': DataPackage.objects.filter(is_active=True)},
        }

    def validate(self, data):
        data['recipient_phone'] = normalize_guest_phone(data['recipient_phone'])
        data['guest_phone'] = data['recipient_phone']
        data['guest_name'] = data.get('guest_name', '').strip()
        data['recipient_name'] = data.get('recipient_name', '').strip()

        if len(data['recipient_phone']) != 10 or not data['recipient_phone'].startswith('0'):
            raise serializers.ValidationError({
                'recipient_phone': 'Enter a valid Ghana phone number.',
            })
        return data

    def create(self, validated_data):
        request = self.context['request']
        pricing = calculate_storefront_order_pricing(validated_data['package'], request)
        context_user = getattr(request, 'context_user', None)

        metadata = {
            'source_context': pricing['source_context'],
            'guest_checkout': True,
        }
        if context_user:
            metadata.update({
                'context_user_id': str(context_user.id),
                'context_user_role': context_user.role,
            })

        with transaction.atomic():
            order = Order.objects.create(
                customer=None,
                guest_access_token_hash=self.context['guest_access_token_hash'],
                customer_price=pricing['customer_price'],
                agent=pricing['agent'],
                sub_agent=pricing['sub_agent'],
                agent_base_price=pricing['agent_base_price'],
                sub_agent_base_price=pricing['sub_agent_base_price'],
                agent_profit=pricing['agent_profit'],
                sub_agent_profit=pricing['sub_agent_profit'],
                status=Order.Status.PENDING,
                metadata=metadata,
                **validated_data,
            )
            OrderStatusLog.objects.create(
                order=order,
                status=Order.Status.PENDING,
                notes='Guest order placed',
                changed_by=None,
            )
        return order


class GuestOrderSerializer(FulfillmentStatusMixin, serializers.ModelSerializer):
    package = serializers.SerializerMethodField()
    store = serializers.SerializerMethodField()
    provider_status = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id', 'package', 'store',
            'guest_name', 'guest_phone',
            'recipient_name', 'recipient_phone', 'customer_price',
            'payment_status', 'status', 'provider_status',
            'delivered_at', 'refunded_at', 'failure_reason', 'created_at', 'updated_at',
        ]
        read_only_fields = fields

    def get_package(self, obj):
        return {
            'id': str(obj.package_id),
            'network': obj.package.network,
            'size_gb': str(obj.package.size_gb),
        }

    def get_store(self, obj):
        store_user = obj.sub_agent or obj.agent
        if not store_user:
            return {'type': 'main_site', 'name': None, 'store_url': None}
        profile = getattr(store_user, 'agent_profile', None)
        return {
            'type': 'sub_agent' if obj.sub_agent_id else 'agent',
            'name': profile.shop_name if profile else store_user.username,
            'store_url': profile.store_url if profile else None,
        }

    def get_provider_status(self, obj):
        return saved_provider_status(obj)


# class OrderStatusUpdateSerializer(serializers.Serializer):
#     """Serializer for updating order status."""
    
#     status = serializers.ChoiceField(choices=Order.Status.choices)
#     notes = serializers.CharField(required=False, allow_blank=True)
#     failure_reason = serializers.CharField(required=False, allow_blank=True)
#     delivery_details = serializers.JSONField(required=False, default=dict)
    
#     def update(self, instance, validated_data):
#         request_user = self.context.get('request').user
#         old_status = instance.status
#         new_status = validated_data.get('status')
        
#         # Update order
#         instance.status = new_status
#         instance.failure_reason = validated_data.get('failure_reason', '')
        
#         if new_status == Order.Status.DELIVERED:
#             instance.delivered_at = timezone.now()
        
#         if validated_data.get('delivery_details'):
#             instance.delivery_details = validated_data.get('delivery_details')
        
#         instance.save()
        
#         # Create status log
#         OrderStatusLog.objects.create(
#             order=instance,
#             status=new_status,
#             notes=validated_data.get('notes', ''),
#             changed_by=request_user
#         )
        
#         return instance





class OrderListSerializer(FulfillmentStatusMixin, serializers.ModelSerializer):
    """Serializer for order listing with additional stats."""

    customer = serializers.SerializerMethodField()
    package = serializers.SerializerMethodField()
    agent = serializers.SerializerMethodField()
    sub_agent = serializers.SerializerMethodField()
    recipient = serializers.SerializerMethodField()
    transaction = serializers.SerializerMethodField()
    provider = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payment_status_display = serializers.CharField(source='get_payment_status_display', read_only=True)

    class Meta:
        model = Order
        fields = [
            'id', 'customer', 'package', 'agent', 'sub_agent', 'recipient',
            'customer_price', 'agent_base_price', 'sub_agent_base_price',
            'agent_profit', 'sub_agent_profit',
            'transaction', 'payment_status', 'payment_status_display',
            'status', 'status_display', 'provider', 'provider_response',
            'delivery_details', 'delivered_at',
            'retry_count', 'last_retry_at', 'refunded_at',
            'metadata', 'failure_reason', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_customer(self, obj):
        if obj.customer:
            return {
                'id': str(obj.customer.id),
                'username': obj.customer.username,
                'email': obj.customer.email,
                'phone_number': obj.customer.phone_number,
                'first_name': obj.customer.first_name,
                'last_name': obj.customer.last_name,
            }
        if obj.guest_phone or obj.recipient_phone or obj.guest_email:
            return {
                'id': None,
                'username': None,
                'email': obj.guest_email,
                'phone_number': obj.guest_phone or obj.recipient_phone,
                'first_name': obj.guest_name,
                'last_name': '',
                'is_guest': True,
            }
        return None
    
    def get_package(self, obj):
        if obj.package:
            return {
                'id': str(obj.package.id),
                'network': obj.package.network,
                'size_gb': str(obj.package.size_gb),
                'base_price_customer': str(obj.package.base_price_customer),
                'base_price_agent': str(obj.package.base_price_agent),
            }
        return None
    
    def get_agent(self, obj):
        if obj.agent:
            shop_name = None
            if hasattr(obj.agent, 'agent_profile') and obj.agent.agent_profile:
                shop_name = obj.agent.agent_profile.shop_name
            return {
                'id': str(obj.agent.id),
                'username': obj.agent.username,
                'shop_name': shop_name,
            }
        return None
    
    def get_sub_agent(self, obj):
        if obj.sub_agent:
            shop_name = None
            if hasattr(obj.sub_agent, 'agent_profile') and obj.sub_agent.agent_profile:
                shop_name = obj.sub_agent.agent_profile.shop_name
            return {
                'id': str(obj.sub_agent.id),
                'username': obj.sub_agent.username,
                'shop_name': shop_name,
            }
        return None
    
    def get_recipient(self, obj):
        """Get recipient details from denormalized fields."""
        return {
            'name': obj.recipient_name or '',
            'phone_number': obj.recipient_phone or '',
        }
    
    def get_transaction(self, obj):
        if obj.transaction:
            return {
                'id': str(obj.transaction.id),
                'reference': obj.transaction.reference,
                'amount': str(obj.transaction.amount),
                'status': obj.transaction.status,
                'created_at': obj.transaction.created_at,
            }
        return None
    
    def get_provider(self, obj):
        if obj.provider:
            return {
                'id': str(obj.provider.id),
                'name': obj.provider.name,
            }
        return None



# ==================== ORDER FILTER SERIALIZERS ====================

class OrderSummarySerializer(serializers.Serializer):
    """Serializer for order summary statistics."""
    
    total_orders = serializers.IntegerField()
    total_revenue = serializers.DecimalField(max_digits=12, decimal_places=2)
    total_profit = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
        required=False,
    )
    profit_available = serializers.BooleanField(default=False)
    pending_orders = serializers.IntegerField()
    processing_orders = serializers.IntegerField()
    delivered_orders = serializers.IntegerField()
    completed_orders = serializers.IntegerField()
    failed_orders = serializers.IntegerField()
    
    def to_representation(self, instance):
        return {
            'total_orders': instance.get('total_orders', 0),
            'total_revenue': str(instance.get('total_revenue', 0.00)),
            'profit_available': instance.get('profit_available', False),
            'total_profit': (
                str(instance.get('total_profit', 0.00))
                if instance.get('profit_available', False)
                else None
            ),
            'pending_orders': instance.get('pending_orders', 0),
            'processing_orders': instance.get('processing_orders', 0),
            'delivered_orders': instance.get('delivered_orders', 0),
            'completed_orders': instance.get('completed_orders', 0),
            'failed_orders': instance.get('failed_orders', 0),
        }















# data/serializers.py

class OrderStatusSerializer(FulfillmentStatusMixin, serializers.ModelSerializer):
    """Serializer for order status tracking."""
    
    provider_status = serializers.SerializerMethodField()
    provider_reference = serializers.SerializerMethodField()
    customer_username = serializers.SerializerMethodField()
    agent_username = serializers.CharField(source='agent.username', read_only=True, default=None)
    sub_agent_username = serializers.CharField(source='sub_agent.username', read_only=True, default=None)
    package_name = serializers.CharField(source='package.network', read_only=True)
    package_size = serializers.DecimalField(source='package.size_gb', max_digits=5, decimal_places=2, read_only=True)
    
    class Meta:
        model = Order
        fields = [
            'id',
            'customer',
            'customer_username',
            'package',
            'package_name',
            'package_size',
            'agent',
            'agent_username',
            'sub_agent',
            'sub_agent_username',
            'recipient_name',
            'recipient_phone',
            'customer_price',
            'agent_base_price',
            'sub_agent_base_price',
            'agent_profit',
            'sub_agent_profit',
            'status',
            'payment_status',
            'delivery_details',
            'delivered_at',
            'refunded_at',
            'failure_reason',
            'provider_status',
            'provider_reference',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_provider_status(self, obj):
        return saved_provider_status(obj)

    def get_customer_username(self, obj):
        return obj.customer.username if obj.customer else None
    
    def get_provider_reference(self, obj):
        return provider_reference(obj.provider_response)


class OrderStatusUpdateSerializer(serializers.Serializer):
    """Serializer for updating order status from provider."""
    
    order_id = serializers.UUIDField()
    provider_status = serializers.CharField(required=False, allow_blank=True)
    provider_reference = serializers.CharField(required=False, allow_blank=True)
    provider_response = serializers.JSONField(required=False, default=dict)
    status = serializers.ChoiceField(choices=Order.Status.choices, required=False)






# Import at bottom
from django.utils import timezone
