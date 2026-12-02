"""Shared Daily/Monthly/Yearly hybrid budget + Recurring Bills + Pie Chart calculations."""
from __future__ import annotations

import calendar
from decimal import Decimal
from typing import Any

from django.db.models import Q, Sum
from django.utils import timezone

from core.models import (
    BudgetCategory,
    DebtAccount,
    HouseholdMembership,
    RecurringBill,
    SCOPE_HOUSEHOLD,
    SCOPE_PERSONAL,
    SavingsAccount,
    SinkingFund,
    Transaction,
    WorkItem,
)


def apply_scope_filter(qs, scope: str, user):
    """Filter a household-owned queryset by `all` (household + my personal), `household`, or `personal`."""
    scope = (scope or "all").lower()
    if scope == SCOPE_HOUSEHOLD:
        return qs.filter(scope=SCOPE_HOUSEHOLD)
    if scope == SCOPE_PERSONAL:
        if user and getattr(user, "is_authenticated", False):
            return qs.filter(scope=SCOPE_PERSONAL, owner=user)
        return qs.none()
    # "all": shared household items + current user's own personal items
    if user and getattr(user, "is_authenticated", False):
        return qs.filter(Q(scope=SCOPE_HOUSEHOLD) | Q(scope=SCOPE_PERSONAL, owner=user))
    return qs.filter(scope=SCOPE_HOUSEHOLD)


def compute_budget_overview(household, period: str = "M", scope: str = "all", user=None) -> dict[str, Any]:
    """Compute Daily, Monthly, or Yearly budgets combining Fixed Bills, Flexible Bills, and One-Time Expenses."""
    period = (period or "M").upper()
    if period not in ("D", "M", "Y"):
        period = "M"
    scope = (scope or "all").lower()
    if scope not in ("all", SCOPE_HOUSEHOLD, SCOPE_PERSONAL):
        scope = "all"

    today = timezone.localdate()
    days_in_month = calendar.monthrange(today.year, today.month)[1]

    if period == "D":
        tx_base = Transaction.objects.filter(household=household, date=today)
        scale = Decimal("1") / Decimal(str(days_in_month))
        period_label = today.strftime("%b %d, %Y")
        period_elapsed_pct = 100
        due_end = today
    elif period == "Y":
        tx_base = Transaction.objects.filter(household=household, date__year=today.year)
        scale = Decimal("12")
        period_label = f"{today.year} Full Year"
        day_of_year = today.timetuple().tm_yday
        days_in_year = 366 if calendar.isleap(today.year) else 365
        period_elapsed_pct = int((day_of_year / days_in_year) * 100)
        due_end = today.replace(month=12, day=31)
    else:
        tx_base = Transaction.objects.filter(household=household, date__year=today.year, date__month=today.month)
        scale = Decimal("1")
        period_label = today.strftime("%B %Y")
        period_elapsed_pct = int((today.day / days_in_month) * 100)
        due_end = today.replace(day=days_in_month)

    tx_qs = apply_scope_filter(tx_base, scope, user)
    bills_qs = apply_scope_filter(
        RecurringBill.objects.filter(household=household, is_active=True).select_related("category"),
        scope,
        user,
    )

    fixed_bills = []
    flexible_bills = []
    fixed_total = Decimal("0.00")
    flexible_total = Decimal("0.00")
    bills_by_cat: dict[int | None, list[dict[str, Any]]] = {}
    bill_sum_by_cat: dict[int | None, Decimal] = {}

    for b in bills_qs:
        scaled_amt = (b.amount * scale).quantize(Decimal("0.01"))
        row = {
            "id": b.id,
            "name": b.name,
            "bill_type": b.bill_type,
            "amount": b.amount,
            "scaled_amount": scaled_amt,
            "due_day": b.due_day,
            "category_id": b.category_id,
            "debt_account_id": b.debt_account_id,
            "category_name": b.category.name if b.category else "Uncategorized",
            "category_color": b.category.color if b.category else "#94A3B8",
            "scope": b.scope,
            "notes": b.notes,
        }
        if b.bill_type == RecurringBill.BILL_FIXED:
            fixed_bills.append(row)
            fixed_total += scaled_amt
        else:
            flexible_bills.append(row)
            flexible_total += scaled_amt
        bills_by_cat.setdefault(b.category_id, []).append(row)
        bill_sum_by_cat[b.category_id] = bill_sum_by_cat.get(b.category_id, Decimal("0.00")) + scaled_amt

    fixed_total = fixed_total.quantize(Decimal("0.01"))
    flexible_total = flexible_total.quantize(Decimal("0.01"))

    period_txs = list(tx_qs.select_related("category", "work_item", "savings_account", "sinking_fund"))
    tx_sums: dict[int | None, Decimal] = {}
    txs_by_cat: dict[int | None, list[dict[str, Any]]] = {}
    one_time_total = Decimal("0.00")
    deposits_total = Decimal("0.00")
    transfers_to_savings_total = Decimal("0.00")
    deposit_items: list[dict[str, Any]] = []
    transfer_out_items: list[dict[str, Any]] = []
    standard_expense_txs = []
    for tx in period_txs:
        item_row = {"label": f"{tx.merchant} ({tx.date.strftime('%b %d')})", "amount": float(tx.amount)}
        if tx.kind == Transaction.KIND_INCOME:
            deposits_total += tx.amount
            deposit_items.append(item_row)
            continue
        if tx.source == Transaction.SOURCE_SAVINGS_TRANSFER:
            transfers_to_savings_total += tx.amount
            transfer_out_items.append(item_row)
            continue
        standard_expense_txs.append(tx)
        one_time_total += tx.amount
        tx_sums[tx.category_id] = tx_sums.get(tx.category_id, Decimal("0.00")) + tx.amount
        txs_by_cat.setdefault(tx.category_id, []).append(
            {
                "id": tx.id,
                "name": tx.merchant,
                "amount": float(tx.amount),
                "date": tx.date.strftime("%b %d"),
                "source": tx.get_source_display(),
            }
        )
    one_time_total = one_time_total.quantize(Decimal("0.01"))
    deposits_total = deposits_total.quantize(Decimal("0.01"))
    transfers_to_savings_total = transfers_to_savings_total.quantize(Decimal("0.01"))

    categories = list(BudgetCategory.objects.filter(household=household).order_by("sort_order", "name"))
    cat_rows = []
    total_cap = Decimal("0.00")
    for cat in categories:
        cap = cat.annual_cap if (period == "Y" and cat.annual_cap is not None) else (cat.monthly_cap * scale).quantize(Decimal("0.01"))
        cat_one_time = (tx_sums.get(cat.id) or Decimal("0.00")).quantize(Decimal("0.01"))
        cat_bills_sum = (bill_sum_by_cat.get(cat.id) or Decimal("0.00")).quantize(Decimal("0.01"))
        spent = (cat_one_time + cat_bills_sum).quantize(Decimal("0.01"))
        pct = int((spent / cap) * 100) if cap > 0 else 0
        total_cap += cap
        cat_items = [
            {"label": f"{b['name']} ({'Fixed' if b['bill_type'] == 'fixed' else 'Flex'})", "amount": float(b["scaled_amount"])}
            for b in bills_by_cat.get(cat.id, [])
        ] + [
            {"label": f"{tx['name']} ({tx['date']})", "amount": tx["amount"]}
            for tx in txs_by_cat.get(cat.id, [])[:10]
        ]
        cat_rows.append(
            {
                "id": cat.id,
                "name": cat.name,
                "color": cat.color,
                "mealie_linked": cat.mealie_linked,
                "is_uncategorized": False,
                "monthly_cap": cat.monthly_cap.quantize(Decimal("0.01")),
                "cap": cap,
                "spent": spent,
                "bills_spent": cat_bills_sum,
                "one_time_spent": cat_one_time,
                "remaining": (cap - spent).quantize(Decimal("0.01")),
                "pct": pct,
                "over": spent > cap,
                "items": cat_items,
            }
        )

    uncat_bills = (bill_sum_by_cat.get(None) or Decimal("0.00")).quantize(Decimal("0.01"))
    uncat_txs = (tx_sums.get(None) or Decimal("0.00")).quantize(Decimal("0.01"))
    uncat_spent = (uncat_bills + uncat_txs).quantize(Decimal("0.01"))
    if uncat_spent > 0:
        uncat_items = [
            {"label": f"{b['name']} ({'Fixed' if b['bill_type'] == 'fixed' else 'Flex'})", "amount": float(b["scaled_amount"])}
            for b in bills_by_cat.get(None, [])
        ] + [
            {"label": f"{tx['name']} ({tx['date']})", "amount": tx["amount"]}
            for tx in txs_by_cat.get(None, [])[:10]
        ]
        cat_rows.append(
            {
                "id": None,
                "name": "Uncategorized",
                "color": "#94A3B8",
                "mealie_linked": False,
                "is_uncategorized": True,
                "monthly_cap": Decimal("0.00"),
                "cap": Decimal("0.00"),
                "spent": uncat_spent,
                "bills_spent": uncat_bills,
                "one_time_spent": uncat_txs,
                "remaining": Decimal("0.00"),
                "pct": 100,
                "over": True,
                "items": uncat_items,
            }
        )

    memberships = list(HouseholdMembership.objects.filter(household=household).select_related("user"))
    member_incomes = [
        {
            "user_id": m.user_id,
            "username": m.user.username,
            "display_name": m.user.get_full_name() or m.user.username,
            "monthly_income": m.monthly_income.quantize(Decimal("0.01")),
            "is_current_user": bool(user and getattr(user, "id", None) == m.user_id),
        }
        for m in sorted(memberships, key=lambda x: (x.user.get_full_name() or x.user.username).lower())
    ]
    members_income_sum = sum((m.monthly_income for m in memberships), Decimal("0.00"))
    personal_monthly_income = Decimal("0.00")
    if user and getattr(user, "is_authenticated", False):
        own_m = next((m for m in memberships if m.user_id == user.id), None)
        if own_m:
            personal_monthly_income = own_m.monthly_income
    household_monthly_income = members_income_sum if members_income_sum > 0 else household.monthly_income
    active_monthly_income = personal_monthly_income if scope == SCOPE_PERSONAL else household_monthly_income

    total_spent = (fixed_total + flexible_total + one_time_total).quantize(Decimal("0.01"))
    income_scaled = (active_monthly_income * scale).quantize(Decimal("0.01"))
    total_inflow = (income_scaled + deposits_total).quantize(Decimal("0.01"))
    remaining_spending_cash = max(
        Decimal("0.00"), (total_inflow - total_spent - transfers_to_savings_total).quantize(Decimal("0.01"))
    )
    safe_to_spend = max(Decimal("0.00"), (total_cap - total_spent).quantize(Decimal("0.01")))
    pct_spent = int((total_spent / total_cap) * 100) if total_cap > 0 else 0

    upcoming_tasks_qs = apply_scope_filter(
        WorkItem.objects.filter(
            household=household,
            completed_at__isnull=True,
            estimated_cost__isnull=False,
            due_date__lte=due_end,
        ).exclude(status=WorkItem.STATUS_DONE),
        scope,
        user,
    )
    upcoming_tasks_cost = (upcoming_tasks_qs.aggregate(total=Sum("estimated_cost"))["total"] or Decimal("0.00")).quantize(Decimal("0.01"))

    sinking_funds = list(
        apply_scope_filter(
            SinkingFund.objects.filter(household=household).select_related("linked_work_item"),
            scope,
            user,
        )
    )
    savings_accounts = list(
        apply_scope_filter(SavingsAccount.objects.filter(household=household), scope, user)
    )
    debt_accounts = list(
        apply_scope_filter(DebtAccount.objects.filter(household=household), scope, user)
    )

    savings_accounts_total = sum((a.balance for a in savings_accounts), Decimal("0.00")).quantize(Decimal("0.01"))
    sinking_funds_total = sum((sf.current_balance for sf in sinking_funds), Decimal("0.00")).quantize(Decimal("0.01"))
    total_savings = (savings_accounts_total + sinking_funds_total).quantize(Decimal("0.01"))
    total_debt = sum((d.current_balance for d in debt_accounts), Decimal("0.00")).quantize(Decimal("0.01"))
    total_debt_min_payment = sum((d.minimum_payment for d in debt_accounts), Decimal("0.00")).quantize(Decimal("0.01"))
    net_savings_position = (total_savings - total_debt).quantize(Decimal("0.01"))

    recent_transactions = list(
        apply_scope_filter(Transaction.objects.filter(household=household), scope, user)
        .select_related("category", "work_item", "savings_account", "sinking_fund")[:200]
    )

    # Interactive Pie Chart datasets
    remaining_items = [{"label": "Monthly base income", "amount": float(income_scaled)}]
    if deposit_items:
        remaining_items.extend(deposit_items[:10])
    remaining_items.append({"label": "Available after bills, ledger & transfers", "amount": float(remaining_spending_cash)})

    overview_slices = [
        {
            "key": "fixed",
            "label": "Fixed Bills",
            "value": float(fixed_total),
            "color": "#6366F1",
            "items": [{"label": b["name"], "amount": float(b["scaled_amount"])} for b in fixed_bills],
        },
        {
            "key": "flexible",
            "label": "Flexible Bills",
            "value": float(flexible_total),
            "color": "#F59E0B",
            "items": [{"label": b["name"], "amount": float(b["scaled_amount"])} for b in flexible_bills],
        },
        {
            "key": "onetime",
            "label": "One-Time / Ledger",
            "value": float(one_time_total),
            "color": "#38BDF8",
            "items": [{"label": f"{tx.merchant} ({tx.date.strftime('%b %d')})", "amount": float(tx.amount)} for tx in standard_expense_txs[:15]],
        },
        {
            "key": "to_savings",
            "label": "Moved to Savings",
            "value": float(transfers_to_savings_total),
            "color": "#14B8A6",
            "items": transfer_out_items[:15],
        },
        {
            "key": "remaining",
            "label": "Remaining Spending Cash",
            "value": float(remaining_spending_cash),
            "color": "#10B981",
            "items": remaining_items,
        },
    ]

    bills_slices = [
        s for s in overview_slices[:2] if s["value"] > 0
    ]
    category_slices = [
        {
            "key": f"cat-{c['id']}",
            "label": c["name"],
            "value": float(c["spent"]),
            "color": c["color"],
            "items": c["items"],
        }
        for c in cat_rows
        if c["spent"] > 0
    ]

    savings_type_colors = {
        SavingsAccount.TYPE_EMERGENCY: "#10B981",
        SavingsAccount.TYPE_HYS: "#38BDF8",
        SavingsAccount.TYPE_GENERAL: "#6366F1",
        SavingsAccount.TYPE_CD: "#A855F7",
        SavingsAccount.TYPE_IRA: "#F59E0B",
        SavingsAccount.TYPE_MONEY_MARKET: "#14B8A6",
        SavingsAccount.TYPE_OTHER: "#94A3B8",
    }
    savings_type_labels = dict(SavingsAccount.TYPE_CHOICES)
    savings_grouped: dict[str, list[SavingsAccount]] = {}
    for acc in savings_accounts:
        if acc.balance > 0:
            savings_grouped.setdefault(acc.account_type, []).append(acc)
    savings_slices = [
        {
            "key": f"sav-{atype}",
            "label": savings_type_labels.get(atype, atype.title()),
            "value": float(sum((a.balance for a in accs), Decimal("0.00"))),
            "color": savings_type_colors.get(atype, "#10B981"),
            "items": [
                {
                    "label": f"{a.name}" + (f" ({a.institution})" if a.institution else ""),
                    "amount": float(a.balance),
                }
                for a in accs
            ],
        }
        for atype, accs in savings_grouped.items()
    ]
    if sinking_funds_total > 0:
        savings_slices.append(
            {
                "key": "sinking_funds",
                "label": "Sinking Funds",
                "value": float(sinking_funds_total),
                "color": "#EC4899",
                "items": [{"label": sf.name, "amount": float(sf.current_balance)} for sf in sinking_funds if sf.current_balance > 0],
            }
        )

    debt_palette = ["#F43F5E", "#FB923C", "#A855F7", "#EAB308", "#38BDF8", "#6366F1"]
    debt_slices = [
        {
            "key": f"debt-{d.id}",
            "label": d.name,
            "value": float(d.current_balance),
            "color": debt_palette[idx % len(debt_palette)],
            "items": [
                {
                    "label": f"{d.get_debt_type_display()}" + (f" · {d.apr}% APR" if d.apr else ""),
                    "amount": float(d.current_balance),
                }
            ],
        }
        for idx, d in enumerate([x for x in debt_accounts if x.current_balance > 0])
    ]

    pie_charts = {
        "overview": [s for s in overview_slices if s["value"] > 0],
        "bills": bills_slices,
        "categories": category_slices,
        "savings": savings_slices,
        "debt": debt_slices,
    }

    return {
        "period": period,
        "scope": scope,
        "period_label": period_label,
        "period_elapsed_pct": period_elapsed_pct,
        "income": income_scaled,
        "deposits_total": deposits_total,
        "transfers_to_savings_total": transfers_to_savings_total,
        "total_inflow": total_inflow,
        "personal_monthly_income": personal_monthly_income.quantize(Decimal("0.01")),
        "household_monthly_income": household_monthly_income.quantize(Decimal("0.01")),
        "member_incomes": member_incomes,
        "has_personal_income": personal_monthly_income > 0,
        "total_cap": total_cap.quantize(Decimal("0.01")),
        "fixed_total": fixed_total,
        "flexible_total": flexible_total,
        "bills_total": (fixed_total + flexible_total).quantize(Decimal("0.01")),
        "one_time_total": one_time_total,
        "total_spent": total_spent,
        "remaining_spending_cash": remaining_spending_cash,
        "safe_to_spend": safe_to_spend,
        "pct_spent": pct_spent,
        "on_track": pct_spent <= max(period_elapsed_pct + 10, 85),
        "upcoming_tasks_cost": upcoming_tasks_cost,
        "fixed_bills": fixed_bills,
        "flexible_bills": flexible_bills,
        "categories": cat_rows,
        "sinking_funds": sinking_funds,
        "savings_accounts": savings_accounts,
        "debt_accounts": debt_accounts,
        "savings_accounts_total": savings_accounts_total,
        "sinking_funds_total": sinking_funds_total,
        "total_savings": total_savings,
        "total_debt": total_debt,
        "total_debt_min_payment": total_debt_min_payment,
        "net_savings_position": net_savings_position,
        "recent_transactions": recent_transactions,
        "pie_charts": pie_charts,
    }
