"""Mealie v3 REST API integration (recipes, meal plans, shopping lists, and household sync)."""
from __future__ import annotations

import logging
import random
from typing import Any

import httpx
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)


def _mealie_headers(household=None) -> dict[str, str]:
    token = ""
    if household and getattr(household, "mealie_api_token", ""):
        token = household.mealie_api_token
    else:
        token = settings.MEALIE_API_KEY
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _base_url() -> str:
    return (settings.MEALIE_BASE_URL or "https://mealie.caciel.net").rstrip("/")


def sync_user_mealie_household(email: str, household_slug: str) -> bool:
    """Best-effort sync via Mealie Admin API to align Authentik `household:<slug>` with Mealie."""
    if not settings.MEALIE_API_KEY or not email or not household_slug:
        return False
    base = _base_url()
    headers = _mealie_headers()
    try:
        with httpx.Client(timeout=8.0) as client:
            # Find or create Mealie household
            hh_resp = client.get(f"{base}/api/admin/households?perPage=100", headers=headers)
            if hh_resp.status_code != 200:
                return False
            households = hh_resp.json().get("items", [])
            target_hh = next(
                (h for h in households if (h.get("slug") or "").lower() == household_slug.lower() or (h.get("name") or "").lower() == household_slug.lower()),
                None,
            )
            if not target_hh:
                create_resp = client.post(
                    f"{base}/api/admin/households",
                    headers=headers,
                    json={"name": household_slug.capitalize()},
                )
                if create_resp.status_code in (200, 201):
                    target_hh = create_resp.json()
            if not target_hh or not target_hh.get("id"):
                return False

            # Locate user by email
            u_resp = client.get(f"{base}/api/admin/users?perPage=200", headers=headers)
            if u_resp.status_code != 200:
                return False
            users = u_resp.json().get("items", [])
            m_user = next((u for u in users if (u.get("email") or "").lower() == email.lower()), None)
            if m_user and m_user.get("householdId") != target_hh["id"]:
                client.put(
                    f"{base}/api/admin/users/{m_user['id']}",
                    headers=headers,
                    json={
                        "id": m_user["id"],
                        "username": m_user.get("username"),
                        "email": m_user.get("email"),
                        "fullName": m_user.get("fullName") or m_user.get("username"),
                        "group": m_user.get("group"),
                        "household": target_hh.get("name"),
                    },
                )
            return True
    except Exception as exc:
        logger.debug("Mealie household sync skipped: %s", exc)
        return False


def get_today_and_week_meals(household) -> dict[str, Any]:
    """Fetch today's meal plan and upcoming 7-day plan from Mealie."""
    base = _base_url()
    headers = _mealie_headers(household)
    if not headers.get("Authorization"):
        return {"connected": False, "today": None, "week": []}
    today = timezone.localdate()
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.get(f"{base}/api/households/mealplans/today", headers=headers)
            today_items = resp.json() if resp.status_code == 200 else []
            week_resp = client.get(
                f"{base}/api/households/mealplans",
                headers=headers,
                params={"start_date": today.isoformat(), "perPage": 14},
            )
            week_items = week_resp.json().get("items", []) if week_resp.status_code == 200 else []
        today_meal = None
        if isinstance(today_items, list) and today_items:
            first = today_items[0]
            rec = first.get("recipe") or {}
            today_meal = {
                "title": first.get("title") or rec.get("name") or "Planned Meal",
                "slug": rec.get("slug") or "",
                "total_time": rec.get("totalTime") or rec.get("prepTime") or "",
                "servings": rec.get("recipeServings") or "",
                "entry_type": first.get("entryType") or "dinner",
                "url": f"{base}/g/home/r/{rec.get('slug')}" if rec.get("slug") else base,
            }
        return {"connected": True, "today": today_meal, "week": week_items[:7]}
    except Exception as exc:
        logger.debug("Mealie mealplan fetch failed: %s", exc)
        return {"connected": False, "today": None, "week": []}


def get_random_recipe(household, tag: str | None = None) -> dict[str, Any] | None:
    base = _base_url()
    headers = _mealie_headers(household)
    if not headers.get("Authorization"):
        return None
    try:
        with httpx.Client(timeout=8.0) as client:
            params: dict[str, Any] = {"perPage": 40}
            if tag and tag != "all":
                params["tags"] = tag
            resp = client.get(f"{base}/api/recipes", headers=headers, params=params)
            if resp.status_code != 200:
                return None
            items = resp.json().get("items", [])
            if not items:
                return None
            pick = random.choice(items)
            return {
                "id": pick.get("id"),
                "name": pick.get("name"),
                "slug": pick.get("slug"),
                "total_time": pick.get("totalTime") or pick.get("prepTime") or "",
                "servings": pick.get("recipeServings") or "",
                "url": f"{base}/g/home/r/{pick.get('slug')}" if pick.get("slug") else base,
            }
    except Exception as exc:
        logger.debug("Mealie random recipe failed: %s", exc)
        return None


def get_shopping_lists(household) -> dict[str, Any]:
    base = _base_url()
    headers = _mealie_headers(household)
    if not headers.get("Authorization"):
        return {"connected": False, "list_id": None, "list_name": "", "items": []}
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.get(f"{base}/api/households/shopping/lists", headers=headers, params={"perPage": 10})
            if resp.status_code != 200:
                return {"connected": False, "list_id": None, "list_name": "", "items": []}
            lists = resp.json().get("items", [])
            if not lists:
                return {"connected": True, "list_id": None, "list_name": "No active list", "items": []}
            lst = lists[0]
            detail_resp = client.get(f"{base}/api/households/shopping/lists/{lst['id']}", headers=headers)
            detail = detail_resp.json() if detail_resp.status_code == 200 else lst
            items = [
                {
                    "id": it.get("id"),
                    "display": it.get("display") or it.get("note") or (it.get("food") or {}).get("name") or "Item",
                    "checked": bool(it.get("checked")),
                    "quantity": it.get("quantity") or 1,
                    "food_id": (it.get("food") or {}).get("id") or "",
                    "label": ((it.get("label") or {}).get("name")) or "General",
                }
                for it in detail.get("listItems", [])
            ]
            return {
                "connected": True,
                "list_id": lst.get("id"),
                "list_name": lst.get("name") or "Shopping List",
                "items": items,
            }
    except Exception as exc:
        logger.debug("Mealie shopping list fetch failed: %s", exc)
        return {"connected": False, "list_id": None, "list_name": "", "items": []}


def toggle_shopping_item(household, item_id: str, checked: bool) -> bool:
    base = _base_url()
    headers = _mealie_headers(household)
    if not headers.get("Authorization") or not item_id:
        return False
    try:
        with httpx.Client(timeout=8.0) as client:
            cur = client.get(f"{base}/api/households/shopping/items/{item_id}", headers=headers)
            if cur.status_code != 200:
                return False
            payload = cur.json()
            payload["checked"] = checked
            upd = client.put(f"{base}/api/households/shopping/items/{item_id}", headers=headers, json=payload)
            return upd.status_code in (200, 204)
    except Exception as exc:
        logger.debug("Mealie shopping item toggle failed: %s", exc)
        return False
