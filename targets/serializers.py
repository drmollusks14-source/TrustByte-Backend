from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from .models import Target, TargetAchievement, calculate_period_end


COUNT_METRICS = {
    Target.Metric.ORDER_COUNT,
}


class TargetSerializer(serializers.ModelSerializer):
    repeat = serializers.BooleanField(default=True)
    phase = serializers.CharField(read_only=True)
    reward_summary = serializers.CharField(read_only=True)
    period_label = serializers.CharField(source="get_period_type_display", read_only=True)
    metric_label = serializers.CharField(source="get_metric_display", read_only=True)
    reward_type_label = serializers.CharField(source="get_reward_type_display", read_only=True)
    audience = serializers.SerializerMethodField()
    services = serializers.SerializerMethodField()
    reward_data_package_details = serializers.SerializerMethodField()
    qualified_count = serializers.SerializerMethodField()
    pending_reward_count = serializers.SerializerMethodField()
    next_period = serializers.PrimaryKeyRelatedField(read_only=True, allow_null=True)

    class Meta:
        model = Target
        fields = [
            "id",
            "title",
            "description",
            "period_type",
            "period_label",
            "start_at",
            "end_at",
            "repeat",
            "previous_period",
            "next_period",
            "status",
            "phase",
            "audience_customers",
            "audience_agents",
            "audience_sub_agents",
            "audience",
            "include_data",
            "services",
            "metric",
            "metric_label",
            "threshold",
            "reward_type",
            "reward_type_label",
            "reward_cash_amount",
            "reward_data_package",
            "reward_data_package_details",
            "reward_notes",
            "reward_summary",
            "qualified_count",
            "pending_reward_count",
            "published_at",
            "cancelled_at",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "end_at",
            "previous_period",
            "status",
            "published_at",
            "cancelled_at",
            "created_by",
            "created_at",
            "updated_at",
        ]

    def get_audience(self, obj):
        values = []
        if obj.audience_customers:
            values.append("CUSTOMER")
        if obj.audience_agents:
            values.append("AGENT")
        if obj.audience_sub_agents:
            values.append("SUB_AGENT")
        return values

    def get_services(self, obj):
        values = []
        if obj.include_data:
            values.append("DATA")
        return values

    def get_reward_data_package_details(self, obj):
        package = obj.reward_data_package
        if not package:
            return None
        return {
            "id": str(package.id),
            "network": package.network,
            "size_gb": str(package.size_gb),
            "label": str(package),
        }

    def get_qualified_count(self, obj):
        annotated = getattr(obj, "qualified_total", None)
        if annotated is not None:
            return annotated
        return obj.achievements.filter(is_qualified=True).count()

    def get_pending_reward_count(self, obj):
        annotated = getattr(obj, "pending_reward_total", None)
        if annotated is not None:
            return annotated
        return obj.achievements.filter(
            is_qualified=True,
            reward_status=TargetAchievement.RewardStatus.PENDING,
        ).count()

    def validate(self, attrs):
        instance = self.instance or Target()
        model_fields = [
            "title",
            "description",
            "period_type",
            "start_at",
            "repeat",
            "audience_customers",
            "audience_agents",
            "audience_sub_agents",
            "include_data",
            "metric",
            "threshold",
            "reward_type",
            "reward_cash_amount",
            "reward_data_package",
            "reward_notes",
        ]
        merged = {field: getattr(instance, field, None) for field in model_fields}
        merged.update(attrs)

        reward_type = merged.get("reward_type")
        if reward_type != Target.RewardType.CASH:
            attrs["reward_cash_amount"] = None
            merged["reward_cash_amount"] = None
        if reward_type != Target.RewardType.DATA:
            attrs["reward_data_package"] = None
            merged["reward_data_package"] = None

        threshold = merged.get("threshold")
        if threshold is not None:
            threshold = Decimal(str(threshold))
            if merged.get("metric") in COUNT_METRICS and threshold != threshold.to_integral_value():
                raise serializers.ValidationError(
                    {"threshold": "Count-based targets require a whole number."}
                )

        for field, value in merged.items():
            setattr(instance, field, value)
        if instance.start_at and instance.period_type:
            instance.end_at = calculate_period_end(instance.start_at, instance.period_type, instance.repeat_anchor_day)

        try:
            instance.clean()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict) from exc
        return attrs


class TargetRepeatSerializer(serializers.Serializer):
    repeat = serializers.BooleanField()


class TargetAchievementSerializer(serializers.ModelSerializer):
    user_id = serializers.UUIDField(source="user.id", read_only=True)
    username = serializers.CharField(source="user.username", read_only=True)
    full_name = serializers.SerializerMethodField()
    email = serializers.EmailField(source="user.email", read_only=True)
    phone_number = serializers.CharField(source="user.phone_number", read_only=True)
    role_label = serializers.SerializerMethodField()
    reward_summary = serializers.CharField(source="target.reward_summary", read_only=True)
    metric = serializers.CharField(source="target.metric", read_only=True)
    metric_label = serializers.CharField(source="target.get_metric_display", read_only=True)
    threshold = serializers.DecimalField(
        source="target.threshold",
        max_digits=18,
        decimal_places=2,
        read_only=True,
    )

    class Meta:
        model = TargetAchievement
        fields = [
            "id",
            "target",
            "user_id",
            "username",
            "full_name",
            "email",
            "phone_number",
            "participant_role",
            "role_label",
            "progress",
            "metric",
            "metric_label",
            "threshold",
            "is_qualified",
            "qualified_at",
            "disqualified_at",
            "reward_summary",
            "reward_status",
            "fulfilled_at",
            "fulfilled_by",
            "fulfillment_reference",
            "fulfillment_notes",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_full_name(self, obj):
        return obj.user.get_full_name() or obj.user.username

    def get_role_label(self, obj):
        labels = {
            "CUSTOMER": "Customer",
            "AGENT": "Agent",
            "SUB_AGENT": "Sub-agent",
        }
        return labels.get(obj.participant_role, obj.participant_role)


class ParticipantTargetSerializer(serializers.ModelSerializer):
    """Read-only target details safe to expose to an eligible participant."""

    phase = serializers.CharField(read_only=True)
    period_label = serializers.CharField(source="get_period_type_display", read_only=True)
    metric_label = serializers.CharField(source="get_metric_display", read_only=True)
    reward_type_label = serializers.CharField(source="get_reward_type_display", read_only=True)
    reward_summary = serializers.CharField(read_only=True)
    services = serializers.SerializerMethodField()
    reward_data_package_details = serializers.SerializerMethodField()

    class Meta:
        model = Target
        fields = [
            "id",
            "title",
            "description",
            "period_type",
            "period_label",
            "start_at",
            "end_at",
            "status",
            "phase",
            "services",
            "metric",
            "metric_label",
            "threshold",
            "reward_type",
            "reward_type_label",
            "reward_summary",
            "reward_notes",
            "reward_data_package_details",
        ]
        read_only_fields = fields

    def get_services(self, obj):
        values = []
        if obj.include_data:
            values.append("DATA")
        return values

    def get_reward_data_package_details(self, obj):
        package = obj.reward_data_package
        if not package:
            return None
        return {
            "id": str(package.id),
            "network": package.network,
            "size_gb": str(package.size_gb),
            "label": str(package),
        }

class RewardFulfillmentSerializer(serializers.Serializer):
    reward_status = serializers.ChoiceField(
        choices=TargetAchievement.RewardStatus.choices,
        default=TargetAchievement.RewardStatus.FULFILLED,
    )
    fulfillment_reference = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
    )
    fulfillment_notes = serializers.CharField(required=False, allow_blank=True)
