import logging
from time import sleep

from django.core.management.base import BaseCommand
from django.db import DatabaseError, close_old_connections

from targets.recurrence import roll_over_due_targets


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Start the next period for published repeating targets and keep previous rewards."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true")

    def handle(self, *args, **options):
        watch = options["watch"]
        while True:
            try:
                count = roll_over_due_targets()
                if count or not watch:
                    self.stdout.write(f"Started {count} recurring target periods.")
            except DatabaseError:
                if not watch:
                    raise
                logger.exception("targets.rollover_database_error")
            finally:
                if watch:
                    close_old_connections()
            if not watch:
                return
            sleep(60)
