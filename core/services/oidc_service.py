"""Authentik OIDC integration with multi-household `household:<slug>` provisioning."""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlencode

import httpx
from django.conf import settings
from django.utils.text import slugify

from core.models import Household, HouseholdMembership, User, seed_household_defaults
from core.services.mealie_service import sync_user_mealie_household

logger = logging.getLogger(__name__)

_OIDC_DISCOVERY_CACHE: dict[str, dict[str, Any]] = {}


def get_oidc_discovery() -> dict[str, Any]:
    issuer = (settings.OIDC_ISSUER_URL or "").rstrip("/")
    if not issuer:
        raise ValueError("OIDC_ISSUER_URL is not configured")
    if issuer in _OIDC_DISCOVERY_CACHE:
        return _OIDC_DISCOVERY_CACHE[issuer]
    url = f"{issuer}/.well-known/openid-configuration"
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(url)
        resp.raise_for_status()
        data = resp.json()
    _OIDC_DISCOVERY_CACHE[issuer] = data
    return data


def build_oidc_authorize_url(redirect_uri: str, state: str) -> str:
    disc = get_oidc_discovery()
    params = {
        "client_id": settings.OIDC_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": settings.OIDC_SCOPES or "openid email profile groups",
        "state": state,
    }
    return f"{disc['authorization_endpoint']}?{urlencode(params)}"


def _humanize_household_name(slug: str) -> str:
    if slug.lower() == "crabshack":
        return "CrabShack"
    if slug.lower() == "sanderson":
        return "Sanderson"
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", slug) if part) or "Household"


def sync_user_from_oidc_userinfo(userinfo: dict[str, Any]) -> tuple[User, list[Household]]:
    """Create/update User from Authentik OIDC claims and sync `household:<slug>` memberships."""
    sub = str(userinfo.get("sub") or "").strip()
    email = str(userinfo.get("email") or "").strip().lower()
    preferred = str(userinfo.get("preferred_username") or "").strip()
    name = str(userinfo.get("name") or "").strip()
    given = str(userinfo.get("given_name") or "").strip()
    family = str(userinfo.get("family_name") or "").strip()

    if not given and name:
        parts = name.split(" ", 1)
        given = parts[0]
        if len(parts) > 1 and not family:
            family = parts[1]

    groups_claim = settings.OIDC_GROUPS_CLAIM or "groups"
    raw_groups = userinfo.get(groups_claim) or []
    if isinstance(raw_groups, str):
        raw_groups = [g.strip() for g in raw_groups.split(",") if g.strip()]
    groups = [str(g).strip() for g in raw_groups if str(g).strip()]
    groups_lower = {g.lower(): g for g in groups}

    is_admin = (
        (settings.OIDC_ADMIN_GROUP.lower() in groups_lower)
        or (email and email == settings.HEARTH_ADMIN_EMAIL)
    )
    has_user_group = (settings.OIDC_USER_GROUP.lower() in groups_lower) or is_admin

    prefix = (settings.OIDC_HOUSEHOLD_PREFIX or "household:").lower()
    household_groups = [g for g in groups if g.lower().startswith(prefix)]

    # Locate or create user
    user = None
    if sub:
        user = User.objects.filter(oidc_sub=sub).first()
    if not user and email:
        user = User.objects.filter(email__iexact=email).first()
    if not user:
        base_username = slugify(preferred or (email.split("@")[0] if email else "hearth-user")) or "hearth-user"
        username = base_username
        idx = 1
        while User.objects.filter(username=username).exists():
            idx += 1
            username = f"{base_username}-{idx}"
        user = User(username=username, email=email)
        user.set_unusable_password()

    if sub:
        user.oidc_sub = sub
    if email:
        user.email = email
    if given:
        user.first_name = given[:150]
    if family:
        user.last_name = family[:150]

    user.is_staff = is_admin
    user.is_superuser = is_admin
    if is_admin or has_user_group or household_groups:
        user.is_approved = True
    user.save()

    synced_households: list[Household] = []
    for raw_grp in household_groups:
        raw_slug = raw_grp[len(prefix):].strip()
        hh_slug = slugify(raw_slug)
        if not hh_slug:
            continue
        hh, _ = Household.objects.get_or_create(
            slug=hh_slug,
            defaults={
                "name": _humanize_household_name(raw_slug),
                "authentik_group": raw_grp,
                "mealie_household_slug": hh_slug,
            },
        )
        if not hh.authentik_group:
            hh.authentik_group = raw_grp
            hh.save(update_fields=["authentik_group"])
        seed_household_defaults(hh)
        membership, created = HouseholdMembership.objects.get_or_create(
            user=user,
            household=hh,
            defaults={"role": HouseholdMembership.ROLE_ADMIN if is_admin else HouseholdMembership.ROLE_MEMBER},
        )
        if not created and is_admin and membership.role != HouseholdMembership.ROLE_ADMIN:
            membership.role = HouseholdMembership.ROLE_ADMIN
            membership.save(update_fields=["role"])
        synced_households.append(hh)
        if email:
            sync_user_mealie_household(email, hh_slug)

    return user, synced_households


def exchange_code_and_login(code: str, redirect_uri: str) -> tuple[User, list[Household]]:
    disc = get_oidc_discovery()
    with httpx.Client(timeout=12.0) as client:
        token_resp = client.post(
            disc["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": settings.OIDC_CLIENT_ID,
                "client_secret": settings.OIDC_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
            },
        )
        token_resp.raise_for_status()
        tokens = token_resp.json()
        access_token = tokens.get("access_token")
        if not access_token:
            raise ValueError("Missing access_token from Authentik")
        ui_resp = client.get(
            disc["userinfo_endpoint"],
            headers={"Authorization": f"Bearer {access_token}"},
        )
        ui_resp.raise_for_status()
        userinfo = ui_resp.json()
    return sync_user_from_oidc_userinfo(userinfo)
