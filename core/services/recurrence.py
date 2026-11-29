"""Recurrence calculation & unified WorkItem completion helper."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.utils import timezone

from core.models import BudgetCategory, SinkingFund, Transaction, WorkItem
from core.services.google_calendar import push_work_item_to_google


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
    final_cost = actual_cost if actual_cost is not None else work_item.estimated_cost
    if log_to_budget and final_cost is not None and final_cost > 0:
        tx = Transaction.objects.create(
            household=work_item.household,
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
    if work_item.rrule:
        next_due = compute_next_due_date(work_item.due_date, work_item.rrule)
        next_item = WorkItem.objects.create(
            household=work_item.household,
            parent=work_item.parent,
            title=work_item.title,
            notes=work_item.notes,
            status=WorkItem.STATUS_TODO,
            priority=work_item.priority,
            start_date=next_due,
            due_date=next_due,
            due_time=work_item.due_time,
            rrule=work_item.rrule,
            estimated_cost=work_item.estimated_cost,
            budget_category=work_item.budget_category,
            sinking_fund=work_item.sinking_fund,
            assignee=work_item.assignee,
            reminder_offsets_json=work_item.reminder_offsets_json,
            sync_to_google_calendar=work_item.sync_to_google_calendar,
        )
        push_work_item_to_google(next_item)

    return work_item, next_item, tx
