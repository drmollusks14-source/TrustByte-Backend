import uuid
from calendar import monthrange
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone


def calculate_period_end(start_at, period_type, anchor_day=None):
    """Return the exclusive end of a daily, weekly, or monthly window."""
    if period_type == Target.PeriodType.DAILY:
        return start_at + timedelta(days=1)
    if period_type == Target.PeriodType.WEEKLY:
        return start_at + timedelta(days=7)
    if period_type == Target.PeriodType.MONTHLY:
        year = start_at.year + (1 if start_at.month == 12 else 0)
        month = 1 if start_at.month == 12 else start_at.month + 1
        day = min(anchor_day or start_at.day, monthrange(year, month)[1])
        return start_at.replace(year=year, month=month, day=day)
    raise ValidationError({"period_type": "Unsupported target period."})


class Target(models.Model):
    class PeriodType(models.TextChoices):
        DAILY = "DAILY", "Daily"
        WEEKLY = "WEEKLY", "Weekly"
        MONTHLY = "MONTHLY", "Monthly"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PUBLISHED = "PUBLISHED", "Published"
        CANCELLED = "CANCELLED", "Cancelled"

    class Metric(models.TextChoices):
        ORDER_COUNT = "ORDER_COUNT", "Completed orders"
        REVENUE = "REVENUE", "Sales revenue"
        PROFIT = "PROFIT", "Seller profit"
        DATA_VOLUME_GB = "DATA_VOLUME_GB", "Data volume sold (GB)"

    class RewardType(models.TextChoices):
        CASH = "CASH", "Cash"
        DATA = "DATA", "Data package"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True)

    period_type = models.CharField(max_length=20, choices=PeriodType.choices)
    start_at = models.DateTimeField(db_index=True)
    end_at = models.DateTimeField(db_index=True)
    repeat = models.BooleanField(default=True)
    previous_period = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="next_period",
        editable=False,
    )
    repeat_anchor_day = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )

    audience_customers = models.BooleanField(default=False)
    audience_agents = models.BooleanField(default=False)
    audience_sub_agents = models.BooleanField(default=False)

    include_data = models.BooleanField(default=True)

    metric = models.CharField(max_length=32, choices=Metric.choices, db_index=True)
    threshold = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )

    reward_type = models.CharField(max_length=20, choices=RewardType.choices)
    reward_cash_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    reward_data_package = models.ForeignKey(
        "data.DataPackage",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reward_targets",
    )
    reward_notes = models.TextField(blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_targets",
    )
    published_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sales_targets"
        ordering = ["-start_at", "-created_at"]
        indexes = [
            models.Index(fields=["status", "start_at", "end_at"]),
            models.Index(fields=["metric", "status"]),
        ]

    def __str__(self):
        return f"{self.title} ({self.get_period_type_display()})"

    @property
    def phase(self):
        if self.status == self.Status.DRAFT:
            return "DRAFT"
        if self.status == self.Status.CANCELLED:
            return "CANCELLED"
        now = timezone.now()
        if now < self.start_at:
            return "UPCOMING"
        if now < self.end_at:
            return "ACTIVE"
        return "ENDED"

    @property
    def reward_summary(self):
        if self.reward_type == self.RewardType.CASH:
            return f"GHS {self.reward_cash_amount or Decimal('0.00'):.2f} cash"
        if self.reward_type == self.RewardType.DATA and self.reward_data_package_id:
            return str(self.reward_data_package)
        return self.get_reward_type_display()

    def clean(self):
        errors = {}
        if not any(
            (self.audience_customers, self.audience_agents, self.audience_sub_agents)
        ):
            errors["audience_customers"] = "Select at least one target audience."
        if not self.include_data:
            errors["include_data"] = "Completed data delivery is required for TrustByte targets."

        if self.start_at and self.end_at and self.end_at <= self.start_at:
            errors["end_at"] = "The target end must be after its start."

        count_metrics = {self.Metric.ORDER_COUNT}
        if (
            self.metric in count_metrics
            and self.threshold is not None
            and self.threshold != self.threshold.to_integral_value()
        ):
            errors["threshold"] = "Count-based targets require a whole number."

        if self.metric == self.Metric.PROFIT and self.audience_customers:
            errors["metric"] = "Seller profit targets cannot include customers."
        if self.metric == self.Metric.DATA_VOLUME_GB:
            if not self.include_data:
                errors["metric"] = "Data volume targets must use Data."

        if self.reward_type == self.RewardType.CASH:
            if not self.reward_cash_amount or self.reward_cash_amount <= 0:
                errors["reward_cash_amount"] = "Enter a cash reward greater than zero."
        elif self.reward_type == self.RewardType.DATA:
            if not self.reward_data_package_id:
                errors["reward_data_package"] = "Select the data package to award."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.start_at and self.period_type:
            self.end_at = calculate_period_end(self.start_at, self.period_type, self.repeat_anchor_day)
        self.full_clean()
        super().save(*args, **kwargs)


class TargetAchievement(models.Model):
    class RewardStatus(models.TextChoices):
        PENDING = "PENDING", "Pending"
        FULFILLED = "FULFILLED", "Fulfilled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    target = models.ForeignKey(
        Target,
        on_delete=models.CASCADE,
        related_name="achievements",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="target_achievements",
    )
    participant_role = models.CharField(max_length=20)
    progress = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    is_qualified = models.BooleanField(default=True, db_index=True)
    qualified_at = models.DateTimeField(null=True, blank=True)
    disqualified_at = models.DateTimeField(null=True, blank=True)

    reward_status = models.CharField(
        max_length=20,
        choices=RewardStatus.choices,
        default=RewardStatus.PENDING,
        db_index=True,
    )
    fulfilled_at = models.DateTimeField(null=True, blank=True)
    fulfilled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="fulfilled_target_rewards",
    )
    fulfillment_reference = models.CharField(max_length=200, blank=True)
    fulfillment_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "target_achievements"
        ordering = ["reward_status", "qualified_at", "-progress"]
        constraints = [
            models.UniqueConstraint(
                fields=["target", "user"],
                name="unique_target_achievement_per_user",
            )
        ]
        indexes = [
            models.Index(fields=["target", "is_qualified", "reward_status"]),
            models.Index(fields=["user", "created_at"]),
        ]

    def __str__(self):
        return f"{self.target.title}: {self.user.username}"















