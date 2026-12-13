from __future__ import annotations

import json
import shutil
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import (
    SCOPE_HOUSEHOLD,
    SCOPE_PERSONAL,
    BudgetCategory,
    CalendarEvent,
    DebtAccount,
    GoogleCalendarConnection,
    Household,
    HouseholdMembership,
    RecurringBill,
    SavingsAccount,
    SinkingFund,
    Transaction,
    User,
    DashboardPreference,
    Vehicle,
    VehicleMaintenanceEntry,
    VehicleMonthlyLog,
    WorkItem,
    WorkItemAttachment,
    generate_api_key_token,
    seed_household_defaults,
)
from core.services.budget_service import compute_budget_overview
from core.services.google_calendar import pull_google_events, push_work_item_to_google
from core.services.oidc_service import _OIDC_DISCOVERY_CACHE
from core.services.receipt_scanner import scan_receipt_image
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
        self.assertEqual(parks_shop["create_list_url"], "https://mealie.caciel.net/shopping-lists")

        crab_shop = get_shopping_lists(self.crabshack)
        self.assertTrue(crab_shop["connected"])
        self.assertEqual(crab_shop["list_url"], "https://mealie.caciel.net/shopping-lists/list-1")
        self.assertEqual(len(crab_shop["items"]), 1)

        rec = get_random_recipe(parks)
        self.assertEqual(rec["url"], "https://mealie.caciel.net/g/default/r/tacos")

    def test_recurring_bills_remaining_cash_and_pie_charts(self):
        self.sanderson.monthly_income = Decimal("5000.00")
        self.sanderson.save(update_fields=["monthly_income"])
        cat_bills = BudgetCategory.objects.get(household=self.sanderson, name="Utilities & Bills")
        cat_groc = BudgetCategory.objects.get(household=self.sanderson, name="Groceries")

        c = Client()
        c.force_login(self.user_a)
        r_fixed = c.post(
            reverse("bill_create"),
            {"name": "Rent", "amount": "1500.00", "bill_type": "fixed", "category_id": cat_bills.id, "due_day": "1"},
        )
        self.assertEqual(r_fixed.status_code, 302)
        r_flex = c.post(
            reverse("bill_create"),
            {"name": "Electric", "amount": "180.50", "bill_type": "flexible", "category_id": cat_bills.id, "due_day": "15"},
        )
        self.assertEqual(r_flex.status_code, 302)

        rent = RecurringBill.objects.get(household=self.sanderson, name="Rent")
        r_edit = c.post(
            reverse("bill_edit", args=[rent.id]),
            {"name": "Mortgage", "amount": "1600.00", "bill_type": "fixed", "category_id": cat_bills.id, "due_day": "1"},
        )
        self.assertEqual(r_edit.status_code, 302)

        Transaction.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            category=cat_groc,
            date=date.today(),
            amount=Decimal("200.00"),
            merchant="Aldi",
        )

        ov = compute_budget_overview(self.sanderson, period="M", scope="all", user=self.user_a)
        self.assertEqual(ov["fixed_total"], Decimal("1600.00"))
        self.assertEqual(ov["flexible_total"], Decimal("180.50"))
        self.assertEqual(ov["bills_total"], Decimal("1780.50"))
        self.assertEqual(ov["one_time_total"], Decimal("200.00"))
        self.assertEqual(ov["remaining_spending_cash"], Decimal("3019.50"))
        self.assertEqual({s["key"] for s in ov["pie_charts"]["overview"]}, {"fixed", "flexible", "onetime", "remaining"})
        self.assertEqual(len(ov["pie_charts"]["bills"]), 2)
        self.assertGreaterEqual(len(ov["pie_charts"]["categories"]), 2)

    def test_transaction_edit_and_sinking_fund_custom_contribute(self):
        cat_groc = BudgetCategory.objects.get(household=self.sanderson, name="Groceries")
        tx = Transaction.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            category=cat_groc,
            date=date.today(),
            amount=Decimal("42.00"),
            merchant="Trader Joes",
        )
        sf = SinkingFund.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            name="Car Tires",
            target_amount=Decimal("800.00"),
            current_balance=Decimal("100.00"),
            monthly_contribution=Decimal("75.00"),
        )
        c = Client()
        c.force_login(self.user_a)
        r_tx = c.post(
            reverse("transaction_edit", args=[tx.id]),
            {"merchant": "Trader Joe's Market", "amount": "55.25", "category_id": cat_groc.id, "scope": SCOPE_HOUSEHOLD},
        )
        self.assertEqual(r_tx.status_code, 302)
        tx.refresh_from_db()
        self.assertEqual(tx.merchant, "Trader Joe's Market")
        self.assertEqual(tx.amount, Decimal("55.25"))

        # Default 1-tap monthly contribution ($75.00)
        c.post(reverse("sinking_fund_contribute", args=[sf.id]), {})
        sf.refresh_from_db()
        self.assertEqual(sf.current_balance, Decimal("175.00"))

        # Custom negative withdrawal (-25.00)
        c.post(reverse("sinking_fund_contribute", args=[sf.id]), {"amount": "-25.00"})
        sf.refresh_from_db()
        self.assertEqual(sf.current_balance, Decimal("150.00"))

    def test_personal_vs_household_scope_isolation_and_superuser_switch(self):
        user_a2 = User.objects.create_user(username="caleb_housemate", email="caleb2@example.com")
        HouseholdMembership.objects.create(user=user_a2, household=self.sanderson, role=HouseholdMembership.ROLE_MEMBER)
        cat_groc = BudgetCategory.objects.get(household=self.sanderson, name="Groceries")

        Transaction.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_PERSONAL,
            category=cat_groc,
            date=date.today(),
            amount=Decimal("99.00"),
            merchant="Secret Gift",
        )
        Transaction.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            category=cat_groc,
            date=date.today(),
            amount=Decimal("50.00"),
            merchant="Shared Milk",
        )
        WorkItem.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_PERSONAL,
            title="Private Task",
            status=WorkItem.STATUS_TODO,
        )

        # Housemate should NOT see user_a's personal transaction
        ov_other = compute_budget_overview(self.sanderson, period="M", scope="all", user=user_a2)
        self.assertEqual(ov_other["one_time_total"], Decimal("50.00"))
        # Owner SHOULD see both personal + shared in scope="all", and only personal in scope="personal"
        ov_owner_all = compute_budget_overview(self.sanderson, period="M", scope="all", user=self.user_a)
        self.assertEqual(ov_owner_all["one_time_total"], Decimal("149.00"))
        ov_owner_personal = compute_budget_overview(self.sanderson, period="M", scope="personal", user=self.user_a)
        self.assertEqual(ov_owner_personal["one_time_total"], Decimal("99.00"))

        # Regular user cannot switch into another household; superuser can
        c_reg = Client()
        c_reg.force_login(user_a2)
        c_reg.get(reverse("switch_household", args=[self.crabshack.slug]))
        self.assertIsNone(c_reg.session.get("active_household_slug"))

        self.user_a.is_superuser = True
        self.user_a.save(update_fields=["is_superuser"])
        c_admin = Client()
        c_admin.force_login(self.user_a)
        c_admin.get(reverse("switch_household", args=[self.crabshack.slug]))
        self.assertEqual(c_admin.session.get("active_household_slug"), self.crabshack.slug)

    def test_quick_apps_add_and_delete(self):
        c = Client()
        c.force_login(self.user_a)
        r_add = c.post(
            reverse("quick_app_add"),
            {"name": "Jellyfin", "url": "https://jellyfin.caciel.net", "color": "#8B5CF6", "badge": "JF"},
        )
        self.assertEqual(r_add.status_code, 302)
        pref = DashboardPreference.objects.get(user=self.user_a, household=self.sanderson)
        self.assertTrue(any(a["name"] == "Jellyfin" for a in pref.quick_apps_json))
        idx = next(i for i, a in enumerate(pref.quick_apps_json) if a["name"] == "Jellyfin")

        r_del = c.post(reverse("quick_app_delete"), {"index": str(idx)})
        self.assertEqual(r_del.status_code, 302)
        pref.refresh_from_db()
        self.assertFalse(any(a["name"] == "Jellyfin" for a in pref.quick_apps_json))

    def test_receipt_scanner_missing_key_and_mocked_gemini(self):
        with override_settings(GEMINI_API_KEY=""):
            res = scan_receipt_image(b"fake-bytes", "image/jpeg", ["Groceries", "Dining Out"])
            self.assertFalse(res["ok"])
            self.assertIn("GEMINI_API_KEY", res["error"])

        c = Client()
        c.force_login(self.user_a)
        fake_file = SimpleUploadedFile("receipt.jpg", b"jpegdata", content_type="image/jpeg")
        with override_settings(GEMINI_API_KEY="test-key"), patch("core.services.receipt_scanner.httpx.Client") as mock_httpx:
            inst = MagicMock()
            inst.__enter__.return_value = inst
            inst.__exit__.return_value = False
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": '{"merchant":"Costco","amount":"142.37","date":"2026-12-01","category":"Groceries","notes":"Bulk food"}'
                                }
                            ]
                        }
                    }
                ]
            }
            inst.post.return_value = resp
            mock_httpx.return_value = inst

            r_scan = c.post(reverse("receipt_scan"), {"receipt": fake_file})
            self.assertEqual(r_scan.status_code, 200)
            payload = r_scan.json()
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["merchant"], "Costco")
            self.assertEqual(payload["amount"], "142.37")

    def test_recurring_bill_syncs_to_task_homepage_and_notifications(self):
        from core.services.notifications import run_due_reminders

        today = timezone.localdate()
        cat_bills = BudgetCategory.objects.get(household=self.sanderson, name="Utilities & Bills")
        c = Client()
        c.force_login(self.user_a)

        # Create a shared fixed bill and a personal flexible bill both due today
        c.post(
            reverse("bill_create"),
            {
                "name": "Internet",
                "amount": "80.00",
                "bill_type": "fixed",
                "category_id": cat_bills.id,
                "due_day": str(today.day),
                "scope": SCOPE_HOUSEHOLD,
            },
        )
        c.post(
            reverse("bill_create"),
            {
                "name": "Electric",
                "amount": "140.00",
                "bill_type": "flexible",
                "category_id": cat_bills.id,
                "due_day": str(today.day),
                "scope": SCOPE_PERSONAL,
            },
        )

        internet_bill = RecurringBill.objects.get(household=self.sanderson, name="Internet")
        electric_bill = RecurringBill.objects.get(household=self.sanderson, name="Electric")
        internet_task = WorkItem.objects.get(recurring_bill=internet_bill, completed_at__isnull=True)
        electric_task = WorkItem.objects.get(recurring_bill=electric_bill, completed_at__isnull=True)

        self.assertEqual(internet_task.due_date, today)
        self.assertEqual(internet_task.title, "Pay Internet")
        self.assertEqual(internet_task.estimated_cost, Decimal("80.00"))
        self.assertEqual(electric_task.scope, SCOPE_PERSONAL)

        # Both due-today bill tasks appear in Home Today's Focus
        home_resp = c.get(reverse("home"))
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, "Pay Internet")
        self.assertContains(home_resp, "Pay Electric")
        self.assertContains(home_resp, "💳 Bill")

        # Notifications: personal bill should NOT post to shared household Discord webhook
        self.sanderson.discord_webhook_url = "https://discord.com/api/webhooks/test/123"
        self.sanderson.save(update_fields=["discord_webhook_url"])
        with patch("core.services.notifications.send_discord_webhook", return_value=True) as mock_discord:
            sent = run_due_reminders()
            self.assertGreaterEqual(sent, 1)
            titles = [call.args[1] for call in mock_discord.call_args_list]
            self.assertTrue(any("Pay Internet" in t for t in titles))
            self.assertFalse(any("Pay Electric" in t for t in titles))

        # Completing the flexible bill updates its monthly amount, schedules next month, and creates NO duplicate Transaction
        c.post(
            reverse("task_complete", args=[electric_task.id]),
            {"log_to_budget": "1", "actual_cost": "155.25", "next": "/"},
        )
        electric_bill.refresh_from_db()
        self.assertEqual(electric_bill.amount, Decimal("155.25"))
        self.assertEqual(Transaction.objects.filter(work_item=electric_task).count(), 0)
        next_electric = WorkItem.objects.get(recurring_bill=electric_bill, completed_at__isnull=True)
        self.assertGreater(next_electric.due_date, today)
        self.assertEqual(next_electric.estimated_cost, Decimal("155.25"))

    def test_personal_income_and_household_income_aggregation(self):
        user_b = User.objects.create_user(username="roommate_b", email="b@example.com", is_approved=True)
        HouseholdMembership.objects.create(user=user_b, household=self.sanderson, role=HouseholdMembership.ROLE_MEMBER)

        c_a = Client()
        c_a.force_login(self.user_a)
        c_a.post(reverse("update_income"), {"monthly_income": "3200.00", "period": "M", "scope": "all"})

        c_b = Client()
        c_b.force_login(user_b)
        c_b.post(reverse("update_income"), {"monthly_income": "2800.00", "period": "M", "scope": "personal"})

        self.sanderson.refresh_from_db()
        self.assertEqual(self.sanderson.monthly_income, Decimal("6000.00"))

        ov_a_personal = compute_budget_overview(self.sanderson, period="M", scope="personal", user=self.user_a)
        self.assertEqual(ov_a_personal["income"], Decimal("3200.00"))
        ov_b_personal = compute_budget_overview(self.sanderson, period="M", scope="personal", user=user_b)
        self.assertEqual(ov_b_personal["income"], Decimal("2800.00"))
        ov_household = compute_budget_overview(self.sanderson, period="M", scope="all", user=self.user_a)
        self.assertEqual(ov_household["income"], Decimal("6000.00"))
        self.assertEqual(len(ov_household["member_incomes"]), 2)

    def test_home_and_budget_render_svg_donut_data_and_uncategorized(self):
        cat_bills = BudgetCategory.objects.get(household=self.sanderson, name="Utilities & Bills")
        RecurringBill.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            category=cat_bills,
            name="Power",
            bill_type=RecurringBill.BILL_FIXED,
            amount=Decimal("480.99"),
            due_day=5,
        )
        RecurringBill.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            category=None,
            name="Mystery Bill",
            bill_type=RecurringBill.BILL_FIXED,
            amount=Decimal("500.00"),
            due_day=10,
        )
        ov = compute_budget_overview(self.sanderson, period="M", scope="all", user=self.user_a)
        cat_names = [c["name"] for c in ov["categories"]]
        self.assertIn("Uncategorized", cat_names)
        self.assertTrue(any(s["label"] == "Uncategorized" for s in ov["pie_charts"]["categories"]))

        c = Client()
        c.force_login(self.user_a)
        r_home = c.get(reverse("home"))
        self.assertEqual(r_home.status_code, 200)
        self.assertContains(r_home, "hearth-home-pie-data")
        self.assertContains(r_home, "renderHearthDonutSvg")

        r_budget = c.get(reverse("budget"))
        self.assertEqual(r_budget.status_code, 200)
        self.assertContains(r_budget, "hearth-pie-data")
        self.assertContains(r_budget, "budgetPieSvg")
        self.assertNotContains(r_budget, '<path :d="seg.d"')

    def test_savings_and_debt_accounts_scope_overview_and_pies(self):
        user_b = User.objects.create_user(username="roommate_sav", email="sav@example.com", is_approved=True)
        HouseholdMembership.objects.create(user=user_b, household=self.sanderson, role=HouseholdMembership.ROLE_MEMBER)

        c = Client()
        c.force_login(self.user_a)
        r_sav = c.post(
            reverse("savings_create"),
            {
                "name": "Ally High Yield",
                "account_type": SavingsAccount.TYPE_HYS,
                "balance": "2500.00",
                "apy": "4.25",
                "monthly_contribution": "200.00",
                "institution": "Ally Bank",
                "scope": SCOPE_HOUSEHOLD,
            },
        )
        self.assertEqual(r_sav.status_code, 302)
        c.post(
            reverse("savings_create"),
            {
                "name": "Personal Roth IRA",
                "account_type": SavingsAccount.TYPE_IRA,
                "balance": "1000.00",
                "scope": SCOPE_PERSONAL,
            },
        )
        SinkingFund.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            name="Vacation",
            target_amount=Decimal("2000.00"),
            current_balance=Decimal("500.00"),
            monthly_contribution=Decimal("100.00"),
        )
        ally = SavingsAccount.objects.get(household=self.sanderson, name="Ally High Yield")
        c.post(reverse("savings_adjust", args=[ally.id]), {})
        ally.refresh_from_db()
        self.assertEqual(ally.balance, Decimal("2700.00"))

        r_debt = c.post(
            reverse("debt_create"),
            {
                "name": "Auto Loan",
                "debt_type": DebtAccount.TYPE_AUTO,
                "current_balance": "4000.00",
                "original_balance": "10000.00",
                "apr": "5.50",
                "minimum_payment": "350.00",
                "due_day": "12",
                "scope": SCOPE_HOUSEHOLD,
            },
        )
        self.assertEqual(r_debt.status_code, 302)
        auto = DebtAccount.objects.get(household=self.sanderson, name="Auto Loan")
        self.assertEqual(auto.percent_paid, 60)
        c.post(reverse("debt_payment", args=[auto.id]), {"amount": "4500.00"})
        auto.refresh_from_db()
        self.assertEqual(auto.current_balance, Decimal("0.00"))
        self.assertEqual(auto.percent_paid, 100)

        # Reset balance to verify overview & pie datasets cleanly
        c.post(
            reverse("debt_edit", args=[auto.id]),
            {"name": "Auto Loan", "debt_type": DebtAccount.TYPE_AUTO, "current_balance": "1500.00", "minimum_payment": "350.00"},
        )
        ov_a = compute_budget_overview(self.sanderson, period="M", scope="all", user=self.user_a)
        self.assertEqual(ov_a["savings_accounts_total"], Decimal("3700.00"))
        self.assertEqual(ov_a["sinking_funds_total"], Decimal("500.00"))
        self.assertEqual(ov_a["total_savings"], Decimal("4200.00"))
        self.assertEqual(ov_a["total_debt"], Decimal("1500.00"))
        self.assertEqual(ov_a["net_savings_position"], Decimal("2700.00"))
        self.assertTrue(any(s["key"] == "sinking_funds" for s in ov_a["pie_charts"]["savings"]))
        self.assertEqual(len(ov_a["pie_charts"]["debt"]), 1)

        # Housemate should not see user_a's personal IRA
        ov_b = compute_budget_overview(self.sanderson, period="M", scope="all", user=user_b)
        self.assertEqual(ov_b["savings_accounts_total"], Decimal("2700.00"))

    def test_household_gemini_api_key_used_by_receipt_scan(self):
        c = Client()
        c.force_login(self.user_a)
        r_save = c.post(reverse("update_ai_scanner"), {"gemini_api_key": "hh-gemini-key-123"})
        self.assertEqual(r_save.status_code, 302)
        self.sanderson.refresh_from_db()
        self.assertEqual(self.sanderson.gemini_api_key, "hh-gemini-key-123")

        fake_file = SimpleUploadedFile("receipt.jpg", b"jpegdata", content_type="image/jpeg")
        with override_settings(GEMINI_API_KEY=""), patch("core.services.receipt_scanner.httpx.Client") as mock_httpx:
            inst = MagicMock()
            inst.__enter__.return_value = inst
            inst.__exit__.return_value = False
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                "candidates": [{"content": {"parts": [{"text": '{"merchant":"Aldi","amount":48.10,"date":"2026-12-02","category":"Groceries","notes":"Produce"}'}]}}]
            }
            inst.post.return_value = resp
            mock_httpx.return_value = inst

            r_scan = c.post(reverse("receipt_scan"), {"receipt": fake_file})
            self.assertEqual(r_scan.status_code, 200)
            self.assertTrue(r_scan.json()["ok"])
            self.assertEqual(inst.post.call_args.kwargs["params"]["key"], "hh-gemini-key-123")

        c.post(reverse("update_ai_scanner"), {"clear": "1"})
        self.sanderson.refresh_from_db()
        self.assertEqual(self.sanderson.gemini_api_key, "")

    @override_settings(MEALIE_BASE_URL="https://mealie.caciel.net", MEALIE_API_KEY="global-crab-tok")
    @patch("core.services.mealie_service.httpx.Client")
    def test_templates_render_svg_effects_and_mobile_wrapping(self, mock_httpx):
        inst = MagicMock()
        inst.__enter__.return_value = inst
        inst.__exit__.return_value = False
        def fake_get(url, headers=None, params=None):
            resp = MagicMock()
            resp.status_code = 200
            if url.endswith("/api/users/self"):
                resp.json.return_value = {"groupSlug": "default", "householdSlug": "sanderson"}
            elif url.endswith("/api/recipes"):
                resp.json.return_value = {"items": [{"id": "r1", "name": "Super Long Mobile Test Recipe Name With Many Words", "slug": "long-recipe"}]}
            else:
                resp.json.return_value = {"items": []}
            return resp
        inst.get.side_effect = fake_get
        mock_httpx.return_value = inst

        c = Client()
        c.force_login(self.user_a)
        for url in [
            reverse("home"),
            reverse("budget") + "?tab=overview",
            reverse("budget") + "?tab=savings",
            reverse("budget") + "?tab=debt",
            reverse("budget") + "?tab=funds",
            reverse("settings"),
        ]:
            resp = c.get(url)
            self.assertEqual(resp.status_code, 200)

        r_home = c.get(reverse("home"))
        self.assertContains(r_home, 'x-effect="drawHomePie($el)"')
        r_budget = c.get(reverse("budget") + "?tab=overview")
        self.assertContains(r_budget, 'x-effect="drawPie($el)"')
        r_meals = c.get(reverse("meals"))
        self.assertEqual(r_meals.status_code, 200)
        self.assertContains(r_meals, "break-words whitespace-normal")
        r_settings = c.get(reverse("settings"))
        self.assertContains(r_settings, 'id="ai-scanner"')

    def test_debt_dynamic_sync_to_bills_tasks_and_payoff(self):
        c = Client()
        c.force_login(self.user_a)
        cat_bills = BudgetCategory.objects.get(household=self.sanderson, name="Utilities & Bills")

        # 1. Creating a DebtAccount with minimum_payment & due_day creates synced Bill + Task
        c.post(
            reverse("debt_create"),
            {
                "name": "Chase Sapphire",
                "debt_type": DebtAccount.TYPE_CREDIT_CARD,
                "current_balance": "1200.00",
                "minimum_payment": "214.73",
                "due_day": "15",
                "scope": SCOPE_HOUSEHOLD,
                "sync_to_bills_present": "1",
                "sync_to_bills": "1",
            },
        )
        debt = DebtAccount.objects.get(household=self.sanderson, name="Chase Sapphire")
        bill = RecurringBill.objects.get(debt_account=debt)
        self.assertTrue(bill.is_active)
        self.assertEqual(bill.amount, Decimal("214.73"))
        self.assertEqual(bill.category, cat_bills)
        task = WorkItem.objects.get(recurring_bill=bill, completed_at__isnull=True)
        self.assertEqual(task.title, "Pay Chase Sapphire")
        self.assertEqual(task.estimated_cost, Decimal("214.73"))

        # 2. Completing task with extra payment reduces balance, keeps minimum_payment, no duplicate Transaction
        c.post(
            reverse("task_complete", args=[task.id]),
            {"log_to_budget": "1", "actual_cost": "300.00", "budget_category_id": cat_bills.id},
        )
        debt.refresh_from_db()
        bill.refresh_from_db()
        self.assertEqual(debt.current_balance, Decimal("900.00"))
        self.assertEqual(debt.minimum_payment, Decimal("214.73"))
        self.assertEqual(Transaction.objects.filter(household=self.sanderson).count(), 0)
        self.assertEqual(WorkItem.objects.filter(recurring_bill=bill, completed_at__isnull=True).count(), 1)

        # 3. Editing the synced bill updates DebtAccount; deleting it sets sync_to_bills=False
        c.post(
            reverse("bill_edit", args=[bill.id]),
            {
                "name": "Chase Freedom",
                "bill_type": RecurringBill.BILL_FIXED,
                "amount": "225.00",
                "due_day": "20",
                "category_id": cat_bills.id,
                "scope": SCOPE_HOUSEHOLD,
            },
        )
        debt.refresh_from_db()
        self.assertEqual(debt.name, "Chase Freedom")
        self.assertEqual(debt.minimum_payment, Decimal("225.00"))
        self.assertEqual(debt.due_day, 20)

        # 4. Paying off debt to $0.00 via task completion deactivates bill & stops spawning next month
        next_task = WorkItem.objects.get(recurring_bill=bill, completed_at__isnull=True)
        c.post(
            reverse("task_complete", args=[next_task.id]),
            {"log_to_budget": "1", "actual_cost": "900.00", "budget_category_id": cat_bills.id},
        )
        debt.refresh_from_db()
        bill.refresh_from_db()
        self.assertEqual(debt.current_balance, Decimal("0.00"))
        self.assertFalse(bill.is_active)
        self.assertEqual(WorkItem.objects.filter(recurring_bill=bill, completed_at__isnull=True).count(), 0)

    def test_preexisting_debt_backfills_on_budget_load_and_respects_unsync(self):
        c = Client()
        c.force_login(self.user_a)
        debt = DebtAccount.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            name="Preexisting Student Loan",
            debt_type=DebtAccount.TYPE_STUDENT,
            current_balance=Decimal("5000.00"),
            minimum_payment=Decimal("185.00"),
            due_day=10,
            sync_to_bills=True,
        )
        # Loading Budget triggers ensure_household_debt_sync
        r_cat = c.get(reverse("budget") + "?tab=categories")
        self.assertEqual(r_cat.status_code, 200)
        self.assertContains(r_cat, "All Bills:")
        bill = RecurringBill.objects.get(debt_account=debt)
        self.assertEqual(bill.amount, Decimal("185.00"))
        self.assertTrue(WorkItem.objects.filter(recurring_bill=bill, completed_at__isnull=True).exists())

        # Deleting the synced bill marks sync_to_bills=False so reload doesn't recreate it
        c.post(reverse("bill_delete", args=[bill.id]))
        debt.refresh_from_db()
        self.assertFalse(debt.sync_to_bills)
        c.get(reverse("budget") + "?tab=bills")
        self.assertFalse(RecurringBill.objects.filter(debt_account=debt).exists())

    def test_outside_deposits_and_savings_transfers_to_spending_cash(self):
        self.sanderson.monthly_income = Decimal("3000.00")
        self.sanderson.save(update_fields=["monthly_income"])
        acc = SavingsAccount.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            name="Emergency HYS",
            account_type=SavingsAccount.TYPE_HYS,
            balance=Decimal("1000.00"),
        )
        sf = SinkingFund.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            name="Car Repair",
            target_amount=Decimal("600.00"),
            current_balance=Decimal("400.00"),
        )

        c = Client()
        c.force_login(self.user_a)

        # 1. Outside deposit boosts remaining_spending_cash without counting as expense or Uncategorized
        r_out = c.post(
            reverse("deposit_create"),
            {"transfer_source": "outside", "merchant": "Freelance Gig", "amount": "500.00", "scope": SCOPE_HOUSEHOLD},
        )
        self.assertEqual(r_out.status_code, 302)
        ov = compute_budget_overview(self.sanderson, period="M", scope="all", user=self.user_a)
        self.assertEqual(ov["deposits_total"], Decimal("500.00"))
        self.assertEqual(ov["total_inflow"], Decimal("3500.00"))
        self.assertEqual(ov["one_time_total"], Decimal("0.00"))
        self.assertEqual(ov["remaining_spending_cash"], Decimal("3500.00"))
        self.assertFalse(any(cat["name"] == "Uncategorized" for cat in ov["categories"]))

        # 2. Overdraft from SavingsAccount is rejected cleanly
        c.post(
            reverse("deposit_create"),
            {"transfer_source": "savings_account", "savings_account_id": acc.id, "amount": "1500.00"},
        )
        acc.refresh_from_db()
        self.assertEqual(acc.balance, Decimal("1000.00"))

        # 3. Valid transfer from SavingsAccount & SinkingFund reduces balances and adds to Spending Cash
        c.post(
            reverse("deposit_create"),
            {"transfer_source": "savings_account", "savings_account_id": acc.id, "amount": "250.00"},
        )
        c.post(
            reverse("deposit_create"),
            {"transfer_source": "sinking_fund", "sinking_fund_id": sf.id, "amount": "100.00"},
        )
        acc.refresh_from_db()
        sf.refresh_from_db()
        self.assertEqual(acc.balance, Decimal("750.00"))
        self.assertEqual(sf.current_balance, Decimal("300.00"))

        ov2 = compute_budget_overview(self.sanderson, period="M", scope="all", user=self.user_a)
        self.assertEqual(ov2["deposits_total"], Decimal("850.00"))
        self.assertEqual(ov2["remaining_spending_cash"], Decimal("3850.00"))

        # 4. Move money FROM Spending Cash INTO SavingsAccount via move_with_cash=1
        c.post(reverse("savings_adjust", args=[acc.id]), {"amount": "200.00", "move_with_cash": "1"})
        acc.refresh_from_db()
        self.assertEqual(acc.balance, Decimal("950.00"))
        ov3 = compute_budget_overview(self.sanderson, period="M", scope="all", user=self.user_a)
        self.assertEqual(ov3["transfers_to_savings_total"], Decimal("200.00"))
        self.assertEqual(ov3["remaining_spending_cash"], Decimal("3650.00"))
        self.assertFalse(any(cat["name"] == "Uncategorized" for cat in ov3["categories"]))
        self.assertTrue(any(s["key"] == "to_savings" for s in ov3["pie_charts"]["overview"]))

        r_ledger = c.get(reverse("budget") + "?tab=ledger")
        self.assertEqual(r_ledger.status_code, 200)
        self.assertContains(r_ledger, "+$500.00")
        self.assertContains(r_ledger, "From Savings")
        self.assertContains(r_ledger, "To Savings")

    def test_api_deposits_endpoint(self):
        _, raw_key = generate_api_key_token(self.user_a, self.sanderson, "Test API Key", scope="write")
        acc = SavingsAccount.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            name="API Vault",
            balance=Decimal("600.00"),
        )
        c = Client()
        headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}

        r1 = c.post(
            "/api/v1/deposits",
            data=json.dumps({"amount": "150.00", "merchant": "Cashback", "transfer_source": "outside"}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["kind"], Transaction.KIND_INCOME)

        r2 = c.post(
            "/api/v1/deposits",
            data=json.dumps({"amount": "200.00", "transfer_source": "savings_account", "savings_account_id": acc.id}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["savings_balance"], 400.0)

    def test_task_edit_category_grouping_and_add_category_from_tasks(self):
        c = Client()
        c.force_login(self.user_a)
        cat_auto = BudgetCategory.objects.get(household=self.sanderson, name="Auto Maintenance")

        wi = WorkItem.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            scope=SCOPE_HOUSEHOLD,
            title="Oil Change",
            status=WorkItem.STATUS_TODO,
            due_date=date(2026, 12, 10),
        )
        r_edit = c.post(
            reverse("task_edit", args=[wi.id]),
            {
                "title": "Full Synthetic Oil Change",
                "notes": "Bring coupon",
                "status": "in_progress",
                "priority": "high",
                "start_date": "2026-12-08",
                "due_date": "2026-12-12",
                "due_time": "09:30",
                "rrule": "quarterly",
                "estimated_cost": "75.50",
                "budget_category_id": str(cat_auto.id),
                "scope": SCOPE_PERSONAL,
                "next": "/tasks/?view=checklist",
            },
        )
        self.assertEqual(r_edit.status_code, 302)
        wi.refresh_from_db()
        self.assertEqual(wi.title, "Full Synthetic Oil Change")
        self.assertEqual(wi.notes, "Bring coupon")
        self.assertEqual(wi.status, "in_progress")
        self.assertEqual(wi.priority, "high")
        self.assertEqual(wi.start_date, date(2026, 12, 8))
        self.assertEqual(wi.due_date, date(2026, 12, 12))
        self.assertEqual(wi.due_time.strftime("%H:%M"), "09:30")
        self.assertEqual(wi.rrule, "quarterly")
        self.assertEqual(wi.estimated_cost, Decimal("75.50"))
        self.assertEqual(wi.budget_category, cat_auto)
        self.assertEqual(wi.scope, SCOPE_PERSONAL)

        # Marking done via edit sets completed_at
        c.post(reverse("task_edit", args=[wi.id]), {"title": wi.title, "status": "done"})
        wi.refresh_from_db()
        self.assertIsNotNone(wi.completed_at)

        # Add Category directly from Tasks redirects back to Tasks
        r_cat = c.post(
            reverse("category_create"),
            {"name": "Garage Workshop", "monthly_cap": "150", "color": "#22C55E", "next": "/tasks/?view=checklist"},
        )
        self.assertEqual(r_cat.status_code, 302)
        self.assertEqual(r_cat.url, "/tasks/?view=checklist")
        self.assertTrue(BudgetCategory.objects.filter(household=self.sanderson, name="Garage Workshop").exists())

        # Checklist grouped by category renders category section & Edit button
        r_list = c.get(reverse("tasks") + "?view=checklist&group=category")
        self.assertEqual(r_list.status_code, 200)
        self.assertContains(r_list, "Auto Maintenance")
        self.assertContains(r_list, "Full Synthetic Oil Change")
        self.assertContains(r_list, "openEdit(")

    def test_kanban_columns_crud_and_custom_status_assignment(self):
        c = Client()
        c.force_login(self.user_a)

        # Add custom column "Blocked"
        r_add = c.post(reverse("kanban_column_add"), {"label": "Blocked", "color": "#EF4444"})
        self.assertEqual(r_add.status_code, 302)
        self.sanderson.refresh_from_db()
        cols = self.sanderson.get_kanban_columns()
        self.assertTrue(any(col["id"] == "blocked" and col["label"] == "Blocked" for col in cols))

        # Rename & reorder column
        c.post(reverse("kanban_column_edit"), {"col_id": "blocked", "label": "Blocked / Stuck", "color": "#DC2626", "move": "left"})
        self.sanderson.refresh_from_db()
        cols = self.sanderson.get_kanban_columns()
        self.assertTrue(any(col["id"] == "blocked" and col["label"] == "Blocked / Stuck" for col in cols))

        # Move a task into custom column
        wi = WorkItem.objects.create(household=self.sanderson, owner=self.user_a, title="Permit Approval", status="todo")
        c.post(reverse("task_status", args=[wi.id]), {"status": "blocked"})
        wi.refresh_from_db()
        self.assertEqual(wi.status, "blocked")

        # Cannot delete "done", deleting "blocked" migrates task cleanly
        c.post(reverse("kanban_column_delete"), {"col_id": "done"})
        self.sanderson.refresh_from_db()
        self.assertTrue(any(col["id"] == "done" for col in self.sanderson.get_kanban_columns()))

        c.post(reverse("kanban_column_delete"), {"col_id": "blocked"})
        self.sanderson.refresh_from_db()
        self.assertFalse(any(col["id"] == "blocked" for col in self.sanderson.get_kanban_columns()))
        wi.refresh_from_db()
        self.assertNotEqual(wi.status, "blocked")

    def test_gantt_zoom_levels_and_calendar_view(self):
        cat = BudgetCategory.objects.get(household=self.sanderson, name="Home & Yard")
        WorkItem.objects.create(
            household=self.sanderson,
            owner=self.user_a,
            title="Deck Stain",
            budget_category=cat,
            start_date=date(2026, 12, 5),
            due_date=date(2026, 12, 9),
            estimated_cost=Decimal("120.00"),
        )
        c = Client()
        c.force_login(self.user_a)

        for url, marker in [
            (reverse("tasks") + "?view=gantt&zoom=year&year=2026", "Deck Stain"),
            (reverse("tasks") + "?view=gantt&zoom=month&year=2026&month=12", "December 2026"),
            (reverse("tasks") + "?view=gantt&zoom=days&day=2026-12-06", "Dec 06"),
            (reverse("tasks") + "?view=calendar&year=2026&month=12", "hearth-cal-days"),
        ]:
            resp = c.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, marker)

    def test_vehicle_log_maintenance_budget_and_task_sync(self):
        roommate = User.objects.create_user(
            username="roommate", email="roommate@example.com", password="pw", is_approved=True
        )
        HouseholdMembership.objects.create(
            user=roommate, household=self.sanderson, role="member", is_default=True
        )

        c_a = Client()
        c_a.force_login(self.user_a)
        c_r = Client()
        c_r.force_login(roommate)

        # Create a household vehicle and a personal vehicle owned by user_a
        resp = c_a.post(
            reverse("vehicle_create"),
            {
                "name": "Chevy Astro",
                "year": "2004",
                "make": "Chevy",
                "model_name": "Astro",
                "vehicle_type": Vehicle.TYPE_VAN,
                "current_mileage": "190000",
                "scope": SCOPE_HOUSEHOLD,
            },
        )
        self.assertEqual(resp.status_code, 302)
        c_a.post(
            reverse("vehicle_create"),
            {
                "name": "Suzuki Intruder",
                "vehicle_type": Vehicle.TYPE_MOTORCYCLE,
                "current_mileage": "12000",
                "scope": SCOPE_PERSONAL,
            },
        )

        # Scope check: same-household roommate sees Astro (household) but NOT user_a's personal motorcycle
        resp_r = c_r.get(reverse("budget") + "?tab=vehicles")
        self.assertEqual(resp_r.status_code, 200)
        self.assertContains(resp_r, "Chevy Astro")
        self.assertNotContains(resp_r, "Suzuki Intruder")

        # Cross-household isolation: user_b (CrabShack) sees neither
        c_b = Client()
        c_b.force_login(self.user_b)
        resp_b = c_b.get(reverse("budget") + "?tab=vehicles")
        self.assertEqual(resp_b.status_code, 200)
        self.assertNotContains(resp_b, "190000")

        astro = Vehicle.objects.get(household=self.sanderson, name="Chevy Astro")
        today = timezone.localdate()

        # Monthly log: odometer + fuel -> syncs Auto Maintenance Ledger transaction
        c_a.post(
            reverse("vehicle_monthly_log_save", args=[astro.id]),
            {
                "year": str(today.year),
                "month": str(today.month),
                "mileage": "190420",
                "fuel_cost": "85.50",
                "annotations": "Checked tires and topped off coolant",
            },
        )
        astro.refresh_from_db()
        self.assertEqual(astro.current_mileage, 190420)
        lg = VehicleMonthlyLog.objects.get(vehicle=astro, year=today.year, month=today.month)
        self.assertIsNotNone(lg.fuel_transaction)
        self.assertEqual(lg.fuel_transaction.source, Transaction.SOURCE_VEHICLE)
        self.assertEqual(lg.fuel_transaction.amount, Decimal("85.50"))
        self.assertEqual(lg.fuel_transaction.category.name, "Auto Maintenance")

        # Setting fuel to 0 deletes linked fuel transaction cleanly
        c_a.post(
            reverse("vehicle_monthly_log_save", args=[astro.id]),
            {
                "year": str(today.year),
                "month": str(today.month),
                "mileage": "190500",
                "fuel_cost": "0.00",
                "annotations": "Zeroed fuel",
            },
        )
        lg.refresh_from_db()
        self.assertIsNone(lg.fuel_transaction)
        self.assertFalse(Transaction.objects.filter(household=self.sanderson, source=Transaction.SOURCE_VEHICLE).exists())

        # Log a completed replaced part + completed incident -> both hit Budget Overview
        c_a.post(
            reverse("vehicle_entry_create"),
            {
                "vehicle_id": str(astro.id),
                "kind": VehicleMaintenanceEntry.KIND_PART,
                "action": VehicleMaintenanceEntry.ACTION_REPLACE,
                "component": "Air Filter",
                "date": today.isoformat(),
                "cost": "24.00",
                "mileage_at_service": "190500",
            },
        )
        c_a.post(
            reverse("vehicle_entry_create"),
            {
                "vehicle_id": str(astro.id),
                "kind": VehicleMaintenanceEntry.KIND_INCIDENT,
                "action": VehicleMaintenanceEntry.ACTION_REPAIR,
                "component": "Alternator Belt",
                "date": today.isoformat(),
                "cost": "110.00",
                "description": "Snapped belt on I-70",
            },
        )
        auto_cat = BudgetCategory.objects.get(household=self.sanderson, name="Auto Maintenance")
        overview = compute_budget_overview(self.sanderson, period="M", scope="all", user=self.user_a)
        auto_row = next(r for r in overview["categories"] if r["id"] == auto_cat.id)
        self.assertEqual(auto_row["spent"], Decimal("134.00"))

        # Scheduled recurring maintenance -> creates linked WorkItem; completing WorkItem completes entry, logs cost ONCE, and spawns next entry + task
        c_a.post(
            reverse("vehicle_entry_create"),
            {
                "vehicle_id": str(astro.id),
                "kind": VehicleMaintenanceEntry.KIND_GENERAL,
                "action": VehicleMaintenanceEntry.ACTION_REPLACE,
                "component": "Engine Oil / Oil Change",
                "date": today.isoformat(),
                "cost": "45.00",
                "is_scheduled": "1",
                "rrule": "quarterly",
                "scope": SCOPE_HOUSEHOLD,
            },
        )
        oil_entry = VehicleMaintenanceEntry.objects.get(vehicle=astro, component="Engine Oil / Oil Change", is_completed=False)
        self.assertIsNotNone(oil_entry.work_item)
        self.assertIsNone(oil_entry.transaction)
        wi_id = oil_entry.work_item_id

        # Complete via Task view (NOT duplicate Transaction!)
        c_a.post(reverse("task_complete", args=[wi_id]), {"actual_cost": "48.25"})
        oil_entry.refresh_from_db()
        self.assertTrue(oil_entry.is_completed)
        self.assertEqual(oil_entry.cost, Decimal("48.25"))
        self.assertEqual(
            Transaction.objects.filter(household=self.sanderson, work_item_id=wi_id).count(),
            1,
        )
        # Ensure next recurring entry + task were spawned
        next_oil = VehicleMaintenanceEntry.objects.filter(
            vehicle=astro, component="Engine Oil / Oil Change", is_completed=False
        ).first()
        self.assertIsNotNone(next_oil)
        self.assertIsNotNone(next_oil.work_item)
        self.assertGreater(next_oil.date, today)

        # OpenAPI /api/v1/vehicles
        _, raw_token = generate_api_key_token(self.user_a, self.sanderson, "TestVehicle", scope="write")
        api_resp = c_a.get("/api/v1/vehicles", HTTP_AUTHORIZATION=f"Bearer {raw_token}")
        self.assertEqual(api_resp.status_code, 200)
        api_data = api_resp.json()
        self.assertEqual(len(api_data["vehicles"]), 2)
        self.assertTrue(any(v["name"] == "Chevy Astro" for v in api_data["vehicles"]))

    def test_task_attachments_calendar_star_and_home_shortcuts(self):
        tmp_media = tempfile.mkdtemp()
        try:
            with override_settings(MEDIA_ROOT=tmp_media):
                c_a = Client()
                c_a.force_login(self.user_a)
                c_b = Client()
                c_b.force_login(self.user_b)

                today = timezone.localdate()
                upload1 = SimpleUploadedFile("receipt.txt", b"oil filter receipt $18", content_type="text/plain")
                resp = c_a.post(
                    reverse("task_create"),
                    {
                        "title": "Brake Inspection",
                        "due_date": today.isoformat(),
                        "notes": "Check front pads at 190k mi",
                        "scope": SCOPE_HOUSEHOLD,
                        "attachment": upload1,
                    },
                )
                self.assertEqual(resp.status_code, 302)
                wi = WorkItem.objects.get(household=self.sanderson, title="Brake Inspection")
                self.assertEqual(wi.attachments.count(), 1)
                att = wi.attachments.first()

                # Calendar view shows both star note indicator & paperclip in task JSON & pill
                cal_resp = c_a.get(reverse("tasks") + f"?view=calendar&year={today.year}&month={today.month}")
                self.assertEqual(cal_resp.status_code, 200)
                self.assertContains(cal_resp, "★")
                self.assertContains(cal_resp, "📎")

                # Additional upload to existing task
                upload2 = SimpleUploadedFile("pads.txt", b"ceramic pads spec", content_type="text/plain")
                c_a.post(reverse("task_attachment_upload", args=[wi.id]), {"attachment": upload2})
                self.assertEqual(wi.attachments.count(), 2)

                # Household download succeeds; cross-household download is 404
                dl_ok = c_a.get(reverse("task_attachment_download", args=[att.id]))
                self.assertEqual(dl_ok.status_code, 200)
                self.assertEqual(b"".join(dl_ok.streaming_content), b"oil filter receipt $18")
                dl_other = c_b.get(reverse("task_attachment_download", args=[att.id]))
                self.assertEqual(dl_other.status_code, 404)

                # Delete attachment
                c_a.post(reverse("task_attachment_delete", args=[att.id]))
                self.assertEqual(wi.attachments.count(), 1)

                # Home Quick Jump widget & PWA manifest shortcuts
                home_resp = c_a.get(reverse("home"))
                self.assertEqual(home_resp.status_code, 200)
                self.assertContains(home_resp, "Quick Jump")
                self.assertContains(home_resp, "?tab=vehicles")

                man_resp = Client().get(reverse("pwa_manifest"))
                self.assertEqual(man_resp.status_code, 200)
                manifest = man_resp.json()
                self.assertTrue(len(manifest.get("shortcuts", [])) >= 4)
        finally:
            shutil.rmtree(tmp_media, ignore_errors=True)

    def test_sidebar_scrollable_subcategory_menus_and_anchors(self):
        c = Client()
        c.force_login(self.user_a)

        home_resp = c.get(reverse("home"))
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, "hearth-scroll")
        self.assertContains(home_resp, "mobileNavOpen")
        for expected in (
            "?view=checklist",
            "?view=kanban",
            "?view=gantt",
            "?view=calendar",
            "?tab=overview",
            "?tab=bills",
            "?tab=categories",
            "?tab=ledger",
            "?tab=savings",
            "?tab=debt",
            "?tab=vehicles",
            "#recipes",
            "#shopping-lists",
            "#apps",
            "#gcal",
            "#notifications",
            "#api-keys",
        ):
            self.assertContains(home_resp, expected)

        meals_resp = c.get(reverse("meals"))
        self.assertEqual(meals_resp.status_code, 200)
        self.assertContains(meals_resp, 'id="recipes"')
        self.assertContains(meals_resp, 'id="shopping-lists"')

        settings_resp = c.get(reverse("settings"))
        self.assertEqual(settings_resp.status_code, 200)
        self.assertContains(settings_resp, 'id="notifications"')
        self.assertContains(settings_resp, 'id="api-keys"')





