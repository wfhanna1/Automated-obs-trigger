"""Credential redaction preserves the records that contain the credentials."""

import io
import json
import logging
import sys
import traceback
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from obsws_python.error import OBSSDKRequestError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import obs_websocket  # noqa: E402
from src.credential_redaction import redact_credentials, redact_raised_credentials  # noqa: E402


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            """Connecting host='localhost' password='quoted"password' port=4455 timeout=10""",
            """Connecting host='localhost' password='***' port=4455 timeout=10""",
        ),
        (
            '{"command":"start","server_id":"win-server-1","access_token":"fake-token","code":500}',
            '{"command":"start","server_id":"win-server-1","access_token":"***","code":500}',
        ),
        (
            'REST response status=200 {"value":"fake-vault-secret","id":"https://vault.example.invalid/secrets/obs","enabled":true}',
            'REST response status=200 {"value":"***","id":"https://vault.example.invalid/secrets/obs","enabled":true}',
        ),
        (
            "GET https://operator:fake-pass@example.invalid/config?code=fake-code&mode=verbose",
            "GET https://operator:***@example.invalid/config?code=***&mode=verbose",
        ),
        (
            "Endpoint=sb://example.invalid/;SharedAccessKeyName=Sender;SharedAccessKey=fake==;EntityPath=obs-jobs",
            "Endpoint=sb://example.invalid/;SharedAccessKeyName=Sender;SharedAccessKey=***;EntityPath=obs-jobs",
        ),
        (
            'password: "synthetic-first-line\r\n  synthetic-second-line"\r\nport: 4455',
            'password: "***\r\n***"\r\nport: 4455',
        ),
        (
            "Signature SharedAccessSignature sr=obs-jobs&sig=fake%2Bsig&se=123 status=401",
            "Signature SharedAccessSignature sr=obs-jobs&sig=***&se=123 status=401",
        ),
        (
            "Authorization: Bearer fake-token: token not accepted; OBS code=500",
            "Authorization: Bearer ***: token not accepted; OBS code=500",
        ),
        (
            "SSH path denied\n-----BEGIN RSA PRIVATE KEY-----\nFAKE_KEY\n-----END RSA PRIVATE KEY-----\nConnection closed",
            "SSH path denied\n-----BEGIN RSA PRIVATE KEY-----\n***\n-----END RSA PRIVATE KEY-----\nConnection closed",
        ),
        (
            "Basic authentication unavailable; OBS request returned code=500",
            "Basic authentication unavailable; OBS request returned code=500",
        ),
    ],
)
def test_masks_only_credential_values(source, expected):
    assert redact_credentials(source) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            'servers:\r\n  password: "synthetic-yaml-fragment\r\n  port: 4455\r\n',
            'servers:\r\n  password: "***\r\n  port: 4455\r\n',
        ),
        (
            'password: "synthetic-yaml-fragment\nport: "4455"\n',
            'password: "***\nport: "4455"\n',
        ),
        (
            "password: 'synthetic-yaml-with-a-doubled-''-quote\nport: 4455\n",
            "password: '***\nport: 4455\n",
        ),
        (
            r'{"server_id":"win-server-1","access_token":"synthetic-json-fragment\"partial' + "\\",
            '{"server_id":"win-server-1","access_token":"***',
        ),
        (
            '{"id":"https://vault.example.invalid/secrets/obs","value":"synthetic-vault-fragment',
            '{"id":"https://vault.example.invalid/secrets/obs","value":"***',
        ),
    ],
)
def test_masks_unclosed_credentials_without_changing_other_lines(source, expected):
    assert redact_credentials(source) == expected
    assert redact_credentials(expected) == expected


def test_yaml_scanner_error_masks_unclosed_credentials_in_marks():
    source = 'servers:\n  win-server-1:\n    password: "synthetic-yaml-fragment\n    port: 4455\n'

    @redact_raised_credentials
    def load_config():
        return yaml.safe_load(source)

    with pytest.raises(yaml.scanner.ScannerError) as caught:
        load_config()

    error = caught.value
    assert "synthetic-yaml-fragment" not in str(error)
    assert 'password: "***' in str(error)
    assert "while scanning a quoted scalar" in str(error)
    assert "found unexpected end of stream" in str(error)
    assert "line 3, column 15" in str(error)
    for mark in (error.context_mark, error.problem_mark):
        assert mark.buffer == source.replace("synthetic-yaml-fragment", "***") + "\0"


def test_obs_sdk_preserves_connection_and_response_records(monkeypatch, caplog):
    password = "synthetic-obs-'quote'\nsecond-line"
    socket = Mock()
    replies = iter([
        json.dumps({"d": {"authentication": {"salt": "fake", "challenge": "fake"}}}),
        json.dumps({"op": 2, "d": {"negotiatedRpcVersion": 1}}),
    ])

    def receive():
        if reply := next(replies, None):
            return reply
        request = json.loads(socket.send.call_args.args[0])
        return json.dumps({
            "op": 7,
            "d": {
                "requestId": request["d"]["requestId"],
                "requestType": request["d"]["requestType"],
                "requestStatus": {"result": False, "code": 500, "comment": f"Output already running; echoed {password}"},
            },
        })

    socket.recv.side_effect = receive
    monkeypatch.setattr("obsws_python.baseclient.websocket.WebSocket", lambda: socket)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(OBSSDKRequestError):
            obs_websocket.start_action(8765, password, "streaming")

    assert "synthetic-obs-" not in caplog.text
    assert "host='localhost' port=8765 password='***' subs=0 timeout=10" in caplog.text
    assert "Response received" in caplog.text
    assert "'code': 500" in caplog.text
    assert "Output already running; echoed ***" in caplog.text


def test_python_log_preserves_exception_chain_and_severity():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    logger = logging.getLogger("msal.managed_identity")
    try:
        try:
            try:
                raise ValueError("Provider returned access_token=fake-reply, status=401")
            except ValueError as exc:
                raise RuntimeError("Managed identity returned malformed JSON") from exc
        except RuntimeError:
            logger.exception("Identity request at %s failed (attempt 2)", "https://example.invalid?code=fake-code&site=blue")
    finally:
        root.removeHandler(handler)

    output = stream.getvalue()
    assert "Identity request at https://example.invalid?code=***&site=blue failed (attempt 2)" in output
    assert "ValueError: Provider returned access_token=***, status=401" in output
    assert "RuntimeError: Managed identity returned malformed JSON" in output
    assert "Traceback (most recent call last)" in output
    assert "direct cause" in output
    assert "fake-reply" not in output
    assert "fake-code" not in output


def test_host_exception_keeps_original_type_and_cause():
    rest_token = "fake-rest"
    queue_key = "fake-key"

    @redact_raised_credentials
    def invoke():
        try:
            raise ValueError(f"REST 401 for https://example.invalid/config?token={rest_token}&mode=debug")
        except ValueError as exc:
            raise ConnectionError(f"OBS start failed; SharedAccessKey={queue_key}; status=500") from exc

    with pytest.raises(ConnectionError) as caught:
        invoke()

    stack = "".join(traceback.format_exception(caught.value))
    assert isinstance(caught.value.__cause__, ValueError)
    assert "REST 401 for https://example.invalid/config?token=***&mode=debug" in stack
    assert "OBS start failed; SharedAccessKey=***; status=500" in stack
    assert "fake-rest" not in stack and "fake-key" not in stack


def test_host_exception_redacts_an_azure_response_without_removing_it():
    from azure.core.exceptions import HttpResponseError

    response = Mock(status_code=403, reason="Forbidden")
    response.text.return_value = "Forbidden at the vault, client_secret=fake-client-secret; request ID=abc"

    @redact_raised_credentials
    def invoke():
        raise HttpResponseError(response=response)

    with pytest.raises(HttpResponseError) as caught:
        invoke()

    assert caught.value.status_code == 403
    assert "Forbidden at the vault, client_secret=***; request ID=abc" in str(caught.value)
    assert "fake-client-secret" not in str(caught.value)
    assert "fake-client-secret" in response.text()
