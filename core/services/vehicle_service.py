"""Vehicle Monthly Log, Parts/General/Incident Maintenance, and Budget/Task Sync."""
from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal
from typing import Any

from django.db.models import Q
from django.utils import timezone

from core.models import (
    BudgetCategory,
    Transaction,
    Vehicle,
    VehicleMaintenanceEntry,
    VehicleMonthlyLog,
    WorkItem,
)
from core.services.budget_service import apply_scope_filter
from core.services.google_calendar import delete_work_item_from_google, push_work_item_to_google


def get_auto_category(household) -> BudgetCategory | None:
    """Return the household's Auto/Vehicle budget category if present."""
    return (
        BudgetCategory.objects.filter(household=household)
        .filter(Q(name__icontains="auto") | Q(name__icontains="vehicle") | Q(name__icontains="car"))
        .order_by("sort_order", "name")
        .first()
    )


def sync_vehicle_monthly_fuel(log: VehicleMonthlyLog, actor=None) -> Transaction | None:
    """Sync a VehicleMonthlyLog's fuel cost & mileage with Vehicle odometer and Auto Maintenance Ledger."""
    vehicle = log.vehicle
    if log.mileage and log.mileage > vehicle.current_mileage:
        vehicle.current_mileage = log.mileage
        vehicle.save(update_fields=["current_mileage"])

    month_dt = date(log.year, log.month, min(28, calendar.monthrange(log.year, log.month)[1]))
    month_label = month_dt.strftime("%b %Y")

    if log.fuel_cost and log.fuel_cost > 0:
        auto_cat = get_auto_category(vehicle.household)
        merchant = f"{vehicle.name} — Fuel ({month_label})"[:200]
        if log.fuel_transaction_id:
            tx = log.fuel_transaction
            tx.owner = vehicle.owner or actor or tx.owner
            tx.scope = vehicle.scope
            tx.category = auto_cat
            tx.date = month_dt
            tx.amount = log.fuel_cost
            tx.merchant = merchant
            tx.source = Transaction.SOURCE_VEHICLE
            tx.notes = log.annotations or ""
            tx.save()
        else:
            tx = Transaction.objects.create(
                household=vehicle.household,
                owner=vehicle.owner or actor,
                scope=vehicle.scope,
                kind=Transaction.KIND_EXPENSE,
                category=auto_cat,
                date=month_dt,
                amount=log.fuel_cost,
                merchant=merchant,
                source=Transaction.SOURCE_VEHICLE,
                notes=log.annotations or "",
                created_by=actor,
            )
            log.fuel_transaction = tx
            log.save(update_fields=["fuel_transaction"])
        return tx

    if log.fuel_transaction_id:
        old_tx = log.fuel_transaction
        log.fuel_transaction = None
        log.save(update_fields=["fuel_transaction"])
        old_tx.delete()
    return None


def sync_vehicle_maintenance_entry(entry: VehicleMaintenanceEntry, actor=None) -> tuple[Transaction | None, WorkItem | None]:
    """Dynamically sync a VehicleMaintenanceEntry with Budget Ledger and Tasks/Google Calendar."""
    vehicle = entry.vehicle
    if entry.mileage_at_service and entry.mileage_at_service > vehicle.current_mileage:
        vehicle.current_mileage = entry.mileage_at_service
        vehicle.save(update_fields=["current_mileage"])

    auto_cat = get_auto_category(entry.household)
    tx: Transaction | None = None
    wi: WorkItem | None = None

    # 1. Sync completed cost -> Budget Ledger (Auto Maintenance category)
    if entry.is_completed and entry.cost and entry.cost > 0:
        merchant = f"{vehicle.name} — {entry.component} ({entry.get_kind_display()})"[:200]
        if entry.transaction_id:
            tx = entry.transaction
            tx.owner = entry.owner or actor or tx.owner
            tx.scope = entry.scope
            tx.category = auto_cat
            tx.work_item = entry.work_item
            tx.date = entry.date
            tx.amount = entry.cost
            tx.merchant = merchant
            tx.source = Transaction.SOURCE_VEHICLE
            tx.notes = entry.description or ""
            tx.save()
        else:
            tx = Transaction.objects.create(
                household=entry.household,
                owner=entry.owner or actor,
                scope=entry.scope,
                kind=Transaction.KIND_EXPENSE,
                category=auto_cat,
                work_item=entry.work_item,
                date=entry.date,
                amount=entry.cost,
                merchant=merchant,
                source=Transaction.SOURCE_VEHICLE,
                notes=entry.description or "",
                created_by=actor,
            )
            entry.transaction = tx
            entry.save(update_fields=["transaction", "updated_at"])
    elif entry.transaction_id:
        old_tx = entry.transaction
        entry.transaction = None
        entry.save(update_fields=["transaction", "updated_at"])
        old_tx.delete()

    # 2. Sync scheduled maintenance -> WorkItem Task (+ Google Calendar if enabled)
    if entry.is_scheduled:
        title = f"🚗 {vehicle.name}: {entry.get_action_display()} {entry.component}"[:255]
        notes = entry.description or f"{entry.get_kind_display()} for {vehicle.name}"
        status_val = WorkItem.STATUS_DONE if entry.is_completed else WorkItem.STATUS_TODO
        completed_val = timezone.now() if entry.is_completed else None
        est_val = entry.cost if (entry.cost and entry.cost > 0) else None

        if entry.work_item_id:
            wi = entry.work_item
            wi.owner = entry.owner or actor or wi.owner
            wi.assignee = entry.owner or actor or wi.assignee
            wi.scope = entry.scope
            wi.title = title
            wi.notes = notes
            wi.start_date = entry.date
            wi.due_date = entry.date
            wi.rrule = entry.rrule
            wi.estimated_cost = est_val
            wi.actual_cost = entry.cost if (entry.is_completed and entry.cost > 0) else None
            wi.budget_category = auto_cat
            wi.status = status_val
            if entry.is_completed and not wi.completed_at:
                wi.completed_at = completed_val
            elif not entry.is_completed:
                wi.completed_at = None
            wi.save()
        else:
            wi = WorkItem.objects.create(
                household=entry.household,
                owner=entry.owner or actor,
                assignee=entry.owner or actor,
                scope=entry.scope,
                title=title,
                notes=notes,
                status=status_val,
                priority="normal",
                start_date=entry.date,
                due_date=entry.date,
                rrule=entry.rrule,
                estimated_cost=est_val,
                actual_cost=entry.cost if (entry.is_completed and entry.cost > 0) else None,
                budget_category=auto_cat,
                completed_at=completed_val,
                sync_to_google_calendar=True,
            )
            entry.work_item = wi
            entry.save(update_fields=["work_item", "updated_at"])

        if wi.sync_to_google_calendar and wi.due_date:
            push_work_item_to_google(wi)
    elif entry.work_item_id:
        old_wi = entry.work_item
        entry.work_item = None
        entry.save(update_fields=["work_item", "updated_at"])
        delete_work_item_from_google(old_wi)
        old_wi.delete()

    return tx, wi


def compute_vehicle_month_summary(
    household,
    year: int,
    month: int,
    scope: str = "all",
    user=None,
) -> dict[str, Any]:
    """Assemble monthly spreadsheet-style vehicle overview (mileage, fuel, parts, general, incident, scheduled)."""
    year = max(2020, min(2040, int(year)))
    month = max(1, min(12, int(month)))
    first = date(year, month, 1)
    prev_m = month - 1 if month > 1 else 12
    prev_y = year if month > 1 else year - 1
    next_m = month + 1 if month < 12 else 1
    next_y = year if month < 12 else year + 1

    vehicles = list(
        apply_scope_filter(
            Vehicle.objects.filter(household=household, is_active=True),
            scope,
            user,
        )
    )
    vehicle_ids = [v.id for v in vehicles]
    logs_by_v = {
        lg.vehicle_id: lg
        for lg in VehicleMonthlyLog.objects.filter(vehicle_id__in=vehicle_ids, year=year, month=month)
    }

    month_entries = list(
        VehicleMaintenanceEntry.objects.filter(
            vehicle_id__in=vehicle_ids,
            date__year=year,
            date__month=month,
        ).select_related("work_item")
    )
    open_scheduled = list(
        VehicleMaintenanceEntry.objects.filter(
            vehicle_id__in=vehicle_ids,
            is_scheduled=True,
            is_completed=False,
        ).order_by("date", "id")
    )

    entries_by_v: dict[int, list[VehicleMaintenanceEntry]] = {}
    for e in month_entries:
        entries_by_v.setdefault(e.vehicle_id, []).append(e)

    sched_by_v: dict[int, list[VehicleMaintenanceEntry]] = {}
    for e in open_scheduled:
        sched_by_v.setdefault(e.vehicle_id, []).append(e)

    total_fuel = Decimal("0.00")
    total_parts = Decimal("0.00")
    total_general = Decimal("0.00")
    total_incident = Decimal("0.00")
    vehicle_rows = []

    for v in vehicles:
        lg = logs_by_v.get(v.id)
        fuel = lg.fuel_cost.quantize(Decimal("0.01")) if lg else Decimal("0.00")
        v_entries = entries_by_v.get(v.id, [])
        parts = [e for e in v_entries if e.kind == VehicleMaintenanceEntry.KIND_PART]
        general = [e for e in v_entries if e.kind == VehicleMaintenanceEntry.KIND_GENERAL]
        incident = [e for e in v_entries if e.kind == VehicleMaintenanceEntry.KIND_INCIDENT]

        parts_sum = sum((e.cost for e in parts if e.is_completed), Decimal("0.00")).quantize(Decimal("0.01"))
        general_sum = sum((e.cost for e in general if e.is_completed), Decimal("0.00")).quantize(Decimal("0.01"))
        incident_sum = sum((e.cost for e in incident if e.is_completed), Decimal("0.00")).quantize(Decimal("0.01"))
        v_total = (fuel + parts_sum + general_sum + incident_sum).quantize(Decimal("0.01"))

        total_fuel += fuel
        total_parts += parts_sum
        total_general += general_sum
        total_incident += incident_sum

        vehicle_rows.append(
            {
                "vehicle": v,
                "log": lg,
                "mileage": lg.mileage if (lg and lg.mileage is not None) else v.current_mileage,
                "fuel_cost": fuel,
                "annotations": lg.annotations if lg else "",
                "parts_entries": parts,
                "general_entries": general,
                "incident_entries": incident,
                "parts_total": parts_sum,
                "general_total": general_sum,
                "incident_total": incident_sum,
                "month_total": v_total,
                "scheduled_entries": sched_by_v.get(v.id, []),
            }
        )

    grand_total = (total_fuel + total_parts + total_general + total_incident).quantize(Decimal("0.01"))
    return {
        "year": year,
        "month": month,
        "month_label": first.strftime("%B %Y"),
        "prev_year": prev_y,
        "prev_month": prev_m,
        "next_year": next_y,
        "next_month": next_m,
        "vehicles": vehicle_rows,
        "total_fuel": total_fuel.quantize(Decimal("0.01")),
        "total_parts": total_parts.quantize(Decimal("0.01")),
        "total_general": total_general.quantize(Decimal("0.01")),
        "total_incident": total_incident.quantize(Decimal("0.01")),
        "grand_total": grand_total,
        "upcoming_scheduled_count": len(open_scheduled),
    }
