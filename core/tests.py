from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import (
    BudgetCategory,
    CalendarEvent,
    GoogleCalendarConnection,
    Household,
    HouseholdMembership,
    SinkingFund,
    Transaction,
    User,
    WorkItem,
    generate_api_key_token,
    seed_household_defaults,
)
from core.services.google_calendar import pull_google_events, push_work_item_to_google
from core.services.oidc_service import _OIDC_DISCOVERY_CACHE
from core.services.recurrence import complete_work_item
from core.services.traffic_cameras import parse_modot_corridor_feed


class HearthTestSuite(TestCase):
    def setUp(self):
        self.sanderson, _ = Household.objects.get_or_create(slug="sanderson", defaults={"name": "Sanderson"})
        seed_household_defaults(self.sanderson)
        self.crabshack, _ = Household.objects.get_or_create(slug="crabshack", defaults={"name": "CrabShack"})
        seed_household_defaults(self.crabshack)

        self.user_a = User.objects.create_user(
            username="caleb", email="caleb@example.com", password="pw", is_approved=True
        )
        HouseholdMembership.objects.create(
            user=self.user_a, household=self.sanderson, role="admin", is_default=True
        )

        self.user_b = User.objects.create_user(
            username="friend", email="friend@example.com", password="pw", is_approved=True
        )
        HouseholdMembership.objects.create(
            user=self.user_b, household=self.crabshack, role="admin", is_default=True
        )

    @override_settings(
        OIDC_ISSUER_URL="https://auth.caciel.net/application/o/hearth",
        OIDC_CLIENT_ID="cid",
        OIDC_CLIENT_SECRET="csec",
        HEARTH_ADMIN_EMAIL="owner@example.com",
    )
    @patch("core.services.oidc_service.httpx.Client")
    def test_oidc_household_sync_and_crabshack_cameras(self, mock_httpx):
        _OIDC_DISCOVERY_CACHE.clear()
        inst = MagicMock()
        inst.__enter__.return_value = inst
        inst.__exit__.return_value = False

        disc = MagicMock()
        disc.json.return_value = {
            "authorization_endpoint": "https://auth.caciel.net/authorize",
            "token_endpoint": "https://auth.caciel.net/token",
            "userinfo_endpoint": "https://auth.caciel.net/userinfo",
        }
        tok = MagicMock()
        tok.json.return_value = {"access_token": "tok-123"}
        ui = MagicMock()
        ui.json.return_value = {
            "sub": "sub-crab-1",
            "email": "crabmember@example.com",
            "name": "Crab Member",
            "groups": ["users", "household:crabshack", "household:sanderson"],
        }
        inst.get.side_effect = [disc, ui]
        inst.post.return_value = tok
        mock_httpx.return_value = inst

        c = Client()
        sess = c.session
        sess["oidc_state"] = "st-1"
        sess.save()

        resp = c.get(reverse("oidc_callback"), {"code": "c-1", "state": "st-1"})
        self.assertEqual(resp.status_code, 302)
        u = User.objects.get(email="crabmember@example.com")
        self.assertTrue(u.is_approved)
        self.assertFalse(u.is_superuser)
        self.assertTrue(HouseholdMembership.objects.filter(user=u, household=self.crabshack).exists())
        self.assertTrue(HouseholdMembership.objects.filter(user=u, household=self.sanderson).exists())
        self.crabshack.refresh_from_db()
        self.assertTrue(self.crabshack.enable_traffic_cameras)
        self.assertEqual(len(self.crabshack.traffic_cameras_json), 8)

    def test_task_completion_logs_budget_and_spawns_recurrence(self):
        auto_cat = BudgetCategory.objects.get(household=self.sanderson, name="Auto Maintenance")
        today = timezone.localdate()
        wi = WorkItem.objects.create(
            household=self.sanderson,
            title="Oil Change",
            due_date=today,
            rrule="quarterly",
            estimated_cost=Decimal("75.00"),
            budget_category=auto_cat,
        )
        done, nxt, tx = complete_work_item(
            wi, actual_cost=Decimal("78.50"), log_to_budget=True, actor=self.user_a
        )
        self.assertTrue(done.is_completed)
        self.assertIsNotNone(tx)
        self.assertEqual(tx.amount, Decimal("78.50"))
        self.assertEqual(tx.category, auto_cat)
        self.assertIsNotNone(nxt)
        self.assertGreater(nxt.due_date, today)
        self.assertFalse(nxt.is_completed)

    def test_api_auth_tenant_isolation_and_openapi(self):
        c = Client()
        # Public health & docs
        self.assertEqual(c.get("/api/v1/health").status_code, 200)
        self.assertEqual(c.get("/api/v1/docs").status_code, 200)
        # Unauthenticated task access rejected
        self.assertEqual(c.get("/api/v1/tasks").status_code, 401)

        # Create CrabShack API key and Sanderson task
        _, crab_token = generate_api_key_token(self.user_b, self.crabshack, "Crab Bot", "write")
        _, read_token = generate_api_key_token(self.user_b, self.crabshack, "Read Only", "read")
        WorkItem.objects.create(household=self.sanderson, title="Secret Sanderson Task")
        WorkItem.objects.create(household=self.crabshack, title="CrabShack Task")

        res = c.get("/api/v1/tasks", HTTP_AUTHORIZATION=f"Bearer {crab_token}")
        self.assertEqual(res.status_code, 200)
        titles = [row["title"] for row in res.json()]
        self.assertEqual(titles, ["CrabShack Task"])

        # Read-only key cannot write
        r_ro = c.post(
            "/api/v1/tasks",
            data=json.dumps({"title": "Blocked"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {read_token}",
        )
        self.assertEqual(r_ro.status_code, 403)

        # Write key creates task & sinking fund contribution works
        sf = SinkingFund.objects.create(
            household=self.crabshack, name="Tires", target_amount=Decimal("800.00"), current_balance=Decimal("100.00")
        )
        r_sf = c.post(
            f"/api/v1/sinking-funds/{sf.id}/contribute",
            data=json.dumps({"amount": 50}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {crab_token}",
        )
        self.assertEqual(r_sf.status_code, 200)
        self.assertEqual(r_sf.json()["current_balance"], 150.0)

        # Mealie grocery trip logs to Groceries
        r_meal = c.post(
            "/api/v1/mealie/shopping-trip",
            data=json.dumps({"store": "Schnucks", "total_amount": 84.25}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {crab_token}",
        )
        self.assertEqual(r_meal.status_code, 200)
        r_bud = c.get("/api/v1/budget/overview?period=M", HTTP_AUTHORIZATION=f"Bearer {crab_token}")
        self.assertEqual(r_bud.status_code, 200)
        self.assertAlmostEqual(r_bud.json()["total_spent"], 84.25)

    @patch("core.services.google_calendar.httpx.Client")
    def test_google_calendar_two_way_sync(self, mock_httpx):
        conn = GoogleCalendarConnection.objects.create(
            user=self.user_a,
            household=self.sanderson,
            access_token="g-tok",
            refresh_token="g-ref",
            token_expires_at=timezone.now() + timedelta(hours=1),
            sync_enabled=True,
        )
        inst = MagicMock()
        inst.__enter__.return_value = inst
        inst.__exit__.return_value = False

        post_resp = MagicMock()
        post_resp.status_code = 200
        post_resp.json.return_value = {"id": "gcal-ev-101"}
        get_resp = MagicMock()
        get_resp.status_code = 200
        get_resp.json.return_value = {
            "items": [
                {
                    "id": "gcal-ext-202",
                    "summary": "Dentist Appointment",
                    "start": {"dateTime": "2026-12-01T14:00:00Z"},
                    "end": {"dateTime": "2026-12-01T15:00:00Z"},
                }
            ]
        }
        inst.post.return_value = post_resp
        inst.get.return_value = get_resp
        mock_httpx.return_value = inst

        wi = WorkItem.objects.create(
            household=self.sanderson, title="Pay HOA", due_date=date(2026, 12, 5), sync_to_google_calendar=True
        )
        pushed = push_work_item_to_google(wi)
        self.assertTrue(pushed)
        wi.refresh_from_db()
        self.assertEqual(wi.google_event_id, "gcal-ev-101")

        pulled = pull_google_events(conn)
        self.assertEqual(pulled, 1)
        self.assertTrue(CalendarEvent.objects.filter(household=self.sanderson, title="Dentist Appointment").exists())

    def test_modot_corridor_camera_parser(self):
        sample = [
            {"location": "70 E/O FORISTELL, MM 205.2", "x": -90.9272, "y": 38.8094, "html": "https://sfs03-traveler.modot.mo.gov/rtplive/MODOT_CAM_102/playlist.m3u8"},
            {"location": "44 AT 270, ST LOUIS", "x": -90.44, "y": 38.55, "html": "https://sfs01-traveler.modot.mo.gov/rtplive/MODOT_CAM_999/playlist.m3u8"},
        ]
        parsed = parse_modot_corridor_feed(sample)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["id"], "modot-102")

    @override_settings(
        OIDC_ISSUER_URL="https://auth.caciel.net/application/o/hearth",
        OIDC_CLIENT_ID="cid",
        OIDC_CLIENT_SECRET="csec",
        HEARTH_ADMIN_EMAIL="owner@example.com",
    )
    @patch("core.services.oidc_service.httpx.Client")
    def test_parks_household_seeded_and_preserves_admin_on_oidc(self, mock_httpx):
        parks = Household.objects.get(slug="parks-household")
        self.assertEqual(parks.name, "Parks Household")
        samuel = User.objects.get(email__iexact="badfrog225@gmail.com")
        mem = HouseholdMembership.objects.get(user=samuel, household=parks)
        self.assertEqual(mem.role, HouseholdMembership.ROLE_ADMIN)

        _OIDC_DISCOVERY_CACHE.clear()
        inst = MagicMock()
        inst.__enter__.return_value = inst
        inst.__exit__.return_value = False
        disc = MagicMock()
        disc.json.return_value = {
            "authorization_endpoint": "https://auth.caciel.net/authorize",
            "token_endpoint": "https://auth.caciel.net/token",
            "userinfo_endpoint": "https://auth.caciel.net/userinfo",
        }
        tok = MagicMock()
        tok.json.return_value = {"access_token": "tok-parks"}
        ui = MagicMock()
        ui.json.return_value = {
            "sub": "sub-samuel-6",
            "email": "Badfrog225@gmail.com",
            "name": "Samuel Parks",
            "groups": ["users", "household:parks-household"],
        }
        inst.get.side_effect = [disc, ui]
        inst.post.return_value = tok
        mock_httpx.return_value = inst

        c = Client()
        sess = c.session
        sess["oidc_state"] = "st-parks"
        sess.save()
        resp = c.get(reverse("oidc_callback"), {"code": "c-parks", "state": "st-parks"})
        self.assertEqual(resp.status_code, 302)

        samuel.refresh_from_db()
        mem.refresh_from_db()
        self.assertEqual(samuel.oidc_sub, "sub-samuel-6")
        self.assertEqual(mem.role, HouseholdMembership.ROLE_ADMIN)

    def test_income_and_category_editing(self):
        c = Client()
        c.force_login(self.user_a)
        r_inc = c.post(reverse("update_income"), {"monthly_income": "6150.50", "period": "M"})
        self.assertEqual(r_inc.status_code, 302)
        self.sanderson.refresh_from_db()
        self.assertEqual(self.sanderson.monthly_income, Decimal("6150.50"))

        cat = BudgetCategory.objects.get(household=self.sanderson, name="Groceries")
        r_edit = c.post(
            reverse("category_edit", args=[cat.id]),
            {"name": "Food & Groceries", "monthly_cap": "650.00", "color": "#10B981", "mealie_linked": "on"},
        )
        self.assertEqual(r_edit.status_code, 302)
        cat.refresh_from_db()
        self.assertEqual(cat.name, "Food & Groceries")
        self.assertEqual(cat.monthly_cap, Decimal("650.00"))
        self.assertTrue(cat.mealie_linked)

        r_del = c.post(reverse("category_delete", args=[cat.id]))
        self.assertEqual(r_del.status_code, 302)
        self.assertFalse(BudgetCategory.objects.filter(id=cat.id).exists())

    @override_settings(MEALIE_BASE_URL="https://mealie.caciel.net", MEALIE_API_KEY="global-crab-tok")
    @patch("core.services.mealie_service.httpx.Client")
    def test_mealie_household_isolation_and_real_links(self, mock_httpx):
        from core.services.mealie_service import _TOKEN_IDENTITY_CACHE, get_random_recipe, get_shopping_lists

        _TOKEN_IDENTITY_CACHE.clear()
        inst = MagicMock()
        inst.__enter__.return_value = inst
        inst.__exit__.return_value = False

        def fake_get(url, headers=None, params=None):
            resp = MagicMock()
            resp.status_code = 200
            if url.endswith("/api/users/self"):
                resp.json.return_value = {"groupSlug": "default", "householdSlug": "crabshack"}
            elif url.endswith("/api/households/shopping/lists"):
                resp.json.return_value = {"items": [{"id": "list-1", "name": "Test"}]}
            elif url.endswith("/api/households/shopping/lists/list-1"):
                resp.json.return_value = {"id": "list-1", "name": "Test", "listItems": [{"id": "i1", "display": "Chicken", "checked": False}]}
            elif url.endswith("/api/recipes"):
                resp.json.return_value = {"items": [{"id": "r1", "name": "Tacos", "slug": "tacos"}]}
            else:
                resp.json.return_value = {}
            return resp

        inst.get.side_effect = fake_get
        mock_httpx.return_value = inst

        parks = Household.objects.get(slug="parks-household")
        parks_shop = get_shopping_lists(parks)
        self.assertFalse(parks_shop["connected"])
        self.assertTrue(parks_shop["needs_household_token"])
        self.assertEqual(parks_shop["items"], [])
        self.assertEqual(parks_shop["create_list_url"], "https://mealie.caciel.net/household/shopping/lists")

        crab_shop = get_shopping_lists(self.crabshack)
        self.assertTrue(crab_shop["connected"])
        self.assertEqual(crab_shop["list_url"], "https://mealie.caciel.net/household/shopping/lists/list-1")
        self.assertEqual(len(crab_shop["items"]), 1)

        rec = get_random_recipe(parks)
        self.assertEqual(rec["url"], "https://mealie.caciel.net/g/default/r/tacos")


