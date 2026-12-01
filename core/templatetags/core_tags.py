from django import template
from core.utils import user_has_role

register = template.Library()

@register.filter
def has_role(user, role_names):
    if not user:
        return False
    # Handle comma-separated string from template
    if isinstance(role_names, str):
        role_list = [r.strip() for r in role_names.split(',')]
    else:
        role_list = role_names
        
    return user_has_role(user, role_list)


@register.filter
def role_names(user):
    """Comma-separated role names for display."""
    if not user or not user.is_authenticated:
        return ''
    return ', '.join(ur.role.name for ur in user.user_roles.select_related('role').all())


@register.filter
def split_label(value):
    """'Expire Date (YYYY-MM-DD)' -> 'Expire Date' (format hint is shown by the date picker)."""
    return value.replace(' (YYYY-MM-DD)', '')


@register.filter
def get_item(mapping, key):
    """Dictionary lookup in templates: {{ dict|get_item:key }}"""
    try:
        return mapping.get(key)
    except AttributeError:
        return None
