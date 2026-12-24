"""Optional per-principal admission controls and provider spending reservations."""
from contextlib import contextmanager, ExitStack
from datetime import timedelta
from time import monotonic, time
from uuid import uuid4

from django.core.cache import cache
from django.db import connections, IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .conf import option
from .models import ChatPreferences, ExecutionLease
from .tools import ToolError


def admit(request, token=None):
    """Count one authenticated HTTP request, including discovery and exports."""
    now = int(time())
    minute = now // 60
    for kind, identity, limit in (
        ("user", request.user.pk, option("USER_REQUESTS_PER_MINUTE")),
        ("token", token.pk if token else None, option("TOKEN_REQUESTS_PER_MINUTE")),
    ):
        if not limit or identity is None:
            continue
        principal = salted_hmac("django_admin_mcp." + kind, str(identity)).hexdigest()
        key = f"django_admin_mcp:{minute}:{kind}:{principal}"
        if not cache.add(key, 1, timeout=120) and cache.incr(key) > limit:
            raise ToolError("rate_limited", "Request limit reached. Retry in the next minute.",
                            {"retry_after": 60 - now % 60})


@contextmanager
def execution_slot(user, channel):
    limit = option("MAX_CONCURRENT_" + channel)
    if not limit:
        yield
        return
    now = timezone.now()
    owner = uuid4()
    for slot in range(limit):
        lookup = {"user": user, "channel": channel, "slot": slot}
        values = {"owner": owner, "expires_at": now + timedelta(seconds=option("LEASE_SECONDS"))}
        if ExecutionLease.objects.filter(**lookup, expires_at__lte=now).update(**values):
            break
        try:
            with transaction.atomic():
                ExecutionLease.objects.create(**lookup, **values)
            break
        except IntegrityError:
            continue
    else:
        raise ToolError("busy", "Concurrent execution limit reached. Retry when another request finishes.")
    try:
        yield
    finally:
        ExecutionLease.objects.filter(owner=owner).delete()


@contextmanager
def query_budget():
    """Stop starting new reporting queries once the time or query budget runs out."""
    count, started = 0, monotonic()
    maximum, seconds = option("REPORT_MAX_QUERIES"), option("REPORT_TIMEOUT_SECONDS")

    def execute(run, sql, params, many, context):
        nonlocal count
        count += 1
        if (maximum and count > maximum) or (seconds and monotonic() - started >= seconds):
            raise ToolError("limit_exceeded", "Report budget reached. Narrow filters or request fewer fields.")
        result = run(sql, params, many, context)
        if seconds and monotonic() - started >= seconds:
            raise ToolError("limit_exceeded", "Report time limit reached. Narrow the query using filters.")
        return result

    with ExitStack() as stack:
        if maximum or seconds:
            for connection in connections.all():
                stack.enter_context(connection.execute_wrapper(execute))
        yield


@contextmanager
def reserve_completion(preferences_id, body, byte_count):
    """Charge first. Interrupted calls and missing usage retain the reservation."""
    limit = option("CHAT_TOKEN_LIMIT")
    spend_limit = option("CHAT_SPEND_LIMIT_MICROS")
    if not (limit or spend_limit or option("ENFORCE_PERSONAL_BUDGET")):
        yield None
        return
    # Conservative estimate for text-only providers. Projects choose an upper
    # bound for model-specific hidden prompt overhead and the higher unit rate.
    tokens = byte_count + option("CHAT_PROMPT_OVERHEAD") + body["max_completion_tokens"]
    price = option("CHAT_TOKEN_PRICE_MICROS") if spend_limit else 0
    if spend_limit and not price:
        raise ToolError("budget_exceeded", "Ask the administrator to configure the provider token price.")
    candidates = ChatPreferences.objects.filter(pk=preferences_id)
    if limit:
        candidates = candidates.filter(tokens_used__lte=limit - tokens)
    if option("ENFORCE_PERSONAL_BUDGET"):
        candidates = candidates.filter(tokens_used__lte=F("token_budget") - tokens)
    if spend_limit:
        candidates = candidates.filter(spent_micros__lte=spend_limit - tokens * price)
    if not candidates.update(tokens_used=F("tokens_used") + tokens, spent_micros=F("spent_micros") + tokens * price):
        raise ToolError("budget_exceeded", "Insufficient budget for this provider request. Reduce context or review your budget.")
    usage = {}
    try:
        yield usage
    finally:
        actual = usage.get("tokens")
        if actual is not None:
            difference = actual - tokens
            ChatPreferences.objects.filter(pk=preferences_id).update(
                tokens_used=F("tokens_used") + difference,
                spent_micros=F("spent_micros") + difference * price,
            )
