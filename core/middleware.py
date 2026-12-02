from django.shortcuts import redirect
from django.urls import reverse

from core.models import Household, HouseholdMembership, seed_household_defaults


class ActiveHouseholdMiddleware:
    """Attach `request.active_household` and `request.user_households` on every request."""

    EXEMPT_PREFIXES = (
        "/login/",
        "/logout/",
        "/auth/",
        "/admin/",
        "/api/",
        "/static/",
        "/manifest.json",
        "/sw.js",
        "/pending/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.active_household = None
        request.user_households = []

        if request.user.is_authenticated:
            path = request.path
            if not request.user.is_approved and not request.user.is_superuser:
                if not any(path.startswith(p) for p in self.EXEMPT_PREFIXES):
                    return redirect(reverse("pending_approval"))

            memberships = list(
                HouseholdMembership.objects.select_related("household")
                .filter(user=request.user)
                .order_by("-is_default", "household__name")
            )
            households = [m.household for m in memberships]
            request.user_households = households

            active_slug = request.session.get("active_household_slug")
            active = next((h for h in households if h.slug == active_slug), None)
            if not active and request.user.is_superuser and active_slug:
                active = Household.objects.filter(slug=active_slug).first()
            if not active and households:
                active = households[0]
                request.session["active_household_slug"] = active.slug
            if not active and request.user.is_superuser:
                active = Household.objects.order_by("name").first()
                if active:
                    request.session["active_household_slug"] = active.slug

            if not active and (request.user.is_approved or request.user.is_superuser):
                slug = f"personal-{request.user.username.lower()[:24]}"
                active, _ = Household.objects.get_or_create(
                    slug=slug,
                    defaults={"name": f"{request.user.first_name or request.user.username}'s Home"},
                )
                seed_household_defaults(active)
                HouseholdMembership.objects.get_or_create(
                    user=request.user,
                    household=active,
                    defaults={"role": HouseholdMembership.ROLE_ADMIN, "is_default": True},
                )
                request.user_households = [active]
                request.session["active_household_slug"] = active.slug

            request.active_household = active

        return self.get_response(request)
