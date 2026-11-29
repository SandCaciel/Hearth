"""Two-way Google Calendar synchronization + optional .ics read-only feed support."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any
from urllib.parse import urlencode

import httpx
from django.conf import settings
from django.utils import timezone

from core.models import CalendarEvent, GoogleCalendarConnection, WorkItem

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_CALENDAR_API = "https://www.googleapis.com/calendar/v3"
CALENDAR_SCOPES = "https://www.googleapis.com/auth/calendar.events https://www.googleapis.com/auth/calendar.readonly"


def build_google_calendar_auth_url(redirect_uri: str, state: str) -> str:
    params = {
        "client_id": settings.GOOGLE_CALENDAR_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": CALENDAR_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def exchange_google_calendar_code(code: str, redirect_uri: str) -> dict[str, Any]:
    with httpx.Client(timeout=12.0) as client:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.GOOGLE_CALENDAR_CLIENT_ID,
                "client_secret": settings.GOOGLE_CALENDAR_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        resp.raise_for_status()
        return resp.json()


def refresh_google_token_if_needed(conn: GoogleCalendarConnection) -> str | None:
    if not conn.access_token and not conn.refresh_token:
        return None
    if conn.access_token and conn.token_expires_at and conn.token_expires_at > timezone.now() + timedelta(minutes=2):
        return conn.access_token
    if not conn.refresh_token or not settings.GOOGLE_CALENDAR_CLIENT_ID:
        return conn.access_token or None

    with httpx.Client(timeout=12.0) as client:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": settings.GOOGLE_CALENDAR_CLIENT_ID,
                "client_secret": settings.GOOGLE_CALENDAR_CLIENT_SECRET,
                "refresh_token": conn.refresh_token,
                "grant_type": "refresh_token",
            },
        )
        if resp.status_code != 200:
            logger.warning("Failed to refresh Google Calendar token: %s", resp.text[:200])
            return conn.access_token or None
        data = resp.json()
        conn.access_token = data.get("access_token", conn.access_token)
        expires_in = int(data.get("expires_in") or 3600)
        conn.token_expires_at = timezone.now() + timedelta(seconds=expires_in)
        conn.save(update_fields=["access_token", "token_expires_at"])
        return conn.access_token


def _parse_google_dt(obj: dict[str, Any]) -> tuple[datetime, bool]:
    if "dateTime" in obj:
        dt = datetime.fromisoformat(obj["dateTime"].replace("Z", "+00:00"))
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt, dt_timezone.utc)
        return dt, False
    d_str = obj.get("date")
    dt = datetime.strptime(d_str, "%Y-%m-%d").replace(tzinfo=dt_timezone.utc)
    return dt, True


def _parse_ics_events(ics_text: str) -> list[dict[str, Any]]:
    """Lightweight RFC 5545 VEVENT parser for read-only ICS calendar fallback."""
    events: list[dict[str, Any]] = []
    cur: dict[str, str] | None = None
    unfolded = ics_text.replace("\r\n ", "").replace("\r\n\t", "").replace("\n ", "")
    for line in unfolded.splitlines():
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT" and cur is not None:
            uid = cur.get("UID") or f"ics-{len(events)}"
            dt_raw = cur.get("DTSTART", "")
            if dt_raw:
                all_day = len(dt_raw) == 8
                try:
                    if all_day:
                        dt = datetime.strptime(dt_raw, "%Y%m%d").replace(tzinfo=dt_timezone.utc)
                    elif dt_raw.endswith("Z"):
                        dt = datetime.strptime(dt_raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt_timezone.utc)
                    else:
                        dt = datetime.strptime(dt_raw[:15], "%Y%m%dT%H%M%S").replace(tzinfo=dt_timezone.utc)
                    events.append(
                        {
                            "google_event_id": uid[:255],
                            "title": cur.get("SUMMARY", "Calendar Event")[:255],
                            "description": cur.get("DESCRIPTION", ""),
                            "location": cur.get("LOCATION", "")[:255],
                            "start_at": dt,
                            "end_at": None,
                            "all_day": all_day,
                            "html_link": "",
                        }
                    )
                except ValueError:
                    pass
            cur = None
        elif cur is not None and ":" in line:
            k, v = line.split(":", 1)
            cur[k.split(";")[0].upper()] = v.strip()
    return events


def pull_google_events(conn: GoogleCalendarConnection) -> int:
    """Pull upcoming and recent events from Google Calendar (or ICS URL fallback) into CalendarEvent."""
    if not conn.sync_enabled:
        return 0
    count = 0
    token = refresh_google_token_if_needed(conn)
    if token:
        now = timezone.now()
        time_min = (now - timedelta(days=14)).isoformat()
        time_max = (now + timedelta(days=90)).isoformat()
        cal_id = conn.calendar_id or "primary"
        with httpx.Client(timeout=12.0) as client:
            resp = client.get(
                f"{GOOGLE_CALENDAR_API}/calendars/{cal_id}/events",
                headers={"Authorization": f"Bearer {token}"},
                params={
                    "timeMin": time_min,
                    "timeMax": time_max,
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "maxResults": 100,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("items", [])

        for item in items:
            ev_id = item.get("id")
            if not ev_id or item.get("status") == "cancelled":
                continue
            start_at, all_day = _parse_google_dt(item.get("start") or {})
            end_at = None
            if item.get("end"):
                end_at, _ = _parse_google_dt(item["end"])
            linked_task = WorkItem.objects.filter(household=conn.household, google_event_id=ev_id).first()
            CalendarEvent.objects.update_or_create(
                household=conn.household,
                google_event_id=ev_id,
                defaults={
                    "connection": conn,
                    "title": (item.get("summary") or "Untitled Event")[:255],
                    "description": item.get("description") or "",
                    "location": (item.get("location") or "")[:255],
                    "start_at": start_at,
                    "end_at": end_at,
                    "all_day": all_day,
                    "html_link": item.get("htmlLink") or "",
                    "source_work_item": linked_task,
                },
            )
            count += 1
    elif conn.ics_feed_url:
        with httpx.Client(timeout=12.0) as client:
            resp = client.get(conn.ics_feed_url)
            resp.raise_for_status()
            for ev in _parse_ics_events(resp.text):
                CalendarEvent.objects.update_or_create(
                    household=conn.household,
                    google_event_id=ev["google_event_id"],
                    defaults={
                        "connection": conn,
                        "title": ev["title"],
                        "description": ev["description"],
                        "location": ev["location"],
                        "start_at": ev["start_at"],
                        "end_at": ev["end_at"],
                        "all_day": ev["all_day"],
                        "html_link": ev["html_link"],
                    },
                )
                count += 1

    conn.last_synced_at = timezone.now()
    conn.save(update_fields=["last_synced_at"])
    return count


def _work_item_to_google_payload(work_item: WorkItem) -> dict[str, Any]:
    prefix = "[Done] " if work_item.is_completed else ""
    summary = f"{prefix}{work_item.title}"[:255]
    desc_parts = [work_item.notes.strip()] if work_item.notes else []
    if work_item.estimated_cost:
        desc_parts.append(f"Estimated cost: ${work_item.estimated_cost}")
    desc_parts.append(f"Synced from Hearth ({work_item.household.name})")
    description = "\n".join(desc_parts)

    if work_item.due_time:
        start_dt = datetime.combine(work_item.due_date, work_item.due_time)
        tz_name = work_item.household.timezone or "America/Chicago"
        end_dt = start_dt + timedelta(hours=1)
        start_obj = {"dateTime": start_dt.isoformat(), "timeZone": tz_name}
        end_obj = {"dateTime": end_dt.isoformat(), "timeZone": tz_name}
    else:
        start_obj = {"date": work_item.due_date.isoformat()}
        end_obj = {"date": (work_item.due_date + timedelta(days=1)).isoformat()}

    return {
        "summary": summary,
        "description": description,
        "start": start_obj,
        "end": end_obj,
    }


def push_work_item_to_google(work_item: WorkItem) -> bool:
    """Create or update a Google Calendar event for a Hearth WorkItem."""
    if not work_item.sync_to_google_calendar or not work_item.due_date:
        return False
    conn = (
        GoogleCalendarConnection.objects.filter(household=work_item.household, sync_enabled=True)
        .exclude(access_token="")
        .first()
    )
    if not conn:
        return False
    token = refresh_google_token_if_needed(conn)
    if not token:
        return False

    cal_id = work_item.google_calendar_id or conn.calendar_id or "primary"
    payload = _work_item_to_google_payload(work_item)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    try:
        with httpx.Client(timeout=12.0) as client:
            if work_item.google_event_id:
                resp = client.patch(
                    f"{GOOGLE_CALENDAR_API}/calendars/{cal_id}/events/{work_item.google_event_id}",
                    headers=headers,
                    json=payload,
                )
                if resp.status_code == 404:
                    work_item.google_event_id = ""
                else:
                    resp.raise_for_status()
                    return True

            resp = client.post(
                f"{GOOGLE_CALENDAR_API}/calendars/{cal_id}/events",
                headers=headers,
                json=payload,
            )
            resp.raise_for_status()
            created = resp.json()
            work_item.google_event_id = created.get("id", "")
            work_item.google_calendar_id = cal_id
            work_item.save(update_fields=["google_event_id", "google_calendar_id"])
            return True
    except Exception as exc:
        logger.warning("Push WorkItem %s to Google Calendar failed: %s", work_item.id, exc)
        return False


def delete_work_item_from_google(work_item: WorkItem) -> None:
    if not work_item.google_event_id:
        return
    conn = (
        GoogleCalendarConnection.objects.filter(household=work_item.household, sync_enabled=True)
        .exclude(access_token="")
        .first()
    )
    if not conn:
        return
    token = refresh_google_token_if_needed(conn)
    if not token:
        return
    cal_id = work_item.google_calendar_id or conn.calendar_id or "primary"
    try:
        with httpx.Client(timeout=10.0) as client:
            client.delete(
                f"{GOOGLE_CALENDAR_API}/calendars/{cal_id}/events/{work_item.google_event_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
    except Exception as exc:
        logger.debug("Delete Google Calendar event failed: %s", exc)
