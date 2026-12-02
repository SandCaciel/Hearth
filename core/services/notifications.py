"""Web Push (VAPID) + Discord webhook notification service and reminder runner."""
from __future__ import annotations

import json
import logging
from datetime import timedelta

import httpx
from django.conf import settings
from django.utils import timezone

from core.models import Household, NotificationLog, PushSubscription, SCOPE_PERSONAL, VapidConfig, WorkItem
from core.services.recurrence import ensure_household_bill_tasks

logger = logging.getLogger(__name__)


def get_or_create_vapid_keys() -> tuple[str, str]:
    if settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY:
        return settings.VAPID_PUBLIC_KEY, settings.VAPID_PRIVATE_KEY
    cfg = VapidConfig.objects.first()
    if cfg:
        return cfg.public_key, cfg.private_key

    from py_vapid import Vapid
    import base64
    from cryptography.hazmat.primitives import serialization

    vapid = Vapid()
    vapid.generate_keys()
    raw_priv = vapid.private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    raw_pub_bytes = vapid.public_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    pub_b64 = base64.urlsafe_b64encode(raw_pub_bytes).rstrip(b"=").decode("ascii")
    cfg = VapidConfig.objects.create(public_key=pub_b64, private_key=raw_priv)
    return cfg.public_key, cfg.private_key


def send_webpush(sub: PushSubscription, title: str, body: str, url: str = "/") -> bool:
    try:
        from pywebpush import webpush, WebPushException

        _, priv_key = get_or_create_vapid_keys()
        webpush(
            subscription_info={
                "endpoint": sub.endpoint,
                "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
            },
            data=json.dumps({"title": title, "body": body, "url": url}),
            vapid_private_key=priv_key,
            vapid_claims={"sub": settings.VAPID_CLAIMS_EMAIL or "mailto:sandcm55@gmail.com"},
        )
        return True
    except Exception as exc:
        logger.warning("WebPush failed for %s: %s", sub.id, exc)
        if "410" in str(exc) or "404" in str(exc):
            sub.delete()
        return False


def send_discord_webhook(webhook_url: str, title: str, body: str, color: int = 0xF59E0B) -> bool:
    if not webhook_url:
        return False
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(
                webhook_url,
                json={
                    "embeds": [
                        {
                            "title": title,
                            "description": body,
                            "color": color,
                            "footer": {"text": "Hearth Household Hub"},
                        }
                    ]
                },
            )
            return resp.status_code in (200, 204)
    except Exception as exc:
        logger.warning("Discord webhook failed: %s", exc)
        return False


def send_household_alert(
    household: Household,
    title: str,
    body: str,
    work_item: WorkItem | None = None,
    dedupe_key: str | None = None,
    url: str = "/tasks/",
) -> dict[str, int]:
    """Send alert across active WebPush subscriptions and Discord webhook with deduplication."""
    sent = {"webpush": 0, "discord": 0}
    if dedupe_key and NotificationLog.objects.filter(dedupe_key=dedupe_key).exists():
        return sent

    is_personal = bool(work_item and work_item.scope == SCOPE_PERSONAL and work_item.owner_id)
    subs = PushSubscription.objects.filter(household=household)
    if is_personal:
        subs = subs.filter(user_id=work_item.owner_id)
    for sub in subs:
        if send_webpush(sub, title, body, url=url):
            sent["webpush"] += 1

    if household.discord_webhook_url and not is_personal:
        if send_discord_webhook(household.discord_webhook_url, title, body):
            sent["discord"] += 1

    if dedupe_key:
        NotificationLog.objects.get_or_create(
            dedupe_key=dedupe_key,
            defaults={
                "household": household,
                "work_item": work_item,
                "channel": "webpush" if sent["webpush"] else "discord",
                "title": title[:200],
                "body": body,
                "status": "sent" if (sent["webpush"] or sent["discord"]) else "no_targets",
            },
        )
    return sent


def run_due_reminders() -> int:
    """Scan open WorkItems due today/overdue and dispatch reminders."""
    for hh in Household.objects.all():
        ensure_household_bill_tasks(hh)
    today = timezone.localdate()
    soon = today + timedelta(days=1)
    items = (
        WorkItem.objects.select_related("household")
        .filter(completed_at__isnull=True, due_date__lte=soon)
        .exclude(status=WorkItem.STATUS_DONE)
    )
    dispatched = 0
    for item in items:
        prefix = "Overdue" if item.due_date < today else ("Due Today" if item.due_date == today else "Due Tomorrow")
        cost_note = f" (Est. ${item.estimated_cost})" if item.estimated_cost else ""
        key = f"due-{item.id}-{today.isoformat()}"
        res = send_household_alert(
            item.household,
            title=f"Hearth · {prefix}: {item.title}",
            body=f"{item.household.name} · {item.due_date.isoformat()}{cost_note}",
            work_item=item,
            dedupe_key=key,
        )
        if res["webpush"] or res["discord"]:
            dispatched += 1
    return dispatched
