from collections import defaultdict
from datetime import datetime, time, timedelta

from django.db.models import Count, Q
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from data.models import Order as DataOrder

from .models import Transaction, User


SELLER_LEADERBOARD_LIMIT = 20
SELLER_ROLES = (User.Role.AGENT, User.Role.SUB_AGENT)
PERIOD_LABELS = {
    "all": "All time",
    "month": "This month",
    "week": "This week",
}
ROLE_LABELS = {
    User.Role.AGENT: "Agent",
    User.Role.SUB_AGENT: "Sub-agent",
}


def _period_start(period):
    if period == "all":
        return None

    today = timezone.localdate()
    if period == "month":
        start_date = today.replace(day=1)
    else:
        # Match the Sunday-to-Saturday reporting week used by the dashboards.
        start_date = today - timedelta(days=(today.weekday() + 1) % 7)

    return timezone.make_aware(
        datetime.combine(start_date, time.min),
        timezone.get_current_timezone(),
    )


def _add_grouped_counts(counts, rows, source):
    for row in rows:
        order_count = row["order_count"]
        if row["agent_id"]:
            counts[row["agent_id"]][source] += order_count
        if row["sub_agent_id"]:
            counts[row["sub_agent_id"]][source] += order_count


def _seller_order_counts(period_start):
    """Return seller counts from completed data orders."""
    data_orders = DataOrder.objects.filter(
        payment_status=Transaction.Status.COMPLETED,
        status=DataOrder.Status.COMPLETED,
        refunded_at__isnull=True,
    ).filter(Q(agent__isnull=False) | Q(sub_agent__isnull=False))

    if period_start is not None:
        data_orders = data_orders.filter(created_at__gte=period_start)

    counts = defaultdict(lambda: {"data_orders": 0})
    _add_grouped_counts(
        counts,
        data_orders.values("agent_id", "sub_agent_id")
        .annotate(order_count=Count("id"))
        .order_by(),
        "data_orders",
    )
    return counts


def _serialize_entry(entry):
    return {key: value for key, value in entry.items() if not key.startswith("_")}


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def seller_order_leaderboard_view(request):
    """Rank active agents and sub-agents by qualifying seller-attributed orders."""
    if request.user.role not in (User.Role.ADMIN, *SELLER_ROLES):
        return Response(
            {
                "status": "error",
                "message": "The seller order leaderboard is available to admins, agents, and sub-agents only.",
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    period = request.query_params.get("period", "all").strip().lower()
    if period not in PERIOD_LABELS:
        return Response(
            {"status": "error", "message": "Unknown leaderboard period."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    role_filter = request.query_params.get("role", "ALL").strip().upper()
    if role_filter not in ("ALL", *SELLER_ROLES):
        return Response(
            {"status": "error", "message": "Unknown seller role filter."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    selected_roles = SELLER_ROLES if role_filter == "ALL" else (role_filter,)
    period_start = _period_start(period)
    counts = _seller_order_counts(period_start)

    sellers = (
        User.objects.filter(
            role__in=selected_roles,
            is_active=True,
            agent_profile__is_active=True,
        )
        .select_related("agent_profile__parent_agent")
        .order_by()
    )

    entries = []
    for seller in sellers:
        seller_counts = counts[seller.id]
        data_count = int(seller_counts["data_orders"])
        profile = seller.agent_profile
        entries.append(
            {
                "_user_id": seller.id,
                "seller_name": profile.shop_name or seller.username,
                "store_slug": profile.store_url,
                "seller_role": seller.role,
                "seller_role_label": ROLE_LABELS[seller.role],
                "parent_seller_name": (
                    profile.parent_agent.shop_name
                    if seller.role == User.Role.SUB_AGENT and profile.parent_agent_id
                    else None
                ),
                "data_orders": data_count,
                "total_orders": data_count,
                "is_current_user": seller.id == request.user.id,
            }
        )

    entries.sort(
        key=lambda entry: (
            -entry["total_orders"],
            -entry["data_orders"],
            entry["seller_name"].casefold(),
            str(entry["_user_id"]),
        )
    )

    for position, entry in enumerate(entries, start=1):
        entry["rank"] = position

    visible_entries = entries[:SELLER_LEADERBOARD_LIMIT]
    visible_user_ids = {entry["_user_id"] for entry in visible_entries}
    my_entry = next(
        (entry for entry in entries if entry["_user_id"] == request.user.id),
        None,
    )
    my_standing = None
    if my_entry is not None:
        my_standing = {
            **_serialize_entry(my_entry),
            "is_in_top_list": my_entry["_user_id"] in visible_user_ids,
        }

    now = timezone.now()
    response = Response(
        {
            "status": "success",
            "data": {
                "leaderboard_type": "GENERAL_SELLER_ORDERS",
                "title": "Seller Order Leaderboard",
                "period": period,
                "period_label": PERIOD_LABELS[period],
                "period_start": period_start,
                "period_end": now,
                "role_filter": role_filter,
                "leaderboard_limit": SELLER_LEADERBOARD_LIMIT,
                "seller_count": len(entries),
                "leaderboard": [_serialize_entry(entry) for entry in visible_entries],
                "my_standing": my_standing,
                "ranking_note": (
                    "Agents include qualifying orders from their sub-agent network. "
                    "Sub-agents include only orders attributed to their own storefront."
                ),
            },
        }
    )
    response["Cache-Control"] = "private, max-age=30"
    patch_vary_headers(response, ["Authorization"])
    return response
