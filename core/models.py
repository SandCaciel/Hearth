from __future__ import annotations

import hashlib
import secrets
from decimal import Decimal

from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone

from core.services.traffic_cameras import WENTZVILLE_FORISTELL_CAMERAS


DEFAULT_CATEGORIES = [
    {"name": "Groceries", "monthly_cap": Decimal("500.00"), "color": "#38BDF8", "mealie_linked": True, "sort_order": 1},
    {"name": "Utilities & Bills", "monthly_cap": Decimal("350.00"), "color": "#F59E0B", "mealie_linked": False, "sort_order": 2},
    {"name": "Auto Maintenance", "monthly_cap": Decimal("250.00"), "color": "#10B981", "mealie_linked": False, "sort_order": 3},
    {"name": "Home & Yard", "monthly_cap": Decimal("250.00"), "color": "#A855F7", "mealie_linked": False, "sort_order": 4},
    {"name": "Dining Out", "monthly_cap": Decimal("150.00"), "color": "#F43F5E", "mealie_linked": False, "sort_order": 5},
    {"name": "Pets", "monthly_cap": Decimal("120.00"), "color": "#14B8A6", "mealie_linked": False, "sort_order": 6},
]

DEFAULT_QUICK_APPS = [
    {"name": "Mealie", "url": "https://mealie.caciel.net", "badge": "ME", "color": "#38BDF8"},
    {"name": "Arcane Vault", "url": "https://arcvault.caciel.net", "badge": "AV", "color": "#A855F7"},
]

DEFAULT_KANBAN_COLUMNS = [
    {"id": "backlog", "label": "Backlog", "color": "#94A3B8"},
    {"id": "todo", "label": "To Do", "color": "#38BDF8"},
    {"id": "in_progress", "label": "In Progress", "color": "#F59E0B"},
    {"id": "waiting", "label": "Waiting", "color": "#A855F7"},
    {"id": "done", "label": "Done", "color": "#10B981"},
]

SCOPE_HOUSEHOLD = "household"
SCOPE_PERSONAL = "personal"
SCOPE_CHOICES = [
    (SCOPE_HOUSEHOLD, "Household"),
    (SCOPE_PERSONAL, "Personal"),
]


def default_widgets_for_household(household_slug: str) -> list[dict]:
    is_crabshack = household_slug.lower() == "crabshack"
    widgets = [
        {"id": "shortcuts", "label": "Quick Jump (App Sections)", "enabled": True},
        {"id": "focus", "label": "Today's Focus", "enabled": True},
        {"id": "traffic", "label": "I-70 Traffic Cams (Wentzville ↔ Foristell)", "enabled": is_crabshack},
        {"id": "calendar", "label": "Google Calendar", "enabled": True},
        {"id": "meal", "label": "Tonight's Meal (Mealie)", "enabled": True},
        {"id": "shopping", "label": "Shopping List (Mealie)", "enabled": True},
        {"id": "budget", "label": "Budget Pulse", "enabled": True},
        {"id": "apps", "label": "Quick Apps", "enabled": True},
    ]
    return widgets


class User(AbstractUser):
    oidc_sub = models.CharField(max_length=255, blank=True, db_index=True)
    is_approved = models.BooleanField(default=False)
    avatar_color = models.CharField(max_length=16, default="#F59E0B")
    theme_preference = models.CharField(
        max_length=16,
        choices=[("dark", "Dark"), ("light", "Light"), ("system", "System")],
        default="dark",
    )
    quiet_hours_start = models.CharField(max_length=5, default="22:00")
    quiet_hours_end = models.CharField(max_length=5, default="07:30")
    morning_brief_time = models.CharField(max_length=5, default="08:00")
    discord_user_id = models.CharField(max_length=64, blank=True)

    def display_initials(self) -> str:
        if self.first_name and self.last_name:
            return f"{self.first_name[0]}{self.last_name[0]}".upper()
        name = (self.first_name or self.username or "U").strip()
        return name[:2].upper()


class Household(models.Model):
    slug = models.SlugField(max_length=80, unique=True)
    name = models.CharField(max_length=120)
    currency = models.CharField(max_length=8, default="USD")
    timezone = models.CharField(max_length=64, default="America/Chicago")
    authentik_group = models.CharField(max_length=120, blank=True)
    mealie_household_slug = models.CharField(max_length=120, blank=True)
    mealie_api_token = models.CharField(max_length=512, blank=True)
    gemini_api_key = models.CharField(max_length=512, blank=True)
    discord_webhook_url = models.URLField(max_length=512, blank=True)
    monthly_income = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    default_scope = models.CharField(max_length=16, choices=SCOPE_CHOICES, default=SCOPE_HOUSEHOLD)
    enable_traffic_cameras = models.BooleanField(default=False)
    traffic_cameras_json = models.JSONField(default=list, blank=True)
    kanban_columns_json = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def get_kanban_columns(self) -> list[dict]:
        cols = []
        seen = set()
        for raw in (self.kanban_columns_json or []):
            cid = str(raw.get("id") or "").strip()[:40]
            lbl = str(raw.get("label") or cid).strip()[:40]
            clr = str(raw.get("color") or "#F59E0B").strip()[:16]
            if cid and cid not in seen:
                seen.add(cid)
                cols.append({"id": cid, "label": lbl or cid, "color": clr})
        if not cols:
            return [dict(c) for c in DEFAULT_KANBAN_COLUMNS]
        if "done" not in seen:
            cols.append({"id": "done", "label": "Done", "color": "#10B981"})
        return cols

    def __str__(self) -> str:
        return self.name


class HouseholdMembership(models.Model):
    ROLE_ADMIN = "admin"
    ROLE_MEMBER = "member"
    ROLE_CHOICES = [(ROLE_ADMIN, "Admin"), (ROLE_MEMBER, "Member")]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="memberships")
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=16, choices=ROLE_CHOICES, default=ROLE_MEMBER)
    monthly_income = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    is_default = models.BooleanField(default=False)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "household")
        ordering = ["-is_default", "household__name"]

    def __str__(self) -> str:
        return f"{self.user.username} @ {self.household.slug} ({self.role})"


class DashboardPreference(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="dashboard_prefs")
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="dashboard_prefs")
    widgets_json = models.JSONField(default=list)
    quick_apps_json = models.JSONField(default=list)

    class Meta:
        unique_together = ("user", "household")


class BudgetCategory(models.Model):
    KIND_EXPENSE = "expense"
    KIND_INCOME = "income"
    KIND_CHOICES = [(KIND_EXPENSE, "Expense"), (KIND_INCOME, "Income")]

    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="budget_categories")
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=KIND_EXPENSE)
    monthly_cap = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("250.00"))
    annual_cap = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    color = models.CharField(max_length=16, default="#F59E0B")
    mealie_linked = models.BooleanField(default=False)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]
        unique_together = ("household", "name")

    def __str__(self) -> str:
        return f"{self.household.slug}: {self.name}"


class WorkItem(models.Model):
    STATUS_BACKLOG = "backlog"
    STATUS_TODO = "todo"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_WAITING = "waiting"
    STATUS_DONE = "done"
    STATUS_CHOICES = [
        (STATUS_BACKLOG, "Backlog"),
        (STATUS_TODO, "To Do"),
        (STATUS_IN_PROGRESS, "In Progress"),
        (STATUS_WAITING, "Waiting"),
        (STATUS_DONE, "Done"),
    ]

    PRIORITY_CHOICES = [("low", "Low"), ("normal", "Normal"), ("high", "High")]
    RRULE_CHOICES = [
        ("", "One-time"),
        ("daily", "Daily"),
        ("weekly", "Weekly"),
        ("biweekly", "Every 2 Weeks"),
        ("monthly", "Monthly"),
        ("quarterly", "Every 3 Months"),
        ("semiannual", "Every 6 Months"),
        ("yearly", "Yearly"),
    ]

    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="work_items")
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="owned_work_items")
    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES, default=SCOPE_HOUSEHOLD)
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True, blank=True, related_name="subtasks")
    title = models.CharField(max_length=255)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=40, default=STATUS_TODO)
    priority = models.CharField(max_length=16, choices=PRIORITY_CHOICES, default="normal")
    start_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    due_time = models.TimeField(null=True, blank=True)
    rrule = models.CharField(max_length=24, choices=RRULE_CHOICES, blank=True, default="")
    estimated_cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    actual_cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    budget_category = models.ForeignKey(
        BudgetCategory, on_delete=models.SET_NULL, null=True, blank=True, related_name="work_items"
    )
    sinking_fund = models.ForeignKey(
        "SinkingFund", on_delete=models.SET_NULL, null=True, blank=True, related_name="work_items"
    )
    recurring_bill = models.ForeignKey(
        "RecurringBill", on_delete=models.CASCADE, null=True, blank=True, related_name="work_items"
    )
    assignee = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_work_items"
    )
    reminder_offsets_json = models.JSONField(default=list, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    sync_to_google_calendar = models.BooleanField(default=True)
    google_event_id = models.CharField(max_length=255, blank=True, db_index=True)
    google_calendar_id = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["completed_at", "due_date", "-created_at"]

    def __str__(self) -> str:
        return self.title

    def get_status_display(self) -> str:
        mapping = dict(self.STATUS_CHOICES)
        if self.status in mapping:
            return mapping[self.status]
        return self.status.replace("_", " ").title()

    @property
    def is_completed(self) -> bool:
        return self.status == self.STATUS_DONE or self.completed_at is not None

    @property
    def bucket(self) -> str:
        if self.is_completed:
            return "done"
        today = timezone.localdate()
        if not self.due_date:
            return "later"
        if self.due_date < today:
            return "overdue"
        if self.due_date == today:
            return "today"
        if (self.due_date - today).days <= 7:
            return "week"
        return "later"


class SinkingFund(models.Model):
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="sinking_funds")
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="owned_sinking_funds")
    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES, default=SCOPE_HOUSEHOLD)
    name = models.CharField(max_length=120)
    target_amount = models.DecimalField(max_digits=12, decimal_places=2)
    current_balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    monthly_contribution = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("50.00"))
    target_date = models.DateField(null=True, blank=True)
    linked_work_item = models.ForeignKey(
        WorkItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="linked_sinking_funds"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["target_date", "name"]

    @property
    def percent_funded(self) -> int:
        if not self.target_amount:
            return 0
        return min(100, int((self.current_balance / self.target_amount) * 100))


class Transaction(models.Model):
    KIND_EXPENSE = "expense"
    KIND_INCOME = "income"
    KIND_CHOICES = [
        (KIND_EXPENSE, "Expense"),
        (KIND_INCOME, "Deposit / Income"),
    ]

    SOURCE_MANUAL = "manual"
    SOURCE_TASK = "task"
    SOURCE_MEALIE = "mealie_trip"
    SOURCE_SINKING = "sinking_fund"
    SOURCE_DEPOSIT = "deposit"
    SOURCE_SAVINGS_TRANSFER = "savings_transfer"
    SOURCE_VEHICLE = "vehicle"
    SOURCE_CHOICES = [
        (SOURCE_MANUAL, "Manual"),
        (SOURCE_TASK, "Task"),
        (SOURCE_MEALIE, "Mealie Trip"),
        (SOURCE_SINKING, "Sinking Fund"),
        (SOURCE_DEPOSIT, "Deposit"),
        (SOURCE_SAVINGS_TRANSFER, "Savings Transfer"),
        (SOURCE_VEHICLE, "Vehicle Maintenance"),
    ]

    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="transactions")
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="owned_transactions")
    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES, default=SCOPE_HOUSEHOLD)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=KIND_EXPENSE)
    category = models.ForeignKey(
        BudgetCategory, on_delete=models.SET_NULL, null=True, blank=True, related_name="transactions"
    )
    sinking_fund = models.ForeignKey(
        SinkingFund, on_delete=models.SET_NULL, null=True, blank=True, related_name="transactions"
    )
    savings_account = models.ForeignKey(
        "SavingsAccount", on_delete=models.SET_NULL, null=True, blank=True, related_name="transactions"
    )
    work_item = models.ForeignKey(
        WorkItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="transactions"
    )
    date = models.DateField(default=timezone.localdate)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    merchant = models.CharField(max_length=200)
    source = models.CharField(max_length=24, choices=SOURCE_CHOICES, default=SOURCE_MANUAL)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]


class RecurringBill(models.Model):
    BILL_FIXED = "fixed"
    BILL_FLEXIBLE = "flexible"
    BILL_TYPE_CHOICES = [
        (BILL_FIXED, "Fixed Monthly"),
        (BILL_FLEXIBLE, "Flexible Monthly"),
    ]

    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="recurring_bills")
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="owned_bills")
    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES, default=SCOPE_HOUSEHOLD)
    category = models.ForeignKey(
        BudgetCategory, on_delete=models.SET_NULL, null=True, blank=True, related_name="recurring_bills"
    )
    debt_account = models.OneToOneField(
        "DebtAccount", on_delete=models.CASCADE, null=True, blank=True, related_name="recurring_bill"
    )
    name = models.CharField(max_length=150)
    bill_type = models.CharField(max_length=16, choices=BILL_TYPE_CHOICES, default=BILL_FIXED)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    due_day = models.PositiveSmallIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["bill_type", "due_day", "name"]

    def __str__(self) -> str:
        return f"{self.name} (${self.amount})"


class SavingsAccount(models.Model):
    TYPE_EMERGENCY = "emergency"
    TYPE_GENERAL = "general"
    TYPE_HYS = "hys"
    TYPE_CD = "cd"
    TYPE_IRA = "ira"
    TYPE_MONEY_MARKET = "money_market"
    TYPE_OTHER = "other"
    TYPE_CHOICES = [
        (TYPE_EMERGENCY, "Emergency"),
        (TYPE_GENERAL, "General Savings"),
        (TYPE_HYS, "High Yield Savings"),
        (TYPE_CD, "Certificate (CD)"),
        (TYPE_IRA, "IRA / Retirement"),
        (TYPE_MONEY_MARKET, "Money Market"),
        (TYPE_OTHER, "Other"),
    ]

    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="savings_accounts")
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="owned_savings_accounts")
    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES, default=SCOPE_HOUSEHOLD)
    name = models.CharField(max_length=120)
    account_type = models.CharField(max_length=24, choices=TYPE_CHOICES, default=TYPE_GENERAL)
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    apy = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    monthly_contribution = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    institution = models.CharField(max_length=120, blank=True)
    notes = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["account_type", "name"]

    def __str__(self) -> str:
        return f"{self.name} (${self.balance})"


class DebtAccount(models.Model):
    TYPE_CREDIT_CARD = "credit_card"
    TYPE_AUTO = "auto"
    TYPE_MORTGAGE = "mortgage"
    TYPE_STUDENT = "student"
    TYPE_PERSONAL = "personal"
    TYPE_MEDICAL = "medical"
    TYPE_OTHER = "other"
    TYPE_CHOICES = [
        (TYPE_CREDIT_CARD, "Credit Card"),
        (TYPE_AUTO, "Auto Loan"),
        (TYPE_MORTGAGE, "Mortgage"),
        (TYPE_STUDENT, "Student Loan"),
        (TYPE_PERSONAL, "Personal Loan"),
        (TYPE_MEDICAL, "Medical"),
        (TYPE_OTHER, "Other Debt"),
    ]

    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="debt_accounts")
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="owned_debt_accounts")
    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES, default=SCOPE_HOUSEHOLD)
    category = models.ForeignKey(
        BudgetCategory, on_delete=models.SET_NULL, null=True, blank=True, related_name="debt_accounts"
    )
    name = models.CharField(max_length=120)
    debt_type = models.CharField(max_length=24, choices=TYPE_CHOICES, default=TYPE_CREDIT_CARD)
    current_balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    original_balance = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    apr = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    minimum_payment = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    due_day = models.PositiveSmallIntegerField(null=True, blank=True)
    sync_to_bills = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-current_balance", "name"]

    @property
    def percent_paid(self) -> int:
        if not self.original_balance or self.original_balance <= 0:
            return 0
        paid = ((self.original_balance - self.current_balance) / self.original_balance) * 100
        return max(0, min(100, int(paid)))

    def __str__(self) -> str:
        return f"{self.name} (${self.current_balance})"


class GroceryPriceLog(models.Model):
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="grocery_prices")
    transaction = models.ForeignKey(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name="grocery_items"
    )
    mealie_food_id = models.CharField(max_length=120, blank=True)
    item_name = models.CharField(max_length=180)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("1.00"))
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    total_price = models.DecimalField(max_digits=10, decimal_places=2)
    store = models.CharField(max_length=150, blank=True)
    logged_at = models.DateField(default=timezone.localdate)

    class Meta:
        ordering = ["-logged_at", "item_name"]


class GoogleCalendarConnection(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="google_calendars")
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="google_calendars")
    share_with_household = models.BooleanField(default=False)
    access_token = models.TextField(blank=True)
    refresh_token = models.TextField(blank=True)
    token_expires_at = models.DateTimeField(null=True, blank=True)
    calendar_id = models.CharField(max_length=255, default="primary")
    calendar_name = models.CharField(max_length=150, default="Primary Google Calendar")
    sync_enabled = models.BooleanField(default=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    ics_feed_url = models.URLField(max_length=600, blank=True)

    class Meta:
        unique_together = ("user", "household")


class CalendarEvent(models.Model):
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="calendar_events")
    connection = models.ForeignKey(
        GoogleCalendarConnection, on_delete=models.CASCADE, null=True, blank=True, related_name="events"
    )
    google_event_id = models.CharField(max_length=255, db_index=True)
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    location = models.CharField(max_length=255, blank=True)
    start_at = models.DateTimeField()
    end_at = models.DateTimeField(null=True, blank=True)
    all_day = models.BooleanField(default=False)
    html_link = models.URLField(max_length=500, blank=True)
    source_work_item = models.ForeignKey(
        WorkItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="calendar_mirror"
    )

    class Meta:
        unique_together = ("household", "google_event_id")
        ordering = ["start_at"]


class PushSubscription(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="push_subscriptions")
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="push_subscriptions")
    endpoint = models.TextField(unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    device_label = models.CharField(max_length=120, blank=True, default="Mobile Browser")
    created_at = models.DateTimeField(auto_now_add=True)


class VapidConfig(models.Model):
    public_key = models.TextField()
    private_key = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)


class NotificationLog(models.Model):
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="notification_logs")
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    work_item = models.ForeignKey(WorkItem, on_delete=models.SET_NULL, null=True, blank=True)
    channel = models.CharField(max_length=16, choices=[("webpush", "Web Push"), ("discord", "Discord")])
    dedupe_key = models.CharField(max_length=255, unique=True)
    title = models.CharField(max_length=200)
    body = models.TextField()
    status = models.CharField(max_length=32, default="sent")
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-sent_at"]


class ApiKey(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="api_keys")
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=100)
    prefix = models.CharField(max_length=16, db_index=True)
    key_hash = models.CharField(max_length=64, unique=True)
    scope = models.CharField(max_length=16, choices=[("read", "Read"), ("write", "Read/Write")], default="write")
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


VEHICLE_COMPONENT_PRESETS = [
    "Air Filter",
    "Cabin Air Filter",
    "Engine Oil / Oil Change",
    "Oil Filter",
    "Spark Plugs",
    "Coolant",
    "Transmission Fluid",
    "Brake Fluid",
    "Brake Lines",
    "Brakes",
    "Drive Belt",
    "Drive Shaft",
    "Exhaust",
    "Fuel Lines",
    "Parking Brake",
    "Steering Rack",
    "Suspension",
    "Tie Rods",
    "Valve Clearance",
    "Tires",
    "Battery",
    "Wiper Blades",
]


class Vehicle(models.Model):
    TYPE_CAR = "car"
    TYPE_TRUCK = "truck"
    TYPE_VAN = "van"
    TYPE_SUV = "suv"
    TYPE_MOTORCYCLE = "motorcycle"
    TYPE_OTHER = "other"
    TYPE_CHOICES = [
        (TYPE_CAR, "Car"),
        (TYPE_TRUCK, "Truck"),
        (TYPE_VAN, "Van"),
        (TYPE_SUV, "SUV"),
        (TYPE_MOTORCYCLE, "Motorcycle"),
        (TYPE_OTHER, "Other"),
    ]

    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="vehicles")
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="owned_vehicles")
    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES, default=SCOPE_HOUSEHOLD)
    name = models.CharField(max_length=120)
    year = models.PositiveSmallIntegerField(null=True, blank=True)
    make = models.CharField(max_length=60, blank=True)
    model_name = models.CharField(max_length=60, blank=True)
    vehicle_type = models.CharField(max_length=24, choices=TYPE_CHOICES, default=TYPE_CAR)
    current_mileage = models.PositiveIntegerField(default=0)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class VehicleMonthlyLog(models.Model):
    vehicle = models.ForeignKey(Vehicle, on_delete=models.CASCADE, related_name="monthly_logs")
    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()
    mileage = models.PositiveIntegerField(null=True, blank=True)
    fuel_cost = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    annotations = models.TextField(blank=True)
    fuel_transaction = models.OneToOneField(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name="vehicle_fuel_log"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("vehicle", "year", "month")
        ordering = ["-year", "-month", "vehicle__name"]


class VehicleMaintenanceEntry(models.Model):
    KIND_PART = "part"
    KIND_GENERAL = "general"
    KIND_INCIDENT = "incident"
    KIND_CHOICES = [
        (KIND_PART, "Replaced Part"),
        (KIND_GENERAL, "General Maintenance"),
        (KIND_INCIDENT, "Incident Maintenance"),
    ]

    ACTION_REPLACE = "replace"
    ACTION_INSPECT = "inspect"
    ACTION_FLUSH = "flush"
    ACTION_ADJUST = "adjust"
    ACTION_ROTATE = "rotate"
    ACTION_REPAIR = "repair"
    ACTION_OTHER = "other"
    ACTION_CHOICES = [
        (ACTION_REPLACE, "Replace"),
        (ACTION_INSPECT, "Inspect"),
        (ACTION_FLUSH, "Flush"),
        (ACTION_ADJUST, "Adjust"),
        (ACTION_ROTATE, "Rotate"),
        (ACTION_REPAIR, "Repair"),
        (ACTION_OTHER, "Other"),
    ]

    vehicle = models.ForeignKey(Vehicle, on_delete=models.CASCADE, related_name="maintenance_entries")
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="vehicle_maintenance_entries")
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="owned_vehicle_entries")
    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES, default=SCOPE_HOUSEHOLD)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=KIND_GENERAL)
    component = models.CharField(max_length=100)
    action = models.CharField(max_length=24, choices=ACTION_CHOICES, default=ACTION_REPLACE)
    date = models.DateField(default=timezone.localdate)
    mileage_at_service = models.PositiveIntegerField(null=True, blank=True)
    cost = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    description = models.TextField(blank=True)
    is_scheduled = models.BooleanField(default=False)
    is_completed = models.BooleanField(default=True)
    rrule = models.CharField(max_length=24, choices=WorkItem.RRULE_CHOICES, blank=True, default="")
    transaction = models.OneToOneField(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name="vehicle_maintenance_entry"
    )
    work_item = models.OneToOneField(
        WorkItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="vehicle_maintenance_entry"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date", "-created_at"]


class WorkItemAttachment(models.Model):
    work_item = models.ForeignKey(WorkItem, on_delete=models.CASCADE, related_name="attachments")
    household = models.ForeignKey(Household, on_delete=models.CASCADE, related_name="task_attachments")
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    file = models.FileField(upload_to="task_attachments/%Y/%m/")
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120, blank=True)
    size_bytes = models.PositiveIntegerField(default=0)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-uploaded_at"]


def seed_household_defaults(household: Household) -> None:
    """Idempotently seed default budget categories and CrabShack traffic cameras."""
    for cat in DEFAULT_CATEGORIES:
        BudgetCategory.objects.get_or_create(
            household=household,
            name=cat["name"],
            defaults={
                "monthly_cap": cat["monthly_cap"],
                "color": cat["color"],
                "mealie_linked": cat["mealie_linked"],
                "sort_order": cat["sort_order"],
            },
        )

    if household.slug.lower() == "crabshack":
        changed = False
        if not household.enable_traffic_cameras:
            household.enable_traffic_cameras = True
            changed = True
        if not household.traffic_cameras_json:
            household.traffic_cameras_json = list(WENTZVILLE_FORISTELL_CAMERAS)
            changed = True
        if changed:
            household.save(update_fields=["enable_traffic_cameras", "traffic_cameras_json"])


def ensure_user_dashboard_prefs(user: User, household: Household) -> DashboardPreference:
    defaults_list = default_widgets_for_household(household.slug)
    pref, _ = DashboardPreference.objects.get_or_create(
        user=user,
        household=household,
        defaults={
            "widgets_json": defaults_list,
            "quick_apps_json": list(DEFAULT_QUICK_APPS),
        },
    )
    if not pref.widgets_json:
        pref.widgets_json = defaults_list
        pref.save(update_fields=["widgets_json"])
    else:
        existing_ids = {w.get("id") for w in pref.widgets_json if isinstance(w, dict)}
        missing = [w for w in defaults_list if w["id"] not in existing_ids]
        if missing:
            front = [w for w in missing if w["id"] == "shortcuts"]
            back = [w for w in missing if w["id"] != "shortcuts"]
            pref.widgets_json = front + list(pref.widgets_json) + back
            pref.save(update_fields=["widgets_json"])
    if not pref.quick_apps_json:
        pref.quick_apps_json = list(DEFAULT_QUICK_APPS)
        pref.save(update_fields=["quick_apps_json"])
    return pref


def generate_api_key_token(user: User, household: Household, name: str, scope: str = "write") -> tuple[ApiKey, str]:
    raw_token = f"hrth_{secrets.token_urlsafe(24)}"
    key_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    prefix = raw_token[:10]
    obj = ApiKey.objects.create(
        user=user,
        household=household,
        name=name[:100] or "API Key",
        prefix=prefix,
        key_hash=key_hash,
        scope=scope if scope in ("read", "write") else "write",
    )
    return obj, raw_token
