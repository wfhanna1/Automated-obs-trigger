"""
remote_controller.py

SSH operations for launching and killing OBS on remote Windows and Mac machines,
plus an SSH-tunnel context manager for OBS WebSocket access.

Secrets (SSH private key PEM text) are passed in at call time — this module
never reads from disk or environment variables directly.
"""

from __future__ import annotations

import io
import logging
import socket
import threading
import time
from contextlib import contextmanager

import paramiko

from src.safe_logging import error_summary

logger = logging.getLogger(__name__)

# How long to wait after launching OBS before attempting WebSocket connection
OBS_LAUNCH_WAIT_SECONDS = 10

# SSH connection timeout in seconds
SSH_CONNECT_TIMEOUT = 15

# Number of SSH connection retries
SSH_MAX_RETRIES = 3


def _make_ssh_client(host: str, port: int, user: str, key_pem: str) -> paramiko.SSHClient:
    """
    Create and return a connected paramiko SSHClient.
    Retries up to SSH_MAX_RETRIES times on connection failure.

    Args:
        host:    Remote hostname or IP.
        port:    SSH port (usually 22).
        user:    SSH username.
        key_pem: PEM-encoded private key as a string.

    Returns:
        Connected SSHClient.

    Raises:
        RuntimeError: If all retries fail.
    """
    pkey = paramiko.RSAKey.from_private_key(io.StringIO(key_pem))
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    failure = "unknown error"
    for attempt in range(1, SSH_MAX_RETRIES + 1):
        try:
            client.connect(
                hostname=host,
                port=port,
                username=user,
                pkey=pkey,
                timeout=SSH_CONNECT_TIMEOUT,
                banner_timeout=SSH_CONNECT_TIMEOUT,
            )
            logger.debug("SSH connected (attempt %d).", attempt)
            return client
        except Exception as exc:
            failure = error_summary(exc)
            logger.warning(
                "SSH connection failed (attempt %d/%d): %s",
                attempt, SSH_MAX_RETRIES, failure,
            )
            if attempt < SSH_MAX_RETRIES:
                time.sleep(2 ** attempt)  # 2s, 4s back-off

    logger.error(
        "SSH connection failed after %d attempts: %s", SSH_MAX_RETRIES, failure,
    )
    raise RuntimeError(
        f"Could not SSH after {SSH_MAX_RETRIES} attempts: {failure}"
    )


def _ssh_exec(client: paramiko.SSHClient, command: str) -> tuple[str, str]:
    """Run a command over SSH and return (stdout, stderr)."""
    _, stdout, stderr = client.exec_command(command, timeout=30)
    out = stdout.read().decode().strip()
    err = stderr.read().decode().strip()
    return out, err


def _build_sentinel_cleanup_command(platform: str) -> str:
    """Build the remote shell command that clears OBS's unclean-shutdown sentinel.

    OBS records each launch by writing run_<UUID> into <config>/obs-studio/.sentinel/.
    On clean shutdown OBS deletes the file. If the file survives — for any reason
    (crash, kill-race during stop, OS reboot, power loss) — the next launch shows
    a modal "OBS did not shut down properly" prompt that blocks unattended starts.

    The CLI flag --disable-shutdown-check used to bypass this but was removed in
    OBS 32.0.0, so we clear the sentinel directory ourselves before each launch.
    The command also clears the legacy 'safe_mode' file used by older OBS versions.

    Both forms are best-effort: missing paths are silently ignored so the first
    launch on a fresh machine doesn't error.
    """
    if platform == "windows":
        return (
            "Remove-Item -Path "
            r'"$env:APPDATA\obs-studio\.sentinel" '
            "-Recurse -Force -ErrorAction SilentlyContinue; "
            "Remove-Item -Path "
            r'"$env:APPDATA\obs-studio\safe_mode" '
            "-Force -ErrorAction SilentlyContinue"
        )
    if platform == "mac":
        return (
            'rm -rf "$HOME/Library/Application Support/obs-studio/.sentinel" '
            '"$HOME/Library/Application Support/obs-studio/safe_mode"'
        )
    raise ValueError("Unrecognised platform. Expected 'windows' or 'mac'.")


def _build_mac_launch_command(obs_path: str, scene: str | None, launch_action: str | None) -> str:
    """Build the open command to start OBS inside the user's graphical session.

    Uses macOS `open` rather than the binary directly — `open` delegates to
    LaunchServices, which finds the active graphical session even when called
    from a non-interactive SSH exec context.

    The SSH user must be the Mac user who owns the active graphical session.
    """
    if launch_action is not None and launch_action not in ("streaming", "recording"):
        raise ValueError(
            "Unrecognised launch_action. Expected 'streaming', 'recording', or None."
        )
    # open requires the .app bundle path, not the binary inside it.
    # Derive it from the configured obs_path.
    # e.g. /Applications/OBS.app/Contents/MacOS/obs → /Applications/OBS.app
    if ".app/" in obs_path:
        app_path = obs_path.split(".app/")[0] + ".app"
    else:
        app_path = obs_path

    cmd = f"open '{app_path}' --args"
    if scene is not None:
        cmd += f' --scene "{scene}"'
    if launch_action == "streaming":
        cmd += " --startstreaming"
    elif launch_action == "recording":
        cmd += " --startrecording"
    return cmd


def launch_obs(
    host: str, port: int, user: str, key_pem: str,
    platform: str, obs_path: str,
    scene: str | None = None,
    launch_action: str | None = None,
) -> None:
    """
    SSH into the remote machine and start OBS in the background.

    After launching, waits OBS_LAUNCH_WAIT_SECONDS to let the OBS WebSocket
    server initialise before the caller attempts a WebSocket connection.

    Args:
        host:          Remote hostname or IP.
        port:          SSH port.
        user:          SSH username.
        key_pem:       PEM private key string.
        platform:      "windows" or "mac".
        obs_path:      Full path to OBS executable on the remote machine.
        scene:         Optional OBS scene name to pass via --scene flag (Mac only).
        launch_action: Optional action to start on launch via CLI: "streaming" or
                       "recording" (Mac only). No-op on Windows.
    """
    client = _make_ssh_client(host, port, user, key_pem)
    try:
        # Always clear OBS's unclean-shutdown sentinel BEFORE launching, regardless
        # of how the previous run ended. This suppresses the "OBS did not shut down
        # properly" safe-mode prompt that otherwise blocks unattended starts.
        cleanup_cmd = _build_sentinel_cleanup_command(platform)
        _, cleanup_err = _ssh_exec(client, cleanup_cmd)
        if cleanup_err:
            logger.warning("Sentinel cleanup returned stderr.")
        logger.info("Cleared OBS sentinel (%s).", platform)

        if platform == "windows":
            # Start-Process via an SSH exec channel runs in a non-interactive session
            # (Session 0) and cannot access the active desktop, so GUI apps like OBS
            # never start. Task Scheduler with LogonType Interactive runs the process
            # in the logged-on user's desktop session instead.
            # Derive the directory containing obs64.exe so Task Scheduler sets
            # the working directory correctly. Without this, sched tasks default
            # to C:\Windows\System32 and OBS cannot find its locale files.
            obs_dir = obs_path.rsplit("\\", 1)[0]
            register_cmd = (
                f'Register-ScheduledTask -TaskName "OBSAutoStart" '
                f'-Action (New-ScheduledTaskAction -Execute "{obs_path}" '
                f'-WorkingDirectory "{obs_dir}") '
                f'-Principal (New-ScheduledTaskPrincipal '
                f'-UserId $env:USERNAME -LogonType Interactive) '
                f'-Force | Out-Null'
            )
            run_cmd = 'Start-ScheduledTask -TaskName "OBSAutoStart"'

            _, err = _ssh_exec(client, register_cmd)
            if err:
                logger.warning("OBS launch task registration returned stderr.")
            _, err = _ssh_exec(client, run_cmd)
            if err:
                logger.warning("OBS launch task start returned stderr.")
        else:
            # Mac: launchctl asuser injects OBS into the logged-on user's Aqua session,
            # giving it access to WindowServer — which nohup over SSH cannot provide.
            command = _build_mac_launch_command(obs_path, scene, launch_action)
            _ssh_exec(client, command)

        logger.info("OBS launch command sent (%s). Waiting %ds for startup…",
                    platform, OBS_LAUNCH_WAIT_SECONDS)
    except Exception as exc:
        logger.error("Failed to launch OBS (%s): %s",
                     platform if platform in ("windows", "mac") else "unknown platform", error_summary(exc))
        raise
    finally:
        client.close()

    time.sleep(OBS_LAUNCH_WAIT_SECONDS)


def kill_obs(host: str, port: int, user: str, key_pem: str, platform: str) -> None:
    """
    SSH into the remote machine and terminate the OBS process.

    Args:
        host:     Remote hostname or IP.
        port:     SSH port.
        user:     SSH username.
        key_pem:  PEM private key string.
        platform: "windows" or "mac".
    """
    client = _make_ssh_client(host, port, user, key_pem)
    try:
        if platform == "windows":
            # taskkill without /F sends WM_CLOSE, letting OBS save state and
            # exit cleanly. Using /F would hard-kill it, causing the
            # "didn't shut down properly" dialog on next launch.
            command = "taskkill /IM obs64.exe"
        else:
            command = "pkill -x OBS || true"

        _ssh_exec(client, command)
        logger.info("OBS kill command sent.")
    finally:
        client.close()


def run_close_exe(host: str, port: int, user: str, key_pem: str, exe_path: str) -> None:
    """
    SSH into the remote Windows machine and run a custom close executable
    in the interactive user session via Task Scheduler.

    Args:
        host:     Remote hostname or IP.
        port:     SSH port.
        user:     SSH username.
        key_pem:  PEM private key string.
        exe_path: Full path to the close executable on the remote machine.
    """
    client = _make_ssh_client(host, port, user, key_pem)
    try:
        register_cmd = (
            f'Register-ScheduledTask -TaskName "OBSClose" '
            f'-Action (New-ScheduledTaskAction -Execute "{exe_path}") '
            f'-Principal (New-ScheduledTaskPrincipal '
            f'-UserId $env:USERNAME -LogonType Interactive) '
            f'-Force | Out-Null'
        )
        run_cmd = 'Start-ScheduledTask -TaskName "OBSClose"'
        _, err = _ssh_exec(client, register_cmd)
        if err:
            logger.warning("OBSClose task registration returned stderr.")
        _, err = _ssh_exec(client, run_cmd)
        if err:
            logger.warning("OBSClose task start returned stderr.")
        logger.info("close.exe dispatched via Task Scheduler.")
    finally:
        client.close()


def _forward(local_sock: socket.socket, channel: paramiko.Channel) -> None:
    """Bidirectionally forward data between a local socket and a paramiko channel."""
    channel.settimeout(0.5)

    def _pipe(src_recv, dst_send) -> None:
        try:
            while True:
                data = src_recv(1024)
                if not data:
                    break
                dst_send(data)
        except (OSError, EOFError):
            pass
        except Exception as exc:
            logger.error("SSH tunnel forwarding failed: %s", error_summary(exc))

    t1 = threading.Thread(target=_pipe, args=(local_sock.recv, channel.sendall), daemon=True)
    t2 = threading.Thread(target=_pipe, args=(channel.recv, local_sock.sendall), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    local_sock.close()
    channel.close()


@contextmanager
def obs_tunnel(host: str, ssh_port: int, user: str, key_pem: str, ws_port: int):
    """
    Context manager that opens an SSH tunnel to the remote machine's OBS WebSocket port.

    Uses paramiko.Transport directly — no sshtunnel dependency.

    Usage:
        with obs_tunnel(host, ssh_port, user, key_pem, ws_port) as local_port:
            client = obs.ReqClient(host='localhost', port=local_port, ...)

    Args:
        host:     Remote hostname or IP.
        ssh_port: SSH port on the remote machine.
        user:     SSH username.
        key_pem:  PEM private key string.
        ws_port:  OBS WebSocket port on the remote machine (default 4455).

    Yields:
        int: The local port to connect to (tunnelled to remote ws_port).
    """
    pkey = paramiko.RSAKey.from_private_key(io.StringIO(key_pem))
    transport = paramiko.Transport((host, ssh_port))
    try:
        transport.connect(username=user, pkey=pkey)
    except Exception as exc:
        logger.error("SSH tunnel transport connect failed: %s", error_summary(exc))
        transport.close()
        raise

    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_sock.bind(("127.0.0.1", 0))
    local_port = server_sock.getsockname()[1]
    server_sock.listen(5)
    server_sock.settimeout(0.5)

    stop_event = threading.Event()

    def _accept_loop() -> None:
        while not stop_event.is_set():
            try:
                local_conn, _ = server_sock.accept()
                channel = transport.open_channel(
                    "direct-tcpip", ("127.0.0.1", ws_port), ("127.0.0.1", 0)
                )
                threading.Thread(
                    target=_forward, args=(local_conn, channel), daemon=True
                ).start()
            except socket.timeout:
                continue
            except OSError:
                break
            except Exception as exc:
                logger.error("SSH tunnel channel failed: %s", error_summary(exc))
                break

    accept_thread = threading.Thread(target=_accept_loop, daemon=True)
    accept_thread.start()

    try:
        logger.debug("SSH tunnel open on localhost:%d.", local_port)
        yield local_port
    finally:
        stop_event.set()
        server_sock.close()
        accept_thread.join(timeout=2)
        transport.close()
        logger.debug("SSH tunnel closed.")


