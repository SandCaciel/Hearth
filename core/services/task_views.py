"""View-data builders for Tasks: Category grouping, Year/Month/Days Gantt, Month Calendar, and edit serialization."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any

from core.models import BudgetCategory, CalendarEvent, WorkItem


def build_category_groups(
    tasks: list[WorkItem], categories: list[BudgetCategory]
) -> tuple[list[dict[str, Any]], list[BudgetCategory]]:
    """Split tasks into per-category sections plus Uncategorized; return (active_groups, empty_categories)."""
    by_cat: dict[int | None, list[WorkItem]] = {}
    for t in tasks:
        by_cat.setdefault(t.budget_category_id, []).append(t)

    groups: list[dict[str, Any]] = []
    empty_cats: list[BudgetCategory] = []
    seen_ids: set[int] = set()

    for cat in categories:
        seen_ids.add(cat.id)
        items = by_cat.get(cat.id, [])
        if not items:
            empty_cats.append(cat)
            continue
        open_tasks = [t for t in items if not t.is_completed]
        done_tasks = [t for t in items if t.is_completed][:10]
        groups.append(
            {
                "id": cat.id,
                "name": cat.name,
                "color": cat.color,
                "open_tasks": open_tasks,
                "done_tasks": done_tasks,
                "total_open": len(open_tasks),
                "has_tasks": True,
            }
        )

    uncat_items = [t for cid, items in by_cat.items() if cid is None or cid not in seen_ids for t in items]
    if uncat_items:
        open_uncat = [t for t in uncat_items if not t.is_completed]
        done_uncat = [t for t in uncat_items if t.is_completed][:10]
        groups.append(
            {
                "id": None,
                "name": "Uncategorized",
                "color": "#94A3B8",
                "open_tasks": open_uncat,
                "done_tasks": done_uncat,
                "total_open": len(open_uncat),
                "has_tasks": True,
            }
        )

    return groups, empty_cats


def build_gantt_data(
    tasks: list[WorkItem],
    categories: list[BudgetCategory],
    zoom: str,
    year: int,
    month: int,
    day_iso: str,
    today: date,
) -> dict[str, Any]:
    """Build Year (12 months), Month (1..N days), or Days (7-day week) Gantt timeline grouped by category."""
    zoom = zoom if zoom in ("year", "month", "days") else "year"
    year = max(2020, min(2040, int(year)))
    month = max(1, min(12, int(month)))

    if zoom == "month":
        days_in_m = calendar.monthrange(year, month)[1]
        win_start = date(year, month, 1)
        win_end = date(year, month, days_in_m)
        title_label = win_start.strftime("%B %Y")
        prev_m = month - 1 if month > 1 else 12
        prev_y = year if month > 1 else year - 1
        next_m = month + 1 if month < 12 else 1
        next_y = year if month < 12 else year + 1
        prev_params = f"zoom=month&year={prev_y}&month={prev_m}"
        next_params = f"zoom=month&year={next_y}&month={next_m}"
        columns = [
            {
                "label": str(d),
                "sublabel": date(year, month, d).strftime("%a")[:2],
                "iso": date(year, month, d).isoformat(),
                "is_current": date(year, month, d) == today,
                "is_weekend": date(year, month, d).weekday() >= 5,
                "drill_params": f"zoom=days&day={date(year, month, d).isoformat()}",
            }
            for d in range(1, days_in_m + 1)
        ]
    elif zoom == "days":
        try:
            anchor = date.fromisoformat(day_iso) if day_iso else today
        except ValueError:
            anchor = today
        # Start on Monday if defaulting to today's week, else anchor directly
        win_start = anchor - timedelta(days=anchor.weekday()) if not day_iso else anchor
        win_end = win_start + timedelta(days=6)
        title_label = f"{win_start.strftime('%b %d')} – {win_end.strftime('%b %d, %Y')}"
        prev_params = f"zoom=days&day={(win_start - timedelta(days=7)).isoformat()}"
        next_params = f"zoom=days&day={(win_start + timedelta(days=7)).isoformat()}"
        columns = [
            {
                "label": (win_start + timedelta(days=i)).strftime("%a %b %d"),
                "sublabel": "",
                "iso": (win_start + timedelta(days=i)).isoformat(),
                "is_current": (win_start + timedelta(days=i)) == today,
                "is_weekend": (win_start + timedelta(days=i)).weekday() >= 5,
                "drill_params": "",
            }
            for i in range(7)
        ]
    else:
        zoom = "year"
        win_start = date(year, 1, 1)
        win_end = date(year, 12, 31)
        title_label = str(year)
        prev_params = f"zoom=year&year={year - 1}"
        next_params = f"zoom=year&year={year + 1}"
        columns = [
            {
                "label": date(year, m, 1).strftime("%b"),
                "sublabel": "",
                "iso": date(year, m, 1).isoformat(),
                "is_current": (year == today.year and m == today.month),
                "is_weekend": False,
                "drill_params": f"zoom=month&year={year}&month={m}",
            }
            for m in range(1, 13)
        ]

    total_days = (win_end - win_start).days + 1
    today_line_pct = None
    if win_start <= today <= win_end:
        today_line_pct = round((((today - win_start).days + 0.5) / total_days) * 100, 2)

    cat_lookup: dict[int | None, dict[str, Any]] = {
        c.id: {"id": c.id, "name": c.name, "color": c.color, "rows": []} for c in categories
    }
    uncat_rows: list[dict[str, Any]] = []

    min_width = round(max(2.5, (1 / total_days) * 100), 2)
    for t in tasks:
        s = t.start_date or t.due_date
        e = t.due_date or s
        if not s:
            if zoom == "year":
                s = e = today
            else:
                continue
        if e < s:
            s, e = e, s
        if e < win_start or s > win_end:
            continue

        cs = max(s, win_start)
        ce = min(e, win_end)
        left_pct = round(((cs - win_start).days / total_days) * 100, 2)
        span_days = (ce - cs).days + 1
        width_pct = round(max(min_width, min(100.0 - left_pct, (span_days / total_days) * 100)), 2)

        date_label = (
            s.strftime("%b %d")
            if s == e
            else f"{s.strftime('%b %d')}–{e.strftime('%b %d')}"
        )
        row_obj = {
            "task": t,
            "left_pct": left_pct,
            "width_pct": width_pct,
            "date_label": date_label,
        }
        if t.budget_category_id and t.budget_category_id in cat_lookup:
            cat_lookup[t.budget_category_id]["rows"].append(row_obj)
        else:
            uncat_rows.append(row_obj)

    gantt_groups = [g for g in cat_lookup.values() if g["rows"]]
    if uncat_rows:
        gantt_groups.append({"id": None, "name": "Uncategorized", "color": "#94A3B8", "rows": uncat_rows})

    return {
        "zoom": zoom,
        "year": year,
        "month": month,
        "win_start": win_start.isoformat(),
        "win_end": win_end.isoformat(),
        "title_label": title_label,
        "prev_params": prev_params,
        "next_params": next_params,
        "columns": columns,
        "col_count": len(columns),
        "today_line_pct": today_line_pct,
        "gantt_groups": gantt_groups,
    }


def build_calendar_month(
    tasks: list[WorkItem],
    events: list[CalendarEvent],
    year: int,
    month: int,
    today: date,
) -> dict[str, Any]:
    """Build Sun–Sat monthly calendar grid combining WorkItems and Google Calendar events."""
    year = max(2020, min(2040, int(year)))
    month = max(1, min(12, int(month)))
    first = date(year, month, 1)
    prev_m = month - 1 if month > 1 else 12
    prev_y = year if month > 1 else year - 1
    next_m = month + 1 if month < 12 else 1
    next_y = year if month < 12 else year + 1

    cal = calendar.Calendar(firstweekday=6)  # Sunday first
    month_dates = cal.monthdatescalendar(year, month)
    grid_start = month_dates[0][0]
    grid_end = month_dates[-1][-1]

    day_tasks: dict[str, list[dict[str, Any]]] = {}
    for t in tasks:
        due = t.due_date or t.start_date
        if not due:
            continue
        start = t.start_date or due
        if due < start:
            start, due = due, start
        span = (due - start).days
        dates_for_task = (
            [start + timedelta(days=i) for i in range(span + 1)] if span <= 14 else [due]
        )
        cat_color = t.budget_category.color if t.budget_category else "#F59E0B"
        cat_name = t.budget_category.name if t.budget_category else "General"
        att_count = len(list(t.attachments.all()))
        has_notes = bool(t.notes and t.notes.strip())
        for d in dates_for_task:
            if d < grid_start or d > grid_end:
                continue
            iso = d.isoformat()
            day_tasks.setdefault(iso, []).append(
                {
                    "id": t.id,
                    "title": t.title,
                    "color": cat_color,
                    "category": cat_name,
                    "completed": t.is_completed,
                    "is_due": d == due,
                    "time": t.due_time.strftime("%I:%M %p").lstrip("0") if t.due_time else "",
                    "cost": str(t.estimated_cost) if t.estimated_cost else "",
                    "has_notes": has_notes,
                    "attachment_count": att_count,
                }
            )

    day_events: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        if ev.source_work_item_id:
            continue
        d = ev.start_at.date()
        if d < grid_start or d > grid_end:
            continue
        iso = d.isoformat()
        day_events.setdefault(iso, []).append(
            {
                "id": ev.id,
                "title": ev.title,
                "time": "All day" if ev.all_day else ev.start_at.strftime("%I:%M %p").lstrip("0"),
                "location": ev.location,
            }
        )

    weeks = []
    day_map_json: dict[str, dict[str, Any]] = {}
    for week in month_dates:
        row = []
        for d in week:
            iso = d.isoformat()
            t_list = day_tasks.get(iso, [])
            e_list = day_events.get(iso, [])
            cell = {
                "day": d.day,
                "iso": iso,
                "label": d.strftime("%a, %b %d"),
                "in_month": d.month == month,
                "is_today": d == today,
                "tasks": t_list,
                "events": e_list,
            }
            row.append(cell)
            day_map_json[iso] = cell
        weeks.append(row)

    selected_default = today.isoformat() if (today.year == year and today.month == month) else first.isoformat()
    return {
        "year": year,
        "month": month,
        "month_label": first.strftime("%B %Y"),
        "prev_year": prev_y,
        "prev_month": prev_m,
        "next_year": next_y,
        "next_month": next_m,
        "selected_default": selected_default,
        "weeks": weeks,
        "day_map_json": day_map_json,
    }


def serialize_tasks_for_edit(tasks: list[WorkItem]) -> dict[str, dict[str, Any]]:
    """Return a clean ID-keyed dict of tasks for safe Alpine edit modal binding via json_script."""
    out: dict[str, dict[str, Any]] = {}
    for t in tasks:
        out[str(t.id)] = {
            "id": t.id,
            "title": t.title,
            "notes": t.notes,
            "status": t.status,
            "priority": t.priority,
            "start_date": t.start_date.isoformat() if t.start_date else "",
            "due_date": t.due_date.isoformat() if t.due_date else "",
            "due_time": t.due_time.strftime("%H:%M") if t.due_time else "",
            "rrule": t.rrule,
            "estimated_cost": str(t.estimated_cost) if t.estimated_cost is not None else "",
            "category_id": str(t.budget_category_id) if t.budget_category_id else "",
            "parent_id": str(t.parent_id) if t.parent_id else "",
            "scope": t.scope,
            "sync_to_google_calendar": bool(t.sync_to_google_calendar),
            "is_bill": bool(t.recurring_bill_id),
            "is_debt": bool(t.recurring_bill_id and t.recurring_bill.debt_account_id),
            "has_notes": bool(t.notes and t.notes.strip()),
            "attachments": [
                {
                    "id": a.id,
                    "name": a.original_name,
                    "url": f"/tasks/attachments/{a.id}/download/",
                    "size_kb": max(1, round(a.size_bytes / 1024)),
                }
                for a in t.attachments.all()
            ],
        }
    return out
