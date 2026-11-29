from django.conf import settings


def hearth_context(request):
    active_hh = getattr(request, "active_household", None)
    user_hhs = getattr(request, "user_households", [])
    theme = "dark"
    if request.user.is_authenticated:
        theme = getattr(request.user, "theme_preference", "dark") or "dark"
    return {
        "active_household": active_hh,
        "user_households": user_hhs,
        "hearth_theme": theme,
        "oidc_provider_name": settings.OIDC_PROVIDER_NAME,
    }
