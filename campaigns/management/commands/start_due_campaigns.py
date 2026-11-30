import logging

from django.core.management import BaseCommand, call_command
from django.db import transaction
from django.utils import timezone

from campaigns.models import Batch, Channel


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Start campaigns whose scheduled start time has arrived"

    def handle(self, *args, **options):
        due_ids = list(
            Batch.objects.filter(
                status=Batch.Status.SCHEDULED,
                scheduled_at__lte=timezone.now(),
            )
            .order_by("scheduled_at", "pk")
            .values_list("pk", flat=True)
        )

        started = 0
        for batch_id in due_ids:
            batch = self._claim_due_campaign(batch_id)
            if batch is None:
                continue
            started += 1
            self.stdout.write(
                f"Starting campaign {batch.pk} ({batch.name}) on {batch.sequence.channel}."
            )
            try:
                if batch.sequence.channel == Channel.EMAIL:
                    call_command("process_email_campaign", batch_id=batch.pk)
                elif batch.sequence.channel == Channel.WHATSAPP:
                    call_command("process_whatsapp_campaign", batch_id=batch.pk)
                else:
                    self._fail_campaign(
                        batch.pk,
                        f"Unsupported campaign channel: {batch.sequence.channel}",
                    )
            except Exception as error:
                logger.exception(
                    "Scheduled campaign %s failed during startup.", batch.pk
                )
                self._fail_campaign(batch.pk, str(error))

        self.stdout.write(
            self.style.SUCCESS(
                f"Started {started} due campaign{'s' if started != 1 else ''}."
            )
        )

    @staticmethod
    def _claim_due_campaign(batch_id):
        with transaction.atomic():
            batch = (
                Batch.objects.select_for_update()
                .select_related("sequence")
                .filter(pk=batch_id)
                .first()
            )
            if (
                batch is None
                or batch.status != Batch.Status.SCHEDULED
                or batch.scheduled_at is None
                or batch.scheduled_at > timezone.now()
            ):
                return None

            if batch.sequence_id is None:
                error = "A scheduled campaign must have a sequence before it can start."
                batch.transition_to(
                    Batch.Status.FAILED,
                    reason="Scheduled campaign has no sequence",
                    error=error,
                    failed_at=timezone.now(),
                    completed_at=timezone.now(),
                    last_error=error,
                )
                return None

            batch.transition_to(
                Batch.Status.SENDING,
                reason="Scheduled start time reached",
                started_at=timezone.now(),
            )
            return batch

    @staticmethod
    def _fail_campaign(batch_id, error):
        with transaction.atomic():
            batch = Batch.objects.select_for_update().filter(pk=batch_id).first()
            if batch is None or batch.status != Batch.Status.SENDING:
                return
            batch.batch_leads.filter(
                completed=False,
                failed=False,
                replied=False,
                unsubscribed=False,
            ).update(failed=True, last_error=error)
            now = timezone.now()
            batch.transition_to(
                Batch.Status.FAILED,
                reason="Scheduled campaign startup failed",
                error=error,
                failed_at=now,
                completed_at=now,
                last_error=error,
            )
