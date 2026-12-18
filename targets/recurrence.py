from django.db import transaction
from django.utils import timezone

from .models import Target, calculate_period_end
from .services import calculate_target_progress, sync_target_achievements


REPEATED_RULE_FIELDS = (
    "title", "description", "period_type", "repeat", "created_by_id",
    "audience_customers", "audience_agents", "audience_sub_agents",
    "include_data", "metric", "threshold",
    "reward_type", "reward_cash_amount", "reward_data_package_id", "reward_notes",
)


def _next_start(target, now, anchor_day):
    start = target.end_at
    if target.period_type == Target.PeriodType.MONTHLY:
        while (end := calculate_period_end(start, target.period_type, anchor_day)) <= now:
            start = end
        return start
    length = calculate_period_end(start, target.period_type) - start
    return start + ((now - start) // length) * length


@transaction.atomic
def _roll_over(target_id, now):
    target = Target.objects.select_for_update().filter(
        pk=target_id, status=Target.Status.PUBLISHED, repeat=True, end_at__lte=now,
    ).first()
    if target is None or Target.objects.filter(previous_period_id=target.pk).exists():
        return False

    sync_target_achievements(target, calculate_target_progress(target))
    anchor_day = (
        target.repeat_anchor_day or target.start_at.day
        if target.period_type == Target.PeriodType.MONTHLY else None
    )
    Target.objects.create(
        **{field: getattr(target, field) for field in REPEATED_RULE_FIELDS},
        previous_period=target,
        repeat_anchor_day=anchor_day,
        start_at=_next_start(target, now, anchor_day),
        status=Target.Status.PUBLISHED,
        published_at=now,
    )
    return True


def roll_over_due_targets(*, now=None, limit=50):
    now = now or timezone.now()
    due = list(Target.objects.filter(
        status=Target.Status.PUBLISHED, repeat=True, end_at__lte=now, next_period__isnull=True,
    ).order_by("end_at", "pk").values_list("pk", flat=True)[:limit])
    return sum(_roll_over(target_id, now) for target_id in due)
