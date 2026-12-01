from rest_framework.permissions import BasePermission

from core.utils import user_has_role


class HasAnyRole(BasePermission):
    """Allow access only to users holding one of `required_roles` (superusers always pass)."""
    required_roles = ()

    def has_permission(self, request, view):
        return user_has_role(request.user, list(self.required_roles))


class IsAdminRole(HasAnyRole):
    required_roles = ('Admin',)


class CanExecuteSoap(HasAnyRole):
    required_roles = ('Admin', 'Underwriter')
