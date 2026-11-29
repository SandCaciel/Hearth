"""Mealie v3 REST API integration with per-household isolation, deep links, and household sync."""
from __future__ import annotations

import hashlib
import logging
import random
from typing import Any

import httpx
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

_TOKEN_IDENTITY_CACHE: dict[str, tuple[str, str]] = {}


def _base_url() -> str:
    return (settings.MEALIE_BASE_URL or "https://mealie.caciel.net").rstrip("/")


def _headers_for_token(token: str) -> dict[str, str]:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _get_token_identity(token: str) -> tuple[str, str]:
    """Return (group_slug, household_slug) for a Mealie token via /api/users/self."""
    if not token:
        return "default", ""
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if key in _TOKEN_IDENTITY_CACHE:
        return _TOKEN_IDENTITY_CACHE[key]
    base = _base_url()
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.get(f"{base}/api/users/self", headers=_headers_for_token(token))
            if resp.status_code == 200:
                data = resp.json()
                group_slug = (data.get("groupSlug") or "default").strip() or "default"
                hh_slug = (data.get("householdSlug") or "").strip().lower()
                _TOKEN_IDENTITY_CACHE[key] = (group_slug, hh_slug)
                return group_slug, hh_slug
    except Exception as exc:
        logger.debug("Mealie token identity lookup failed: %s", exc)
    return "default", ""


def _resolve_household_mealie_auth(household) -> tuple[str, str, bool]:
    """
    Return (token, group_slug, matches_household).
    Prevents a global admin token bound to one Mealie household (e.g., CrabShack)
    from leaking its shopping lists/meal plans into other Hearth households.
    """
    custom_tok = (getattr(household, "mealie_api_token", "") or "").strip()
    if custom_tok:
        group_slug, _ = _get_token_identity(custom_tok)
        return custom_tok, group_slug, True

    global_tok = (settings.MEALIE_API_KEY or "").strip()
    if not global_tok:
        return "", "default", False

    group_slug, token_hh_slug = _get_token_identity(global_tok)
    expected = ((getattr(household, "mealie_household_slug", "") or household.slug) or "").strip().lower()
    matches = bool(token_hh_slug and expected and token_hh_slug == expected)
    return global_tok, group_slug, matches


def sync_user_mealie_household(email: str, household_slug: str) -> bool:
    """Best-effort sync via Mealie Admin API to align Authentik `household:<slug>` with Mealie."""
    if not settings.MEALIE_API_KEY or not email or not household_slug:
        return False
    base = _base_url()
    headers = _headers_for_token(settings.MEALIE_API_KEY)
    try:
        with httpx.Client(timeout=8.0) as client:
            hh_resp = client.get(f"{base}/api/admin/households?perPage=100", headers=headers)
            if hh_resp.status_code != 200:
                return False
            households = hh_resp.json().get("items", [])
            target_hh = next(
                (
                    h
                    for h in households
                    if (h.get("slug") or "").lower() == household_slug.lower()
                    or (h.get("name") or "").lower() == household_slug.lower()
                ),
                None,
            )
            if not target_hh:
                create_resp = client.post(
                    f"{base}/api/admin/households",
                    headers=headers,
                    json={"name": household_slug.replace("-", " ").title()},
                )
                if create_resp.status_code in (200, 201):
                    target_hh = create_resp.json()
            if not target_hh or not target_hh.get("id"):
                return False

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
    """Fetch today's meal plan and upcoming 7-day plan for this household."""
    base = _base_url()
    token, group_slug, matches = _resolve_household_mealie_auth(household)
    links = {
        "recipes_url": f"{base}/g/{group_slug}/",
        "planner_url": f"{base}/household/mealplan/planner/view",
        "tokens_url": f"{base}/user/profile/api-tokens",
    }
    if not token or not matches:
        return {
            "connected": False,
            "needs_household_token": bool(token and not matches),
            "today": None,
            "week": [],
            **links,
        }

    headers = _headers_for_token(token)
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
            slug = rec.get("slug") or ""
            today_meal = {
                "title": first.get("title") or rec.get("name") or "Planned Meal",
                "slug": slug,
                "total_time": rec.get("totalTime") or rec.get("prepTime") or "",
                "servings": rec.get("recipeServings") or "",
                "entry_type": first.get("entryType") or "dinner",
                "url": f"{base}/g/{group_slug}/r/{slug}" if slug else links["planner_url"],
            }
        return {"connected": True, "needs_household_token": False, "today": today_meal, "week": week_items[:7], **links}
    except Exception as exc:
        logger.debug("Mealie mealplan fetch failed: %s", exc)
        return {"connected": False, "needs_household_token": False, "today": None, "week": [], **links}


def get_recent_recipes(household, limit: int = 6) -> list[dict[str, Any]]:
    """Return clickable Mealie recipes from the shared Mealie group."""
    base = _base_url()
    token, group_slug, _ = _resolve_household_mealie_auth(household)
    if not token:
        return []
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.get(
                f"{base}/api/recipes",
                headers=_headers_for_token(token),
                params={"perPage": limit},
            )
            if resp.status_code != 200:
                return []
            items = resp.json().get("items", [])
            return [
                {
                    "id": r.get("id"),
                    "name": r.get("name"),
                    "slug": r.get("slug"),
                    "total_time": r.get("totalTime") or r.get("prepTime") or "",
                    "url": f"{base}/g/{group_slug}/r/{r.get('slug')}" if r.get("slug") else f"{base}/g/{group_slug}/",
                }
                for r in items
                if r.get("slug")
            ]
    except Exception as exc:
        logger.debug("Mealie recent recipes failed: %s", exc)
        return []


def get_random_recipe(household, tag: str | None = None) -> dict[str, Any] | None:
    base = _base_url()
    token, group_slug, _ = _resolve_household_mealie_auth(household)
    if not token:
        return None
    try:
        with httpx.Client(timeout=8.0) as client:
            params: dict[str, Any] = {"perPage": 40}
            if tag and tag != "all":
                params["tags"] = tag
            resp = client.get(f"{base}/api/recipes", headers=_headers_for_token(token), params=params)
            if resp.status_code != 200:
                return None
            items = resp.json().get("items", [])
            if not items:
                return None
            pick = random.choice(items)
            slug = pick.get("slug")
            return {
                "id": pick.get("id"),
                "name": pick.get("name"),
                "slug": slug,
                "total_time": pick.get("totalTime") or pick.get("prepTime") or "",
                "servings": pick.get("recipeServings") or "",
                "url": f"{base}/g/{group_slug}/r/{slug}" if slug else f"{base}/g/{group_slug}/",
            }
    except Exception as exc:
        logger.debug("Mealie random recipe failed: %s", exc)
        return None


def get_shopping_lists(household) -> dict[str, Any]:
    base = _base_url()
    token, group_slug, matches = _resolve_household_mealie_auth(household)
    links = {
        "create_list_url": f"{base}/household/shopping/lists",
        "recipes_url": f"{base}/g/{group_slug}/",
        "tokens_url": f"{base}/user/profile/api-tokens",
    }
    if not token or not matches:
        return {
            "connected": False,
            "needs_household_token": bool(token and not matches),
            "list_id": None,
            "list_name": "",
            "list_url": links["create_list_url"],
            "lists": [],
            "items": [],
            **links,
        }
    headers = _headers_for_token(token)
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.get(f"{base}/api/households/shopping/lists", headers=headers, params={"perPage": 20})
            if resp.status_code != 200:
                return {
                    "connected": False,
                    "needs_household_token": False,
                    "list_id": None,
                    "list_name": "",
                    "list_url": links["create_list_url"],
                    "lists": [],
                    "items": [],
                    **links,
                }
            raw_lists = resp.json().get("items", [])
            if not raw_lists:
                return {
                    "connected": True,
                    "needs_household_token": False,
                    "list_id": None,
                    "list_name": "No shopping lists yet",
                    "list_url": links["create_list_url"],
                    "lists": [],
                    "items": [],
                    **links,
                }
            lists_summary = [
                {
                    "id": lst.get("id"),
                    "name": lst.get("name") or "Shopping List",
                    "url": f"{base}/household/shopping/lists/{lst.get('id')}",
                }
                for lst in raw_lists
            ]
            first = raw_lists[0]
            detail_resp = client.get(f"{base}/api/households/shopping/lists/{first['id']}", headers=headers)
            detail = detail_resp.json() if detail_resp.status_code == 200 else first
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
                "needs_household_token": False,
                "list_id": first.get("id"),
                "list_name": first.get("name") or "Shopping List",
                "list_url": f"{base}/household/shopping/lists/{first.get('id')}",
                "lists": lists_summary,
                "items": items,
                **links,
            }
    except Exception as exc:
        logger.debug("Mealie shopping list fetch failed: %s", exc)
        return {
            "connected": False,
            "needs_household_token": False,
            "list_id": None,
            "list_name": "",
            "list_url": links["create_list_url"],
            "lists": [],
            "items": [],
            **links,
        }


def toggle_shopping_item(household, item_id: str, checked: bool) -> bool:
    base = _base_url()
    token, _, matches = _resolve_household_mealie_auth(household)
    if not token or not matches or not item_id:
        return False
    headers = _headers_for_token(token)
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
