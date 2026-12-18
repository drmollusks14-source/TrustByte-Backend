import re
from decimal import Decimal

from rest_framework import serializers

from account.models import User
from .guest_utils import normalize_guest_phone
from .models import UtilityOrder, UtilityProviderConfig


SERVICE_ALIASES = {
    'electricity': UtilityProviderConfig.ServiceType.ECG,
    'gwcl': UtilityProviderConfig.ServiceType.WATER,
    'ghana_water': UtilityProviderConfig.ServiceType.WATER,
    'startime': UtilityProviderConfig.ServiceType.STARTIMES,
}


class UtilityLookupSerializer(serializers.Serializer):
    service_type = serializers.CharField(max_length=30)
    recipient = serializers.CharField(max_length=100)

    def validate_service_type(self, value):
        normalized = value.strip().lower()
        normalized = SERVICE_ALIASES.get(normalized, normalized)
        valid = {choice for choice, _ in UtilityProviderConfig.ServiceType.choices}
        if normalized not in valid:
            raise serializers.ValidationError('Choose a supported utility service.')
        return normalized

    def validate_recipient(self, value):
        normalized = re.sub(r'[\s-]+', '', value.strip())
        if len(normalized) < 4:
            raise serializers.ValidationError('Enter a valid account, meter, or smart card number.')
        return normalized


class UtilityOrderCreateSerializer(UtilityLookupSerializer):
    amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        max_value=Decimal('5000.00'),
    )
    phone_number = serializers.CharField(required=False, allow_blank=True, max_length=20)
    guest_name = serializers.CharField(required=False, allow_blank=True, max_length=100)

    def validate(self, attrs):
        phone = normalize_guest_phone(attrs.get('phone_number', ''))
        if attrs['service_type'] == UtilityProviderConfig.ServiceType.ECG:
            if len(phone) != 10 or not phone.startswith('0'):
                raise serializers.ValidationError({
                    'phone_number': 'Enter the Ghana mobile number registered to the meter.',
                })
        elif phone and (len(phone) != 10 or not phone.startswith('0')):
            raise serializers.ValidationError({
                'phone_number': 'Enter a valid Ghana phone number.',
            })
        attrs['phone_number'] = phone
        attrs['guest_name'] = attrs.get('guest_name', '').strip()
        return attrs

    def create(self, validated_data):
        request = self.context['request']
        lookup_data = self.context['lookup_data']
        context_user = getattr(request, 'context_user', None)
        context_type = getattr(request, 'context_type', None)
        agent = None
        sub_agent = None
        source_context = 'main_site'

        if context_user and context_type == User.Role.AGENT:
            agent = context_user
            source_context = 'agent_site'
        elif context_user and context_type == User.Role.SUB_AGENT:
            profile = getattr(request, 'context_profile', None) or getattr(
                context_user, 'agent_profile', None
            )
            if profile and profile.parent_agent_id:
                agent = profile.parent_agent.user
                sub_agent = context_user
                source_context = 'sub_agent_site'

        customer = request.user if request.user.is_authenticated else None
        return UtilityOrder.objects.create(
            customer=customer,
            agent=agent,
            sub_agent=sub_agent,
            customer_name=lookup_data['customer_name'],
            guest_access_token_hash=(
                self.context.get('guest_access_token_hash') if customer is None else None
            ),
            metadata={'source_context': source_context},
            **validated_data,
        )


class UtilityOrderSerializer(serializers.ModelSerializer):
    service_label = serializers.CharField(source='get_service_type_display', read_only=True)
    store = serializers.SerializerMethodField()
    receipt_reference = serializers.CharField(source='provider_reference', read_only=True)

    class Meta:
        model = UtilityOrder
        fields = [
            'id', 'service_type', 'service_label', 'recipient', 'phone_number',
            'customer_name', 'amount', 'payment_status', 'status',
            'receipt_reference', 'failure_reason', 'store', 'paid_at',
            'completed_at', 'created_at', 'updated_at',
        ]
        read_only_fields = fields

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
