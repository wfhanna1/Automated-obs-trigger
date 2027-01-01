#!/usr/bin/env python3
"""
smoke_test.py -- Post-deployment smoke test for the OBS Service Bus pipeline.

Sends one Service Bus message to obs-jobs and confirms the OBSControl function
consumes it without dead-lettering it.

Exit codes:
  0 -- message consumed successfully
  1 -- message dead-lettered
  2 -- timeout: message neither consumed nor dead-lettered within the wait window
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

from azure.servicebus import ServiceBusClient, ServiceBusMessage
from azure.servicebus.management import ServiceBusAdministrationClient

QUEUE_NAME = "obs-jobs"
POLL_INTERVAL_SECONDS = 15


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Post-deployment smoke test for the OBS Service Bus pipeline."
    )
    parser.add_argument("--sb-connection-string", required=True,
                        help="Azure Service Bus connection string")
    parser.add_argument("--server-id", default="win-server-1",
                        help="Server ID matching an entry in servers.yaml")
    parser.add_argument("--action", default="recording",
                        help="OBS action: recording or streaming")
    parser.add_argument("--command", default="start",
                        help="Command to send: start or stop")
    parser.add_argument("--max-wait-seconds", type=int, default=600,
                        help="Maximum seconds to wait for the message to be processed")
    return parser.parse_args()


def build_payload(server_id: str, action: str, command: str) -> str:
    return json.dumps({"command": command, "server_id": server_id, "action": action})


def get_queue_counts(admin_client: ServiceBusAdministrationClient) -> tuple[int, int]:
    """Return (active_message_count, dead_letter_message_count) for obs-jobs."""
    props = admin_client.get_queue_runtime_properties(QUEUE_NAME)
    return props.active_message_count or 0, props.dead_letter_message_count or 0


def send_message(connection_string: str, payload: str) -> None:
    with ServiceBusClient.from_connection_string(connection_string) as client:
        with client.get_queue_sender(QUEUE_NAME) as sender:
            sender.send_messages(ServiceBusMessage(payload))


def _run_phase(args: argparse.Namespace, command: str,
               admin_client: ServiceBusAdministrationClient) -> int:
    """Send one message with the given command and poll for its outcome.

    Returns exit code: 0 success, 1 dead-lettered, 2 timeout.
    """
    print(f"[smoke_test] Recording baseline queue counts for '{QUEUE_NAME}'...")
    baseline_active, baseline_dlq = get_queue_counts(admin_client)
    print(f"[smoke_test]   active={baseline_active}, dlq={baseline_dlq}")

    payload = build_payload(args.server_id, args.action, command)
    sent_at_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    print(f"[smoke_test] Sending message at {sent_at_iso}.")
    send_message(args.sb_connection_string, payload)
    print(
        f"[smoke_test] Polling every {POLL_INTERVAL_SECONDS}s "
        f"(max {args.max_wait_seconds}s)..."
    )

    deadline = time.monotonic() + args.max_wait_seconds
    while time.monotonic() < deadline:
        time.sleep(POLL_INTERVAL_SECONDS)

        active, dlq = get_queue_counts(admin_client)
        print(f"[smoke_test]   active={active}, dlq={dlq}")

        if dlq > baseline_dlq:
            print("[smoke_test] FAIL: Message was dead-lettered.")
            return 1

        if active <= baseline_active:
            print("[smoke_test] PASS: Message consumed successfully.")
            return 0

    print(
        f"[smoke_test] TIMEOUT: Message not processed within {args.max_wait_seconds}s."
    )
    return 2


def run(args: argparse.Namespace) -> int:
    """Run the smoke test. If command is 'start', always enqueue a cleanup stop."""
    admin_client = ServiceBusAdministrationClient.from_connection_string(
        args.sb_connection_string
    )

    primary_rc = _run_phase(args, args.command, admin_client)

    if args.command == "start":
        print("[smoke_test] Cleanup: enqueuing stop to release the recording...")
        cleanup_rc = _run_phase(args, "stop", admin_client)
        if primary_rc == 0 and cleanup_rc != 0:
            return cleanup_rc

    return primary_rc


def main() -> None:
    try:
        exit_code = run(parse_args())
    except Exception as exc:
        print(f"[smoke_test] FAIL: {type(exc).__name__}.", file=sys.stderr)
        exit_code = 1
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
