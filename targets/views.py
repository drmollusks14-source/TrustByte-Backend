from decimal import Decimal

from django.db import transaction
from django.db.models import Case, Count, IntegerField, Prefetch, Q, Value, When
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from account.models import User
from data.models import DataPackage

from .models import Target, TargetAchievement
from .permissions import IsTargetParticipant, IsTrustByteAdmin
from .serializers import (
    ParticipantTargetSerializer,
    RewardFulfillmentSerializer,
    TargetAchievementSerializer,
    TargetRepeatSerializer,
    TargetSerializer,
)
from .services import (
    ZERO,
    calculate_target_progress,
    calculate_user_target_progress,
    sync_target_achievements,
)


PARTICIPANT_LEADERBOARD_LIMIT = 10
COUNT_METRICS = {
    Target.Metric.ORDER_COUNT,
}


def _target_queryset():
    return Target.objects.select_related(
        "reward_data_package",
        "created_by",
        "next_period",
    ).annotate(
        qualified_total=Count(
            "achievements",
            filter=Q(achievements__is_qualified=True),
            distinct=True,
        ),
        pending_reward_total=Count(
            "achievements",
            filter=Q(
                achievements__is_qualified=True,
                achievements__reward_status=TargetAchievement.RewardStatus.PENDING,
            ),
            distinct=True,
        ),
    )


def _locked_target_queryset():
    """Lock only the target row, not nullable reward relations."""
    return Target.objects.select_related(
        "reward_data_package",
    ).select_for_update(of=("self",))


def _locked_achievement_queryset():
    """Lock only the achievement row while retaining serializer relations."""
    return TargetAchievement.objects.select_related(
        "user",
        "target",
        "target__reward_data_package",
    ).select_for_update(of=("self",))


def _paginate(queryset, request, default_size=20, max_size=100):
    try:
        page = max(int(request.query_params.get("page", 1)), 1)
        page_size = min(
            max(int(request.query_params.get("page_size", default_size)), 1),
            max_size,
        )
    except (TypeError, ValueError):
        page, page_size = 1, default_size
    total_count = queryset.count()
    offset = (page - 1) * page_size
    rows = queryset[offset : offset + page_size]
    return rows, {
        "count": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total_count + page_size - 1) // page_size),
    }


def _target_or_404(target_id):
    return get_object_or_404(_target_queryset(), id=target_id)


def _participant_target_queryset(user):
    audience_field = {
        User.Role.CUSTOMER: "audience_customers",
        User.Role.AGENT: "audience_agents",
        User.Role.SUB_AGENT: "audience_sub_agents",
    }[user.role]
    viewer_achievements = TargetAchievement.objects.filter(user=user).only(
        "id",
        "target_id",
        "progress",
        "is_qualified",
        "qualified_at",
        "disqualified_at",
        "reward_status",
        "fulfilled_at",
    )
    return (
        Target.objects.select_related("reward_data_package")
        .filter(status=Target.Status.PUBLISHED, **{audience_field: True})
        .prefetch_related(
            Prefetch(
                "achievements",
                queryset=viewer_achievements,
                to_attr="viewer_achievements",
            )
        )
    )


def _viewer_achievement(target):
    rows = getattr(target, "viewer_achievements", None)
    return rows[0] if rows else None


def _decimal_string(value):
    return format(Decimal(str(value or ZERO)).quantize(Decimal("0.01")), "f")


def _metric_step(target):
    return Decimal("1.00") if target.metric in COUNT_METRICS else Decimal("0.01")


def _participant_progress_payload(
    target,
    progress,
    *,
    achievement=None,
    rank=None,
    gap_to_leaderboard=None,
    cutoff_progress=None,
    participants_with_progress=0,
):
    progress = Decimal(str(progress or ZERO))
    remaining = max(target.threshold - progress, ZERO)
    percentage = (
        (progress / target.threshold * 100).quantize(Decimal("0.01"))
        if target.threshold
        else ZERO
    )
    qualified = progress >= target.threshold
    return {
        "progress": _decimal_string(progress),
        "remaining": _decimal_string(remaining),
        "progress_percentage": _decimal_string(percentage),
        "is_qualified": qualified,
        "rank": rank,
        "is_on_leaderboard": bool(
            rank is not None and rank <= PARTICIPANT_LEADERBOARD_LIMIT
        ),
        "gap_to_leaderboard": (
            _decimal_string(gap_to_leaderboard)
            if gap_to_leaderboard is not None
            else None
        ),
        "leaderboard_cutoff": (
            _decimal_string(cutoff_progress)
            if cutoff_progress is not None
            else None
        ),
        "participants_with_progress": participants_with_progress,
        "reward_status": achievement.reward_status if achievement else None,
        "qualified_at": achievement.qualified_at if achievement else None,
        "fulfilled_at": achievement.fulfilled_at if achievement else None,
    }


def _participant_card(target, user):
    progress = (
        ZERO
        if timezone.now() < target.start_at
        else calculate_user_target_progress(target, user)
    )
    achievement = _viewer_achievement(target)
    return {
        "target": ParticipantTargetSerializer(target).data,
        "my_progress": _participant_progress_payload(
            target,
            progress,
            achievement=achievement,
        ),
    }


def _masked_participant_name(user, is_current_user=False):
    full_name = user.get_full_name().strip()
    if full_name:
        if is_current_user:
            return full_name
        parts = full_name.split()
        return parts[0] if len(parts) == 1 else f"{parts[0]} {parts[-1][0]}."

    handle = (user.username or "Participant").strip()
    if is_current_user or len(handle) <= 3:
        return handle
    return f"{handle[:2]}***{handle[-1]}"


def _participant_leaderboard_entry(entry, target, rank, current_user_id):
    progress = entry["progress"]
    is_current_user = entry["user"].id == current_user_id
    return {
        "rank": rank,
        "display_name": _masked_participant_name(entry["user"], is_current_user),
        "participant_role": entry["role"],
        "progress": _decimal_string(progress),
        "progress_percentage": _decimal_string(
            progress / target.threshold * 100 if target.threshold else ZERO
        ),
        "qualified": progress >= target.threshold,
        "is_current_user": is_current_user,
    }


def _participant_target_detail_payload(target, user):
    now = timezone.now()
    entries = [] if now < target.start_at else calculate_target_progress(target)
    if now >= target.start_at:
        sync_target_achievements(target, entries)

    current_rank = None
    current_progress = ZERO
    for index, entry in enumerate(entries, start=1):
        if entry["user"].id == user.id:
            current_rank = index
            current_progress = entry["progress"]
            break

    cutoff_progress = (
        entries[PARTICIPANT_LEADERBOARD_LIMIT - 1]["progress"]
        if len(entries) >= PARTICIPANT_LEADERBOARD_LIMIT
        else None
    )
    gap_to_leaderboard = None
    if now >= target.start_at:
        if current_rank is not None and current_rank <= PARTICIPANT_LEADERBOARD_LIMIT:
            gap_to_leaderboard = ZERO
        elif cutoff_progress is None:
            gap_to_leaderboard = _metric_step(target)
        else:
            gap_to_leaderboard = max(
                cutoff_progress - current_progress + _metric_step(target),
                _metric_step(target),
            )

    achievement = TargetAchievement.objects.filter(
        target=target,
        user=user,
    ).first()
    top_entries = [
        _participant_leaderboard_entry(entry, target, rank, user.id)
        for rank, entry in enumerate(
            entries[:PARTICIPANT_LEADERBOARD_LIMIT],
            start=1,
        )
    ]
    return {
        "target": ParticipantTargetSerializer(target).data,
        "my_progress": _participant_progress_payload(
            target,
            current_progress,
            achievement=achievement,
            rank=current_rank,
            gap_to_leaderboard=gap_to_leaderboard,
            cutoff_progress=cutoff_progress,
            participants_with_progress=len(entries),
        ),
        "leaderboard": top_entries,
        "leaderboard_limit": PARTICIPANT_LEADERBOARD_LIMIT,
        "participants_with_progress": len(entries),
        "qualified_count": sum(
            1 for entry in entries if entry["progress"] >= target.threshold
        ),
    }


def _participant_response(data, **extra):
    response = Response({"status": "success", "data": data, **extra})
    response["Cache-Control"] = "private, max-age=15"
    patch_vary_headers(response, ["Authorization"])
    return response


@api_view(["GET"])
@permission_classes([IsTargetParticipant])
def participant_dashboard_view(request):
    now = timezone.now()
    targets = list(
        _participant_target_queryset(request.user)
        .filter(end_at__gt=now)
        .annotate(
            participant_phase_order=Case(
                When(start_at__lte=now, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("participant_phase_order", "end_at", "start_at")[:4]
    )
    if not targets:
        return _participant_response(
            {"primary": None, "other_targets": [], "leaderboard_limit": 10}
        )

    primary = _participant_target_detail_payload(targets[0], request.user)
    return _participant_response(
        {
            "primary": primary,
            "other_targets": [
                _participant_card(target, request.user) for target in targets[1:]
            ],
            "leaderboard_limit": PARTICIPANT_LEADERBOARD_LIMIT,
        }
    )


@api_view(["GET"])
@permission_classes([IsTargetParticipant])
def participant_target_list_view(request):
    now = timezone.now()
    scope = request.query_params.get("scope", "current").lower()
    queryset = _participant_target_queryset(request.user)

    if scope == "current":
        queryset = (
            queryset.filter(end_at__gt=now)
            .annotate(
                participant_phase_order=Case(
                    When(start_at__lte=now, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .order_by("participant_phase_order", "end_at", "start_at")
        )
    elif scope == "active":
        queryset = queryset.filter(start_at__lte=now, end_at__gt=now).order_by(
            "end_at"
        )
    elif scope == "upcoming":
        queryset = queryset.filter(start_at__gt=now).order_by("start_at")
    elif scope == "past":
        queryset = queryset.filter(end_at__lte=now).order_by("-end_at")
    elif scope == "all":
        queryset = queryset.order_by("-start_at")
    else:
        return Response(
            {"status": "error", "message": "Unknown target scope."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    rows, pagination = _paginate(queryset, request, default_size=8, max_size=20)
    return _participant_response(
        [_participant_card(target, request.user) for target in rows],
        **pagination,
    )


@api_view(["GET"])
@permission_classes([IsTargetParticipant])
def participant_target_detail_view(request, target_id):
    target = get_object_or_404(
        _participant_target_queryset(request.user),
        id=target_id,
    )
    return _participant_response(
        _participant_target_detail_payload(target, request.user)
    )


@api_view(["GET", "POST"])
@permission_classes([IsTrustByteAdmin])
def target_list_create_view(request):
    if request.method == "POST":
        serializer = TargetSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        target = serializer.save(created_by=request.user)
        return Response(
            {
                "status": "success",
                "message": "Target created as a draft.",
                "data": TargetSerializer(target).data,
            },
            status=status.HTTP_201_CREATED,
        )

    queryset = _target_queryset()
    if request.query_params.get("include_archived", "true").lower() == "false":
        queryset = queryset.exclude(status=Target.Status.CANCELLED).filter(
            end_at__gt=timezone.now()
        )
    status_filter = request.query_params.get("status")
    if status_filter:
        queryset = queryset.filter(status=status_filter.upper())
    search = request.query_params.get("search", "").strip()
    if search:
        queryset = queryset.filter(
            Q(title__icontains=search) | Q(description__icontains=search)
        )
    rows, pagination = _paginate(queryset, request, default_size=20)
    return Response(
        {
            "status": "success",
            "data": TargetSerializer(rows, many=True).data,
            **pagination,
        }
    )


@api_view(["GET", "PATCH", "DELETE"])
@permission_classes([IsTrustByteAdmin])
def target_detail_view(request, target_id):
    if request.method == "GET":
        target = _target_or_404(target_id)
        return Response({"status": "success", "data": TargetSerializer(target).data})

    with transaction.atomic():
        target = get_object_or_404(_locked_target_queryset(), id=target_id)
        if target.status != Target.Status.DRAFT:
            if (
                request.method == "PATCH" and target.status == Target.Status.PUBLISHED
                and isinstance(request.data, dict) and set(request.data) == {"repeat"}
                and not hasattr(target, "next_period")
            ):
                serializer = TargetRepeatSerializer(data=request.data)
                serializer.is_valid(raise_exception=True)
                target.repeat = serializer.validated_data["repeat"]
                target.save(update_fields=["repeat", "updated_at"])
            else:
                return Response(
                    {
                        "status": "error",
                        "message": "Published target rules and past periods are locked. Only the latest published period can change whether it repeats.",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif request.method == "DELETE":
            target.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        else:
            serializer = TargetSerializer(target, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            target = serializer.save()

    return Response(
        {
            "status": "success",
            "message": "Target updated.",
            "data": TargetSerializer(target).data,
        }
    )


@api_view(["POST"])
@permission_classes([IsTrustByteAdmin])
def target_publish_view(request, target_id):
    with transaction.atomic():
        target = get_object_or_404(
            _locked_target_queryset(),
            id=target_id,
        )
        if target.status != Target.Status.DRAFT:
            return Response(
                {"status": "error", "message": "Only draft targets can be published."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        target.status = Target.Status.PUBLISHED
        target.published_at = timezone.now()
        target.cancelled_at = None
        target.save(update_fields=[
            "status",
            "published_at",
            "cancelled_at",
            "end_at",
            "updated_at",
        ])

    return Response(
        {
            "status": "success",
            "message": "Target published.",
            "data": TargetSerializer(target).data,
        }
    )


@api_view(["POST"])
@permission_classes([IsTrustByteAdmin])
def target_cancel_view(request, target_id):
    with transaction.atomic():
        target = get_object_or_404(
            _locked_target_queryset(),
            id=target_id,
        )
        if target.status != Target.Status.PUBLISHED:
            return Response(
                {"status": "error", "message": "Only published targets can be cancelled."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if hasattr(target, "next_period"):
            return Response(
                {"status": "error", "message": "This period has ended. Cancel the latest period to stop the series."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        target.status = Target.Status.CANCELLED
        target.cancelled_at = timezone.now()
        target.save(update_fields=["status", "cancelled_at", "end_at", "updated_at"])

    return Response(
        {
            "status": "success",
            "message": "Target cancelled. Existing reward records were retained for audit.",
            "data": TargetSerializer(target).data,
        }
    )


def _leaderboard_entry(entry, target, rank):
    user = entry["user"]
    progress = entry["progress"]
    remaining = max(target.threshold - progress, 0)
    percentage = (
        (progress / target.threshold * 100).quantize(Decimal("0.01"))
        if target.threshold
        else Decimal("0.00")
    )
    return {
        "rank": rank,
        "user_id": str(user.id),
        "username": user.username,
        "full_name": user.get_full_name() or user.username,
        "email": user.email,
        "phone_number": user.phone_number,
        "participant_role": entry["role"],
        "progress": str(progress),
        "remaining": str(remaining),
        "progress_percentage": str(percentage),
        "qualified": progress >= target.threshold,
    }


@api_view(["GET"])
@permission_classes([IsTrustByteAdmin])
def target_leaderboard_view(request, target_id):
    target = _target_or_404(target_id)
    entries = calculate_target_progress(target)
    sync_target_achievements(target, entries)

    roles = []
    if target.audience_customers:
        roles.append(User.Role.CUSTOMER)
    if target.audience_agents:
        roles.append(User.Role.AGENT)
    if target.audience_sub_agents:
        roles.append(User.Role.SUB_AGENT)

    achievements = TargetAchievement.objects.filter(target=target, is_qualified=True)
    top_entries = [
        _leaderboard_entry(entry, target, rank)
        for rank, entry in enumerate(entries[:20], start=1)
    ]
    response = Response(
        {
            "status": "success",
            "data": {
                "target": TargetSerializer(_target_or_404(target_id)).data,
                "leaderboard": top_entries,
                "leaderboard_limit": 20,
                "eligible_participant_count": User.objects.filter(role__in=roles).count(),
                "participants_with_progress": len(entries),
                "qualified_count": achievements.count(),
                "pending_reward_count": achievements.filter(
                    reward_status=TargetAchievement.RewardStatus.PENDING
                ).count(),
            },
        }
    )
    response["Cache-Control"] = "no-store"
    return response


@api_view(["GET"])
@permission_classes([IsTrustByteAdmin])
def target_rewards_view(request, target_id):
    target = _target_or_404(target_id)
    entries = calculate_target_progress(target)
    sync_target_achievements(target, entries)

    queryset = TargetAchievement.objects.filter(
        target=target,
        is_qualified=True,
    ).select_related("user", "target", "target__reward_data_package")

    reward_status = request.query_params.get(
        "reward_status", TargetAchievement.RewardStatus.PENDING
    ).upper()
    if reward_status != "ALL":
        queryset = queryset.filter(reward_status=reward_status)
    search = request.query_params.get("search", "").strip()
    if search:
        queryset = queryset.filter(
            Q(user__username__icontains=search)
            | Q(user__first_name__icontains=search)
            | Q(user__last_name__icontains=search)
            | Q(user__email__icontains=search)
            | Q(user__phone_number__icontains=search)
        )

    rows, pagination = _paginate(queryset, request, default_size=20)
    response = Response(
        {
            "status": "success",
            "data": TargetAchievementSerializer(rows, many=True).data,
            **pagination,
        }
    )
    response["Cache-Control"] = "no-store"
    return response


@api_view(["PATCH"])
@permission_classes([IsTrustByteAdmin])
def reward_fulfillment_view(request, achievement_id):
    serializer = RewardFulfillmentSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    with transaction.atomic():
        achievement = get_object_or_404(
            _locked_achievement_queryset(),
            id=achievement_id,
        )
        reward_status = serializer.validated_data["reward_status"]
        if (
            reward_status == TargetAchievement.RewardStatus.FULFILLED
            and not achievement.is_qualified
        ):
            return Response(
                {
                    "status": "error",
                    "message": "This participant no longer meets the target threshold.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        achievement.reward_status = reward_status
        achievement.fulfillment_reference = serializer.validated_data.get(
            "fulfillment_reference", ""
        )
        achievement.fulfillment_notes = serializer.validated_data.get(
            "fulfillment_notes", ""
        )
        if reward_status == TargetAchievement.RewardStatus.FULFILLED:
            achievement.fulfilled_at = timezone.now()
            achievement.fulfilled_by = request.user
        else:
            achievement.fulfilled_at = None
            achievement.fulfilled_by = None
        achievement.save()

    return Response(
        {
            "status": "success",
            "message": (
                "Reward marked as fulfilled."
                if reward_status == TargetAchievement.RewardStatus.FULFILLED
                else "Reward returned to the pending queue."
            ),
            "data": TargetAchievementSerializer(achievement).data,
        }
    )


@api_view(["GET"])
@permission_classes([IsTrustByteAdmin])
def target_options_view(request):
    packages = DataPackage.objects.filter(is_active=True).order_by("network", "size_gb")
    return Response(
        {
            "status": "success",
            "data": {
                "periods": [
                    {"value": value, "label": label}
                    for value, label in Target.PeriodType.choices
                ],
                "metrics": [
                    {"value": value, "label": label}
                    for value, label in Target.Metric.choices
                ],
                "reward_types": [
                    {"value": value, "label": label}
                    for value, label in Target.RewardType.choices
                ],
                "data_packages": [
                    {
                        "id": str(package.id),
                        "network": package.network,
                        "size_gb": str(package.size_gb),
                        "label": str(package),
                    }
                    for package in packages
                ],
            },
        }
    )
