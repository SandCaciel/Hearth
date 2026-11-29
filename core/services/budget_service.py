"""Shared Daily/Monthly/Yearly hybrid budget calculations."""
from __future__ import annotations

import calendar
from decimal import Decimal
from typing import Any

from django.db.models import Sum
from django.utils import timezone

from core.models import BudgetCategory, SinkingFund, Transaction, WorkItem


def compute_budget_overview(household, period: str = "M") -> dict[str, Any]:
    """Compute Daily, Monthly, or Yearly category caps, actual spend, pacing, and upcoming task costs."""
    period = (period or "M").upper()
    if period not in ("D", "M", "Y"):
        period = "M"

    today = timezone.localdate()
    days_in_month = calendar.monthrange(today.year, today.month)[1]

    if period == "D":
        tx_qs = Transaction.objects.filter(household=household, date=today)
        scale = Decimal("1") / Decimal(str(days_in_month))
        period_label = today.strftime("%b %d, %Y")
        period_elapsed_pct = 100
        due_end = today
    elif period == "Y":
        tx_qs = Transaction.objects.filter(household=household, date__year=today.year)
        scale = Decimal("12")
        period_label = f"{today.year} Full Year"
        day_of_year = today.timetuple().tm_yday
        days_in_year = 366 if calendar.isleap(today.year) else 365
        period_elapsed_pct = int((day_of_year / days_in_year) * 100)
        due_end = today.replace(month=12, day=31)
    else:
        tx_qs = Transaction.objects.filter(household=household, date__year=today.year, date__month=today.month)
        scale = Decimal("1")
        period_label = today.strftime("%B %Y")
        period_elapsed_pct = int((today.day / days_in_month) * 100)
        due_end = today.replace(day=days_in_month)

    categories = list(BudgetCategory.objects.filter(household=household).order_by("sort_order", "name"))
    tx_sums = {
        row["category_id"]: row["total"] or Decimal("0.00")
        for row in tx_qs.values("category_id").annotate(total=Sum("amount"))
    }

    cat_rows = []
    total_cap = Decimal("0.00")
    total_spent = Decimal("0.00")
    for cat in categories:
        if period == "Y" and cat.annual_cap is not None:
            cap = cat.annual_cap
        else:
            cap = (cat.monthly_cap * scale).quantize(Decimal("0.01"))
        spent = (tx_sums.get(cat.id) or Decimal("0.00")).quantize(Decimal("0.01"))
        pct = int((spent / cap) * 100) if cap > 0 else 0
        total_cap += cap
        total_spent += spent
        cat_rows.append(
            {
                "id": cat.id,
                "name": cat.name,
                "color": cat.color,
                "mealie_linked": cat.mealie_linked,
                "cap": cap,
                "spent": spent,
                "remaining": (cap - spent).quantize(Decimal("0.01")),
                "pct": pct,
                "over": spent > cap,
            }
        )

    uncategorized = tx_sums.get(None) or Decimal("0.00")
    total_spent = (total_spent + uncategorized).quantize(Decimal("0.01"))
    income_scaled = (household.monthly_income * scale).quantize(Decimal("0.01"))
    safe_to_spend = max(Decimal("0.00"), (total_cap - total_spent).quantize(Decimal("0.01")))
    pct_spent = int((total_spent / total_cap) * 100) if total_cap > 0 else 0

    upcoming_tasks_cost = (
        WorkItem.objects.filter(
            household=household,
            completed_at__isnull=True,
            estimated_cost__isnull=False,
            due_date__lte=due_end,
        )
        .exclude(status=WorkItem.STATUS_DONE)
        .aggregate(total=Sum("estimated_cost"))["total"]
        or Decimal("0.00")
    ).quantize(Decimal("0.01"))

    sinking_funds = list(SinkingFund.objects.filter(household=household).select_related("linked_work_item"))
    recent_transactions = list(
        Transaction.objects.filter(household=household).select_related("category", "work_item")[:25]
    )

    return {
        "period": period,
        "period_label": period_label,
        "period_elapsed_pct": period_elapsed_pct,
        "income": income_scaled,
        "total_cap": total_cap.quantize(Decimal("0.01")),
        "total_spent": total_spent,
        "safe_to_spend": safe_to_spend,
        "pct_spent": pct_spent,
        "on_track": pct_spent <= max(period_elapsed_pct + 10, 85),
        "upcoming_tasks_cost": upcoming_tasks_cost,
        "categories": cat_rows,
        "sinking_funds": sinking_funds,
        "recent_transactions": recent_transactions,
    }
