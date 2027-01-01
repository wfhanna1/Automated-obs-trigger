"""Exercise the real OBS SDK logging paths without opening a WebSocket."""

import io
import json
import logging
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from obsws_python.error import OBSSDKRequestError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import obs_websocket  # noqa: E402


@pytest.fixture
def host_logs(caplog):
    """Observe a root handler as used by Functions and Azure Monitor."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    caplog.set_level(logging.DEBUG)
    try:
        yield stream
    finally:
        root.removeHandler(handler)


def test_obs_sdk_connection_arguments_and_responses_stay_out_of_logs(monkeypatch, host_logs):
    password = "synthetic-password-with-'quotes'\nand-newline"
    response_secret = "synthetic-response-token"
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
                "requestStatus": {"result": False, "code": 500, "comment": response_secret},
            },
        })

    socket.recv.side_effect = receive
    monkeypatch.setattr("obsws_python.baseclient.websocket.WebSocket", lambda: socket)

    with pytest.raises(OBSSDKRequestError):
        obs_websocket.start_action(8765, password, "streaming")

    output = host_logs.getvalue()
    assert "synthetic-password" not in output
    assert response_secret not in output
    assert "OBS status 500" in output
    assert "localhost:8765" in output


def test_obs_sdk_connection_failure_keeps_retry_detail_without_exception_text(monkeypatch, host_logs):
    secret = "synthetic-connection-secret"
    socket = Mock()
    socket.connect.side_effect = ConnectionRefusedError(secret)
    monkeypatch.setattr("obsws_python.baseclient.websocket.WebSocket", lambda: socket)
    monkeypatch.setattr(obs_websocket, "WS_MAX_RETRIES", 2)
    monkeypatch.setattr(obs_websocket.time, "sleep", lambda _delay: None)

    with pytest.raises(RuntimeError, match="after 2 attempts: ConnectionRefusedError") as caught:
        obs_websocket.start_action(8765, secret, "recording")

    assert secret not in host_logs.getvalue()
    assert caught.value.__context__ is None
    assert "attempt 1/2" in host_logs.getvalue()
    assert socket.connect.call_count == 2
