from __future__ import annotations

import json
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
    GoogleCalendarConnection,
    Household,
    HouseholdMembership,
    RecurringBill,
    SinkingFund,
    Transaction,
    User,
    DashboardPreference,
    WorkItem,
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



