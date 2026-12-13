"""Recurrence calculation & unified WorkItem completion helper."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.db.models import Q
from django.utils import timezone

from core.models import BudgetCategory, DebtAccount, RecurringBill, SinkingFund, Transaction, VehicleMaintenanceEntry, WorkItem
from core.services.google_calendar import delete_work_item_from_google, push_work_item_to_google


def compute_bill_due_date(due_day: int, ref_date: date | None = None, *, for_next_month: bool = False) -> date:
    """Return a valid calendar date for `due_day` in `ref_date`'s month (or the following month)."""
    ref = ref_date or timezone.localdate()
    if for_next_month:
        ref = ref.replace(day=1) + relativedelta(months=1)
    max_day = calendar.monthrange(ref.year, ref.month)[1]
    day = min(max(1, int(due_day)), max_day)
    return date(ref.year, ref.month, day)


def sync_bill_task(bill: RecurringBill) -> WorkItem | None:
    """Create or update the open monthly payment WorkItem linked to a RecurringBill."""
    open_qs = (
        WorkItem.objects.filter(recurring_bill=bill, completed_at__isnull=True)
        .exclude(status=WorkItem.STATUS_DONE)
        .order_by("due_date", "-created_at")
    )
    if not bill.is_active or not bill.due_day:
        for wi in open_qs:
            delete_work_item_from_google(wi)
        open_qs.delete()
        return None

    today = timezone.localdate()
    title = bill.name if bill.name.lower().startswith("pay ") else f"Pay {bill.name}"
    title = title[:255]
    notes = bill.notes or f"Recurring {bill.get_bill_type_display()} bill (${bill.amount}/mo)"

    existing = open_qs.first()
    if existing:
        ref = existing.due_date or today
        due_d = compute_bill_due_date(bill.due_day, ref, for_next_month=False)
        existing.title = title
        existing.notes = notes
        existing.estimated_cost = bill.amount
        existing.budget_category = bill.category
        existing.scope = bill.scope
        existing.owner = bill.owner
        existing.assignee = bill.owner
        existing.rrule = "monthly"
        existing.start_date = due_d
        existing.due_date = due_d
        existing.save()
        if existing.sync_to_google_calendar:
            push_work_item_to_google(existing)
        return existing

    already_paid_this_month = WorkItem.objects.filter(
        recurring_bill=bill,
        status=WorkItem.STATUS_DONE,
        due_date__year=today.year,
        due_date__month=today.month,
    ).exists()
    due_d = compute_bill_due_date(bill.due_day, today, for_next_month=already_paid_this_month)

    return WorkItem.objects.create(
        household=bill.household,
        owner=bill.owner,
        assignee=bill.owner,
        scope=bill.scope,
        recurring_bill=bill,
        title=title,
        notes=notes,
        status=WorkItem.STATUS_TODO,
        priority="high",
        start_date=due_d,
        due_date=due_d,
        rrule="monthly",
        estimated_cost=bill.amount,
        budget_category=bill.category,
        sync_to_google_calendar=False,
    )


def sync_debt_bill_and_task(debt: DebtAccount) -> tuple[RecurringBill | None, WorkItem | None]:
    """Keep a DebtAccount's monthly RecurringBill and recurring payment WorkItem in sync."""
    should_be_active = bool(debt.sync_to_bills and debt.current_balance > 0 and debt.minimum_payment > 0)
    bill = RecurringBill.objects.filter(debt_account=debt).first()
    if not should_be_active:
        if bill:
            bill.is_active = False
            bill.save(update_fields=["is_active", "updated_at"])
            sync_bill_task(bill)
        return bill, None

    cat = debt.category or (
        BudgetCategory.objects.filter(household=debt.household)
        .filter(Q(name__icontains="bill") | Q(name__icontains="utilit"))
        .first()
    )
    bill_amount = min(debt.minimum_payment, debt.current_balance).quantize(Decimal("0.01"))
    notes = debt.notes or f"Synced monthly payment for {debt.name} ({debt.get_debt_type_display()})"
    if bill:
        bill.owner = debt.owner
        bill.scope = debt.scope
        bill.category = cat
        bill.name = debt.name[:150]
        bill.bill_type = RecurringBill.BILL_FIXED
        bill.amount = bill_amount
        bill.due_day = debt.due_day
        bill.is_active = True
        bill.notes = notes
        bill.save()
    else:
        bill = RecurringBill.objects.create(
            household=debt.household,
            owner=debt.owner,
            scope=debt.scope,
            category=cat,
            debt_account=debt,
            name=debt.name[:150],
            bill_type=RecurringBill.BILL_FIXED,
            amount=bill_amount,
            due_day=debt.due_day,
            is_active=True,
            notes=notes,
        )
    wi = sync_bill_task(bill)
    return bill, wi


def ensure_household_debt_sync(household) -> int:
    """Ensure every active synced DebtAccount has its RecurringBill and due-day Task."""
    synced = 0
    debts = DebtAccount.objects.filter(
        household=household,
        sync_to_bills=True,
        current_balance__gt=0,
        minimum_payment__gt=0,
    ).select_related("category", "owner")
    existing_bills = {
        b.debt_account_id: b
        for b in RecurringBill.objects.filter(household=household, debt_account__isnull=False)
    }
    for debt in debts:
        b = existing_bills.get(debt.id)
        if b is None or not b.is_active:
            sync_debt_bill_and_task(debt)
            synced += 1
    return synced


def ensure_household_bill_tasks(household) -> int:
    """Ensure every active RecurringBill with a due_day has an open payment task."""
    ensure_household_debt_sync(household)
    created = 0
    bills = RecurringBill.objects.filter(
        household=household, is_active=True, due_day__isnull=False
    ).select_related("category", "owner")
    open_bill_ids = set(
        WorkItem.objects.filter(
            household=household,
            recurring_bill__isnull=False,
            completed_at__isnull=True,
        )
        .exclude(status=WorkItem.STATUS_DONE)
        .values_list("recurring_bill_id", flat=True)
    )
    for bill in bills:
        if bill.id not in open_bill_ids:
            if sync_bill_task(bill) is not None:
                created += 1
    return created


def compute_next_due_date(current_date: date | None, rrule: str) -> date:
    base = current_date or timezone.localdate()
    if rrule == "daily":
        return base + timedelta(days=1)
    if rrule == "weekly":
        return base + timedelta(weeks=1)
    if rrule == "biweekly":
        return base + timedelta(weeks=2)
    if rrule == "monthly":
        return base + relativedelta(months=1)
    if rrule == "quarterly":
        return base + relativedelta(months=3)
    if rrule == "semiannual":
        return base + relativedelta(months=6)
    if rrule == "yearly":
        return base + relativedelta(years=1)
    return base


def complete_work_item(
    work_item: WorkItem,
    *,
    actual_cost: Decimal | None = None,
    category: BudgetCategory | None = None,
    log_to_budget: bool = False,
    actor=None,
) -> tuple[WorkItem, WorkItem | None, Transaction | None]:
    """Mark a WorkItem complete, optionally log to budget, push to Google Calendar, and spawn next recurrence."""
    work_item.status = WorkItem.STATUS_DONE
    work_item.completed_at = timezone.now()
    if actual_cost is not None:
        work_item.actual_cost = actual_cost
    if category is not None:
        work_item.budget_category = category
    work_item.save()

    tx = None
    bill = work_item.recurring_bill
    maint_entry = VehicleMaintenanceEntry.objects.filter(work_item=work_item).select_related("vehicle").first()
    final_cost = actual_cost if actual_cost is not None else work_item.estimated_cost
    if maint_entry:
        # Vehicle maintenance task syncs its own Transaction via vehicle_service; do not duplicate.
        from core.services.vehicle_service import sync_vehicle_maintenance_entry

        maint_entry.is_completed = True
        maint_entry.date = timezone.localdate()
        if final_cost is not None and final_cost >= 0:
            maint_entry.cost = final_cost
        maint_entry.save(update_fields=["is_completed", "date", "cost", "updated_at"])
        tx, _ = sync_vehicle_maintenance_entry(maint_entry, actor=actor)
    elif bill:
        # Recurring bills are already counted in category caps & totals; do not double-log a Transaction.
        if bill.debt_account_id:
            debt = bill.debt_account
            paid_amt = final_cost if (final_cost is not None and final_cost > 0) else bill.amount
            debt.current_balance = max(
                Decimal("0.00"), (debt.current_balance - paid_amt).quantize(Decimal("0.01"))
            )
            debt.save(update_fields=["current_balance", "updated_at"])
            if debt.current_balance <= 0:
                bill.is_active = False
                bill.save(update_fields=["is_active", "updated_at"])
            else:
                next_amt = min(debt.minimum_payment, debt.current_balance).quantize(Decimal("0.01"))
                if next_amt != bill.amount:
                    bill.amount = next_amt
                    bill.save(update_fields=["amount", "updated_at"])
        elif actual_cost is not None and actual_cost > 0 and actual_cost != bill.amount:
            bill.amount = actual_cost
            bill.save(update_fields=["amount", "updated_at"])
    elif log_to_budget and final_cost is not None and final_cost > 0:
        tx = Transaction.objects.create(
            household=work_item.household,
            owner=work_item.owner or actor,
            scope=work_item.scope,
            category=work_item.budget_category,
            sinking_fund=work_item.sinking_fund,
            work_item=work_item,
            date=timezone.localdate(),
            amount=final_cost,
            merchant=f"{work_item.title} (Task)",
            source=Transaction.SOURCE_TASK,
            created_by=actor,
        )
        if work_item.sinking_fund:
            sf: SinkingFund = work_item.sinking_fund
            sf.current_balance = max(Decimal("0.00"), sf.current_balance - final_cost)
            sf.save(update_fields=["current_balance"])

    push_work_item_to_google(work_item)

    next_item = None
    if work_item.rrule and not (bill and not bill.is_active):
        if bill and bill.due_day:
            next_due = compute_bill_due_date(
                bill.due_day, work_item.due_date or timezone.localdate(), for_next_month=True
            )
            next_est = bill.amount
        else:
            next_due = compute_next_due_date(work_item.due_date, work_item.rrule)
            next_est = work_item.estimated_cost
        next_item = WorkItem.objects.create(
            household=work_item.household,
            owner=work_item.owner,
            scope=work_item.scope,
            parent=work_item.parent,
            recurring_bill=bill,
            title=work_item.title,
            notes=work_item.notes,
            status=WorkItem.STATUS_TODO,
            priority=work_item.priority,
            start_date=next_due,
            due_date=next_due,
            due_time=work_item.due_time,
            rrule=work_item.rrule,
            estimated_cost=next_est,
            budget_category=work_item.budget_category,
            sinking_fund=work_item.sinking_fund,
            assignee=work_item.assignee,
            reminder_offsets_json=work_item.reminder_offsets_json,
            sync_to_google_calendar=work_item.sync_to_google_calendar,
        )
        push_work_item_to_google(next_item)
        if maint_entry:
            VehicleMaintenanceEntry.objects.create(
                vehicle=maint_entry.vehicle,
                household=maint_entry.household,
                owner=maint_entry.owner,
                scope=maint_entry.scope,
                kind=maint_entry.kind,
                component=maint_entry.component,
                action=maint_entry.action,
                date=next_due,
                cost=maint_entry.cost,
                description=maint_entry.description,
                is_scheduled=True,
                is_completed=False,
                rrule=maint_entry.rrule,
                work_item=next_item,
            )

    return work_item, next_item, tx
