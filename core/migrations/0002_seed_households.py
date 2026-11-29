from decimal import Decimal

from django.contrib.auth.hashers import make_password
from django.db import migrations

from core.services.traffic_cameras import WENTZVILLE_FORISTELL_CAMERAS


DEFAULT_CATEGORIES = [
    {"name": "Groceries", "monthly_cap": Decimal("500.00"), "color": "#38BDF8", "mealie_linked": True, "sort_order": 1},
    {"name": "Utilities & Bills", "monthly_cap": Decimal("350.00"), "color": "#F59E0B", "mealie_linked": False, "sort_order": 2},
    {"name": "Auto Maintenance", "monthly_cap": Decimal("250.00"), "color": "#10B981", "mealie_linked": False, "sort_order": 3},
    {"name": "Home & Yard", "monthly_cap": Decimal("250.00"), "color": "#A855F7", "mealie_linked": False, "sort_order": 4},
    {"name": "Dining Out", "monthly_cap": Decimal("150.00"), "color": "#F43F5E", "mealie_linked": False, "sort_order": 5},
    {"name": "Pets", "monthly_cap": Decimal("120.00"), "color": "#14B8A6", "mealie_linked": False, "sort_order": 6},
]


def seed_households_and_samuel(apps, schema_editor):
    Household = apps.get_model("core", "Household")
    BudgetCategory = apps.get_model("core", "BudgetCategory")
    User = apps.get_model("core", "User")
    HouseholdMembership = apps.get_model("core", "HouseholdMembership")

    specs = [
        {
            "slug": "sanderson",
            "name": "Sanderson Household",
            "authentik_group": "household:sanderson",
            "mealie_household_slug": "sanderson-household",
            "enable_traffic_cameras": False,
            "traffic_cameras_json": [],
        },
        {
            "slug": "crabshack",
            "name": "CrabShack",
            "authentik_group": "household:crabshack",
            "mealie_household_slug": "crabshack",
            "enable_traffic_cameras": True,
            "traffic_cameras_json": list(WENTZVILLE_FORISTELL_CAMERAS),
        },
        {
            "slug": "parks-household",
            "name": "Parks Household",
            "authentik_group": "household:parks-household",
            "mealie_household_slug": "parks-household",
            "enable_traffic_cameras": False,
            "traffic_cameras_json": [],
        },
    ]

    hh_by_slug = {}
    for spec in specs:
        hh, _ = Household.objects.update_or_create(
            slug=spec["slug"],
            defaults={
                "name": spec["name"],
                "authentik_group": spec["authentik_group"],
                "mealie_household_slug": spec["mealie_household_slug"],
                "enable_traffic_cameras": spec["enable_traffic_cameras"],
                "traffic_cameras_json": spec["traffic_cameras_json"],
            },
        )
        hh_by_slug[spec["slug"]] = hh
        for cat in DEFAULT_CATEGORIES:
            BudgetCategory.objects.get_or_create(
                household=hh,
                name=cat["name"],
                defaults={
                    "monthly_cap": cat["monthly_cap"],
                    "color": cat["color"],
                    "mealie_linked": cat["mealie_linked"],
                    "sort_order": cat["sort_order"],
                },
            )

    samuel = User.objects.filter(email__iexact="badfrog225@gmail.com").first()
    if not samuel:
        samuel, _ = User.objects.get_or_create(
            username="badfrog225",
            defaults={
                "email": "badfrog225@gmail.com",
                "first_name": "Samuel",
                "last_name": "Parks",
                "is_approved": True,
                "password": make_password(None),
            },
        )
    else:
        changed = False
        if not samuel.is_approved:
            samuel.is_approved = True
            changed = True
        if not samuel.first_name:
            samuel.first_name = "Samuel"
            changed = True
        if not samuel.last_name:
            samuel.last_name = "Parks"
            changed = True
        if changed:
            samuel.save()

    HouseholdMembership.objects.update_or_create(
        user=samuel,
        household=hh_by_slug["parks-household"],
        defaults={"role": "admin", "is_default": True},
    )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_households_and_samuel, migrations.RunPython.noop),
    ]
