from rest_framework import permissions


def is_site_admin(user) -> bool:
    """True for anyone allowed into the store's admin dashboard."""
    return bool(
        user
        and user.is_authenticated
        and (getattr(user, "role", None) == "admin" or user.is_staff or user.is_superuser)
    )


class IsSiteAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        return is_site_admin(request.user)


class IsAdminOrReadOnly(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return True
        return is_site_admin(request.user)
