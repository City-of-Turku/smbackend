from rest_framework.permissions import BasePermission

PUSH_MAINTENANCE_DATA_PERMISSION = "maintenance.push_maintenance_data"


class CanPushMaintenanceData(BasePermission):
    """Allows only authenticated users with the dedicated push permission."""

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.has_perm(PUSH_MAINTENANCE_DATA_PERMISSION)
        )
