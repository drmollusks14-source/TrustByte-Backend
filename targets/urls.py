from django.urls import path

from . import views


app_name = "targets"

urlpatterns = [
    path("me/dashboard/", views.participant_dashboard_view, name="participant-dashboard"),
    path("me/targets/", views.participant_target_list_view, name="participant-target-list"),
    path(
        "me/targets/<uuid:target_id>/",
        views.participant_target_detail_view,
        name="participant-target-detail",
    ),
    path("admin/options/", views.target_options_view, name="target-options"),
    path("admin/targets/", views.target_list_create_view, name="target-list-create"),
    path(
        "admin/targets/<uuid:target_id>/",
        views.target_detail_view,
        name="target-detail",
    ),
    path(
        "admin/targets/<uuid:target_id>/publish/",
        views.target_publish_view,
        name="target-publish",
    ),
    path(
        "admin/targets/<uuid:target_id>/cancel/",
        views.target_cancel_view,
        name="target-cancel",
    ),
    path(
        "admin/targets/<uuid:target_id>/leaderboard/",
        views.target_leaderboard_view,
        name="target-leaderboard",
    ),
    path(
        "admin/targets/<uuid:target_id>/rewards/",
        views.target_rewards_view,
        name="target-rewards",
    ),
    path(
        "admin/rewards/<uuid:achievement_id>/",
        views.reward_fulfillment_view,
        name="reward-fulfillment",
    ),
]
