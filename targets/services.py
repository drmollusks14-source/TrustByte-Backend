from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from account.models import Transaction, User
from data.models import Order as DataOrder

from .models import Target, TargetAchievement


ZERO = Decimal("0.00")


def _decimal(value):
    if value is None:
        return ZERO
    return Decimal(str(value))


def _identity_fields(prefix=""):
    return [
        f"{prefix}customer_id",
        f"{prefix}customer__role",
        f"{prefix}agent_id",
        f"{prefix}agent__role",
        f"{prefix}sub_agent_id",
        f"{prefix}sub_agent__role",
        f"{prefix}sub_agent__agent_profile__parent_agent__user_id",
    ]


def _normalise_identity(row, prefix="", customer_field="customer"):
    if customer_field == "user":
        customer_id = row.get("user_id")
        customer_role = row.get("user__role")
    else:
        customer_id = row.get(f"{prefix}customer_id")
        customer_role = row.get(f"{prefix}customer__role")

    return {
        "customer_id": customer_id,
        "customer_role": customer_role,
        "agent_id": row.get(f"{prefix}agent_id"),
        "agent_role": row.get(f"{prefix}agent__role"),
        "sub_agent_id": row.get(f"{prefix}sub_agent_id"),
        "sub_agent_role": row.get(f"{prefix}sub_agent__role"),
        "parent_agent_id": row.get(
            f"{prefix}sub_agent__agent_profile__parent_agent__user_id"
        ),
    }


def _add_row(progress, roles, target, identity, common_value, agent_value=None, sub_value=None):
    common_value = _decimal(common_value)

    if (
        target.audience_customers
        and identity["customer_id"]
        and identity["customer_role"] == User.Role.CUSTOMER
        and not identity["agent_id"]
        and not identity["sub_agent_id"]
    ):
        progress[identity["customer_id"]] += common_value
        roles[identity["customer_id"]] = User.Role.CUSTOMER

    if target.audience_agents:
        agent_id = None
        if identity["agent_id"] and identity["agent_role"] == User.Role.AGENT:
            agent_id = identity["agent_id"]
        elif identity["parent_agent_id"]:
            agent_id = identity["parent_agent_id"]
        if agent_id:
            progress[agent_id] += _decimal(
                agent_value if agent_value is not None else common_value
            )
            roles[agent_id] = User.Role.AGENT

    if (
        target.audience_sub_agents
        and identity["sub_agent_id"]
        and identity["sub_agent_role"] == User.Role.SUB_AGENT
    ):
        progress[identity["sub_agent_id"]] += _decimal(
            sub_value if sub_value is not None else common_value
        )
        roles[identity["sub_agent_id"]] = User.Role.SUB_AGENT


def _add_data_progress(progress, roles, target):
    queryset = DataOrder.objects.filter(
        created_at__gte=target.start_at,
        created_at__lt=target.end_at,
        payment_status=Transaction.Status.COMPLETED,
        status=DataOrder.Status.COMPLETED,
        refunded_at__isnull=True,
    )
    fields = _identity_fields()

    if target.metric == Target.Metric.ORDER_COUNT:
        rows = queryset.values(*fields).annotate(metric_value=Count("id"))
    elif target.metric == Target.Metric.REVENUE:
        rows = queryset.values(*fields).annotate(metric_value=Sum("customer_price"))
    elif target.metric == Target.Metric.PROFIT:
        rows = queryset.values(*fields).annotate(
            agent_value=Sum("agent_profit"),
            sub_value=Sum("sub_agent_profit"),
        )
    elif target.metric == Target.Metric.DATA_VOLUME_GB:
        rows = queryset.values(*fields).annotate(metric_value=Sum("package__size_gb"))
    else:
        return

    for row in rows.iterator():
        identity = _normalise_identity(row)
        if target.metric == Target.Metric.PROFIT:
            _add_row(
                progress,
                roles,
                target,
                identity,
                ZERO,
                agent_value=row["agent_value"],
                sub_value=row["sub_value"],
            )
        else:
            _add_row(progress, roles, target, identity, row["metric_value"])


def calculate_target_progress(target):
    """Calculate trusted progress from completed backend orders only."""
    progress = defaultdict(lambda: ZERO)
    roles = {}

    if target.include_data:
        _add_data_progress(progress, roles, target)

    users = User.objects.in_bulk(progress.keys())
    entries = []
    for user_id, value in progress.items():
        user = users.get(user_id)
        expected_role = roles.get(user_id)
        if not user or user.role != expected_role or value <= ZERO:
            continue
        entries.append(
            {
                "user": user,
                "role": expected_role,
                "progress": value,
            }
        )

    entries.sort(
        key=lambda entry: (
            -entry["progress"],
            (entry["user"].username or "").lower(),
            str(entry["user"].id),
        )
    )
    return entries


def target_accepts_role(target, role):
    """Return whether a published target includes the supplied participant role."""
    return bool(
        (role == User.Role.CUSTOMER and target.audience_customers)
        or (role == User.Role.AGENT and target.audience_agents)
        or (role == User.Role.SUB_AGENT and target.audience_sub_agents)
    )


def _user_identity_filter(user, prefix="", customer_field="customer"):
    if user.role == User.Role.CUSTOMER:
        return Q(
            **{
                f"{prefix}{customer_field}_id": user.id,
                f"{prefix}agent__isnull": True,
                f"{prefix}sub_agent__isnull": True,
            }
        )
    if user.role == User.Role.AGENT:
        return Q(**{f"{prefix}agent_id": user.id}) | Q(
            **{
                f"{prefix}sub_agent__agent_profile__parent_agent__user_id": user.id
            }
        )
    if user.role == User.Role.SUB_AGENT:
        return Q(**{f"{prefix}sub_agent_id": user.id})
    return Q(pk__in=[])


def _seller_profit_field(user):
    if user.role == User.Role.AGENT:
        return "agent_profit"
    if user.role == User.Role.SUB_AGENT:
        return "sub_agent_profit"
    return None


def _calculate_user_data_progress(target, user):
    queryset = DataOrder.objects.filter(
        created_at__gte=target.start_at,
        created_at__lt=target.end_at,
        payment_status=Transaction.Status.COMPLETED,
        status=DataOrder.Status.COMPLETED,
        refunded_at__isnull=True,
    ).filter(_user_identity_filter(user))

    if target.metric == Target.Metric.ORDER_COUNT:
        return queryset.aggregate(value=Count("id"))["value"]
    if target.metric == Target.Metric.REVENUE:
        return queryset.aggregate(value=Sum("customer_price"))["value"]
    if target.metric == Target.Metric.DATA_VOLUME_GB:
        return queryset.aggregate(value=Sum("package__size_gb"))["value"]
    if target.metric == Target.Metric.PROFIT:
        field = _seller_profit_field(user)
        return queryset.aggregate(value=Sum(field))["value"] if field else ZERO
    return ZERO


def calculate_user_target_progress(target, user):
    """Calculate one participant's progress without scanning every participant."""
    if not target_accepts_role(target, user.role):
        return ZERO

    progress = ZERO
    if target.include_data:
        progress += _decimal(_calculate_user_data_progress(target, user))
    return progress


@transaction.atomic
def sync_target_achievements(target, entries):
    """Persist qualification and reward state without trusting the client."""
    if target.status != Target.Status.PUBLISHED:
        return

    # Leaderboard and reward-queue requests can arrive together. Locking the
    # target gives both refreshes one stable serialization point even when no
    # achievement rows exist yet, preventing duplicate qualification inserts.
    locked_target = Target.objects.select_for_update().only("id", "status").get(id=target.id)
    if locked_target.status != Target.Status.PUBLISHED:
        return

    now = timezone.now()
    entries_by_user = {entry["user"].id: entry for entry in entries}
    existing = {
        achievement.user_id: achievement
        for achievement in TargetAchievement.objects.select_for_update().filter(target=target)
    }
    to_create = []
    to_update = []

    for user_id, entry in entries_by_user.items():
        progress = entry["progress"]
        qualified = progress >= target.threshold
        achievement = existing.pop(user_id, None)

        if achievement is None:
            if not qualified:
                continue
            to_create.append(
                TargetAchievement(
                    target=target,
                    user=entry["user"],
                    participant_role=entry["role"],
                    progress=progress,
                    is_qualified=True,
                    qualified_at=now,
                )
            )
            continue

        changed = False
        if achievement.progress != progress:
            achievement.progress = progress
            changed = True
        if achievement.participant_role != entry["role"]:
            achievement.participant_role = entry["role"]
            changed = True
        if qualified:
            if not achievement.is_qualified:
                achievement.is_qualified = True
                changed = True
            if achievement.disqualified_at is not None:
                achievement.disqualified_at = None
                changed = True
            if achievement.qualified_at is None:
                achievement.qualified_at = now
                changed = True
        else:
            if achievement.is_qualified:
                achievement.disqualified_at = now
                achievement.is_qualified = False
                changed = True
        if changed:
            achievement.updated_at = now
            to_update.append(achievement)

    for achievement in existing.values():
        changed = False
        if achievement.progress != ZERO:
            achievement.progress = ZERO
            changed = True
        if achievement.is_qualified:
            achievement.disqualified_at = now
            achievement.is_qualified = False
            changed = True
        if changed:
            achievement.updated_at = now
            to_update.append(achievement)

    if to_create:
        TargetAchievement.objects.bulk_create(to_create)
    if to_update:
        TargetAchievement.objects.bulk_update(
            to_update,
            [
                "participant_role",
                "progress",
                "is_qualified",
                "qualified_at",
                "disqualified_at",
                "updated_at",
            ],
        )
