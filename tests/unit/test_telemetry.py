"""
tests/unit/test_telemetry.py

Unit tests for src/telemetry.py :: configure_telemetry()

These tests are written against the expected contract of the module.
They WILL FAIL until src/telemetry.py is implemented.
"""

import logging
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from unittest.mock import patch
import pytest


# ---------------------------------------------------------------------------
# Happy path: env var is set
# ---------------------------------------------------------------------------

class TestConfigureTelemetryHappyPath:

    @patch("telemetry.configure_azure_monitor")
    def test_telemetry_calls_configure_azure_monitor_when_connection_string_is_set(
        self, mock_configure, monkeypatch
    ):
        # Arrange
        monkeypatch.setenv(
            "APPLICATIONINSIGHTS_CONNECTION_STRING",
            "InstrumentationKey=fake-key-1234",
        )
        from telemetry import configure_telemetry

        # Act
        configure_telemetry()

        # Assert
        mock_configure.assert_called_once()

    @patch("telemetry.configure_azure_monitor")
    def test_telemetry_passes_connection_string_to_configure_azure_monitor(
        self, mock_configure, monkeypatch
    ):
        # Arrange
        connection_string = "InstrumentationKey=fake-key-1234"
        monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", connection_string)
        from telemetry import configure_telemetry

        # Act
        configure_telemetry()

        # Assert
        _call_kwargs = mock_configure.call_args
        assert connection_string in (
            _call_kwargs.args + tuple(_call_kwargs.kwargs.values())
        )


# ---------------------------------------------------------------------------
# Missing env var: no connection string
# ---------------------------------------------------------------------------

class TestConfigureTelemetryMissingEnvVar:

    @patch("telemetry.configure_azure_monitor")
    def test_telemetry_does_not_call_configure_azure_monitor_when_connection_string_is_missing(
        self, mock_configure, monkeypatch
    ):
        # Arrange
        monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
        from telemetry import configure_telemetry

        # Act
        configure_telemetry()

        # Assert
        mock_configure.assert_not_called()

    @patch("telemetry.configure_azure_monitor")
    def test_telemetry_logs_warning_when_connection_string_is_missing(
        self, mock_configure, monkeypatch, caplog
    ):
        # Arrange
        monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
        from telemetry import configure_telemetry

        # Act
        with caplog.at_level(logging.WARNING, logger="telemetry"):
            configure_telemetry()

        # Assert
        assert len(caplog.records) >= 1
        assert any(r.levelno == logging.WARNING for r in caplog.records)


# ---------------------------------------------------------------------------
# SDK error handling: configure_azure_monitor raises
# ---------------------------------------------------------------------------

class TestConfigureTelemetryImportFailure:

    def test_telemetry_does_not_crash_when_azure_monitor_package_is_missing(
        self, monkeypatch, caplog
    ):
        """configure_telemetry() must not crash if azure-monitor-opentelemetry
        is not installed. It should log a warning and return gracefully."""
        # Arrange
        monkeypatch.setenv(
            "APPLICATIONINSIGHTS_CONNECTION_STRING",
            "InstrumentationKey=fake-key-1234",
        )
        import telemetry as tel_module
        # Simulate the package being absent by setting the module-level ref to None
        monkeypatch.setattr(tel_module, "configure_azure_monitor", None)

        # Act & Assert: must not crash
        with caplog.at_level(logging.WARNING, logger="telemetry"):
            try:
                tel_module.configure_telemetry()
            except (ImportError, TypeError):
                pytest.fail(
                    "configure_telemetry() crashed when azure-monitor-opentelemetry "
                    "is not available. It should handle this gracefully."
                )

        # Assert — a warning must be logged about the missing package
        warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warning_records, (
            "Expected a WARNING-level log when azure-monitor-opentelemetry is not "
            "installed, but none were emitted."
        )


class TestConfigureTelemetrySdkError:

    @patch("telemetry.configure_azure_monitor", side_effect=RuntimeError("SDK init failed"))
    def test_telemetry_does_not_crash_when_configure_azure_monitor_raises(
        self, mock_configure, monkeypatch
    ):
        # Arrange
        monkeypatch.setenv(
            "APPLICATIONINSIGHTS_CONNECTION_STRING",
            "InstrumentationKey=fake-key-1234",
        )
        from telemetry import configure_telemetry

        # Act & Assert: must not propagate the exception
        try:
            configure_telemetry()
        except Exception as exc:
            pytest.fail(
                f"configure_telemetry() raised an exception when it should not have: {exc}"
            )

    @patch("telemetry.configure_azure_monitor", side_effect=Exception("unexpected SDK error"))
    def test_telemetry_logs_error_when_configure_azure_monitor_raises(
        self, mock_configure, monkeypatch, caplog
    ):
        # Arrange
        monkeypatch.setenv(
            "APPLICATIONINSIGHTS_CONNECTION_STRING",
            "InstrumentationKey=fake-key-1234",
        )
        from telemetry import configure_telemetry

        # Act
        with caplog.at_level(logging.ERROR, logger="telemetry"):
            configure_telemetry()

        # Assert
        assert len(caplog.records) >= 1
        assert any(r.levelno == logging.ERROR for r in caplog.records)


@patch("telemetry.configure_azure_monitor")
def test_dependency_export_keeps_span_and_exception_detail(mock_configure):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import SpanKind
    from telemetry import configure_telemetry

    configure_telemetry()
    settings = mock_configure.call_args.kwargs
    assert "instrumentation_options" not in settings

    sink = InMemorySpanExporter()
    provider = TracerProvider()
    try:
        for processor in settings["span_processors"]:
            provider.add_span_processor(processor)
        provider.add_span_processor(SimpleSpanProcessor(sink))
        tracer = provider.get_tracer(__name__)
        token = "fake-trace-token"
        try:
            with tracer.start_as_current_span("GET", kind=SpanKind.CLIENT) as span:
                span.set_attribute("http.url", f"https://example.invalid/config?token={token}&mode=debug")
                span.set_attribute("http.status_code", 401)
                raise ConnectionError(f"Provider rejected Authorization: Bearer {token}; attempt 2")
        except ConnectionError:
            pass

        exported, = sink.get_finished_spans()
        assert exported.name == "GET"
        assert exported.kind is SpanKind.CLIENT
        assert exported.attributes["http.url"] == "https://example.invalid/config?token=***&mode=debug"
        assert exported.attributes["http.status_code"] == 401
        assert "Provider rejected Authorization: Bearer ***; attempt 2" in exported.status.description
        event, = exported.events
        assert event.name == "exception"
        assert event.attributes["exception.type"] == "ConnectionError"
        assert "Traceback (most recent call last)" in event.attributes["exception.stacktrace"]
        assert token not in exported.to_json()
    finally:
        provider.shutdown()


@patch("telemetry.configure_azure_monitor")
def test_azure_telemetry_policy_preserves_fields_and_metric_dimensions(mock_configure):
    import json
    from azure.core.pipeline import PipelineContext, PipelineRequest
    from azure.core.rest import HttpRequest
    from telemetry import configure_telemetry

    configure_telemetry()
    policy = mock_configure.call_args.kwargs["custom_hook_policy"]
    envelope = {
        "name": "Microsoft.ApplicationInsights.Metric",
        "iKey": "synthetic-routing-id",
        "data": {
            "baseType": "MetricData",
            "baseData": {
                "metrics": [{"name": "http.client.duration", "value": 2}],
                "properties": {"http.url": "https://example.invalid/jobs?code=fake-code&channel=blue"},
            },
        },
    }
    request = HttpRequest("POST", "https://monitor.example.invalid/track", json=[envelope])
    policy.on_request(PipelineRequest(request, PipelineContext(None)))

    expected = envelope["data"]["baseData"]["properties"]
    expected["http.url"] = "https://example.invalid/jobs?code=***&channel=blue"
    assert json.loads(request.content) == [envelope]


@patch("telemetry.configure_azure_monitor")
def test_exported_log_retains_structured_fields_and_exception_stack(mock_configure):
    from opentelemetry.instrumentation.logging.handler import LoggingHandler
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from telemetry import configure_telemetry

    configure_telemetry()
    sink = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    for processor in mock_configure.call_args.kwargs["log_record_processors"]:
        provider.add_log_record_processor(processor)
    provider.add_log_record_processor(SimpleLogRecordProcessor(sink))
    logger = logging.getLogger("msal.managed_identity")
    handler = LoggingHandler(logger_provider=provider)
    logger.addHandler(handler)
    token = "fake-msal-token"
    try:
        try:
            raise ValueError(f"MSAL returned access_token={token}, status=401")
        except ValueError:
            logger.exception("Token request rejected on attempt %d", 2, extra={
                "server": "example.invalid", "http.request.header.authorization": [f"Bearer {token}"],
            })
        exported, = sink.get_finished_logs()
        record = exported.log_record
        assert record.body == "Token request rejected on attempt 2"
        assert record.severity_text == "ERROR"
        assert record.attributes["server"] == "example.invalid"
        assert record.attributes["http.request.header.authorization"] == ("Bearer ***",)
        assert record.attributes["exception.message"] == "MSAL returned access_token=***, status=401"
        assert "Traceback (most recent call last)" in record.attributes["exception.stacktrace"]
        assert token not in repr(record.attributes)
    finally:
        logger.removeHandler(handler)
        provider.shutdown()
