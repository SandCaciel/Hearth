"""Hearth Django views for PWA shell, OIDC auth, tasks, budget, Mealie, Google Calendar, traffic cams, and settings."""
from __future__ import annotations

import json
import secrets
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from core.models import (
    BudgetCategory,
    CalendarEvent,
    DebtAccount,
    GoogleCalendarConnection,
    Household,
    HouseholdMembership,
    RecurringBill,
    SCOPE_HOUSEHOLD,
    SCOPE_PERSONAL,
    SavingsAccount,
    SinkingFund,
    Transaction,
    VEHICLE_COMPONENT_PRESETS,
    Vehicle,
    VehicleMaintenanceEntry,
    VehicleMonthlyLog,
    WorkItem,
    WorkItemAttachment,
    ensure_user_dashboard_prefs,
    generate_api_key_token,
    seed_household_defaults,
)
from core.services.budget_service import apply_scope_filter, compute_budget_overview
from core.services.receipt_scanner import scan_receipt_image
from core.services.google_calendar import (
    build_google_calendar_auth_url,
    delete_work_item_from_google,
    exchange_google_calendar_code,
    pull_google_events,
    push_work_item_to_google,
)
from core.services.mealie_service import (
    get_random_recipe,
    get_recent_recipes,
    get_shopping_lists,
    get_today_and_week_meals,
    toggle_shopping_item,
)
from core.services.notifications import get_or_create_vapid_keys, send_household_alert
from core.services.oidc_service import build_oidc_authorize_url, exchange_code_and_login
from core.services.recurrence import (
    complete_work_item,
    compute_next_due_date,
    ensure_household_bill_tasks,
    ensure_household_debt_sync,
    sync_bill_task,
    sync_debt_bill_and_task,
)
from core.services.task_views import (
    build_calendar_month,
    build_category_groups,
    build_gantt_data,
    serialize_tasks_for_edit,
)
from core.services.vehicle_service import (
    compute_vehicle_month_summary,
    sync_vehicle_maintenance_entry,
    sync_vehicle_monthly_fuel,
)
from core.services.traffic_cameras import WENTZVILLE_FORISTELL_CAMERAS, refresh_modot_corridor_cameras


def _decimal_or_none(val: str | None) -> Decimal | None:
    if not val or not str(val).strip():
        return None
    try:
        d = Decimal(str(val).strip())
        return d if d >= 0 else None
    except (InvalidOperation, ValueError):
        return None


def _date_or_none(val: str | None) -> date | None:
    if not val or not str(val).strip():
        return None
    try:
        return date.fromisoformat(str(val).strip())
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# PWA Manifest & Service Worker
# ---------------------------------------------------------------------------
def pwa_manifest(request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        {
            "name": "Hearth — Household Hub",
            "short_name": "Hearth",
            "description": "All-in-one household tasks, hybrid budgeting, Mealie meals, Google Calendar & traffic.",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#0E1116",
            "theme_color": "#0E1116",
            "icons": [
                {
                    "src": "/static/icons/hearth-192.svg",
                    "sizes": "192x192",
                    "type": "image/svg+xml",
                    "purpose": "any",
                },
                {
                    "src": "/static/icons/hearth-512.svg",
                    "sizes": "512x512",
                    "type": "image/svg+xml",
                    "purpose": "any maskable",
                },
            ],
            "shortcuts": [
                {"name": "Tasks", "short_name": "Tasks", "url": "/tasks/"},
                {"name": "Calendar", "short_name": "Calendar", "url": "/tasks/?view=calendar"},
                {"name": "Budget", "short_name": "Budget", "url": "/budget/"},
                {"name": "Vehicles", "short_name": "Vehicles", "url": "/budget/?tab=vehicles"},
                {"name": "Meals", "short_name": "Meals", "url": "/meals/"},
            ],
        }
    )


def service_worker(request: HttpRequest) -> HttpResponse:
    js = """
self.addEventListener('install', (event) => {
  self.skipWaiting();
});
self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});
self.addEventListener('push', (event) => {
  let data = { title: 'Hearth', body: 'You have an upcoming household reminder.', url: '/' };
  try {
    if (event.data) data = Object.assign(data, event.data.json());
  } catch (e) {}
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: '/static/icons/hearth-192.svg',
      badge: '/static/icons/hearth-192.svg',
      data: { url: data.url || '/' }
    })
  );
});
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then((list) => {
      for (const client of list) {
        if ('focus' in client) {
          client.navigate(targetUrl);
          return client.focus();
        }
      }
      return clients.openWindow(targetUrl);
    })
  );
});
""".strip()
    return HttpResponse(js, content_type="application/javascript")


# ---------------------------------------------------------------------------
# Auth & Multi-Household Switching
# ---------------------------------------------------------------------------
def login_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        return redirect("home")
    if request.method == "POST" and settings.DEBUG:
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=username, password=password)
        if user:
            login(request, user)
            return redirect("home")
        messages.error(request, "Invalid credentials.")
    return render(
        request,
        "core/login.html",
        {
            "oidc_configured": bool(settings.OIDC_ISSUER_URL and settings.OIDC_CLIENT_ID and settings.OIDC_CLIENT_SECRET),
            "debug_mode": settings.DEBUG,
        },
    )


def logout_view(request: HttpRequest) -> HttpResponse:
    logout(request)
    return redirect("login")


def pending_approval_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated and (request.user.is_approved or request.user.is_superuser):
        return redirect("home")
    return render(request, "core/pending.html")


def oidc_login_start(request: HttpRequest) -> HttpResponse:
    if not (settings.OIDC_ISSUER_URL and settings.OIDC_CLIENT_ID and settings.OIDC_CLIENT_SECRET):
        messages.error(request, "Authentik OIDC is not configured yet.")
        return redirect("login")
    state = secrets.token_urlsafe(24)
    request.session["oidc_state"] = state
    callback_url = f"{settings.BASE_URL}{reverse('oidc_callback')}"
    try:
        url = build_oidc_authorize_url(callback_url, state)
        return redirect(url)
    except Exception as exc:
        messages.error(request, f"OIDC discovery failed: {exc}")
        return redirect("login")


def oidc_login_callback(request: HttpRequest) -> HttpResponse:
    state = request.GET.get("state")
    code = request.GET.get("code")
    expected = request.session.pop("oidc_state", None)
    if not code or (expected and state != expected):
        messages.error(request, "Invalid or expired login state.")
        return redirect("login")

    callback_url = f"{settings.BASE_URL}{reverse('oidc_callback')}"
    try:
        user, households = exchange_code_and_login(code, callback_url)
    except Exception as exc:
        messages.error(request, f"Authentik sign-in error: {exc}")
        return redirect("login")

    login(request, user)
    if households:
        request.session["active_household_slug"] = households[0].slug
    if not user.is_approved and not user.is_superuser:
        return redirect("pending_approval")
    return redirect("home")


@login_required
def switch_household_view(request: HttpRequest, slug: str) -> HttpResponse:
    membership = HouseholdMembership.objects.select_related("household").filter(
        user=request.user, household__slug=slug
    ).first()
    target_hh = membership.household if membership else None
    if not target_hh and request.user.is_superuser:
        target_hh = Household.objects.filter(slug=slug).first()
    if target_hh:
        request.session["active_household_slug"] = target_hh.slug
        seed_household_defaults(target_hh)
    next_url = request.GET.get("next") or request.META.get("HTTP_REFERER") or reverse("home")
    return redirect(next_url)


# ---------------------------------------------------------------------------
# Core 5 Tabs + Traffic View
# ---------------------------------------------------------------------------
@login_required
def home_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    ensure_household_bill_tasks(hh)
    prefs = ensure_user_dashboard_prefs(request.user, hh)
    budget = compute_budget_overview(hh, period="M", scope="all", user=request.user)

    open_tasks_qs = apply_scope_filter(
        WorkItem.objects.filter(household=hh, completed_at__isnull=True)
        .exclude(status=WorkItem.STATUS_DONE)
        .select_related("budget_category", "recurring_bill__debt_account")
        .order_by("due_date", "-created_at"),
        "all",
        request.user,
    )
    open_tasks = list(open_tasks_qs)
    focus_tasks = [t for t in open_tasks if t.bucket in ("overdue", "today")][:6]
    due_today_count = len([t for t in open_tasks if t.bucket in ("overdue", "today")])

    mealie_meals = get_today_and_week_meals(hh)
    mealie_shop = get_shopping_lists(hh)
    upcoming_events = list(
        CalendarEvent.objects.filter(household=hh, start_at__gte=timezone.now() - timedelta(hours=6))
        .filter(
            Q(connection__user=request.user)
            | Q(connection__share_with_household=True)
            | Q(connection__isnull=True)
        )
        .order_by("start_at")[:5]
    )
    cams = hh.traffic_cameras_json or (WENTZVILLE_FORISTELL_CAMERAS if hh.enable_traffic_cameras else [])
    categories = list(BudgetCategory.objects.filter(household=hh))

    return render(
        request,
        "core/home.html",
        {
            "active_tab": "home",
            "prefs": prefs,
            "budget": budget,
            "focus_tasks": focus_tasks,
            "due_today_count": due_today_count,
            "mealie_meals": mealie_meals,
            "mealie_shop": mealie_shop,
            "upcoming_events": upcoming_events,
            "traffic_cameras": cams,
            "categories": categories,
            "today_iso": timezone.localdate().isoformat(),
        },
    )


@login_required
def tasks_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    ensure_household_bill_tasks(hh)
    view_mode = request.GET.get("view", "checklist")
    if view_mode not in ("checklist", "kanban", "gantt", "calendar"):
        view_mode = "checklist"
    time_range = request.GET.get("range", "all")
    group_by = request.GET.get("group", "category")
    if group_by not in ("category", "date"):
        group_by = "category"
    scope = request.GET.get("scope", "all")
    q = request.GET.get("q", "").strip().lower()

    today = timezone.localdate()
    gantt_zoom = request.GET.get("zoom", "year")
    if gantt_zoom not in ("year", "month", "days"):
        gantt_zoom = "year"
    try:
        sel_year = int(request.GET.get("year") or today.year)
    except (TypeError, ValueError):
        sel_year = today.year
    try:
        sel_month = int(request.GET.get("month") or today.month)
    except (TypeError, ValueError):
        sel_month = today.month
    sel_day = request.GET.get("day", "").strip()

    all_items = list(
        apply_scope_filter(
            WorkItem.objects.filter(household=hh)
            .select_related("budget_category", "parent", "sinking_fund", "recurring_bill__debt_account")
            .prefetch_related("attachments")
            .order_by("due_date", "-created_at"),
            scope,
            request.user,
        )
    )
    if q:
        all_items = [t for t in all_items if q in t.title.lower() or q in t.notes.lower()]
    if time_range == "today":
        filtered = [t for t in all_items if t.bucket in ("overdue", "today")]
    elif time_range == "week":
        filtered = [t for t in all_items if t.bucket in ("overdue", "today", "week")]
    else:
        filtered = all_items

    categories = list(BudgetCategory.objects.filter(household=hh).order_by("sort_order", "name"))
    category_groups, empty_categories = build_category_groups(filtered, categories)

    grouped = {
        "overdue": [t for t in filtered if not t.is_completed and t.bucket == "overdue"],
        "today": [t for t in filtered if not t.is_completed and t.bucket == "today"],
        "week": [t for t in filtered if not t.is_completed and t.bucket == "week"],
        "later": [t for t in filtered if not t.is_completed and t.bucket == "later"],
        "done": [t for t in filtered if t.is_completed][:15],
    }

    hh_kanban_cols = hh.get_kanban_columns()
    valid_col_ids = {c["id"] for c in hh_kanban_cols}
    fallback_col = next((c["id"] for c in hh_kanban_cols if c["id"] != WorkItem.STATUS_DONE), hh_kanban_cols[0]["id"])
    tasks_by_col: dict[str, list[WorkItem]] = {c["id"]: [] for c in hh_kanban_cols}
    for t in filtered:
        col_key = t.status if t.status in valid_col_ids else (WorkItem.STATUS_DONE if t.is_completed else fallback_col)
        tasks_by_col[col_key].append(t)
    kanban_cols = [
        (c["id"], c["label"], c["color"], tasks_by_col.get(c["id"], []))
        for c in hh_kanban_cols
    ]

    gantt = build_gantt_data(filtered, categories, gantt_zoom, sel_year, sel_month, sel_day, today)

    cal_events = list(
        CalendarEvent.objects.filter(
            household=hh,
            start_at__year=sel_year,
            start_at__month=sel_month,
        ).filter(
            Q(connection__user=request.user)
            | Q(connection__share_with_household=True)
            | Q(connection__isnull=True)
        )
    )
    cal_data = build_calendar_month(all_items, cal_events, sel_year, sel_month, today)

    parents = [t for t in all_items if t.parent_id is None and not t.is_completed]
    sinking_funds = list(SinkingFund.objects.filter(household=hh))
    tasks_map = serialize_tasks_for_edit(all_items)

    return render(
        request,
        "core/tasks.html",
        {
            "active_tab": "tasks",
            "view_mode": view_mode,
            "time_range": time_range,
            "group_by": group_by,
            "scope": scope,
            "query": request.GET.get("q", ""),
            "grouped": grouped,
            "category_groups": category_groups,
            "empty_categories": empty_categories,
            "kanban_cols": kanban_cols,
            "kanban_column_defs": hh_kanban_cols,
            "gantt": gantt,
            "cal_data": cal_data,
            "categories": categories,
            "parents": parents,
            "sinking_funds": sinking_funds,
            "tasks_map": tasks_map,
            "today_iso": today.isoformat(),
        },
    )


@login_required
@require_POST
def task_create_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    title = request.POST.get("title", "").strip()
    if not title:
        messages.error(request, "Task title is required.")
        return redirect("tasks")

    due_d = _date_or_none(request.POST.get("due_date"))
    start_d = _date_or_none(request.POST.get("start_date")) or due_d
    cat_id = request.POST.get("budget_category_id")
    cat = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else None
    sf_id = request.POST.get("sinking_fund_id")
    sf = SinkingFund.objects.filter(household=hh, id=sf_id).first() if sf_id else None
    parent_id = request.POST.get("parent_id")
    parent = WorkItem.objects.filter(household=hh, id=parent_id).first() if parent_id else None

    due_time_obj = None
    due_time_raw = request.POST.get("due_time", "").strip()
    if due_time_raw:
        try:
            due_time_obj = datetime.strptime(due_time_raw, "%H:%M").time()
        except ValueError:
            due_time_obj = None

    scope = request.POST.get("scope", SCOPE_HOUSEHOLD)
    if scope not in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = SCOPE_HOUSEHOLD

    wi = WorkItem.objects.create(
        household=hh,
        owner=request.user,
        scope=scope,
        parent=parent,
        title=title[:255],
        notes=request.POST.get("notes", ""),
        status=request.POST.get("status") or WorkItem.STATUS_TODO,
        priority=request.POST.get("priority") or "normal",
        start_date=start_d,
        due_date=due_d,
        due_time=due_time_obj,
        rrule=request.POST.get("rrule", ""),
        estimated_cost=_decimal_or_none(request.POST.get("estimated_cost")),
        budget_category=cat,
        sinking_fund=sf,
        assignee=request.user,
        sync_to_google_calendar=request.POST.get("sync_to_google_calendar") == "on",
    )
    if wi.sync_to_google_calendar and wi.due_date:
        push_work_item_to_google(wi)

    uploaded = request.FILES.get("attachment")
    if uploaded:
        if uploaded.size <= 15 * 1024 * 1024:
            WorkItemAttachment.objects.create(
                work_item=wi,
                household=hh,
                uploaded_by=request.user,
                file=uploaded,
                original_name=(uploaded.name or "attachment")[:255],
                content_type=(getattr(uploaded, "content_type", "") or "")[:120],
                size_bytes=int(uploaded.size or 0),
            )
        else:
            messages.warning(request, f"Attachment skipped (max 15 MB).")

    messages.success(request, f"Created '{wi.title}'.")
    return redirect(request.POST.get("next") or "tasks")


@login_required
@require_POST
def task_complete_view(request: HttpRequest, task_id: int) -> HttpResponse:
    hh = request.active_household
    wi = get_object_or_404(WorkItem, household=hh, id=task_id)

    if wi.is_completed and request.POST.get("reopen") == "1":
        wi.status = WorkItem.STATUS_TODO
        wi.completed_at = None
        wi.save(update_fields=["status", "completed_at"])
        push_work_item_to_google(wi)
        return redirect(request.POST.get("next") or "tasks")

    log_budget = request.POST.get("log_to_budget") == "1"
    actual_cost = _decimal_or_none(request.POST.get("actual_cost"))
    cat_id = request.POST.get("budget_category_id")
    cat = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else wi.budget_category

    _, next_item, tx = complete_work_item(
        wi,
        actual_cost=actual_cost,
        category=cat,
        log_to_budget=log_budget,
        actor=request.user,
    )
    msg = f"Completed '{wi.title}'."
    if tx:
        msg += f" Logged ${tx.amount} to Budget."
    if next_item:
        msg += f" Next scheduled for {next_item.due_date}."
    messages.success(request, msg)
    return redirect(request.POST.get("next") or "tasks")


@login_required
@require_POST
def task_edit_view(request: HttpRequest, task_id: int) -> HttpResponse:
    hh = request.active_household
    wi = get_object_or_404(WorkItem, household=hh, id=task_id)
    title = request.POST.get("title", "").strip()
    if title:
        wi.title = title[:255]
    wi.notes = request.POST.get("notes", wi.notes)

    valid_statuses = {c["id"] for c in hh.get_kanban_columns()} | {WorkItem.STATUS_DONE, WorkItem.STATUS_TODO}
    new_status = request.POST.get("status")
    if new_status in valid_statuses:
        wi.status = new_status
        if new_status == WorkItem.STATUS_DONE and not wi.completed_at:
            wi.completed_at = timezone.now()
        elif new_status != WorkItem.STATUS_DONE:
            wi.completed_at = None

    prio = request.POST.get("priority")
    if prio in dict(WorkItem.PRIORITY_CHOICES):
        wi.priority = prio

    if "start_date" in request.POST:
        wi.start_date = _date_or_none(request.POST.get("start_date"))
    if "due_date" in request.POST:
        wi.due_date = _date_or_none(request.POST.get("due_date"))
        if wi.due_date and not wi.start_date:
            wi.start_date = wi.due_date
    if "due_time" in request.POST:
        raw_t = request.POST.get("due_time", "").strip()
        if raw_t:
            try:
                wi.due_time = datetime.strptime(raw_t, "%H:%M").time()
            except ValueError:
                pass
        else:
            wi.due_time = None

    if "rrule" in request.POST:
        rrule = request.POST.get("rrule", "")
        if rrule in dict(WorkItem.RRULE_CHOICES):
            wi.rrule = rrule

    if "estimated_cost" in request.POST:
        wi.estimated_cost = _decimal_or_none(request.POST.get("estimated_cost"))

    cat_id = request.POST.get("budget_category_id")
    if cat_id is not None:
        wi.budget_category = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else None

    parent_id = request.POST.get("parent_id")
    if parent_id is not None:
        if parent_id and str(wi.id) != str(parent_id):
            wi.parent = WorkItem.objects.filter(household=hh, id=parent_id).first()
        elif not parent_id:
            wi.parent = None

    scope = request.POST.get("scope")
    if scope in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        wi.scope = scope

    wi.sync_to_google_calendar = request.POST.get("sync_to_google_calendar") == "on"
    wi.save()

    if wi.sync_to_google_calendar and wi.due_date:
        push_work_item_to_google(wi)
    elif not wi.sync_to_google_calendar and wi.google_event_id:
        delete_work_item_from_google(wi)

    messages.success(request, f"Updated '{wi.title}'.")
    return redirect(request.POST.get("next") or reverse("tasks"))


@login_required
@require_POST
def task_status_view(request: HttpRequest, task_id: int) -> HttpResponse:
    hh = request.active_household
    wi = get_object_or_404(WorkItem, household=hh, id=task_id)
    new_status = request.POST.get("status", WorkItem.STATUS_TODO)
    valid_statuses = {c["id"] for c in hh.get_kanban_columns()} | {WorkItem.STATUS_DONE, WorkItem.STATUS_TODO}
    if new_status in valid_statuses:
        wi.status = new_status
        wi.completed_at = timezone.now() if new_status == WorkItem.STATUS_DONE else None
        wi.save(update_fields=["status", "completed_at"])
        push_work_item_to_google(wi)
    if request.headers.get("HX-Request"):
        return HttpResponse(status=204)
    return redirect(request.POST.get("next") or reverse("tasks") + "?view=kanban")


@login_required
@require_POST
def kanban_column_add_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    label = request.POST.get("label", "").strip()
    color = request.POST.get("color", "#38BDF8").strip() or "#38BDF8"
    next_url = request.POST.get("next") or (reverse("tasks") + "?view=kanban")
    if not label:
        messages.error(request, "Column name is required.")
        return redirect(next_url)

    cols = hh.get_kanban_columns()
    existing_ids = {c["id"] for c in cols}
    base_slug = slugify(label).replace("-", "_")[:32] or "column"
    cid = base_slug
    counter = 2
    while cid in existing_ids:
        cid = f"{base_slug[:28]}_{counter}"
        counter += 1

    new_col = {"id": cid, "label": label[:40], "color": color[:16]}
    done_idx = next((i for i, c in enumerate(cols) if c["id"] == WorkItem.STATUS_DONE), len(cols))
    cols.insert(done_idx, new_col)
    hh.kanban_columns_json = cols
    hh.save(update_fields=["kanban_columns_json"])
    messages.success(request, f"Added Kanban column '{label}'.")
    return redirect(next_url)


@login_required
@require_POST
def kanban_column_edit_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    col_id = request.POST.get("col_id", "").strip()
    move = request.POST.get("move", "").strip()
    next_url = request.POST.get("next") or (reverse("tasks") + "?view=kanban")
    cols = hh.get_kanban_columns()
    idx = next((i for i, c in enumerate(cols) if c["id"] == col_id), None)
    if idx is None:
        return redirect(next_url)

    label = request.POST.get("label", "").strip()
    if label:
        cols[idx]["label"] = label[:40]
    color = request.POST.get("color", "").strip()
    if color:
        cols[idx]["color"] = color[:16]

    if move == "left" and idx > 0:
        cols[idx - 1], cols[idx] = cols[idx], cols[idx - 1]
    elif move == "right" and idx < len(cols) - 1:
        cols[idx + 1], cols[idx] = cols[idx], cols[idx + 1]

    hh.kanban_columns_json = cols
    hh.save(update_fields=["kanban_columns_json"])
    messages.success(request, f"Updated column '{cols[idx if not move else (idx - 1 if move == 'left' and idx > 0 else min(len(cols) - 1, idx + 1))]['label']}'.")
    return redirect(next_url)


@login_required
@require_POST
def kanban_column_delete_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    col_id = request.POST.get("col_id", "").strip()
    next_url = request.POST.get("next") or (reverse("tasks") + "?view=kanban")
    if col_id == WorkItem.STATUS_DONE:
        messages.error(request, "Cannot remove the Done column.")
        return redirect(next_url)

    cols = hh.get_kanban_columns()
    if len(cols) <= 2:
        messages.error(request, "Keep at least two Kanban columns.")
        return redirect(next_url)

    new_cols = [c for c in cols if c["id"] != col_id]
    if len(new_cols) == len(cols):
        return redirect(next_url)

    fallback = next((c["id"] for c in new_cols if c["id"] != WorkItem.STATUS_DONE), new_cols[0]["id"])
    WorkItem.objects.filter(household=hh, status=col_id).update(status=fallback)
    hh.kanban_columns_json = new_cols
    hh.save(update_fields=["kanban_columns_json"])
    messages.info(request, "Removed Kanban column and moved its tasks.")
    return redirect(next_url)


@login_required
@require_POST
def task_delete_view(request: HttpRequest, task_id: int) -> HttpResponse:
    hh = request.active_household
    wi = get_object_or_404(WorkItem, household=hh, id=task_id)
    delete_work_item_from_google(wi)
    wi.delete()
    messages.info(request, "Task deleted.")
    return redirect("tasks")


@login_required
@require_POST
def task_attachment_upload_view(request: HttpRequest, task_id: int) -> HttpResponse:
    hh = request.active_household
    wi = get_object_or_404(WorkItem, household=hh, id=task_id)
    next_url = request.POST.get("next") or reverse("tasks")
    uploaded = request.FILES.get("attachment")
    if not uploaded:
        messages.error(request, "Please choose a file to attach.")
        return redirect(next_url)
    if uploaded.size > 15 * 1024 * 1024:
        messages.error(request, "File exceeds the 15 MB attachment limit.")
        return redirect(next_url)
    WorkItemAttachment.objects.create(
        work_item=wi,
        household=hh,
        uploaded_by=request.user,
        file=uploaded,
        original_name=(uploaded.name or "file")[:255],
        content_type=(getattr(uploaded, "content_type", "") or "")[:120],
        size_bytes=int(uploaded.size or 0),
    )
    messages.success(request, f"Attached '{uploaded.name}' to '{wi.title}'.")
    return redirect(next_url)


@login_required
def task_attachment_download_view(request: HttpRequest, att_id: int) -> FileResponse:
    hh = request.active_household
    att = get_object_or_404(WorkItemAttachment.objects.select_related("work_item"), id=att_id, household=hh)
    wi = att.work_item
    if wi.scope == SCOPE_PERSONAL and wi.owner_id != request.user.id:
        raise Http404("Attachment not found.")
    try:
        fh = att.file.open("rb")
    except FileNotFoundError:
        raise Http404("Attachment file missing from disk.")
    resp = FileResponse(fh, content_type=att.content_type or "application/octet-stream")
    resp["Content-Disposition"] = f'inline; filename="{att.original_name}"'
    return resp


@login_required
@require_POST
def task_attachment_delete_view(request: HttpRequest, att_id: int) -> HttpResponse:
    hh = request.active_household
    att = get_object_or_404(WorkItemAttachment.objects.select_related("work_item"), id=att_id, household=hh)
    next_url = request.POST.get("next") or reverse("tasks")
    if att.work_item.scope == SCOPE_PERSONAL and att.work_item.owner_id != request.user.id:
        raise Http404("Attachment not found.")
    if att.file:
        att.file.delete(save=False)
    att.delete()
    messages.info(request, "Removed attachment.")
    return redirect(next_url)


@login_required
def budget_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    ensure_household_debt_sync(hh)
    sub_tab = request.GET.get("tab", "overview")
    if sub_tab == "funds":
        sub_tab = "savings"
    if sub_tab not in ("overview", "bills", "categories", "ledger", "savings", "debt", "vehicles"):
        sub_tab = "overview"
    period = request.GET.get("period", "M").upper()
    scope = request.GET.get("scope", "all").lower()
    overview = compute_budget_overview(hh, period=period, scope=scope, user=request.user)
    open_tasks = list(
        apply_scope_filter(WorkItem.objects.filter(household=hh, completed_at__isnull=True), scope, request.user)
    )
    today = timezone.localdate()
    try:
        vyear = int(request.GET.get("vyear") or today.year)
    except (TypeError, ValueError):
        vyear = today.year
    try:
        vmonth = int(request.GET.get("vmonth") or today.month)
    except (TypeError, ValueError):
        vmonth = today.month
    vehicles_data = compute_vehicle_month_summary(hh, vyear, vmonth, scope=scope, user=request.user)

    return render(
        request,
        "core/budget.html",
        {
            "active_tab": "budget",
            "sub_tab": sub_tab,
            "scope": overview["scope"],
            "budget": overview,
            "open_tasks": open_tasks,
            "today_iso": today.isoformat(),
            "savings_type_choices": SavingsAccount.TYPE_CHOICES,
            "debt_type_choices": DebtAccount.TYPE_CHOICES,
            "vehicles_data": vehicles_data,
            "vehicle_component_presets": VEHICLE_COMPONENT_PRESETS,
            "vehicle_type_choices": Vehicle.TYPE_CHOICES,
            "vehicle_action_choices": VehicleMaintenanceEntry.ACTION_CHOICES,
            "vehicle_kind_choices": VehicleMaintenanceEntry.KIND_CHOICES,
            "gemini_configured": bool(hh.gemini_api_key or getattr(settings, "GEMINI_API_KEY", "")),
        },
    )


@login_required
@require_POST
def update_income_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    income = _decimal_or_none(request.POST.get("monthly_income"))
    if income is None:
        messages.error(request, "Please enter a valid non-negative monthly income.")
    else:
        default_role = HouseholdMembership.ROLE_ADMIN if request.user.is_superuser else HouseholdMembership.ROLE_MEMBER
        membership, _ = HouseholdMembership.objects.get_or_create(
            user=request.user,
            household=hh,
            defaults={"role": default_role},
        )
        membership.monthly_income = income
        membership.save(update_fields=["monthly_income"])

        total_hh_income = (
            HouseholdMembership.objects.filter(household=hh).aggregate(total=Sum("monthly_income"))["total"]
            or Decimal("0.00")
        ).quantize(Decimal("0.01"))
        hh.monthly_income = total_hh_income
        hh.save(update_fields=["monthly_income"])
        messages.success(
            request,
            f"Updated your personal monthly income to ${income} ({hh.name} household total: ${total_hh_income}/mo).",
        )
    period = request.POST.get("period", "M")
    scope = request.POST.get("scope", "all")
    return redirect(f"{reverse('budget')}?tab=overview&period={period}&scope={scope}")


@login_required
@require_POST
def bill_create_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    name = request.POST.get("name", "").strip()
    amount = _decimal_or_none(request.POST.get("amount"))
    if not name or amount is None or amount <= 0:
        messages.error(request, "Bill name and positive amount are required.")
        return redirect(reverse("budget") + "?tab=bills")
    bill_type = request.POST.get("bill_type", RecurringBill.BILL_FIXED)
    if bill_type not in (RecurringBill.BILL_FIXED, RecurringBill.BILL_FLEXIBLE):
        bill_type = RecurringBill.BILL_FIXED
    cat_id = request.POST.get("category_id")
    cat = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else None
    if not cat:
        cat = (
            BudgetCategory.objects.filter(household=hh)
            .filter(Q(name__icontains="bill") | Q(name__icontains="utilit"))
            .first()
        )
    due_day = None
    try:
        d = int(request.POST.get("due_day") or 0)
        if 1 <= d <= 31:
            due_day = d
    except ValueError:
        due_day = None
    scope = request.POST.get("scope", SCOPE_HOUSEHOLD)
    if scope not in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = SCOPE_HOUSEHOLD

    bill = RecurringBill.objects.create(
        household=hh,
        owner=request.user,
        scope=scope,
        category=cat,
        name=name[:150],
        bill_type=bill_type,
        amount=amount,
        due_day=due_day,
        notes=request.POST.get("notes", ""),
    )
    sync_bill_task(bill)
    messages.success(request, f"Added recurring bill '{name}' (${amount}/mo).")
    return redirect(reverse("budget") + "?tab=bills")


@login_required
@require_POST
def bill_edit_view(request: HttpRequest, bill_id: int) -> HttpResponse:
    hh = request.active_household
    bill = get_object_or_404(RecurringBill, household=hh, id=bill_id)
    name = request.POST.get("name", "").strip()
    if name:
        bill.name = name[:150]
    amt = _decimal_or_none(request.POST.get("amount"))
    if amt is not None and amt >= 0:
        bill.amount = amt
    btype = request.POST.get("bill_type")
    if btype in (RecurringBill.BILL_FIXED, RecurringBill.BILL_FLEXIBLE):
        bill.bill_type = btype
    cat_id = request.POST.get("category_id")
    if cat_id is not None:
        bill.category = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else None
    try:
        d = int(request.POST.get("due_day") or 0)
        bill.due_day = d if 1 <= d <= 31 else None
    except ValueError:
        pass
    scope = request.POST.get("scope")
    if scope in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        bill.scope = scope
    bill.notes = request.POST.get("notes", bill.notes)
    bill.save()
    if bill.debt_account_id:
        debt = bill.debt_account
        debt.name = bill.name[:120]
        debt.minimum_payment = bill.amount
        debt.due_day = bill.due_day
        debt.scope = bill.scope
        debt.category = bill.category
        debt.save(update_fields=["name", "minimum_payment", "due_day", "scope", "category", "updated_at"])
    sync_bill_task(bill)
    messages.success(request, f"Updated '{bill.name}' (${bill.amount}/mo).")
    return redirect(reverse("budget") + "?tab=bills")


@login_required
@require_POST
def bill_delete_view(request: HttpRequest, bill_id: int) -> HttpResponse:
    hh = request.active_household
    bill = get_object_or_404(RecurringBill, household=hh, id=bill_id)
    if bill.debt_account_id:
        debt = bill.debt_account
        debt.sync_to_bills = False
        debt.save(update_fields=["sync_to_bills", "updated_at"])
    for wi in bill.work_items.all():
        delete_work_item_from_google(wi)
    bill.delete()
    messages.info(request, "Recurring bill removed.")
    return redirect(reverse("budget") + "?tab=bills")


@login_required
@require_POST
def transaction_create_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    merchant = request.POST.get("merchant", "").strip()
    amount = _decimal_or_none(request.POST.get("amount"))
    if not merchant or amount is None or amount <= 0:
        messages.error(request, "Merchant and positive amount are required.")
        return redirect("budget")
    cat_id = request.POST.get("category_id")
    cat = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else None
    tx_date = _date_or_none(request.POST.get("date")) or timezone.localdate()
    scope = request.POST.get("scope", SCOPE_HOUSEHOLD)
    if scope not in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = SCOPE_HOUSEHOLD
    Transaction.objects.create(
        household=hh,
        owner=request.user,
        scope=scope,
        category=cat,
        date=tx_date,
        amount=amount,
        merchant=merchant[:200],
        source=Transaction.SOURCE_MANUAL,
        notes=request.POST.get("notes", ""),
        created_by=request.user,
    )
    messages.success(request, f"Logged ${amount} for {merchant}.")
    return redirect(request.POST.get("next") or "budget")


@login_required
@require_POST
def transaction_edit_view(request: HttpRequest, tx_id: int) -> HttpResponse:
    hh = request.active_household
    tx = get_object_or_404(Transaction, household=hh, id=tx_id)
    merchant = request.POST.get("merchant", "").strip()
    if merchant:
        tx.merchant = merchant[:200]
    amt = _decimal_or_none(request.POST.get("amount"))
    if amt is not None and amt > 0:
        tx.amount = amt
    tx_date = _date_or_none(request.POST.get("date"))
    if tx_date:
        tx.date = tx_date
    cat_id = request.POST.get("category_id")
    if cat_id is not None:
        tx.category = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else None
    scope = request.POST.get("scope")
    if scope in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        tx.scope = scope
    kind = request.POST.get("kind")
    if kind in (Transaction.KIND_EXPENSE, Transaction.KIND_INCOME):
        tx.kind = kind
    tx.notes = request.POST.get("notes", tx.notes)
    tx.save()
    messages.success(request, f"Updated '{tx.merchant}'.")
    return redirect(reverse("budget") + "?tab=ledger")


@login_required
@require_POST
def deposit_create_view(request: HttpRequest) -> HttpResponse:
    """Record an outside deposit or move funds from Savings / Sinking Fund into Spending Cash."""
    hh = request.active_household
    next_url = request.POST.get("next") or (reverse("budget") + "?tab=overview")
    transfer_source = request.POST.get("transfer_source", "outside")
    amount = _decimal_or_none(request.POST.get("amount"))
    if amount is None or amount <= 0:
        messages.error(request, "Please enter a positive deposit amount.")
        return redirect(next_url)
    amount = amount.quantize(Decimal("0.01"))
    tx_date = _date_or_none(request.POST.get("date")) or timezone.localdate()
    scope = request.POST.get("scope", SCOPE_HOUSEHOLD)
    if scope not in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = SCOPE_HOUSEHOLD
    merchant = request.POST.get("merchant", "").strip()
    notes = request.POST.get("notes", "")

    if transfer_source == "savings_account":
        acc = get_object_or_404(SavingsAccount, household=hh, id=request.POST.get("savings_account_id"))
        if amount > acc.balance:
            messages.error(request, f"Only ${acc.balance} available in '{acc.name}'.")
            return redirect(next_url)
        acc.balance = (acc.balance - amount).quantize(Decimal("0.01"))
        acc.save(update_fields=["balance", "updated_at"])
        label = merchant or f"Transfer from {acc.name}"
        Transaction.objects.create(
            household=hh,
            owner=request.user,
            scope=scope,
            kind=Transaction.KIND_INCOME,
            savings_account=acc,
            date=tx_date,
            amount=amount,
            merchant=label[:200],
            source=Transaction.SOURCE_SAVINGS_TRANSFER,
            notes=notes,
            created_by=request.user,
        )
        messages.success(request, f"Moved ${amount} from '{acc.name}' into Spending Cash.")
        return redirect(next_url)

    if transfer_source == "sinking_fund":
        sf = get_object_or_404(SinkingFund, household=hh, id=request.POST.get("sinking_fund_id"))
        if amount > sf.current_balance:
            messages.error(request, f"Only ${sf.current_balance} available in '{sf.name}'.")
            return redirect(next_url)
        sf.current_balance = (sf.current_balance - amount).quantize(Decimal("0.01"))
        sf.save(update_fields=["current_balance"])
        label = merchant or f"Transfer from {sf.name}"
        Transaction.objects.create(
            household=hh,
            owner=request.user,
            scope=scope,
            kind=Transaction.KIND_INCOME,
            sinking_fund=sf,
            date=tx_date,
            amount=amount,
            merchant=label[:200],
            source=Transaction.SOURCE_SAVINGS_TRANSFER,
            notes=notes,
            created_by=request.user,
        )
        messages.success(request, f"Moved ${amount} from '{sf.name}' into Spending Cash.")
        return redirect(next_url)

    label = merchant or "Outside Deposit"
    Transaction.objects.create(
        household=hh,
        owner=request.user,
        scope=scope,
        kind=Transaction.KIND_INCOME,
        date=tx_date,
        amount=amount,
        merchant=label[:200],
        source=Transaction.SOURCE_DEPOSIT,
        notes=notes,
        created_by=request.user,
    )
    messages.success(request, f"Added ${amount} deposit ({label}) to Spending Cash.")
    return redirect(next_url)


@login_required
@require_POST
def receipt_scan_view(request: HttpRequest) -> JsonResponse:
    hh = request.active_household
    uploaded = request.FILES.get("receipt")
    if not uploaded:
        return JsonResponse({"ok": False, "error": "Please select a receipt photo."}, status=400)
    cats = list(BudgetCategory.objects.filter(household=hh).values_list("name", flat=True))
    res = scan_receipt_image(
        uploaded.read(),
        uploaded.content_type or "image/jpeg",
        cats,
        api_key=hh.gemini_api_key,
    )
    return JsonResponse(res)


@login_required
@require_POST
def transaction_delete_view(request: HttpRequest, tx_id: int) -> HttpResponse:
    hh = request.active_household
    tx = get_object_or_404(Transaction, household=hh, id=tx_id)
    tx.delete()
    messages.info(request, "Transaction deleted.")
    return redirect(reverse("budget") + "?tab=ledger")


@login_required
@require_POST
def category_create_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    name = request.POST.get("name", "").strip()
    cap = _decimal_or_none(request.POST.get("monthly_cap")) or Decimal("250.00")
    annual = _decimal_or_none(request.POST.get("annual_cap"))
    color = request.POST.get("color", "#F59E0B")
    mealie_linked = request.POST.get("mealie_linked") == "on"
    if name:
        BudgetCategory.objects.update_or_create(
            household=hh,
            name=name[:100],
            defaults={"monthly_cap": cap, "annual_cap": annual, "color": color, "mealie_linked": mealie_linked},
        )
        messages.success(request, f"Saved category '{name}'.")
    return redirect(request.POST.get("next") or (reverse("budget") + "?tab=categories"))


@login_required
@require_POST
def category_edit_view(request: HttpRequest, cat_id: int) -> HttpResponse:
    hh = request.active_household
    cat = get_object_or_404(BudgetCategory, household=hh, id=cat_id)
    name = request.POST.get("name", "").strip()
    if name:
        cat.name = name[:100]
    cap = _decimal_or_none(request.POST.get("monthly_cap"))
    if cap is not None:
        cat.monthly_cap = cap
    cat.annual_cap = _decimal_or_none(request.POST.get("annual_cap"))
    color = request.POST.get("color", "").strip()
    if color:
        cat.color = color[:16]
    cat.mealie_linked = request.POST.get("mealie_linked") == "on"
    cat.save()
    messages.success(request, f"Updated '{cat.name}'.")
    return redirect(reverse("budget") + "?tab=categories")


@login_required
@require_POST
def category_delete_view(request: HttpRequest, cat_id: int) -> HttpResponse:
    hh = request.active_household
    cat = get_object_or_404(BudgetCategory, household=hh, id=cat_id)
    cat.delete()
    messages.info(request, "Category deleted.")
    return redirect(reverse("budget") + "?tab=categories")


@login_required
@require_POST
def sinking_fund_create_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    name = request.POST.get("name", "").strip()
    target = _decimal_or_none(request.POST.get("target_amount"))
    monthly = _decimal_or_none(request.POST.get("monthly_contribution")) or Decimal("50.00")
    target_d = _date_or_none(request.POST.get("target_date"))
    scope = request.POST.get("scope", SCOPE_HOUSEHOLD)
    if scope not in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = SCOPE_HOUSEHOLD
    if name and target and target > 0:
        SinkingFund.objects.create(
            household=hh,
            owner=request.user,
            scope=scope,
            name=name[:120],
            target_amount=target,
            monthly_contribution=monthly,
            target_date=target_d,
        )
        messages.success(request, f"Created sinking fund '{name}'.")
    return redirect(reverse("budget") + "?tab=savings")


@login_required
@require_POST
def sinking_fund_edit_view(request: HttpRequest, fund_id: int) -> HttpResponse:
    hh = request.active_household
    sf = get_object_or_404(SinkingFund, household=hh, id=fund_id)
    name = request.POST.get("name", "").strip()
    if name:
        sf.name = name[:120]
    target = _decimal_or_none(request.POST.get("target_amount"))
    if target and target > 0:
        sf.target_amount = target
    monthly = _decimal_or_none(request.POST.get("monthly_contribution"))
    if monthly is not None:
        sf.monthly_contribution = monthly
    cur = _decimal_or_none(request.POST.get("current_balance"))
    if cur is not None:
        sf.current_balance = cur
    target_d = _date_or_none(request.POST.get("target_date"))
    if target_d is not None:
        sf.target_date = target_d
    sf.save()
    messages.success(request, f"Updated '{sf.name}'.")
    return redirect(reverse("budget") + "?tab=savings")


@login_required
@require_POST
def sinking_fund_contribute_view(request: HttpRequest, fund_id: int) -> HttpResponse:
    hh = request.active_household
    sf = get_object_or_404(SinkingFund, household=hh, id=fund_id)
    raw = (request.POST.get("amount") or "").strip()
    try:
        amt = Decimal(raw) if raw else sf.monthly_contribution
    except (InvalidOperation, ValueError):
        amt = sf.monthly_contribution
    sf.current_balance = max(Decimal("0.00"), sf.current_balance + amt)
    sf.save(update_fields=["current_balance"])
    verb = "Added" if amt >= 0 else "Withdrew"
    messages.success(request, f"{verb} ${abs(amt)} {'to' if amt >= 0 else 'from'} '{sf.name}'.")
    return redirect(reverse("budget") + "?tab=savings")


@login_required
@require_POST
def sinking_fund_delete_view(request: HttpRequest, fund_id: int) -> HttpResponse:
    hh = request.active_household
    sf = get_object_or_404(SinkingFund, household=hh, id=fund_id)
    sf.delete()
    messages.info(request, "Sinking fund deleted.")
    return redirect(reverse("budget") + "?tab=savings")


@login_required
@require_POST
def savings_create_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    name = request.POST.get("name", "").strip()
    account_type = request.POST.get("account_type", SavingsAccount.TYPE_GENERAL)
    valid_types = {c[0] for c in SavingsAccount.TYPE_CHOICES}
    if account_type not in valid_types:
        account_type = SavingsAccount.TYPE_GENERAL
    balance = _decimal_or_none(request.POST.get("balance")) or Decimal("0.00")
    apy = _decimal_or_none(request.POST.get("apy"))
    monthly = _decimal_or_none(request.POST.get("monthly_contribution")) or Decimal("0.00")
    scope = request.POST.get("scope", SCOPE_HOUSEHOLD)
    if scope not in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = SCOPE_HOUSEHOLD
    if name:
        SavingsAccount.objects.create(
            household=hh,
            owner=request.user,
            scope=scope,
            name=name[:120],
            account_type=account_type,
            balance=balance,
            apy=apy,
            monthly_contribution=monthly,
            institution=request.POST.get("institution", "").strip()[:120],
            notes=request.POST.get("notes", ""),
        )
        messages.success(request, f"Added savings account '{name}'.")
    return redirect(reverse("budget") + "?tab=savings")


@login_required
@require_POST
def savings_edit_view(request: HttpRequest, account_id: int) -> HttpResponse:
    hh = request.active_household
    acc = get_object_or_404(SavingsAccount, household=hh, id=account_id)
    name = request.POST.get("name", "").strip()
    if name:
        acc.name = name[:120]
    account_type = request.POST.get("account_type")
    if account_type in {c[0] for c in SavingsAccount.TYPE_CHOICES}:
        acc.account_type = account_type
    bal = _decimal_or_none(request.POST.get("balance"))
    if bal is not None:
        acc.balance = bal
    acc.apy = _decimal_or_none(request.POST.get("apy"))
    monthly = _decimal_or_none(request.POST.get("monthly_contribution"))
    if monthly is not None:
        acc.monthly_contribution = monthly
    scope = request.POST.get("scope")
    if scope in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        acc.scope = scope
    acc.institution = request.POST.get("institution", acc.institution).strip()[:120]
    acc.notes = request.POST.get("notes", acc.notes)
    acc.save()
    messages.success(request, f"Updated '{acc.name}'.")
    return redirect(reverse("budget") + "?tab=savings")


@login_required
@require_POST
def savings_adjust_view(request: HttpRequest, account_id: int) -> HttpResponse:
    hh = request.active_household
    acc = get_object_or_404(SavingsAccount, household=hh, id=account_id)
    raw = (request.POST.get("amount") or "").strip()
    try:
        amt = Decimal(raw) if raw else acc.monthly_contribution
    except (InvalidOperation, ValueError):
        amt = acc.monthly_contribution
    move_with_cash = request.POST.get("move_with_cash") in ("1", "on", "true", "True")
    if move_with_cash and amt < 0 and abs(amt) > acc.balance:
        messages.error(request, f"Only ${acc.balance} available in '{acc.name}'.")
        return redirect(reverse("budget") + "?tab=savings")
    acc.balance = max(Decimal("0.00"), acc.balance + amt)
    acc.save(update_fields=["balance", "updated_at"])
    if move_with_cash and amt != 0:
        Transaction.objects.create(
            household=hh,
            owner=request.user,
            scope=acc.scope,
            kind=Transaction.KIND_EXPENSE if amt > 0 else Transaction.KIND_INCOME,
            savings_account=acc,
            date=timezone.localdate(),
            amount=abs(amt).quantize(Decimal("0.01")),
            merchant=(f"Transfer to {acc.name}" if amt > 0 else f"Transfer from {acc.name}")[:200],
            source=Transaction.SOURCE_SAVINGS_TRANSFER,
            created_by=request.user,
        )
    verb = "Added" if amt >= 0 else "Withdrew"
    messages.success(request, f"{verb} ${abs(amt)} {'to' if amt >= 0 else 'from'} '{acc.name}'.")
    return redirect(reverse("budget") + "?tab=savings")


@login_required
@require_POST
def savings_delete_view(request: HttpRequest, account_id: int) -> HttpResponse:
    hh = request.active_household
    acc = get_object_or_404(SavingsAccount, household=hh, id=account_id)
    acc.delete()
    messages.info(request, "Savings account deleted.")
    return redirect(reverse("budget") + "?tab=savings")


@login_required
@require_POST
def debt_create_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    name = request.POST.get("name", "").strip()
    debt_type = request.POST.get("debt_type", DebtAccount.TYPE_CREDIT_CARD)
    if debt_type not in {c[0] for c in DebtAccount.TYPE_CHOICES}:
        debt_type = DebtAccount.TYPE_CREDIT_CARD
    cur = _decimal_or_none(request.POST.get("current_balance")) or Decimal("0.00")
    orig = _decimal_or_none(request.POST.get("original_balance"))
    apr = _decimal_or_none(request.POST.get("apr"))
    min_pay = _decimal_or_none(request.POST.get("minimum_payment")) or Decimal("0.00")
    due_day = None
    try:
        d = int(request.POST.get("due_day") or 0)
        if 1 <= d <= 31:
            due_day = d
    except ValueError:
        pass
    scope = request.POST.get("scope", SCOPE_HOUSEHOLD)
    if scope not in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = SCOPE_HOUSEHOLD
    cat_id = request.POST.get("category_id")
    cat = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else None
    if not cat:
        cat = (
            BudgetCategory.objects.filter(household=hh)
            .filter(Q(name__icontains="bill") | Q(name__icontains="utilit"))
            .first()
        )
    if request.POST.get("sync_to_bills_present") == "1":
        sync_to_bills = request.POST.get("sync_to_bills") in ("1", "on", "true", "True")
    else:
        sync_to_bills = request.POST.get("sync_to_bills") != "0"

    if name:
        debt = DebtAccount.objects.create(
            household=hh,
            owner=request.user,
            scope=scope,
            category=cat,
            name=name[:120],
            debt_type=debt_type,
            current_balance=cur,
            original_balance=orig,
            apr=apr,
            minimum_payment=min_pay,
            due_day=due_day,
            sync_to_bills=sync_to_bills,
            notes=request.POST.get("notes", ""),
        )
        sync_debt_bill_and_task(debt)
        messages.success(request, f"Added debt '{name}'.")
    return redirect(reverse("budget") + "?tab=debt")


@login_required
@require_POST
def debt_edit_view(request: HttpRequest, debt_id: int) -> HttpResponse:
    hh = request.active_household
    debt = get_object_or_404(DebtAccount, household=hh, id=debt_id)
    name = request.POST.get("name", "").strip()
    if name:
        debt.name = name[:120]
    debt_type = request.POST.get("debt_type")
    if debt_type in {c[0] for c in DebtAccount.TYPE_CHOICES}:
        debt.debt_type = debt_type
    cur = _decimal_or_none(request.POST.get("current_balance"))
    if cur is not None:
        debt.current_balance = cur
    debt.original_balance = _decimal_or_none(request.POST.get("original_balance"))
    debt.apr = _decimal_or_none(request.POST.get("apr"))
    min_pay = _decimal_or_none(request.POST.get("minimum_payment"))
    if min_pay is not None:
        debt.minimum_payment = min_pay
    if "due_day" in request.POST:
        try:
            d = int(request.POST.get("due_day") or 0)
            debt.due_day = d if 1 <= d <= 31 else None
        except ValueError:
            debt.due_day = None
    scope = request.POST.get("scope")
    if scope in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        debt.scope = scope
    cat_id = request.POST.get("category_id")
    if cat_id is not None:
        debt.category = BudgetCategory.objects.filter(household=hh, id=cat_id).first() if cat_id else None
    if request.POST.get("sync_to_bills_present") == "1":
        debt.sync_to_bills = request.POST.get("sync_to_bills") in ("1", "on", "true", "True")
    elif "sync_to_bills" in request.POST:
        debt.sync_to_bills = request.POST.get("sync_to_bills") not in ("0", "false", "False")
    debt.notes = request.POST.get("notes", debt.notes)
    debt.save()
    sync_debt_bill_and_task(debt)
    messages.success(request, f"Updated '{debt.name}'.")
    return redirect(reverse("budget") + "?tab=debt")


@login_required
@require_POST
def debt_payment_view(request: HttpRequest, debt_id: int) -> HttpResponse:
    hh = request.active_household
    debt = get_object_or_404(DebtAccount, household=hh, id=debt_id)
    raw = (request.POST.get("amount") or "").strip()
    try:
        amt = Decimal(raw) if raw else debt.minimum_payment
    except (InvalidOperation, ValueError):
        amt = debt.minimum_payment
    debt.current_balance = max(Decimal("0.00"), debt.current_balance - amt)
    debt.save(update_fields=["current_balance", "updated_at"])
    sync_debt_bill_and_task(debt)
    verb = "Paid" if amt >= 0 else "Added"
    messages.success(request, f"{verb} ${abs(amt)} {'toward' if amt >= 0 else 'to'} '{debt.name}'.")
    return redirect(reverse("budget") + "?tab=debt")


@login_required
@require_POST
def debt_delete_view(request: HttpRequest, debt_id: int) -> HttpResponse:
    hh = request.active_household
    debt = get_object_or_404(DebtAccount, household=hh, id=debt_id)
    bill = RecurringBill.objects.filter(debt_account=debt).first()
    if bill:
        for wi in bill.work_items.all():
            delete_work_item_from_google(wi)
    debt.delete()
    messages.info(request, "Debt account deleted.")
    return redirect(reverse("budget") + "?tab=debt")


# ---------------------------------------------------------------------------
# Vehicles: Monthly Mileage/Fuel Logs + Parts/General/Incident Maintenance
# ---------------------------------------------------------------------------
@login_required
@require_POST
def vehicle_create_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    name = request.POST.get("name", "").strip()
    if not name:
        messages.error(request, "Vehicle name is required.")
        return redirect(reverse("budget") + "?tab=vehicles")
    vtype = request.POST.get("vehicle_type", Vehicle.TYPE_CAR)
    if vtype not in {c[0] for c in Vehicle.TYPE_CHOICES}:
        vtype = Vehicle.TYPE_CAR
    scope = request.POST.get("scope", SCOPE_HOUSEHOLD)
    if scope not in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = SCOPE_HOUSEHOLD
    yr = None
    try:
        y = int(request.POST.get("year") or 0)
        if 1900 <= y <= 2100:
            yr = y
    except ValueError:
        pass
    try:
        miles = max(0, int(request.POST.get("current_mileage") or 0))
    except ValueError:
        miles = 0

    Vehicle.objects.create(
        household=hh,
        owner=request.user,
        scope=scope,
        name=name[:120],
        year=yr,
        make=request.POST.get("make", "").strip()[:60],
        model_name=request.POST.get("model_name", "").strip()[:60],
        vehicle_type=vtype,
        current_mileage=miles,
        notes=request.POST.get("notes", ""),
    )
    messages.success(request, f"Added vehicle '{name}'.")
    return redirect(request.POST.get("next") or (reverse("budget") + "?tab=vehicles"))


@login_required
@require_POST
def vehicle_edit_view(request: HttpRequest, vehicle_id: int) -> HttpResponse:
    hh = request.active_household
    v = get_object_or_404(Vehicle, household=hh, id=vehicle_id)
    name = request.POST.get("name", "").strip()
    if name:
        v.name = name[:120]
    vtype = request.POST.get("vehicle_type")
    if vtype in {c[0] for c in Vehicle.TYPE_CHOICES}:
        v.vehicle_type = vtype
    scope = request.POST.get("scope")
    if scope in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        v.scope = scope
    try:
        y = int(request.POST.get("year") or 0)
        v.year = y if 1900 <= y <= 2100 else None
    except ValueError:
        pass
    if "make" in request.POST:
        v.make = request.POST.get("make", "").strip()[:60]
    if "model_name" in request.POST:
        v.model_name = request.POST.get("model_name", "").strip()[:60]
    try:
        if request.POST.get("current_mileage") not in (None, ""):
            v.current_mileage = max(0, int(request.POST.get("current_mileage")))
    except ValueError:
        pass
    if "notes" in request.POST:
        v.notes = request.POST.get("notes", "")
    v.save()
    messages.success(request, f"Updated '{v.name}'.")
    return redirect(request.POST.get("next") or (reverse("budget") + "?tab=vehicles"))


@login_required
@require_POST
def vehicle_delete_view(request: HttpRequest, vehicle_id: int) -> HttpResponse:
    hh = request.active_household
    v = get_object_or_404(Vehicle, household=hh, id=vehicle_id)
    for lg in v.monthly_logs.select_related("fuel_transaction"):
        if lg.fuel_transaction_id:
            lg.fuel_transaction.delete()
    for e in v.maintenance_entries.select_related("transaction", "work_item"):
        if e.transaction_id:
            e.transaction.delete()
        if e.work_item_id:
            delete_work_item_from_google(e.work_item)
            e.work_item.delete()
    v.delete()
    messages.info(request, "Vehicle and its synced records removed.")
    return redirect(request.POST.get("next") or (reverse("budget") + "?tab=vehicles"))


@login_required
@require_POST
def vehicle_monthly_log_save_view(request: HttpRequest, vehicle_id: int) -> HttpResponse:
    hh = request.active_household
    v = get_object_or_404(Vehicle, household=hh, id=vehicle_id)
    today = timezone.localdate()
    try:
        year = int(request.POST.get("year") or today.year)
        month = max(1, min(12, int(request.POST.get("month") or today.month)))
    except ValueError:
        year, month = today.year, today.month
    next_url = request.POST.get("next") or f"{reverse('budget')}?tab=vehicles&vyear={year}&vmonth={month}"

    mileage = None
    raw_m = (request.POST.get("mileage") or "").strip()
    if raw_m:
        try:
            mileage = max(0, int(raw_m))
        except ValueError:
            pass
    fuel_cost = _decimal_or_none(request.POST.get("fuel_cost")) or Decimal("0.00")
    annotations = request.POST.get("annotations", "")

    lg, _ = VehicleMonthlyLog.objects.update_or_create(
        vehicle=v,
        year=year,
        month=month,
        defaults={
            "mileage": mileage,
            "fuel_cost": fuel_cost,
            "annotations": annotations,
        },
    )
    sync_vehicle_monthly_fuel(lg, actor=request.user)
    messages.success(request, f"Saved {v.name} log for {year}-{month:02d}.")
    return redirect(next_url)


@login_required
@require_POST
def vehicle_entry_create_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    v = get_object_or_404(Vehicle, household=hh, id=request.POST.get("vehicle_id"))
    component = request.POST.get("component", "").strip()
    next_url = request.POST.get("next") or (reverse("budget") + "?tab=vehicles")
    if not component:
        messages.error(request, "Component or service description is required.")
        return redirect(next_url)
    kind = request.POST.get("kind", VehicleMaintenanceEntry.KIND_GENERAL)
    if kind not in {c[0] for c in VehicleMaintenanceEntry.KIND_CHOICES}:
        kind = VehicleMaintenanceEntry.KIND_GENERAL
    action = request.POST.get("action", VehicleMaintenanceEntry.ACTION_REPLACE)
    if action not in {c[0] for c in VehicleMaintenanceEntry.ACTION_CHOICES}:
        action = VehicleMaintenanceEntry.ACTION_REPLACE
    entry_date = _date_or_none(request.POST.get("date")) or timezone.localdate()
    cost = _decimal_or_none(request.POST.get("cost")) or Decimal("0.00")
    mileage = None
    try:
        raw_m = (request.POST.get("mileage_at_service") or "").strip()
        if raw_m:
            mileage = max(0, int(raw_m))
    except ValueError:
        pass
    is_scheduled = request.POST.get("is_scheduled") in ("1", "on", "true", "True")
    if "is_completed" in request.POST:
        is_completed = request.POST.get("is_completed") in ("1", "on", "true", "True")
    else:
        is_completed = not is_scheduled
    rrule = request.POST.get("rrule", "")
    if rrule not in dict(WorkItem.RRULE_CHOICES):
        rrule = ""
    scope = request.POST.get("scope", v.scope)
    if scope not in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = v.scope

    entry = VehicleMaintenanceEntry.objects.create(
        vehicle=v,
        household=hh,
        owner=request.user,
        scope=scope,
        kind=kind,
        component=component[:100],
        action=action,
        date=entry_date,
        mileage_at_service=mileage,
        cost=cost,
        description=request.POST.get("description", ""),
        is_scheduled=is_scheduled,
        is_completed=is_completed,
        rrule=rrule if is_scheduled else "",
    )
    sync_vehicle_maintenance_entry(entry, actor=request.user)
    messages.success(request, f"{'Scheduled' if is_scheduled and not is_completed else 'Logged'} '{component}' for {v.name}.")
    return redirect(next_url)


@login_required
@require_POST
def vehicle_entry_edit_view(request: HttpRequest, entry_id: int) -> HttpResponse:
    hh = request.active_household
    entry = get_object_or_404(VehicleMaintenanceEntry, household=hh, id=entry_id)
    next_url = request.POST.get("next") or (reverse("budget") + "?tab=vehicles")
    comp = request.POST.get("component", "").strip()
    if comp:
        entry.component = comp[:100]
    kind = request.POST.get("kind")
    if kind in {c[0] for c in VehicleMaintenanceEntry.KIND_CHOICES}:
        entry.kind = kind
    action = request.POST.get("action")
    if action in {c[0] for c in VehicleMaintenanceEntry.ACTION_CHOICES}:
        entry.action = action
    d = _date_or_none(request.POST.get("date"))
    if d:
        entry.date = d
    c = _decimal_or_none(request.POST.get("cost"))
    if c is not None:
        entry.cost = c
    if "mileage_at_service" in request.POST:
        raw_m = (request.POST.get("mileage_at_service") or "").strip()
        try:
            entry.mileage_at_service = max(0, int(raw_m)) if raw_m else None
        except ValueError:
            pass
    if "description" in request.POST:
        entry.description = request.POST.get("description", "")
    if "is_scheduled" in request.POST or request.POST.get("is_scheduled_present") == "1":
        entry.is_scheduled = request.POST.get("is_scheduled") in ("1", "on", "true", "True")
    if "is_completed" in request.POST or request.POST.get("is_completed_present") == "1":
        entry.is_completed = request.POST.get("is_completed") in ("1", "on", "true", "True")
    rrule = request.POST.get("rrule")
    if rrule is not None and rrule in dict(WorkItem.RRULE_CHOICES):
        entry.rrule = rrule if entry.is_scheduled else ""
    scope = request.POST.get("scope")
    if scope in (SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        entry.scope = scope
    entry.save()
    sync_vehicle_maintenance_entry(entry, actor=request.user)
    messages.success(request, f"Updated '{entry.component}'.")
    return redirect(next_url)


@login_required
@require_POST
def vehicle_entry_complete_view(request: HttpRequest, entry_id: int) -> HttpResponse:
    hh = request.active_household
    entry = get_object_or_404(VehicleMaintenanceEntry, household=hh, id=entry_id)
    next_url = request.POST.get("next") or (reverse("budget") + "?tab=vehicles")
    actual_cost = _decimal_or_none(request.POST.get("cost"))
    if entry.work_item_id and not entry.is_completed:
        complete_work_item(
            entry.work_item,
            actual_cost=actual_cost if actual_cost is not None else entry.cost,
            actor=request.user,
        )
    else:
        entry.is_completed = True
        entry.date = timezone.localdate()
        if actual_cost is not None:
            entry.cost = actual_cost
        entry.save(update_fields=["is_completed", "date", "cost", "updated_at"])
        sync_vehicle_maintenance_entry(entry, actor=request.user)
        if entry.rrule:
            next_due = compute_next_due_date(entry.date, entry.rrule)
            nxt = VehicleMaintenanceEntry.objects.create(
                vehicle=entry.vehicle,
                household=hh,
                owner=entry.owner,
                scope=entry.scope,
                kind=entry.kind,
                component=entry.component,
                action=entry.action,
                date=next_due,
                cost=entry.cost,
                description=entry.description,
                is_scheduled=True,
                is_completed=False,
                rrule=entry.rrule,
            )
            sync_vehicle_maintenance_entry(nxt, actor=request.user)
    messages.success(request, f"Completed '{entry.component}' for {entry.vehicle.name}.")
    return redirect(next_url)


@login_required
@require_POST
def vehicle_entry_delete_view(request: HttpRequest, entry_id: int) -> HttpResponse:
    hh = request.active_household
    entry = get_object_or_404(VehicleMaintenanceEntry, household=hh, id=entry_id)
    next_url = request.POST.get("next") or (reverse("budget") + "?tab=vehicles")
    if entry.transaction_id:
        entry.transaction.delete()
    if entry.work_item_id:
        delete_work_item_from_google(entry.work_item)
        entry.work_item.delete()
    entry.delete()
    messages.info(request, "Maintenance entry deleted.")
    return redirect(next_url)


@login_required
def meals_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    meals = get_today_and_week_meals(hh)
    shopping = get_shopping_lists(hh)
    recent_recipes = get_recent_recipes(hh, limit=6)
    random_pick = request.session.pop("mealie_random_pick", None)
    return render(
        request,
        "core/meals.html",
        {
            "active_tab": "meals",
            "meals": meals,
            "shopping": shopping,
            "recent_recipes": recent_recipes,
            "random_pick": random_pick,
            "mealie_url": settings.MEALIE_BASE_URL,
        },
    )


@login_required
@require_POST
def meals_random_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    tag = request.POST.get("tag", "").strip() or None
    pick = get_random_recipe(hh, tag=tag)
    if pick:
        request.session["mealie_random_pick"] = pick
        messages.success(request, f"Random Mealie pick: {pick['name']}")
    else:
        messages.warning(request, "Could not fetch a random recipe from Mealie (check MEALIE_API_KEY).")
    return redirect(request.POST.get("next") or "meals")


@login_required
@require_POST
def meals_toggle_item_view(request: HttpRequest, item_id: str) -> HttpResponse:
    hh = request.active_household
    checked = request.POST.get("checked") == "1"
    toggle_shopping_item(hh, item_id, checked)
    return redirect("meals")


@login_required
@require_POST
def meals_finish_trip_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    store = request.POST.get("store", "").strip() or "Grocery Store"
    total = _decimal_or_none(request.POST.get("total_amount"))
    if total and total > 0:
        groceries = BudgetCategory.objects.filter(household=hh, mealie_linked=True).first()
        if not groceries:
            groceries = BudgetCategory.objects.filter(household=hh, name__icontains="grocer").first()
        Transaction.objects.create(
            household=hh,
            category=groceries,
            date=timezone.localdate(),
            amount=total,
            merchant=f"{store} (Mealie Grocery Trip)",
            source=Transaction.SOURCE_MEALIE,
            created_by=request.user,
        )
        messages.success(request, f"Logged ${total} grocery trip at {store} to Budget.")
    return redirect(request.POST.get("next") or "meals")


# ---------------------------------------------------------------------------
# Traffic Cameras (CrabShack & Optional Households)
# ---------------------------------------------------------------------------
@login_required
def traffic_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    cams = hh.traffic_cameras_json or list(WENTZVILLE_FORISTELL_CAMERAS)
    return render(
        request,
        "core/traffic.html",
        {
            "active_tab": "home",
            "traffic_cameras": cams,
            "corridor": "I-70 Wentzville ↔ Foristell (MoDOT)",
        },
    )


@login_required
@require_POST
def traffic_toggle_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    hh.enable_traffic_cameras = not hh.enable_traffic_cameras
    if hh.enable_traffic_cameras and not hh.traffic_cameras_json:
        hh.traffic_cameras_json = list(WENTZVILLE_FORISTELL_CAMERAS)
    hh.save(update_fields=["enable_traffic_cameras", "traffic_cameras_json"])
    prefs = ensure_user_dashboard_prefs(request.user, hh)
    for w in prefs.widgets_json:
        if w.get("id") == "traffic":
            w["enabled"] = hh.enable_traffic_cameras
    prefs.save(update_fields=["widgets_json"])
    return redirect("settings")


@login_required
@require_POST
def traffic_refresh_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    cams = refresh_modot_corridor_cameras(hh)
    messages.success(request, f"Refreshed {len(cams)} live MoDOT cameras (Wentzville ↔ Foristell).")
    return redirect(request.POST.get("next") or "traffic")


@login_required
@require_POST
def traffic_add_camera_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    name = request.POST.get("name", "").strip()
    stream_url = request.POST.get("stream_url", "").strip()
    if name and stream_url:
        cams = list(hh.traffic_cameras_json or [])
        cams.append(
            {
                "id": f"custom-{secrets.token_hex(4)}",
                "name": name[:120],
                "stream_url": stream_url,
                "mile_marker": 999.0,
            }
        )
        hh.enable_traffic_cameras = True
        hh.traffic_cameras_json = cams
        hh.save(update_fields=["enable_traffic_cameras", "traffic_cameras_json"])
        messages.success(request, f"Added camera '{name}'.")
    return redirect("traffic")


@login_required
@require_POST
def traffic_remove_camera_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    cam_id = request.POST.get("cam_id", "").strip()
    cams = [c for c in (hh.traffic_cameras_json or []) if c.get("id") != cam_id]
    hh.traffic_cameras_json = cams
    hh.save(update_fields=["traffic_cameras_json"])
    messages.info(request, "Removed camera.")
    return redirect("traffic")


# ---------------------------------------------------------------------------
# Google Calendar Two-Way OAuth & Sync
# ---------------------------------------------------------------------------
@login_required
def google_calendar_connect(request: HttpRequest) -> HttpResponse:
    if not (settings.GOOGLE_CALENDAR_CLIENT_ID and settings.GOOGLE_CALENDAR_CLIENT_SECRET):
        messages.error(request, "GOOGLE_CALENDAR_CLIENT_ID/SECRET are not set in environment.")
        return redirect("settings")
    state = secrets.token_urlsafe(20)
    request.session["gcal_state"] = state
    redirect_uri = f"{settings.BASE_URL}{reverse('google_calendar_callback')}"
    return redirect(build_google_calendar_auth_url(redirect_uri, state))


@login_required
def google_calendar_callback(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    state = request.GET.get("state")
    code = request.GET.get("code")
    expected = request.session.pop("gcal_state", None)
    if not code or (expected and state != expected):
        messages.error(request, "Google Calendar authorization canceled or invalid state.")
        return redirect("settings")

    redirect_uri = f"{settings.BASE_URL}{reverse('google_calendar_callback')}"
    try:
        tokens = exchange_google_calendar_code(code, redirect_uri)
        expires_in = int(tokens.get("expires_in") or 3600)
        conn, _ = GoogleCalendarConnection.objects.update_or_create(
            user=request.user,
            household=hh,
            defaults={
                "access_token": tokens.get("access_token", ""),
                "refresh_token": tokens.get("refresh_token") or "",
                "token_expires_at": timezone.now() + timedelta(seconds=expires_in),
                "sync_enabled": True,
            },
        )
        pulled = pull_google_events(conn)
        messages.success(request, f"Google Calendar connected! Synced {pulled} event(s).")
    except Exception as exc:
        messages.error(request, f"Google Calendar connection failed: {exc}")
    return redirect("settings")


@login_required
@require_POST
def google_calendar_sync_now(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    pulled = 0
    for conn in GoogleCalendarConnection.objects.filter(household=hh, sync_enabled=True):
        try:
            pulled += pull_google_events(conn)
        except Exception as exc:
            messages.warning(request, f"Calendar pull note: {exc}")
    pushed = 0
    for wi in WorkItem.objects.filter(household=hh, sync_to_google_calendar=True, due_date__isnull=False, google_event_id=""):
        if push_work_item_to_google(wi):
            pushed += 1
    messages.success(request, f"Google Calendar synced: {pulled} pulled, {pushed} task(s) pushed.")
    return redirect(request.POST.get("next") or "settings")


@login_required
@require_POST
def google_calendar_save_ics(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    ics_url = request.POST.get("ics_feed_url", "").strip()
    if ics_url:
        conn, _ = GoogleCalendarConnection.objects.update_or_create(
            user=request.user,
            household=hh,
            defaults={"ics_feed_url": ics_url, "sync_enabled": True, "calendar_name": "Google Calendar (ICS Feed)"},
        )
        try:
            pulled = pull_google_events(conn)
            messages.success(request, f"Saved ICS calendar feed and imported {pulled} events.")
        except Exception as exc:
            messages.error(request, f"Failed to import ICS feed: {exc}")
    return redirect("settings")


@login_required
@require_POST
def google_calendar_toggle_share(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    conn = GoogleCalendarConnection.objects.filter(user=request.user, household=hh).first()
    if conn:
        conn.share_with_household = not conn.share_with_household
        conn.save(update_fields=["share_with_household"])
        state_lbl = "shared with household" if conn.share_with_household else "private to you"
        messages.success(request, f"Google Calendar events are now {state_lbl}.")
    return redirect("settings")


@login_required
@require_POST
def google_calendar_disconnect(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    GoogleCalendarConnection.objects.filter(user=request.user, household=hh).delete()
    messages.info(request, "Google Calendar disconnected for this household.")
    return redirect("settings")


# ---------------------------------------------------------------------------
# Settings, Notifications, Dashboard Prefs, API Keys
# ---------------------------------------------------------------------------
@login_required
def settings_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    prefs = ensure_user_dashboard_prefs(request.user, hh)
    gcal_conn = GoogleCalendarConnection.objects.filter(household=hh, user=request.user).first()
    vapid_pub, _ = get_or_create_vapid_keys()
    members = list(hh.memberships.select_related("user"))
    api_keys = list(hh.api_keys.filter(user=request.user).order_by("-created_at"))
    new_raw_key = request.session.pop("new_raw_api_key", None)

    gcal_cid = settings.GOOGLE_CALENDAR_CLIENT_ID or ""
    gcal_cid_hint = f"{gcal_cid[:16]}…" if len(gcal_cid) > 16 else gcal_cid
    return render(
        request,
        "core/settings.html",
        {
            "active_tab": "more",
            "prefs": prefs,
            "gcal_conn": gcal_conn,
            "gcal_configured": bool(settings.GOOGLE_CALENDAR_CLIENT_ID and settings.GOOGLE_CALENDAR_CLIENT_SECRET),
            "gcal_client_id_hint": gcal_cid_hint,
            "gcal_redirect_uri": f"{settings.BASE_URL}{reverse('google_calendar_callback')}",
            "mealie_url": settings.MEALIE_BASE_URL,
            "mealie_tokens_url": f"{settings.MEALIE_BASE_URL}/user/profile/api-tokens",
            "gemini_server_configured": bool(getattr(settings, "GEMINI_API_KEY", "")),
            "vapid_public_key": vapid_pub,
            "members": members,
            "api_keys": api_keys,
            "new_raw_key": new_raw_key,
            "push_sub_count": request.user.push_subscriptions.filter(household=hh).count(),
        },
    )


@login_required
@require_POST
def toggle_theme_view(request: HttpRequest) -> HttpResponse:
    new_theme = request.POST.get("theme")
    if new_theme not in ("dark", "light", "system"):
        new_theme = "light" if request.user.theme_preference == "dark" else "dark"
    request.user.theme_preference = new_theme
    request.user.save(update_fields=["theme_preference"])
    return redirect(request.POST.get("next") or request.META.get("HTTP_REFERER") or "home")


@login_required
@require_POST
def update_widgets_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    prefs = ensure_user_dashboard_prefs(request.user, hh)
    enabled_ids = set(request.POST.getlist("enabled_widgets"))
    for w in prefs.widgets_json:
        w["enabled"] = w["id"] in enabled_ids
    prefs.save(update_fields=["widgets_json"])
    messages.success(request, "Dashboard widgets updated.")
    return redirect(request.POST.get("next") or "home")


@login_required
@require_POST
def quick_app_add_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    prefs = ensure_user_dashboard_prefs(request.user, hh)
    name = request.POST.get("name", "").strip()
    url = request.POST.get("url", "").strip()
    color = request.POST.get("color", "#F59E0B").strip() or "#F59E0B"
    if name and url:
        apps = list(prefs.quick_apps_json or [])
        badge = (request.POST.get("badge", "").strip() or name[:2]).upper()[:3]
        apps.append({"name": name[:40], "url": url[:500], "badge": badge, "color": color[:16]})
        prefs.quick_apps_json = apps
        prefs.save(update_fields=["quick_apps_json"])
        messages.success(request, f"Added '{name}' to Quick Apps.")
    return redirect(request.POST.get("next") or "settings")


@login_required
@require_POST
def quick_app_delete_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    prefs = ensure_user_dashboard_prefs(request.user, hh)
    idx_raw = request.POST.get("index", "")
    apps = list(prefs.quick_apps_json or [])
    try:
        idx = int(idx_raw)
        if 0 <= idx < len(apps):
            removed = apps.pop(idx)
            prefs.quick_apps_json = apps
            prefs.save(update_fields=["quick_apps_json"])
            messages.info(request, f"Removed '{removed.get('name', 'App')}' from Quick Apps.")
    except ValueError:
        pass
    return redirect(request.POST.get("next") or "settings")


@login_required
@require_POST
def update_mealie_token_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    if request.POST.get("clear") == "1":
        hh.mealie_api_token = ""
        hh.save(update_fields=["mealie_api_token"])
        messages.info(request, f"Cleared custom Mealie token for {hh.name}.")
        return redirect("settings")

    token = request.POST.get("mealie_api_token", "").strip()
    slug = request.POST.get("mealie_household_slug", "").strip()
    if slug:
        hh.mealie_household_slug = slug[:120]
    if token:
        hh.mealie_api_token = token[:512]
    hh.save(update_fields=["mealie_api_token", "mealie_household_slug"])
    messages.success(request, f"Saved Mealie settings for {hh.name}.")
    return redirect("settings")


@login_required
@require_POST
def update_ai_scanner_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    if request.POST.get("clear") == "1":
        hh.gemini_api_key = ""
        hh.save(update_fields=["gemini_api_key"])
        messages.info(request, f"Cleared Gemini receipt-scanner API key for {hh.name}.")
        return redirect(reverse("settings") + "#ai-scanner")
    key = request.POST.get("gemini_api_key", "").strip()
    if key:
        hh.gemini_api_key = key[:512]
        hh.save(update_fields=["gemini_api_key"])
        messages.success(request, f"Saved Gemini API key for {hh.name}'s AI receipt scanner.")
    return redirect(reverse("settings") + "#ai-scanner")


@login_required
@require_POST
def update_notifications_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    hh.discord_webhook_url = request.POST.get("discord_webhook_url", "").strip()
    hh.save(update_fields=["discord_webhook_url"])
    request.user.quiet_hours_start = request.POST.get("quiet_hours_start", "22:00")[:5]
    request.user.quiet_hours_end = request.POST.get("quiet_hours_end", "07:30")[:5]
    request.user.morning_brief_time = request.POST.get("morning_brief_time", "08:00")[:5]
    request.user.save(update_fields=["quiet_hours_start", "quiet_hours_end", "morning_brief_time"])
    messages.success(request, "Notification preferences saved.")
    return redirect("settings")


@login_required
@require_POST
def test_notification_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    res = send_household_alert(
        hh,
        title=f"Hearth · Test Alert ({hh.name})",
        body="Lock-screen Web Push & Discord alerts are working!",
        url="/settings/",
    )
    messages.success(
        request,
        f"Test alert sent (Web Push devices: {res['webpush']}, Discord: {res['discord']}).",
    )
    return redirect("settings")


@login_required
@require_POST
def create_api_key_view(request: HttpRequest) -> HttpResponse:
    hh = request.active_household
    name = request.POST.get("name", "").strip() or "Local AI / Roko"
    scope = request.POST.get("scope", "write")
    _, raw_token = generate_api_key_token(request.user, hh, name=name, scope=scope)
    request.session["new_raw_api_key"] = raw_token
    messages.success(request, f"Created API key '{name}'. Copy it below—it won't be shown again.")
    return redirect("settings")


@login_required
@require_POST
def revoke_api_key_view(request: HttpRequest, key_id: int) -> HttpResponse:
    hh = request.active_household
    hh.api_keys.filter(user=request.user, id=key_id).delete()
    messages.info(request, "API key revoked.")
    return redirect("settings")
