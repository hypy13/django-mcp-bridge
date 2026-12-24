from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from ...conf import option
from ...models import ExecutionLease, AgentQuery, AgentToken, Conversation, DirectQuery, Preview, TemporaryUpload, ToolAudit


class Command(BaseCommand):
    help = "Delete expired Django MCP Bridge tokens, previews, uploads, queries, history, and audit records."

    def handle(self, **options):
        now = timezone.now()
        querysets = (
            ExecutionLease.objects.filter(expires_at__lte=now),
            AgentToken.objects.filter(expires_at__lte=now),
            Preview.objects.filter(status__in=("pending", "awaiting_review"), expires_at__lte=now),
            Preview.objects.exclude(status__in=("pending", "awaiting_review")).filter(
                expires_at__lte=now - timedelta(days=option("AUDIT_DAYS")),
            ),
            AgentQuery.objects.filter(expires_at__lte=now),
            TemporaryUpload.objects.filter(expires_at__lte=now),
            DirectQuery.objects.filter(expires_at__lte=now),
            Conversation.objects.filter(updated_at__lte=now - timedelta(days=option("HISTORY_DAYS"))),
            ToolAudit.objects.filter(created_at__lte=now - timedelta(days=option("AUDIT_DAYS"))),
        )
        for queryset in querysets:
            count, _ = queryset.delete()
            self.stdout.write("%s: %s records deleted" % (queryset.model.__name__, count))
