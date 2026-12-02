from django.conf import settings

from core.models import Household


def hearth_context(request):
    active_hh = getattr(request, "active_household", None)
    user_hhs = getattr(request, "user_households", [])
    admin_all_hhs = []
    if request.user.is_authenticated and request.user.is_superuser:
        member_ids = {h.id for h in user_hhs}
        admin_all_hhs = [h for h in Household.objects.order_by("name") if h.id not in member_ids]
    theme = "dark"
    if request.user.is_authenticated:
        theme = getattr(request.user, "theme_preference", "dark") or "dark"
    return {
        "active_household": active_hh,
        "user_households": user_hhs,
        "admin_all_households": admin_all_hhs,
        "hearth_theme": theme,
        "oidc_provider_name": settings.OIDC_PROVIDER_NAME,
    }
