"""Background loop for task push reminders and periodic Google Calendar sync."""
import logging
import time

from django.core.management.base import BaseCommand

from core.models import GoogleCalendarConnection
from core.services.google_calendar import pull_google_events
from core.services.notifications import run_due_reminders

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run Hearth background reminder and Google Calendar sync scheduler."

    def handle(self, *args, **options):
        self.stdout.write("Hearth scheduler started (60s interval).")
        tick = 0
        while True:
            try:
                sent = run_due_reminders()
                if sent:
                    self.stdout.write(f"Dispatched {sent} due reminder(s).")
            except Exception as exc:
                logger.warning("Reminder loop error: %s", exc)

            if tick % 10 == 0:
                for conn in GoogleCalendarConnection.objects.filter(sync_enabled=True):
                    try:
                        pull_google_events(conn)
                    except Exception as exc:
                        logger.debug("Google Calendar sync skipped for %s: %s", conn.id, exc)

            tick += 1
            time.sleep(60)
