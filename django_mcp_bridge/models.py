import uuid

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class AgentToken(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    label = models.CharField(max_length=100)
    digest = models.CharField(max_length=64, unique=True, editable=False)
    can_write = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    allowed_models = models.JSONField(null=True, blank=True)
    writable_models = models.JSONField(null=True, blank=True)
    write_operations = models.JSONField(null=True, blank=True)


class Preview(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    channel = models.CharField(max_length=80)
    operation = models.CharField(max_length=64)
    summary = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    encrypted_review = models.BinaryField(default=bytes, editable=False)
    encrypted_inputs = models.BinaryField(default=bytes, editable=False)
    approved_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    input_digest = models.CharField(max_length=64)
    state_digest = models.CharField(max_length=64)
    database = models.CharField(max_length=128)
    status = models.CharField(max_length=16, default="pending")
    expires_at = models.DateTimeField(db_index=True)


class TemporaryUpload(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    channel = models.CharField(max_length=80)
    name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=200)
    data = models.BinaryField()
    expires_at = models.DateTimeField(db_index=True)


class Conversation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    title = models.CharField(max_length=120)
    updated_at = models.DateTimeField(db_index=True, auto_now=True)
    active_turn = models.UUIDField(null=True, editable=False)
    turn_expires_at = models.DateTimeField(null=True)


class Message(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=12)
    text = models.TextField()
    total_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class DirectQuery(models.Model):
    """A chat result that can be re-run with the caller's live permissions."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE)
    tool = models.CharField(max_length=64)
    arguments = models.JSONField()
    expires_at = models.DateTimeField(db_index=True)


class AgentQuery(models.Model):
    """A reusable query reference scoped to one bearer token."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    token = models.ForeignKey(AgentToken, on_delete=models.CASCADE)
    tool = models.CharField(max_length=64)
    arguments = models.JSONField()
    expires_at = models.DateTimeField(db_index=True)


class ChatModel(models.Model):
    name = models.CharField(max_length=255)
    model = models.CharField(max_length=255)
    base_url = models.URLField(max_length=2048)
    extra_params = models.JSONField(default=dict, blank=True)
    encrypted_api_key = models.BinaryField(editable=False)
    creator = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    def __str__(self):
        return self.name


class ChatPreferences(models.Model):
    selected_model = models.ForeignKey(ChatModel, null=True, blank=True, on_delete=models.PROTECT)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    base_url = models.URLField(max_length=2048, blank=True)
    model = models.CharField(max_length=255, blank=True)
    encrypted_api_key = models.BinaryField(blank=True, default=bytes, editable=False)
    token_budget = models.PositiveBigIntegerField(null=True, blank=True)
    spent_micros = models.PositiveBigIntegerField(default=0, editable=False)
    tokens_used = models.PositiveBigIntegerField(default=0, editable=False)


class ChatSkill(models.Model):
    """Deployment-managed instructions available to the admin chat model."""

    class LoadMode(models.TextChoices):
        DEFAULT = "default", _("Load by default")
        EXPLICIT = "explicit", _("Explicit /command only")

    name = models.SlugField(max_length=64, primary_key=True)
    description = models.CharField(max_length=1024)
    instructions = models.TextField()
    load_mode = models.CharField(
        max_length=16,
        choices=LoadMode.choices,
        default=LoadMode.DEFAULT,
    )

    class Meta:
        db_table = "django_daisy_mcp_chatskill"

    def __str__(self):
        return self.name


class ExecutionLease(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    channel = models.CharField(max_length=8)
    slot = models.PositiveIntegerField()
    owner = models.UUIDField(unique=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "channel", "slot"], name="mcp_execution_slot")]


class ToolAudit(models.Model):
    trace_id = models.UUIDField(null=True, db_index=True)
    duration_ms = models.PositiveIntegerField(null=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    channel = models.CharField(max_length=80)
    tool = models.CharField(max_length=64)
    outcome = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
