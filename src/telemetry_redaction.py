"""Redact credentials before Azure Monitor processes and sends telemetry."""

import json

from azure.core.pipeline.policies import SansIOHTTPPolicy
from opentelemetry.attributes import BoundedAttributes
from opentelemetry.sdk._logs import LogRecordProcessor
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor
from opentelemetry.trace import Status

from src.credential_redaction import redact_credentials, redact_diagnostic


def _redact_span_attributes(item) -> None:
    attributes = item.attributes
    redacted = redact_diagnostic(attributes)
    if redacted == attributes:
        return
    # SDK spans and events are read-only when on_end runs. Replace the
    # attribute container before the next processor, preserving drop counts.
    original = item._attributes
    if isinstance(original, BoundedAttributes):
        replacement = BoundedAttributes(maxlen=original.maxlen, attributes=redacted)
        replacement.dropped = original.dropped
        item._attributes = replacement
    else:
        item._attributes = redacted


class CredentialSpanProcessor(SpanProcessor):
    """Preserve dependency spans, status details and exception events."""

    def on_end(self, span: ReadableSpan) -> None:
        _redact_span_attributes(span)
        name = redact_credentials(span.name)
        if name != span.name:
            span._name = name
        if span.status.description:
            description = redact_credentials(span.status.description)
            if description != span.status.description:
                span._status = Status(span.status.status_code, description)
        for event in span.events:
            _redact_span_attributes(event)
        for link in span.links:
            _redact_span_attributes(link)


class CredentialLogProcessor(LogRecordProcessor):
    """Redact structured SDK log fields and serialized exception chains."""

    def on_emit(self, record) -> None:
        log = record.log_record
        log.body = redact_diagnostic(log.body)
        if log.attributes:
            for key, value in list(log.attributes.items()):
                replacement = redact_diagnostic(value, key)
                if replacement != value:
                    log.attributes[key] = replacement

    # Older OpenTelemetry SDKs used emit instead of on_emit.
    emit = on_emit

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return True


class CredentialTelemetryPolicy(SansIOHTTPPolicy):
    """Redact credentials in serialized Azure telemetry, including metric labels."""

    def on_request(self, request) -> None:
        http_request = request.http_request
        body = http_request.body
        content_type = http_request.headers.get("Content-Type", "")
        if not isinstance(body, (bytes, str)) or "application/json" not in content_type:
            return
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return
        redacted = redact_diagnostic(data)
        if redacted != data:
            http_request.set_json_body(redacted)
