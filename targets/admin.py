from django.contrib import admin

from .models import Target, TargetAchievement


@admin.register(Target)
class TargetAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "period_type",
        "metric",
        "threshold",
        "status",
        "repeat",
        "start_at",
        "end_at",
    )
    list_filter = ("status", "period_type", "repeat", "metric", "reward_type")
    search_fields = ("title", "description")
    readonly_fields = ("end_at", "published_at", "cancelled_at", "created_at", "updated_at")


@admin.register(TargetAchievement)
class TargetAchievementAdmin(admin.ModelAdmin):
    list_display = (
        "target",
        "user",
        "participant_role",
        "progress",
        "is_qualified",
        "reward_status",
        "qualified_at",
    )
    list_filter = ("is_qualified", "reward_status", "participant_role")
    search_fields = ("target__title", "user__username", "user__email", "user__phone_number")
    readonly_fields = ("created_at", "updated_at")
