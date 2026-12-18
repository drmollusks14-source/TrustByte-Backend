from rest_framework.permissions import BasePermission

from account.models import User


class IsTrustByteAdmin(BasePermission):
    message = "Only TrustByte administrators can manage targets."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.role == User.Role.ADMIN
        )


class IsTargetParticipant(BasePermission):
    message = "Only customers, agents, and sub-agents can view participant targets."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.role
            in (User.Role.CUSTOMER, User.Role.AGENT, User.Role.SUB_AGENT)
        )

