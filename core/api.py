"""Hearth OpenAPI 3.1 REST API (Django Ninja) for local AI, Roko, OpenBot, and PWA clients."""
from __future__ import annotations

import hashlib
from datetime import date, time as dt_time
from decimal import Decimal
from typing import Any, Optional

from django.db.models import Q
from django.utils import timezone
from ninja import NinjaAPI, Schema
from ninja.errors import HttpError
from ninja.security import HttpBearer

from core.models import (
    ApiKey,
    BudgetCategory,
    CalendarEvent,
    DebtAccount,
    GoogleCalendarConnection,
    GroceryPriceLog,
    Household,
    PushSubscription,
    RecurringBill,
    SCOPE_HOUSEHOLD,
    SavingsAccount,
    SinkingFund,
    Transaction,
    Vehicle,
    VehicleMaintenanceEntry,
    VehicleMonthlyLog,
    WorkItem,
)
from core.services.budget_service import compute_budget_overview
from core.services.vehicle_service import (
    compute_vehicle_month_summary,
    sync_vehicle_maintenance_entry,
    sync_vehicle_monthly_fuel,
)
from core.services.google_calendar import (
    delete_work_item_from_google,
    pull_google_events,
    push_work_item_to_google,
)
from core.services.mealie_service import (
    get_random_recipe,
    get_shopping_lists,
    get_today_and_week_meals,
    toggle_shopping_item,
)
from core.services.notifications import send_household_alert
from core.services.recurrence import (
    complete_work_item,
    ensure_household_debt_sync,
    sync_bill_task,
    sync_debt_bill_and_task,
)
from core.services.traffic_cameras import WENTZVILLE_FORISTELL_CAMERAS, refresh_modot_corridor_cameras


class HearthApiAuth(HttpBearer):
    def authenticate(self, request, token: str):
        if token:
            key_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            api_key = (
                ApiKey.objects.select_related("user", "household")
                .filter(key_hash=key_hash)
                .first()
            )
            if api_key and (api_key.user.is_approved or api_key.user.is_superuser):
                api_key.last_used_at = timezone.now()
                api_key.save(update_fields=["last_used_at"])
                request.api_user = api_key.user
                request.api_household = api_key.household
                request.api_scope = api_key.scope
                return api_key
        return None


def _resolve_context(request, require_write: bool = False) -> tuple[Any, Household]:
    if getattr(request, "api_household", None) is not None:
        if require_write and getattr(request, "api_scope", "read") != "write":
            raise HttpError(403, "API key is read-only")
        return request.api_user, request.api_household
    if request.user.is_authenticated and (request.user.is_approved or request.user.is_superuser):
        hh = getattr(request, "active_household", None)
        if hh:
            return request.user, hh
    raise HttpError(401, "Unauthorized")


class SessionOrBearerAuth:
    """Allow either Bearer `hrth_...` token or authenticated Django session."""

    def __call__(self, request):
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
            res = HearthApiAuth().authenticate(request, token)
            if res:
                return res
            return None
        if request.user.is_authenticated and (request.user.is_approved or request.user.is_superuser):
            if getattr(request, "active_household", None):
                return request.user
        return None


api = NinjaAPI(
    title="Hearth Household API",
    version="1.0.0",
    description="Multi-household productivity, hybrid budgeting, Mealie bridge, two-way Google Calendar, and MoDOT traffic API.",
    urls_namespace="hearth_api_v1",
)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
class TaskIn(Schema):
    title: str
    notes: str = ""
    status: str = WorkItem.STATUS_TODO
    priority: str = "normal"
    start_date: Optional[date] = None
    due_date: Optional[date] = None
    due_time: Optional[str] = None
    rrule: str = ""
    estimated_cost: Optional[Decimal] = None
    budget_category_id: Optional[int] = None
    sinking_fund_id: Optional[int] = None
    parent_id: Optional[int] = None
    sync_to_google_calendar: bool = True


class TaskPatch(Schema):
    title: Optional[str] = None
    notes: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    start_date: Optional[date] = None
    due_date: Optional[date] = None
    rrule: Optional[str] = None
    estimated_cost: Optional[Decimal] = None
    budget_category_id: Optional[int] = None
    sync_to_google_calendar: Optional[bool] = None


class TaskCompleteIn(Schema):
    actual_cost: Optional[Decimal] = None
    budget_category_id: Optional[int] = None
    log_to_budget: bool = False


class HouseholdPatch(Schema):
    name: Optional[str] = None
    currency: Optional[str] = None
    timezone: Optional[str] = None
    monthly_income: Optional[Decimal] = None


class KanbanColumnIn(Schema):
    id: str
    label: str
    color: str = "#F59E0B"


class KanbanColumnsUpdateIn(Schema):
    columns: list[KanbanColumnIn]


class CategoryIn(Schema):
    name: str
    monthly_cap: Decimal = Decimal("250.00")
    annual_cap: Optional[Decimal] = None
    color: str = "#F59E0B"
    mealie_linked: bool = False


class CategoryPatch(Schema):
    name: Optional[str] = None
    monthly_cap: Optional[Decimal] = None
    annual_cap: Optional[Decimal] = None
    color: Optional[str] = None
    mealie_linked: Optional[bool] = None


class TransactionIn(Schema):
    merchant: str
    amount: Decimal
    kind: str = Transaction.KIND_EXPENSE
    category_id: Optional[int] = None
    sinking_fund_id: Optional[int] = None
    savings_account_id: Optional[int] = None
    date: Optional[date] = None
    source: str = Transaction.SOURCE_MANUAL
    scope: str = SCOPE_HOUSEHOLD
    notes: str = ""


class TransactionPatch(Schema):
    merchant: Optional[str] = None
    amount: Optional[Decimal] = None
    kind: Optional[str] = None
    category_id: Optional[int] = None
    date: Optional[date] = None
    scope: Optional[str] = None
    notes: Optional[str] = None


class DepositIn(Schema):
    amount: Decimal
    merchant: str = ""
    transfer_source: str = "outside"  # outside | savings_account | sinking_fund
    savings_account_id: Optional[int] = None
    sinking_fund_id: Optional[int] = None
    date: Optional[date] = None
    scope: str = SCOPE_HOUSEHOLD
    notes: str = ""


class BillIn(Schema):
    name: str
    bill_type: str = RecurringBill.BILL_FIXED
    amount: Decimal
    due_day: Optional[int] = None
    category_id: Optional[int] = None
    scope: str = SCOPE_HOUSEHOLD
    notes: str = ""


class BillPatch(Schema):
    name: Optional[str] = None
    bill_type: Optional[str] = None
    amount: Optional[Decimal] = None
    due_day: Optional[int] = None
    category_id: Optional[int] = None
    scope: Optional[str] = None
    is_active: Optional[bool] = None
    notes: Optional[str] = None


class SinkingFundIn(Schema):
    name: str
    target_amount: Decimal
    current_balance: Decimal = Decimal("0.00")
    monthly_contribution: Decimal = Decimal("50.00")
    target_date: Optional[date] = None
    linked_work_item_id: Optional[int] = None


class ContributeIn(Schema):
    amount: Decimal


class SavingsAccountIn(Schema):
    name: str
    account_type: str = SavingsAccount.TYPE_GENERAL
    balance: Decimal = Decimal("0.00")
    apy: Optional[Decimal] = None
    monthly_contribution: Decimal = Decimal("0.00")
    institution: str = ""
    scope: str = SCOPE_HOUSEHOLD
    notes: str = ""


class SavingsAccountPatch(Schema):
    name: Optional[str] = None
    account_type: Optional[str] = None
    balance: Optional[Decimal] = None
    apy: Optional[Decimal] = None
    monthly_contribution: Optional[Decimal] = None
    institution: Optional[str] = None
    scope: Optional[str] = None
    notes: Optional[str] = None


class DebtAccountIn(Schema):
    name: str
    debt_type: str = DebtAccount.TYPE_CREDIT_CARD
    current_balance: Decimal = Decimal("0.00")
    original_balance: Optional[Decimal] = None
    apr: Optional[Decimal] = None
    minimum_payment: Decimal = Decimal("0.00")
    due_day: Optional[int] = None
    category_id: Optional[int] = None
    sync_to_bills: bool = True
    scope: str = SCOPE_HOUSEHOLD
    notes: str = ""


class DebtAccountPatch(Schema):
    name: Optional[str] = None
    debt_type: Optional[str] = None
    current_balance: Optional[Decimal] = None
    original_balance: Optional[Decimal] = None
    apr: Optional[Decimal] = None
    minimum_payment: Optional[Decimal] = None
    due_day: Optional[int] = None
    category_id: Optional[int] = None
    sync_to_bills: Optional[bool] = None
    scope: Optional[str] = None
    notes: Optional[str] = None


class ShoppingItemIn(Schema):
    item_name: str
    quantity: Decimal = Decimal("1.00")
    unit_price: Optional[Decimal] = None
    total_price: Decimal


class ShoppingTripIn(Schema):
    store: str = "Grocery Store"
    total_amount: Decimal
    clear_checked: bool = True
    checked_item_ids: list[str] = []
    items: list[ShoppingItemIn] = []


class PushSubscribeIn(Schema):
    endpoint: str
    p256dh: str
    auth: str
    device_label: str = "Mobile PWA"


def _serialize_task(t: WorkItem) -> dict[str, Any]:
    return {
        "id": t.id,
        "household_id": t.household_id,
        "parent_id": t.parent_id,
        "title": t.title,
        "notes": t.notes,
        "status": t.status,
        "priority": t.priority,
        "bucket": t.bucket,
        "start_date": t.start_date.isoformat() if t.start_date else None,
        "due_date": t.due_date.isoformat() if t.due_date else None,
        "due_time": t.due_time.strftime("%H:%M") if t.due_time else None,
        "rrule": t.rrule,
        "estimated_cost": float(t.estimated_cost) if t.estimated_cost is not None else None,
        "actual_cost": float(t.actual_cost) if t.actual_cost is not None else None,
        "budget_category_id": t.budget_category_id,
        "budget_category_name": t.budget_category.name if t.budget_category else None,
        "sinking_fund_id": t.sinking_fund_id,
        "completed": t.is_completed,
        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        "sync_to_google_calendar": t.sync_to_google_calendar,
        "google_event_id": t.google_event_id or None,
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@api.get("/health", auth=None)
def health(request):
    return {"status": "ok", "service": "hearth"}


@api.get("/household", auth=SessionOrBearerAuth())
def get_household(request):
    _, hh = _resolve_context(request)
    members = [
        {
            "username": m.user.username,
            "name": m.user.get_full_name() or m.user.username,
            "initials": m.user.display_initials(),
            "role": m.role,
            "monthly_income": float(m.monthly_income),
        }
        for m in hh.memberships.select_related("user")
    ]
    return {
        "id": hh.id,
        "slug": hh.slug,
        "name": hh.name,
        "currency": hh.currency,
        "timezone": hh.timezone,
        "monthly_income": float(hh.monthly_income),
        "authentik_group": hh.authentik_group,
        "enable_traffic_cameras": hh.enable_traffic_cameras,
        "members": members,
    }


@api.patch("/household", auth=SessionOrBearerAuth())
def patch_household(request, payload: HouseholdPatch):
    _, hh = _resolve_context(request, require_write=True)
    for field, val in payload.dict(exclude_unset=True).items():
        setattr(hh, field, val)
    hh.save()
    return {
        "id": hh.id,
        "slug": hh.slug,
        "name": hh.name,
        "currency": hh.currency,
        "timezone": hh.timezone,
        "monthly_income": float(hh.monthly_income),
    }


@api.get("/tasks", auth=SessionOrBearerAuth())
def list_tasks(request, status: Optional[str] = None, include_done: bool = True):
    _, hh = _resolve_context(request)
    qs = WorkItem.objects.filter(household=hh).select_related("budget_category")
    if status:
        qs = qs.filter(status=status)
    if not include_done:
        qs = qs.exclude(status=WorkItem.STATUS_DONE)
    return [_serialize_task(t) for t in qs]


@api.post("/tasks", auth=SessionOrBearerAuth())
def create_task(request, payload: TaskIn):
    user, hh = _resolve_context(request, require_write=True)
    cat = None
    if payload.budget_category_id:
        cat = BudgetCategory.objects.filter(household=hh, id=payload.budget_category_id).first()
    sf = None
    if payload.sinking_fund_id:
        sf = SinkingFund.objects.filter(household=hh, id=payload.sinking_fund_id).first()
    parent = None
    if payload.parent_id:
        parent = WorkItem.objects.filter(household=hh, id=payload.parent_id).first()
    parsed_time = None
    if payload.due_time:
        try:
            parts = payload.due_time.split(":")
            parsed_time = dt_time(int(parts[0]), int(parts[1]))
        except Exception:
            parsed_time = None

    item = WorkItem.objects.create(
        household=hh,
        parent=parent,
        title=payload.title.strip(),
        notes=payload.notes,
        status=payload.status,
        priority=payload.priority,
        start_date=payload.start_date or payload.due_date,
        due_date=payload.due_date,
        due_time=parsed_time,
        rrule=payload.rrule,
        estimated_cost=payload.estimated_cost,
        budget_category=cat,
        sinking_fund=sf,
        assignee=user,
        sync_to_google_calendar=payload.sync_to_google_calendar,
    )
    push_work_item_to_google(item)
    return _serialize_task(item)


@api.patch("/tasks/{task_id}", auth=SessionOrBearerAuth())
def update_task(request, task_id: int, payload: TaskPatch):
    _, hh = _resolve_context(request, require_write=True)
    item = WorkItem.objects.filter(household=hh, id=task_id).first()
    if not item:
        raise HttpError(404, "Task not found")
    data = payload.dict(exclude_unset=True)
    if "budget_category_id" in data:
        cat_id = data.pop("budget_category_id")
        item.budget_category = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else None
    for field, val in data.items():
        setattr(item, field, val)
    if item.status == WorkItem.STATUS_DONE and not item.completed_at:
        item.completed_at = timezone.now()
    elif item.status != WorkItem.STATUS_DONE and item.completed_at:
        item.completed_at = None
    item.save()
    push_work_item_to_google(item)
    return _serialize_task(item)


@api.get("/kanban/columns", auth=SessionOrBearerAuth())
def list_kanban_columns(request):
    _, hh = _resolve_context(request)
    return hh.get_kanban_columns()


@api.put("/kanban/columns", auth=SessionOrBearerAuth())
def replace_kanban_columns(request, payload: KanbanColumnsUpdateIn):
    _, hh = _resolve_context(request, require_write=True)
    cleaned = []
    seen = set()
    for c in payload.columns:
        cid = c.id.strip().lower().replace(" ", "_")[:40]
        if not cid or cid in seen:
            continue
        seen.add(cid)
        cleaned.append({"id": cid, "label": (c.label.strip() or cid)[:40], "color": (c.color.strip() or "#F59E0B")[:16]})
    if not cleaned:
        raise HttpError(400, "At least one column is required")
    if "done" not in seen:
        cleaned.append({"id": "done", "label": "Done", "color": "#10B981"})
    hh.kanban_columns_json = cleaned
    hh.save(update_fields=["kanban_columns_json"])
    return hh.get_kanban_columns()


@api.post("/tasks/{task_id}/complete", auth=SessionOrBearerAuth())
def api_complete_task(request, task_id: int, payload: TaskCompleteIn):
    user, hh = _resolve_context(request, require_write=True)
    item = WorkItem.objects.filter(household=hh, id=task_id).first()
    if not item:
        raise HttpError(404, "Task not found")
    cat = item.budget_category
    if payload.budget_category_id:
        cat = BudgetCategory.objects.filter(household=hh, id=payload.budget_category_id).first()
    done_item, next_item, tx = complete_work_item(
        item,
        actual_cost=payload.actual_cost,
        category=cat,
        log_to_budget=payload.log_to_budget,
        actor=user,
    )
    return {
        "completed_task": _serialize_task(done_item),
        "next_recurring_task": _serialize_task(next_item) if next_item else None,
        "transaction_id": tx.id if tx else None,
    }


@api.delete("/tasks/{task_id}", auth=SessionOrBearerAuth())
def delete_task(request, task_id: int):
    _, hh = _resolve_context(request, require_write=True)
    item = WorkItem.objects.filter(household=hh, id=task_id).first()
    if not item:
        raise HttpError(404, "Task not found")
    delete_work_item_from_google(item)
    item.delete()
    return {"deleted": True}


@api.get("/budget/overview", auth=SessionOrBearerAuth())
def budget_overview(request, period: str = "M"):
    user, hh = _resolve_context(request)
    ensure_household_debt_sync(hh)
    ov = compute_budget_overview(hh, period=period, scope="all", user=user)
    return {
        "period": ov["period"],
        "period_label": ov["period_label"],
        "period_elapsed_pct": ov["period_elapsed_pct"],
        "income": float(ov["income"]),
        "deposits_total": float(ov["deposits_total"]),
        "transfers_to_savings_total": float(ov["transfers_to_savings_total"]),
        "total_inflow": float(ov["total_inflow"]),
        "total_cap": float(ov["total_cap"]),
        "total_spent": float(ov["total_spent"]),
        "safe_to_spend": float(ov["safe_to_spend"]),
        "remaining_spending_cash": float(ov["remaining_spending_cash"]),
        "total_savings": float(ov["total_savings"]),
        "total_debt": float(ov["total_debt"]),
        "net_savings_position": float(ov["net_savings_position"]),
        "pct_spent": ov["pct_spent"],
        "on_track": ov["on_track"],
        "upcoming_tasks_cost": float(ov["upcoming_tasks_cost"]),
        "categories": [
            {
                "id": c["id"],
                "name": c["name"],
                "color": c["color"],
                "mealie_linked": c["mealie_linked"],
                "cap": float(c["cap"]),
                "spent": float(c["spent"]),
                "remaining": float(c["remaining"]),
                "pct": c["pct"],
                "over": c["over"],
            }
            for c in ov["categories"]
        ],
    }


@api.get("/categories", auth=SessionOrBearerAuth())
def list_categories(request):
    _, hh = _resolve_context(request)
    return [
        {
            "id": c.id,
            "name": c.name,
            "monthly_cap": float(c.monthly_cap),
            "annual_cap": float(c.annual_cap) if c.annual_cap is not None else None,
            "color": c.color,
            "mealie_linked": c.mealie_linked,
        }
        for c in BudgetCategory.objects.filter(household=hh)
    ]


@api.post("/categories", auth=SessionOrBearerAuth())
def create_category(request, payload: CategoryIn):
    _, hh = _resolve_context(request, require_write=True)
    cat, _ = BudgetCategory.objects.update_or_create(
        household=hh,
        name=payload.name.strip(),
        defaults={
            "monthly_cap": payload.monthly_cap,
            "annual_cap": payload.annual_cap,
            "color": payload.color,
            "mealie_linked": payload.mealie_linked,
        },
    )
    return {"id": cat.id, "name": cat.name, "monthly_cap": float(cat.monthly_cap)}


@api.patch("/categories/{cat_id}", auth=SessionOrBearerAuth())
def update_category(request, cat_id: int, payload: CategoryPatch):
    _, hh = _resolve_context(request, require_write=True)
    cat = BudgetCategory.objects.filter(household=hh, id=cat_id).first()
    if not cat:
        raise HttpError(404, "Category not found")
    for field, val in payload.dict(exclude_unset=True).items():
        setattr(cat, field, val)
    cat.save()
    return {
        "id": cat.id,
        "name": cat.name,
        "monthly_cap": float(cat.monthly_cap),
        "annual_cap": float(cat.annual_cap) if cat.annual_cap is not None else None,
        "color": cat.color,
        "mealie_linked": cat.mealie_linked,
    }


@api.delete("/categories/{cat_id}", auth=SessionOrBearerAuth())
def delete_category(request, cat_id: int):
    _, hh = _resolve_context(request, require_write=True)
    cat = BudgetCategory.objects.filter(household=hh, id=cat_id).first()
    if not cat:
        raise HttpError(404, "Category not found")
    cat.delete()
    return {"deleted": True}


@api.get("/transactions", auth=SessionOrBearerAuth())
def list_transactions(request, limit: int = 50):
    _, hh = _resolve_context(request)
    qs = Transaction.objects.filter(household=hh).select_related("category")[: max(1, min(limit, 200))]
    return [
        {
            "id": tx.id,
            "merchant": tx.merchant,
            "amount": float(tx.amount),
            "kind": tx.kind,
            "date": tx.date.isoformat(),
            "source": tx.source,
            "category_id": tx.category_id,
            "category_name": tx.category.name if tx.category else None,
            "savings_account_id": tx.savings_account_id,
            "notes": tx.notes,
        }
        for tx in qs
    ]


@api.post("/transactions", auth=SessionOrBearerAuth())
def create_transaction(request, payload: TransactionIn):
    user, hh = _resolve_context(request, require_write=True)
    cat = BudgetCategory.objects.filter(household=hh, id=payload.category_id).first() if payload.category_id else None
    sf = SinkingFund.objects.filter(household=hh, id=payload.sinking_fund_id).first() if payload.sinking_fund_id else None
    sa = SavingsAccount.objects.filter(household=hh, id=payload.savings_account_id).first() if payload.savings_account_id else None
    tx_kind = payload.kind if payload.kind in (Transaction.KIND_EXPENSE, Transaction.KIND_INCOME) else Transaction.KIND_EXPENSE
    tx = Transaction.objects.create(
        household=hh,
        owner=user,
        scope=payload.scope,
        kind=tx_kind,
        category=cat,
        sinking_fund=sf,
        savings_account=sa,
        date=payload.date or timezone.localdate(),
        amount=payload.amount,
        merchant=payload.merchant.strip(),
        source=payload.source,
        notes=payload.notes,
        created_by=user,
    )
    return {"id": tx.id, "merchant": tx.merchant, "kind": tx.kind, "amount": float(tx.amount), "date": tx.date.isoformat()}


@api.post("/deposits", auth=SessionOrBearerAuth())
def create_deposit(request, payload: DepositIn):
    user, hh = _resolve_context(request, require_write=True)
    if payload.amount <= 0:
        raise HttpError(400, "Deposit amount must be positive")
    amt = payload.amount.quantize(Decimal("0.01"))
    tx_date = payload.date or timezone.localdate()

    if payload.transfer_source == "savings_account":
        acc = SavingsAccount.objects.filter(household=hh, id=payload.savings_account_id).first()
        if not acc:
            raise HttpError(404, "Savings account not found")
        if amt > acc.balance:
            raise HttpError(400, f"Only ${acc.balance} available in '{acc.name}'")
        acc.balance = (acc.balance - amt).quantize(Decimal("0.01"))
        acc.save(update_fields=["balance", "updated_at"])
        tx = Transaction.objects.create(
            household=hh,
            owner=user,
            scope=payload.scope,
            kind=Transaction.KIND_INCOME,
            savings_account=acc,
            date=tx_date,
            amount=amt,
            merchant=(payload.merchant.strip() or f"Transfer from {acc.name}")[:200],
            source=Transaction.SOURCE_SAVINGS_TRANSFER,
            notes=payload.notes,
            created_by=user,
        )
        return {"id": tx.id, "kind": tx.kind, "source": tx.source, "amount": float(tx.amount), "savings_balance": float(acc.balance)}

    if payload.transfer_source == "sinking_fund":
        sf = SinkingFund.objects.filter(household=hh, id=payload.sinking_fund_id).first()
        if not sf:
            raise HttpError(404, "Sinking fund not found")
        if amt > sf.current_balance:
            raise HttpError(400, f"Only ${sf.current_balance} available in '{sf.name}'")
        sf.current_balance = (sf.current_balance - amt).quantize(Decimal("0.01"))
        sf.save(update_fields=["current_balance"])
        tx = Transaction.objects.create(
            household=hh,
            owner=user,
            scope=payload.scope,
            kind=Transaction.KIND_INCOME,
            sinking_fund=sf,
            date=tx_date,
            amount=amt,
            merchant=(payload.merchant.strip() or f"Transfer from {sf.name}")[:200],
            source=Transaction.SOURCE_SAVINGS_TRANSFER,
            notes=payload.notes,
            created_by=user,
        )
        return {"id": tx.id, "kind": tx.kind, "source": tx.source, "amount": float(tx.amount), "sinking_fund_balance": float(sf.current_balance)}

    tx = Transaction.objects.create(
        household=hh,
        owner=user,
        scope=payload.scope,
        kind=Transaction.KIND_INCOME,
        date=tx_date,
        amount=amt,
        merchant=(payload.merchant.strip() or "Outside Deposit")[:200],
        source=Transaction.SOURCE_DEPOSIT,
        notes=payload.notes,
        created_by=user,
    )
    return {"id": tx.id, "kind": tx.kind, "source": tx.source, "amount": float(tx.amount)}


@api.patch("/transactions/{tx_id}", auth=SessionOrBearerAuth())
def update_transaction(request, tx_id: int, payload: TransactionPatch):
    _, hh = _resolve_context(request, require_write=True)
    tx = Transaction.objects.filter(household=hh, id=tx_id).first()
    if not tx:
        raise HttpError(404, "Transaction not found")
    data = payload.dict(exclude_unset=True)
    if "category_id" in data:
        cid = data.pop("category_id")
        tx.category = BudgetCategory.objects.filter(household=hh, id=cid).first() if cid else None
    for f, v in data.items():
        setattr(tx, f, v)
    tx.save()
    return {"id": tx.id, "merchant": tx.merchant, "amount": float(tx.amount), "date": tx.date.isoformat()}


@api.get("/bills", auth=SessionOrBearerAuth())
def list_bills(request):
    _, hh = _resolve_context(request)
    ensure_household_debt_sync(hh)
    return [
        {
            "id": b.id,
            "name": b.name,
            "bill_type": b.bill_type,
            "amount": float(b.amount),
            "due_day": b.due_day,
            "category_id": b.category_id,
            "debt_account_id": b.debt_account_id,
            "scope": b.scope,
            "is_active": b.is_active,
            "notes": b.notes,
        }
        for b in RecurringBill.objects.filter(household=hh)
    ]


@api.post("/bills", auth=SessionOrBearerAuth())
def create_bill(request, payload: BillIn):
    user, hh = _resolve_context(request, require_write=True)
    cat = BudgetCategory.objects.filter(household=hh, id=payload.category_id).first() if payload.category_id else None
    b = RecurringBill.objects.create(
        household=hh,
        owner=user,
        scope=payload.scope,
        category=cat,
        name=payload.name.strip()[:150],
        bill_type=payload.bill_type,
        amount=payload.amount,
        due_day=payload.due_day,
        notes=payload.notes,
    )
    sync_bill_task(b)
    return {"id": b.id, "name": b.name, "bill_type": b.bill_type, "amount": float(b.amount)}


@api.patch("/bills/{bill_id}", auth=SessionOrBearerAuth())
def update_bill(request, bill_id: int, payload: BillPatch):
    _, hh = _resolve_context(request, require_write=True)
    b = RecurringBill.objects.filter(household=hh, id=bill_id).first()
    if not b:
        raise HttpError(404, "Bill not found")
    data = payload.dict(exclude_unset=True)
    if "category_id" in data:
        cid = data.pop("category_id")
        b.category = BudgetCategory.objects.filter(household=hh, id=cid).first() if cid else None
    for f, v in data.items():
        setattr(b, f, v)
    b.save()
    if b.debt_account_id:
        debt = b.debt_account
        debt.name = b.name[:120]
        debt.minimum_payment = b.amount
        debt.due_day = b.due_day
        debt.scope = b.scope
        debt.category = b.category
        debt.save(update_fields=["name", "minimum_payment", "due_day", "scope", "category", "updated_at"])
    sync_bill_task(b)
    return {"id": b.id, "name": b.name, "bill_type": b.bill_type, "amount": float(b.amount)}


@api.delete("/bills/{bill_id}", auth=SessionOrBearerAuth())
def delete_bill(request, bill_id: int):
    _, hh = _resolve_context(request, require_write=True)
    b = RecurringBill.objects.filter(household=hh, id=bill_id).first()
    if not b:
        raise HttpError(404, "Bill not found")
    if b.debt_account_id:
        debt = b.debt_account
        debt.sync_to_bills = False
        debt.save(update_fields=["sync_to_bills", "updated_at"])
    for wi in b.work_items.all():
        delete_work_item_from_google(wi)
    b.delete()
    return {"deleted": True}


@api.get("/sinking-funds", auth=SessionOrBearerAuth())
def list_sinking_funds(request):
    _, hh = _resolve_context(request)
    return [
        {
            "id": sf.id,
            "name": sf.name,
            "target_amount": float(sf.target_amount),
            "current_balance": float(sf.current_balance),
            "monthly_contribution": float(sf.monthly_contribution),
            "target_date": sf.target_date.isoformat() if sf.target_date else None,
            "percent_funded": sf.percent_funded,
        }
        for sf in SinkingFund.objects.filter(household=hh)
    ]


@api.post("/sinking-funds", auth=SessionOrBearerAuth())
def create_sinking_fund(request, payload: SinkingFundIn):
    _, hh = _resolve_context(request, require_write=True)
    linked = WorkItem.objects.filter(household=hh, id=payload.linked_work_item_id).first() if payload.linked_work_item_id else None
    sf = SinkingFund.objects.create(
        household=hh,
        name=payload.name.strip(),
        target_amount=payload.target_amount,
        current_balance=payload.current_balance,
        monthly_contribution=payload.monthly_contribution,
        target_date=payload.target_date,
        linked_work_item=linked,
    )
    return {"id": sf.id, "name": sf.name, "percent_funded": sf.percent_funded}


@api.post("/sinking-funds/{fund_id}/contribute", auth=SessionOrBearerAuth())
def contribute_sinking_fund(request, fund_id: int, payload: ContributeIn):
    _, hh = _resolve_context(request, require_write=True)
    sf = SinkingFund.objects.filter(household=hh, id=fund_id).first()
    if not sf:
        raise HttpError(404, "Sinking fund not found")
    sf.current_balance = min(sf.target_amount, sf.current_balance + max(Decimal("0.00"), payload.amount))
    sf.save(update_fields=["current_balance"])
    return {"id": sf.id, "current_balance": float(sf.current_balance), "percent_funded": sf.percent_funded}


@api.get("/savings", auth=SessionOrBearerAuth())
def list_savings_accounts(request):
    _, hh = _resolve_context(request)
    return [
        {
            "id": a.id,
            "name": a.name,
            "account_type": a.account_type,
            "balance": float(a.balance),
            "apy": float(a.apy) if a.apy is not None else None,
            "monthly_contribution": float(a.monthly_contribution),
            "institution": a.institution,
            "scope": a.scope,
            "notes": a.notes,
        }
        for a in SavingsAccount.objects.filter(household=hh)
    ]


@api.post("/savings", auth=SessionOrBearerAuth())
def create_savings_account(request, payload: SavingsAccountIn):
    user, hh = _resolve_context(request, require_write=True)
    acc = SavingsAccount.objects.create(
        household=hh,
        owner=user,
        scope=payload.scope,
        name=payload.name.strip()[:120],
        account_type=payload.account_type,
        balance=payload.balance,
        apy=payload.apy,
        monthly_contribution=payload.monthly_contribution,
        institution=payload.institution.strip()[:120],
        notes=payload.notes,
    )
    return {"id": acc.id, "name": acc.name, "balance": float(acc.balance)}


@api.patch("/savings/{account_id}", auth=SessionOrBearerAuth())
def patch_savings_account(request, account_id: int, payload: SavingsAccountPatch):
    _, hh = _resolve_context(request, require_write=True)
    acc = SavingsAccount.objects.filter(household=hh, id=account_id).first()
    if not acc:
        raise HttpError(404, "Savings account not found")
    for field in ("name", "account_type", "balance", "apy", "monthly_contribution", "institution", "scope", "notes"):
        val = getattr(payload, field)
        if val is not None:
            setattr(acc, field, val)
    acc.save()
    return {"id": acc.id, "name": acc.name, "balance": float(acc.balance)}


@api.post("/savings/{account_id}/adjust", auth=SessionOrBearerAuth())
def adjust_savings_account(request, account_id: int, payload: ContributeIn):
    _, hh = _resolve_context(request, require_write=True)
    acc = SavingsAccount.objects.filter(household=hh, id=account_id).first()
    if not acc:
        raise HttpError(404, "Savings account not found")
    acc.balance = max(Decimal("0.00"), acc.balance + payload.amount)
    acc.save(update_fields=["balance", "updated_at"])
    return {"id": acc.id, "balance": float(acc.balance)}


@api.delete("/savings/{account_id}", auth=SessionOrBearerAuth())
def delete_savings_account(request, account_id: int):
    _, hh = _resolve_context(request, require_write=True)
    acc = SavingsAccount.objects.filter(household=hh, id=account_id).first()
    if not acc:
        raise HttpError(404, "Savings account not found")
    acc.delete()
    return {"deleted": True}


@api.get("/debts", auth=SessionOrBearerAuth())
def list_debt_accounts(request):
    _, hh = _resolve_context(request)
    return [
        {
            "id": d.id,
            "name": d.name,
            "debt_type": d.debt_type,
            "current_balance": float(d.current_balance),
            "original_balance": float(d.original_balance) if d.original_balance is not None else None,
            "apr": float(d.apr) if d.apr is not None else None,
            "minimum_payment": float(d.minimum_payment),
            "due_day": d.due_day,
            "category_id": d.category_id,
            "sync_to_bills": d.sync_to_bills,
            "synced_bill_id": getattr(getattr(d, "recurring_bill", None), "id", None),
            "percent_paid": d.percent_paid,
            "scope": d.scope,
            "notes": d.notes,
        }
        for d in DebtAccount.objects.filter(household=hh).select_related("recurring_bill")
    ]


@api.post("/debts", auth=SessionOrBearerAuth())
def create_debt_account(request, payload: DebtAccountIn):
    user, hh = _resolve_context(request, require_write=True)
    cat = BudgetCategory.objects.filter(household=hh, id=payload.category_id).first() if payload.category_id else None
    if not cat:
        cat = (
            BudgetCategory.objects.filter(household=hh)
            .filter(Q(name__icontains="bill") | Q(name__icontains="utilit"))
            .first()
        )
    d = DebtAccount.objects.create(
        household=hh,
        owner=user,
        scope=payload.scope,
        category=cat,
        name=payload.name.strip()[:120],
        debt_type=payload.debt_type,
        current_balance=payload.current_balance,
        original_balance=payload.original_balance,
        apr=payload.apr,
        minimum_payment=payload.minimum_payment,
        due_day=payload.due_day,
        sync_to_bills=payload.sync_to_bills,
        notes=payload.notes,
    )
    sync_debt_bill_and_task(d)
    return {"id": d.id, "name": d.name, "current_balance": float(d.current_balance)}


@api.patch("/debts/{debt_id}", auth=SessionOrBearerAuth())
def patch_debt_account(request, debt_id: int, payload: DebtAccountPatch):
    _, hh = _resolve_context(request, require_write=True)
    d = DebtAccount.objects.filter(household=hh, id=debt_id).first()
    if not d:
        raise HttpError(404, "Debt account not found")
    if payload.category_id is not None:
        d.category = BudgetCategory.objects.filter(household=hh, id=payload.category_id).first() if payload.category_id else None
    for field in ("name", "debt_type", "current_balance", "original_balance", "apr", "minimum_payment", "due_day", "sync_to_bills", "scope", "notes"):
        val = getattr(payload, field)
        if val is not None:
            setattr(d, field, val)
    d.save()
    sync_debt_bill_and_task(d)
    return {"id": d.id, "name": d.name, "current_balance": float(d.current_balance), "percent_paid": d.percent_paid}


@api.post("/debts/{debt_id}/payment", auth=SessionOrBearerAuth())
def pay_debt_account(request, debt_id: int, payload: ContributeIn):
    _, hh = _resolve_context(request, require_write=True)
    d = DebtAccount.objects.filter(household=hh, id=debt_id).first()
    if not d:
        raise HttpError(404, "Debt account not found")
    d.current_balance = max(Decimal("0.00"), d.current_balance - payload.amount)
    d.save(update_fields=["current_balance", "updated_at"])
    sync_debt_bill_and_task(d)
    return {"id": d.id, "current_balance": float(d.current_balance), "percent_paid": d.percent_paid}


@api.delete("/debts/{debt_id}", auth=SessionOrBearerAuth())
def delete_debt_account(request, debt_id: int):
    _, hh = _resolve_context(request, require_write=True)
    d = DebtAccount.objects.filter(household=hh, id=debt_id).first()
    if not d:
        raise HttpError(404, "Debt account not found")
    bill = RecurringBill.objects.filter(debt_account=d).first()
    if bill:
        for wi in bill.work_items.all():
            delete_work_item_from_google(wi)
    d.delete()
    return {"deleted": True}


@api.get("/calendar/events", auth=SessionOrBearerAuth())
def list_calendar_events(request):
    _, hh = _resolve_context(request)
    events = CalendarEvent.objects.filter(household=hh).order_by("start_at")[:50]
    return [
        {
            "id": ev.id,
            "google_event_id": ev.google_event_id,
            "title": ev.title,
            "location": ev.location,
            "start_at": ev.start_at.isoformat(),
            "end_at": ev.end_at.isoformat() if ev.end_at else None,
            "all_day": ev.all_day,
            "source_work_item_id": ev.source_work_item_id,
        }
        for ev in events
    ]


@api.post("/calendar/sync", auth=SessionOrBearerAuth())
def trigger_calendar_sync(request):
    _, hh = _resolve_context(request, require_write=True)
    pulled = 0
    for conn in GoogleCalendarConnection.objects.filter(household=hh, sync_enabled=True):
        pulled += pull_google_events(conn)
    pushed = 0
    for wi in WorkItem.objects.filter(household=hh, sync_to_google_calendar=True, due_date__isnull=False, google_event_id=""):
        if push_work_item_to_google(wi):
            pushed += 1
    return {"pulled": pulled, "pushed": pushed}


@api.get("/mealie/summary", auth=SessionOrBearerAuth())
def mealie_summary(request):
    _, hh = _resolve_context(request)
    return {
        "meals": get_today_and_week_meals(hh),
        "shopping": get_shopping_lists(hh),
    }


@api.post("/mealie/random", auth=SessionOrBearerAuth())
def mealie_random(request, tag: Optional[str] = None):
    _, hh = _resolve_context(request)
    recipe = get_random_recipe(hh, tag=tag)
    return {"recipe": recipe}


@api.post("/mealie/shopping-trip", auth=SessionOrBearerAuth())
def mealie_shopping_trip(request, payload: ShoppingTripIn):
    user, hh = _resolve_context(request, require_write=True)
    groceries = BudgetCategory.objects.filter(household=hh, mealie_linked=True).first()
    if not groceries:
        groceries = BudgetCategory.objects.filter(household=hh, name__icontains="grocer").first()
    tx = Transaction.objects.create(
        household=hh,
        category=groceries,
        date=timezone.localdate(),
        amount=payload.total_amount,
        merchant=f"{payload.store} (Mealie Trip)",
        source=Transaction.SOURCE_MEALIE,
        created_by=user,
    )
    for item in payload.items:
        GroceryPriceLog.objects.create(
            household=hh,
            transaction=tx,
            item_name=item.item_name[:180],
            quantity=item.quantity,
            unit_price=item.unit_price,
            total_price=item.total_price,
            store=payload.store[:150],
        )
    if payload.clear_checked and payload.checked_item_ids:
        for item_id in payload.checked_item_ids:
            toggle_shopping_item(hh, item_id, True)
    return {"transaction_id": tx.id, "amount": float(tx.amount)}


@api.get("/traffic/cameras", auth=SessionOrBearerAuth())
def list_traffic_cameras(request):
    _, hh = _resolve_context(request)
    cams = hh.traffic_cameras_json or (WENTZVILLE_FORISTELL_CAMERAS if hh.enable_traffic_cameras else [])
    return {
        "enabled": hh.enable_traffic_cameras,
        "corridor": "I-70 Wentzville ↔ Foristell (MoDOT)",
        "cameras": cams,
    }


@api.post("/traffic/refresh", auth=SessionOrBearerAuth())
def refresh_traffic_cameras(request):
    _, hh = _resolve_context(request, require_write=True)
    cams = refresh_modot_corridor_cameras(hh)
    return {"count": len(cams), "cameras": cams}


@api.post("/notifications/subscribe", auth=SessionOrBearerAuth())
def subscribe_push(request, payload: PushSubscribeIn):
    user, hh = _resolve_context(request, require_write=True)
    sub, _ = PushSubscription.objects.update_or_create(
        endpoint=payload.endpoint,
        defaults={
            "user": user,
            "household": hh,
            "p256dh": payload.p256dh,
            "auth": payload.auth,
            "device_label": payload.device_label[:120],
        },
    )
    return {"subscribed": True, "id": sub.id}


@api.post("/notifications/test", auth=SessionOrBearerAuth())
def test_notification(request):
    _, hh = _resolve_context(request, require_write=True)
    res = send_household_alert(
        hh,
        title=f"Hearth · Test Alert ({hh.name})",
        body="Mobile push and Discord notifications are connected for your household.",
        url="/settings/",
    )
    return {"sent": res}


class VehicleIn(Schema):
    name: str
    year: Optional[int] = None
    make: str = ""
    model_name: str = ""
    vehicle_type: str = Vehicle.TYPE_CAR
    current_mileage: int = 0
    scope: str = SCOPE_HOUSEHOLD
    notes: str = ""


class VehicleLogIn(Schema):
    year: int
    month: int
    mileage: Optional[int] = None
    fuel_cost: Decimal = Decimal("0.00")
    annotations: str = ""


class VehicleEntryIn(Schema):
    vehicle_id: int
    kind: str = VehicleMaintenanceEntry.KIND_GENERAL
    component: str
    action: str = VehicleMaintenanceEntry.ACTION_REPLACE
    date: Optional[date] = None
    mileage_at_service: Optional[int] = None
    cost: Decimal = Decimal("0.00")
    description: str = ""
    is_scheduled: bool = False
    is_completed: bool = True
    rrule: str = ""
    scope: Optional[str] = None


@api.get("/vehicles", auth=SessionOrBearerAuth())
def list_vehicles(request, year: Optional[int] = None, month: Optional[int] = None):
    user, hh = _resolve_context(request)
    today = timezone.localdate()
    summary = compute_vehicle_month_summary(hh, year or today.year, month or today.month, scope="all", user=user)
    return {
        "year": summary["year"],
        "month": summary["month"],
        "total_fuel": float(summary["total_fuel"]),
        "total_parts": float(summary["total_parts"]),
        "total_general": float(summary["total_general"]),
        "total_incident": float(summary["total_incident"]),
        "grand_total": float(summary["grand_total"]),
        "vehicles": [
            {
                "id": r["vehicle"].id,
                "name": r["vehicle"].name,
                "scope": r["vehicle"].scope,
                "current_mileage": r["vehicle"].current_mileage,
                "month_mileage": r["mileage"],
                "fuel_cost": float(r["fuel_cost"]),
                "annotations": r["annotations"],
                "month_total": float(r["month_total"]),
            }
            for r in summary["vehicles"]
        ],
    }


@api.post("/vehicles", auth=SessionOrBearerAuth())
def create_vehicle(request, payload: VehicleIn):
    user, hh = _resolve_context(request, require_write=True)
    v = Vehicle.objects.create(
        household=hh,
        owner=user,
        scope=payload.scope,
        name=payload.name.strip()[:120],
        year=payload.year,
        make=payload.make.strip()[:60],
        model_name=payload.model_name.strip()[:60],
        vehicle_type=payload.vehicle_type,
        current_mileage=max(0, payload.current_mileage),
        notes=payload.notes,
    )
    return {"id": v.id, "name": v.name, "current_mileage": v.current_mileage}


@api.post("/vehicles/{vehicle_id}/log", auth=SessionOrBearerAuth())
def upsert_vehicle_log(request, vehicle_id: int, payload: VehicleLogIn):
    user, hh = _resolve_context(request, require_write=True)
    v = Vehicle.objects.filter(household=hh, id=vehicle_id).first()
    if not v:
        raise HttpError(404, "Vehicle not found")
    lg, _ = VehicleMonthlyLog.objects.update_or_create(
        vehicle=v,
        year=payload.year,
        month=max(1, min(12, payload.month)),
        defaults={"mileage": payload.mileage, "fuel_cost": payload.fuel_cost, "annotations": payload.annotations},
    )
    sync_vehicle_monthly_fuel(lg, actor=user)
    return {"id": lg.id, "vehicle_id": v.id, "year": lg.year, "month": lg.month, "fuel_cost": float(lg.fuel_cost)}


@api.get("/vehicles/maintenance", auth=SessionOrBearerAuth())
def list_vehicle_maintenance(request, vehicle_id: Optional[int] = None):
    _, hh = _resolve_context(request)
    qs = VehicleMaintenanceEntry.objects.filter(household=hh).select_related("vehicle")
    if vehicle_id:
        qs = qs.filter(vehicle_id=vehicle_id)
    return [
        {
            "id": e.id,
            "vehicle_id": e.vehicle_id,
            "vehicle_name": e.vehicle.name,
            "kind": e.kind,
            "component": e.component,
            "action": e.action,
            "date": e.date.isoformat(),
            "cost": float(e.cost),
            "is_scheduled": e.is_scheduled,
            "is_completed": e.is_completed,
            "work_item_id": e.work_item_id,
            "transaction_id": e.transaction_id,
        }
        for e in qs[:100]
    ]


@api.post("/vehicles/maintenance", auth=SessionOrBearerAuth())
def create_vehicle_maintenance(request, payload: VehicleEntryIn):
    user, hh = _resolve_context(request, require_write=True)
    v = Vehicle.objects.filter(household=hh, id=payload.vehicle_id).first()
    if not v:
        raise HttpError(404, "Vehicle not found")
    entry = VehicleMaintenanceEntry.objects.create(
        vehicle=v,
        household=hh,
        owner=user,
        scope=payload.scope or v.scope,
        kind=payload.kind,
        component=payload.component.strip()[:100],
        action=payload.action,
        date=payload.date or timezone.localdate(),
        mileage_at_service=payload.mileage_at_service,
        cost=payload.cost,
        description=payload.description,
        is_scheduled=payload.is_scheduled,
        is_completed=payload.is_completed,
        rrule=payload.rrule if payload.is_scheduled else "",
    )
    sync_vehicle_maintenance_entry(entry, actor=user)
    return {"id": entry.id, "work_item_id": entry.work_item_id, "transaction_id": entry.transaction_id}
