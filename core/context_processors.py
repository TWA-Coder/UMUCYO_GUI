from django.conf import settings


def app_env(request):
    """Expose whether we're running in development, for the environment badge."""
    return {'debug_mode': settings.DEBUG}
