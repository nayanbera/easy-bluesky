"""ssh_manager.py — SSH-based remote RE Manager control (key auth only, no passwords)."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from .connection_settings import profile_slug

# ── SSH transport pool ─────────────────────────────────────────────────────────
# Each _get_client() call previously opened a full TCP connection + Ed25519
# key handshake (pure-Python PyNaCl/cffi, holds the GIL ~100 ms).  When
# several operations fire concurrently at startup (register, log tail, heartbeat,
# etc.) the overlapping handshakes stall CA callback and PVA threads for 300+ ms.
#
# Fix: cache one authenticated Transport per remote host.  Concurrent callers for
# the same host serialise on _pool_lock; the second caller finds an active transport
# and returns a new channel on it in microseconds — no handshake, no GIL hold.

_transport_pool: dict = {}   # cache_key → paramiko.Transport
_pool_lock = threading.Lock()


class _PooledClient:
    """
    Thin SSHClient facade backed by a shared Transport.
    exec_command / open_sftp work normally; close() is a no-op so callers
    cannot accidentally tear down the shared transport.
    """

    def __init__(self, transport):
        self._transport = transport

    def exec_command(self, command, timeout=None, **_kwargs):
        chan = self._transport.open_session()
        if timeout is not None:
            chan.settimeout(timeout)
        chan.exec_command(command)
        stdin  = chan.makefile("wb")
        stdout = chan.makefile("r")
        stderr = chan.makefile_stderr("r")
        return stdin, stdout, stderr

    def open_sftp(self):
        return self._transport.open_sftp_client()

    def get_transport(self):
        return self._transport

    def close(self):
        pass  # shared transport — caller must not close it


def _get_client(settings: dict):
    """Return an SSH facade backed by a cached transport (one handshake per host)."""
    try:
        import paramiko
    except ImportError:
        raise RuntimeError(
            "paramiko is not installed.\n"
            "Run:  pip install paramiko"
        )

    host     = settings["host"]
    port     = settings.get("ssh_port", 22)
    user     = settings.get("ssh_user", "")
    key_path = settings.get("ssh_key_path", "")

    if not user:
        raise ValueError("SSH user is not configured. Open Connection Settings.")
    if not key_path:
        raise ValueError("SSH key path is not configured. Open Connection Settings.")

    key_file = Path(key_path).expanduser()
    if not key_file.exists():
        raise FileNotFoundError(
            f"SSH private key not found: {key_file}\n"
            "Generate one with:  ssh-keygen -t ed25519\n"
            "Then copy the public key to the remote machine:\n"
            f"  ssh-copy-id -i {key_file}.pub {user}@{host}"
        )

    cache_key = f"{user}@{host}:{port}"

    with _pool_lock:
        transport = _transport_pool.get(cache_key)
        if transport and transport.is_active() and transport.is_authenticated():
            return _PooledClient(transport)

        # No active transport — full connect.  Held under _pool_lock so a burst
        # of concurrent callers serialises here; the second caller will find the
        # transport active and skip the handshake.
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=host,
            port=port,
            username=user,
            key_filename=str(key_file),
            timeout=10,
        )
        transport = client.get_transport()
        _transport_pool[cache_key] = transport
        return _PooledClient(transport)


def _re_manager_exe(settings: dict, profile: dict = None) -> str:
    """
    Return the path to start-re-manager on the remote host.

    Looks in *profile* first (per-instance conda settings from the registry),
    then falls back to global *settings*.  When conda_env is set, constructs
    the full path directly into the env's bin directory — no activation needed:
        {conda_path}/envs/{conda_env}/bin/start-re-manager

    Falls back to bare 'start-re-manager' (relies on PATH) when not set.
    ~ is replaced with $HOME for safe remote-shell expansion.
    """
    src  = profile or settings
    env  = src.get("conda_env", "").strip() or settings.get("conda_env", "").strip()
    base = (src.get("conda_path", "").strip()
            or settings.get("conda_path", "").strip()).replace("~", "$HOME")
    if env and base:
        return f"{base}/envs/{env}/bin/start-re-manager"
    return "start-re-manager"


def _instance_files(profile_name: str) -> tuple:
    """Return (remote_script, log_file, pid_file) for the given profile name."""
    slug = profile_slug(profile_name)
    return (
        f"/tmp/_easy_bluesky_{slug}.sh",
        f"/tmp/re-manager-{slug}.log",
        f"/tmp/re-manager-{slug}-procserv.pid",
    )


def _settings_for_profile(settings: dict, profile: dict) -> dict:
    """Return settings with host set to the profile's own host (if set).

    Profiles running on different machines in the network carry their own
    'host' field.  SSH operations (restart, stop, log tail) must target
    that host rather than the global settings host.
    """
    profile_host = profile.get("host", "").strip()
    if profile_host:
        s = dict(settings)
        s["host"] = profile_host
        return s
    return settings


def restart_re_manager(settings: dict, profile: dict) -> tuple:
    """
    SSH into the remote RE Manager host and restart the instance for *profile*.

    Uses procServ when available (ideal for EPICS beamlines — survives SSH
    disconnect reliably). Falls back to systemd-run --user --scope, then nohup.

    If settings['ssh_service'] is set, restarts via systemctl --user instead.

    Returns (success, message).
    """
    try:
        client = _get_client(_settings_for_profile(settings, profile))
    except Exception as e:
        return False, str(e)

    service = settings.get("ssh_service", "").strip()
    exe     = _re_manager_exe(settings, profile)

    try:
        if service:
            cmd = f"systemctl --user restart {service}"
            _, stdout, stderr = client.exec_command(cmd, timeout=15)
            stdout.channel.recv_exit_status()
            err = stderr.read().decode().strip()
            client.close()
            if err:
                return False, f"systemctl: {err}"
            return True, f"systemctl --user restart {service} OK"

        scripts_path   = "$HOME/.easy_bluesky/scripts"
        startup_script = "re_startup_mongo.py"
        devices_file   = profile.get("devices_file", "devices.py")
        ctrl_port      = profile.get("control_port", 60615)
        info_port      = profile.get("info_port", 60625)
        procserv_port  = profile.get("procserv_port", 60635)
        _zmq_pub_port  = profile.get("doc_port", 60632)
        profile_name   = profile.get("name", "Default")
        instance_name  = f"RE-{profile_name}"

        remote_script, log_file, pid_file = _instance_files(profile_name)

        # Write launcher script via SFTP — avoids all shell-quoting issues.
        # It sources .bash_profile for EPICS env vars, optionally activates the
        # conda env, then exec's start-re-manager.
        conda_env  = settings.get("conda_env",  "").strip()
        conda_path = settings.get("conda_path", "~/miniconda3").strip().replace("~", "$HOME")
        if conda_env:
            # Belt-and-suspenders: source conda.sh and activate the env even
            # when the full path is already used.  Helps when conda_path is
            # slightly wrong but the env name is correct and conda is on PATH.
            conda_block = (
                f"__conda_sh={conda_path}/etc/profile.d/conda.sh\n"
                f"[ -f \"$__conda_sh\" ] && source \"$__conda_sh\" 2>/dev/null\n"
                f"conda activate {conda_env} 2>/dev/null || true\n"
            )
        else:
            conda_block = ""
        mongo_db   = profile.get("mongo_db",   "").strip()
        mongo_host = profile.get("mongo_host", "").strip() or "localhost"
        mongo_port = int(profile.get("mongo_port", 27017))
        mongo_exports = (
            f"export EASY_BLUESKY_MONGO_DB={mongo_db}\n"
            f"export EASY_BLUESKY_MONGO_HOST={mongo_host}\n"
            f"export EASY_BLUESKY_MONGO_PORT={mongo_port}\n"
        ) if mongo_db else ""

        script_body = (
            "#!/bin/bash\n"
            "source ~/.bash_profile 2>/dev/null || source ~/.bashrc 2>/dev/null\n"
            + conda_block +
            f"export EASY_BLUESKY_DEVICES_FILE={devices_file}\n"
            f"export EASY_BLUESKY_PLANS_DIR={scripts_path}/{profile_slug(profile_name)}_plans\n"
            f"export BLUESKY_ZMQ_PUB_PORT={_zmq_pub_port}\n"
            "export PYTHONUNBUFFERED=1\n"
            + mongo_exports
            + f"if ! command -v \"{exe}\" >/dev/null 2>&1; then\n"
            f"  echo \"ERROR: {exe} not found.\"\n"
            f"  echo \"  Set Conda Environment and Conda Path in EasyBluesky"
            f" Connection Settings.\"\n"
            f"  exit 1\n"
            f"fi\n"
            f"exec {exe}"
            f" --zmq-control-addr tcp://*:{ctrl_port}"
            f" --zmq-info-addr tcp://*:{info_port}"
            f" --zmq-publish-console ON"
            f" --redis-name-prefix qs_{ctrl_port}"
            f" --startup-script {scripts_path}/{startup_script}"
            f" --existing-plans-devices {scripts_path}/existing_plans_and_devices.yaml"
            f" --user-group-permissions {scripts_path}/user_group_permissions.yaml"
            f" >> {log_file} 2>&1\n"
        )
        # Ensure remote scripts directory exists
        _, _home_out, _ = client.exec_command("echo $HOME", timeout=5)
        _remote_home = _home_out.read().decode().strip()
        _remote_scripts_dir = f"{_remote_home}/.easy_bluesky/scripts" if _remote_home else None
        if _remote_scripts_dir:
            client.exec_command(f"mkdir -p {_remote_scripts_dir}", timeout=5)

        sftp = client.open_sftp()
        with sftp.open(remote_script, "w") as f:
            f.write(script_body)
        sftp.chmod(remote_script, 0o755)

        # Upload bundled config files so the remote always has the latest versions.
        _scripts_pkg = Path(__file__).parent / "scripts"
        _always_upload = [startup_script, "easy_bluesky_common.py", "user_group_permissions.yaml"]
        for _fname in _always_upload:
            _local = _scripts_pkg / _fname
            if _remote_scripts_dir and _local.exists():
                try:
                    sftp.put(str(_local), f"{_remote_scripts_dir}/{_fname}")
                except Exception:
                    pass  # non-fatal

        # If the user has a locally-generated devices_sim.py, push it so the
        # remote is always in sync without a separate "Copy to Remote?" step.
        _user_scripts = Path.home() / ".easy_bluesky" / "scripts"
        _sim_local = _user_scripts / "devices_sim.py"
        if _remote_scripts_dir and _sim_local.exists():
            try:
                sftp.put(str(_sim_local), f"{_remote_scripts_dir}/devices_sim.py")
            except Exception:
                pass  # non-fatal

        # Sync user_plans.py (written by Plan Builder) so custom plans persist
        # across RE Manager restarts — re_startup_mongo.py imports it automatically.
        _plans_local = _user_scripts / "user_plans.py"
        if _remote_scripts_dir and _plans_local.exists():
            try:
                sftp.put(str(_plans_local), f"{_remote_scripts_dir}/user_plans.py")
            except Exception:
                pass  # non-fatal

        # Ensure the profile plans directory exists on the remote
        if _remote_scripts_dir:
            _slug = profile_slug(profile_name)
            _remote_plans_dir = f"{_remote_scripts_dir}/{_slug}_plans"
            try:
                sftp.mkdir(_remote_plans_dir)
            except OSError:
                pass  # already exists

        sftp.close()

        # ── Stop ──────────────────────────────────────────────────────────────
        # Stop only the RE Manager instance that owns this profile's ports.
        # We identify it by the ZMQ control port it is bound to, using lsof/fuser
        # to find the exact PID — this avoids killing RE Manager instances
        # belonging to other profiles running on the same remote host.
        # procServ wrapper is killed first (by pid file, then by port pattern)
        # so it does not immediately restart the RE Manager after the kill.
        stop_cmd = (
            # 1. Kill procServ by pid file, then by port pattern for this profile
            f"kill $(cat {pid_file} 2>/dev/null) 2>/dev/null; "
            f"rm -f {pid_file}; "
            f"pkill -f 'procServ.*{ctrl_port}' 2>/dev/null; "
            # The pid file may be gone (tmp cleaner) and procServ's own port
            # (not the control port) is what its command line contains, so also
            # match by that and by the manager's control-port argument.  The
            # [x] bracket trick keeps the pattern from matching this shell.
            f"pkill -f '[p]rocServ.*-n {instance_name} ' 2>/dev/null; "
            f"pkill -f '[s]tart-re-manager.*tcp://[*]:{ctrl_port} ' 2>/dev/null; "
            # 2. Kill the RE Manager process bound to THIS profile's control port
            f"_pids=$(lsof -t -i:{ctrl_port} 2>/dev/null || fuser {ctrl_port}/tcp 2>/dev/null); "
            f"[ -n \"$_pids\" ] && kill $_pids 2>/dev/null; "
            f"sleep 1; "
            f"_pids=$(lsof -t -i:{ctrl_port} 2>/dev/null || fuser {ctrl_port}/tcp 2>/dev/null); "
            f"[ -n \"$_pids\" ] && kill -9 $_pids 2>/dev/null; "
            # 3. Free the ZMQ PUB port for this profile so the new instance can bind it
            f"fuser -k {_zmq_pub_port}/tcp 2>/dev/null || "
            f"  kill $(lsof -t -i:{_zmq_pub_port} 2>/dev/null) 2>/dev/null; "
            f"true"
        )
        _, stdout, _ = client.exec_command(stop_cmd, timeout=15)
        try:
            stdout.channel.recv_exit_status()
        except Exception:
            pass   # bash self-terminated; RE Managers are still being killed

        time.sleep(2)  # let old processes fully exit before binding the ports

        # Wait until this profile's ports are really free; escalate to SIGKILL
        # after 5 s.  A leftover instance makes the new procServ exit silently.
        _ports = f"{ctrl_port} {info_port} {procserv_port}"
        _ere   = f":({ctrl_port}|{info_port}|{procserv_port})$"
        wait_cmd = (
            f"for _i in $(seq 1 12); do "
            f"  ss -ltn 2>/dev/null | awk '{{print $4}}' | grep -qE '{_ere}' || {{ echo PORTS_FREE; exit 0; }}; "
            f"  if [ $_i -eq 6 ]; then "
            f"    pkill -9 -f '[p]rocServ.*-n {instance_name} ' 2>/dev/null; "
            f"    pkill -9 -f '[s]tart-re-manager.*tcp://[*]:{ctrl_port} ' 2>/dev/null; "
            f"  fi; "
            f"  sleep 1; "
            f"done; "
            f"echo PORTS_BUSY; "
            f"for _p in {_ports}; do ss -ltnp 2>/dev/null | grep \":$_p \"; done"
        )
        try:
            _, wout, _ = client.exec_command(wait_cmd, timeout=25)
            _wres = wout.read().decode()
        except Exception:
            _wres = "PORTS_FREE"   # could not check; fall through to the log check
        if "PORTS_BUSY" in _wres:
            client.close()
            _held = _wres.split("PORTS_BUSY", 1)[1].strip()
            return False, (
                f"Could not stop the old RE Manager for profile {profile_name}: ports "
                f"{_ports} are still in use after 12 s.\n{_held}\n"
                f"Stop that process on the RE computer (another profile or a stale "
                f"instance may be using these ports), then restart again.")

        # ── Start ─────────────────────────────────────────────────────────────
        # Fresh channel — bash cmdline is just the procServ invocation, so no
        # self-match risk.  procServ daemonizes on its own; the nohup+setsid
        # fallback achieves the same effect when procServ is absent.
        run_cmd = (
            f"if command -v procServ &>/dev/null; then "
            f"  procServ --noautorestart -n {instance_name}"
            f" -L {log_file} -p {pid_file} {procserv_port}"
            f" /bin/bash {remote_script}; "
            f"else "
            f"  nohup setsid bash {remote_script} >> {log_file} 2>&1 & echo $! > {pid_file}; "
            f"fi"
        )
        _, stdout, stderr = client.exec_command(run_cmd, timeout=15)
        stdout.channel.recv_exit_status()
        # procServ creates its log file immediately; if it is missing the launch
        # failed silently (typically the old instance still holds the ports).
        time.sleep(2)
        _, chk, _ = client.exec_command(
            f"[ -e {log_file} ] && echo LOG_OK || echo LOG_MISSING", timeout=10)
        if "LOG_MISSING" in chk.read().decode():
            client.close()
            return False, (
                f"RE Manager (profile: {profile_name}) did not start: {log_file} was not "
                f"created. An old instance probably still holds ports {ctrl_port}/"
                f"{procserv_port}. On the RE computer run: "
                f"pkill -f 'procServ.*-n {instance_name} '; "
                f"pkill -f 'start-re-manager.*{ctrl_port}'  and restart again.")
        client.close()
        env_note = f" (conda env: {settings['conda_env']})" if settings.get("conda_env") else ""
        return True, f"RE Manager (profile: {profile_name}) restarted on remote host{env_note}"

    except Exception as e:
        try:
            client.close()
        except Exception:
            pass
        return False, f"SSH command failed: {e}"


def stop_re_manager(settings: dict, profile: dict) -> tuple:
    """SSH into the remote host and kill the RE Manager instance for *profile*."""
    try:
        client = _get_client(_settings_for_profile(settings, profile))
    except Exception as e:
        return False, str(e)

    service = settings.get("ssh_service", "").strip()
    try:
        if service:
            cmd = f"systemctl --user stop {service}"
        else:
            profile_name = profile.get("name", "Default")
            ctrl_port = profile.get("control_port", 60615)
            _, log_file, pid_file = _instance_files(profile_name)
            cmd = (
                # Kill procServ wrapper first (prevents immediate restart),
                # then kill only the RE Manager bound to this profile's port.
                f"if [ -f {pid_file} ]; then "
                f"  kill $(cat {pid_file}) 2>/dev/null; "
                f"  rm -f {pid_file}; "
                f"fi; "
                f"pkill -f 'procServ.*{ctrl_port}' 2>/dev/null; "
                f"pkill -f '[p]rocServ.*-n RE-{profile_name} ' 2>/dev/null; "
                f"pkill -f '[s]tart-re-manager.*tcp://[*]:{ctrl_port} ' 2>/dev/null; "
                f"_pids=$(lsof -t -i:{ctrl_port} 2>/dev/null || fuser {ctrl_port}/tcp 2>/dev/null); "
                f"[ -n \"$_pids\" ] && kill $_pids 2>/dev/null; "
                f"sleep 1; "
                f"_pids=$(lsof -t -i:{ctrl_port} 2>/dev/null || fuser {ctrl_port}/tcp 2>/dev/null); "
                f"[ -n \"$_pids\" ] && kill -9 $_pids 2>/dev/null; "
                f"true"
            )
        _, stdout, stderr = client.exec_command(cmd, timeout=10)
        stdout.channel.recv_exit_status()
        client.close()
        return True, "RE Manager stopped on remote host"
    except Exception as e:
        try:
            client.close()
        except Exception:
            pass
        return False, f"SSH stop failed: {e}"


def get_used_ports_ssh(settings: dict) -> set:
    """SSH to the remote and return the set of TCP ports currently listening.

    Runs 'ss -tlnH' (or netstat fallback) on the remote — one round-trip,
    sub-second.  Returns an empty set on any error so callers can fall back
    gracefully.
    """
    try:
        client = _get_client(settings)
        _, stdout, _ = client.exec_command(
            "ss -tlnH 2>/dev/null || netstat -tlnp 2>/dev/null",
            timeout=8,
        )
        output = stdout.read().decode()
        client.close()
    except Exception:
        return set()

    ports = set()
    for line in output.splitlines():
        # ss:      LISTEN 0 128 0.0.0.0:60615  0.0.0.0:*
        # netstat: tcp    0   0 0.0.0.0:60615  0.0.0.0:* LISTEN
        for token in line.split():
            if ":" in token:
                try:
                    port = int(token.rsplit(":", 1)[-1])
                    if 1 <= port <= 65535:
                        ports.add(port)
                except ValueError:
                    pass
    return ports


def wait_for_port(host: str, port: int, timeout: int = 30) -> bool:
    """Poll host:port every 2 s until it accepts a connection or timeout expires."""
    import socket, time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=2):
                return True
        except OSError:
            time.sleep(2)
    return False


# ── Operator lock ─────────────────────────────────────────────────────────────

def _operator_lock_file(profile_name: str) -> str:
    """Remote path of the operator lock file for the given profile."""
    slug = profile_slug(profile_name)
    return f"/tmp/.easy_bluesky_{slug}.operator"


def read_operator_lock(settings: dict, profile: dict) -> dict | None:
    """
    Read the operator lock file from the remote machine.
    Returns the holder dict or None if the lock is free or unreadable.
    """
    import json as _json
    lock_path = _operator_lock_file(profile.get("name", "Default"))
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        _, stdout, _ = client.exec_command(f"cat {lock_path} 2>/dev/null", timeout=5)
        data = stdout.read().decode().strip()
        client.close()
        if not data:
            return None
        return _json.loads(data)
    except Exception:
        return None


def claim_operator_lock(settings: dict, profile: dict) -> tuple:
    """Write the operator lock file on the remote, claiming this session."""
    import json as _json, socket as _socket
    from datetime import datetime as _dt
    lock_path = _operator_lock_file(profile.get("name", "Default"))
    payload = _json.dumps({
        "host":  _socket.gethostname(),
        "user":  settings.get("ssh_user", ""),
        "since": _dt.utcnow().isoformat(),
    })
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        sftp = client.open_sftp()
        with sftp.open(lock_path, "w") as f:
            f.write(payload)
        sftp.close()
        client.close()
        return True, "Operator lock claimed"
    except Exception as e:
        return False, str(e)


def release_operator_lock(settings: dict, profile: dict) -> tuple:
    """Delete the operator lock file on the remote machine."""
    lock_path = _operator_lock_file(profile.get("name", "Default"))
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        _, stdout, _ = client.exec_command(f"rm -f {lock_path}", timeout=5)
        stdout.channel.recv_exit_status()
        client.close()
        return True, "Operator lock released"
    except Exception as e:
        return False, str(e)


# ── Remote profile-plans directory operations ────────────────────────────────


def _plans_dir_name(profile_name: str) -> str:
    """Return the remote sub-directory name for a profile's plans."""
    return f"{profile_slug(profile_name)}_plans"


def list_remote_plan_files(settings: dict, profile: dict) -> list:
    """Return a sorted list of .py filenames in the profile's plans dir.

    Creates the plans directory on the remote if it does not yet exist.
    Returns an empty list on any error.
    """
    pname = profile.get("name", "Default")
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        sftp   = client.open_sftp()
        _, stdout, _ = client.exec_command(
            "echo $HOME", timeout=5
        )
        remote_home = stdout.read().decode().strip() or "~"
        plans_dir = f"{remote_home}/.easy_bluesky/scripts/{_plans_dir_name(pname)}"
        try:
            sftp.mkdir(plans_dir)
        except OSError:
            pass  # already exists
        files = sorted(
            f for f in sftp.listdir(plans_dir) if f.endswith(".py")
        )
        sftp.close()
        client.close()
        return files
    except Exception:
        return []


def read_remote_plan_file(settings: dict, profile: dict, filename: str) -> str:
    """Read and return the text content of a .py file in the profile's plans dir."""
    pname = profile.get("name", "Default")
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        sftp   = client.open_sftp()
        _, stdout, _ = client.exec_command("echo $HOME", timeout=5)
        remote_home = stdout.read().decode().strip() or "~"
        path = f"{remote_home}/.easy_bluesky/scripts/{_plans_dir_name(pname)}/{filename}"
        with sftp.open(path, "r") as fh:
            content = fh.read().decode("utf-8")
        sftp.close()
        client.close()
        return content
    except Exception as e:
        raise IOError(f"Cannot read {filename}: {e}") from e


def write_remote_plan_file(settings: dict, profile: dict,
                           filename: str, content: str) -> tuple:
    """Write *content* to a .py file in the profile's plans dir.

    Returns (success, message).
    """
    pname = profile.get("name", "Default")
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        sftp   = client.open_sftp()
        _, stdout, _ = client.exec_command("echo $HOME", timeout=5)
        remote_home = stdout.read().decode().strip() or "~"
        plans_dir = f"{remote_home}/.easy_bluesky/scripts/{_plans_dir_name(pname)}"
        try:
            sftp.mkdir(plans_dir)
        except OSError:
            pass
        path = f"{plans_dir}/{filename}"
        with sftp.open(path, "w") as fh:
            fh.write(content.encode("utf-8"))
        # Record who saved the file, next to the script_upload records (best effort).
        try:
            import json as _json
            import time as _time
            from .plan_provenance import plan_names_in, this_host, this_user
            names = plan_names_in(content)
            if names:
                log_dir = f"{remote_home}/.easy_bluesky"
                try:
                    sftp.mkdir(log_dir)
                except OSError:
                    pass
                line = _json.dumps({"time": _time.time(), "host": this_host(),
                                    "user": this_user(), "source": path,
                                    "names": names}) + "\n"
                with sftp.open(f"{log_dir}/plan_uploads.jsonl", "a") as fh:
                    fh.write(line.encode("utf-8"))
        except Exception:
            pass
        sftp.close()
        client.close()
        return True, f"Saved to remote:{path}"
    except Exception as e:
        return False, str(e)


def delete_remote_plan_file(settings: dict, profile: dict, filename: str) -> tuple:
    """Delete a .py file from the profile's plans dir.  Returns (success, message)."""
    pname = profile.get("name", "Default")
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        sftp   = client.open_sftp()
        _, stdout, _ = client.exec_command("echo $HOME", timeout=5)
        remote_home = stdout.read().decode().strip() or "~"
        path = f"{remote_home}/.easy_bluesky/scripts/{_plans_dir_name(pname)}/{filename}"
        sftp.remove(path)
        sftp.close()
        client.close()
        return True, f"Deleted {filename}"
    except Exception as e:
        return False, str(e)


def test_ssh_connection(settings: dict) -> tuple:
    """
    Verify SSH connectivity and optionally check that the conda env exists.
    Returns (success, message).
    """
    try:
        client = _get_client(settings)
    except Exception as e:
        return False, str(e)

    try:
        # Basic connectivity
        _, stdout, _ = client.exec_command("echo ok", timeout=5)
        if stdout.read().decode().strip() != "ok":
            client.close()
            return False, "Unexpected response to echo"

        # If a conda env is configured, verify start-re-manager exists there
        env = settings.get("conda_env", "").strip()
        if env:
            exe = _re_manager_exe(settings)
            check_cmd = f"test -x {exe} && echo found"
            _, stdout2, _ = client.exec_command(check_cmd, timeout=10)
            result = stdout2.read().decode().strip()
            if result != "found":
                client.close()
                return False, (
                    f"SSH OK, but start-re-manager not found at:\n{exe}\n"
                    f"Check Conda path and env name in Connection Settings."
                )

            # Also report procServ availability
            _, stdout3, _ = client.exec_command(
                "which procServ 2>/dev/null && procServ --version 2>&1 | head -1", timeout=5
            )
            procserv_info = stdout3.read().decode().strip()
            client.close()
            ps_note = f"  |  {procserv_info}" if procserv_info else "  |  procServ not found"
            return True, f"SSH OK  |  start-re-manager found in env '{env}'{ps_note}"

        client.close()
        return True, "SSH connection OK"

    except Exception as e:
        try:
            client.close()
        except Exception:
            pass
        return False, str(e)


def get_zmq_clients(settings: dict, control_port: int, info_port: int) -> list:
    """Return sorted list of unique client IPs connected to the RE Manager ZMQ ports.

    Runs `ss -tn` on the remote machine via SSH and parses peer addresses for the
    given control and info ports.  Returns an empty list on any error.
    """
    try:
        client = _get_client(settings)
        cmd = f"ss -tn 2>/dev/null | grep -E ':{control_port}[[:space:]]|:{info_port}[[:space:]]'"
        _, stdout, _ = client.exec_command(cmd, timeout=5)
        output = stdout.read().decode()
        client.close()

        ips: set = set()
        for line in output.splitlines():
            parts = line.split()
            # ss -tn columns: State Recv-Q Send-Q Local:Port Peer:Port
            if len(parts) < 5:
                continue
            peer = parts[4]           # e.g. "164.54.169.16:54589"
            ip = peer.rsplit(":", 1)[0]
            if ip and ip != "*":
                ips.add(ip)
        return sorted(ips)
    except Exception:
        return []


# ── Connected-client registry (one file per client, mtime = heartbeat) ────────

def _client_file(profile_name: str, hostname: str) -> str:
    """Remote path of the heartbeat file for one EasyBluesky client."""
    slug = profile_slug(profile_name)
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in hostname)
    return f"/tmp/.easy_bluesky_{slug}_client_{safe}.json"


def _client_glob(profile_name: str) -> str:
    slug = profile_slug(profile_name)
    return f"/tmp/.easy_bluesky_{slug}_client_*.json"


def register_client(settings: dict, profile: dict, hostname: str) -> None:
    """Write our heartbeat file to the remote machine (called on connect)."""
    import json as _json, socket as _socket
    path = _client_file(profile.get("name", "Default"), hostname)
    try:
        local_ip = _socket.gethostbyname(_socket.gethostname())
    except Exception:
        local_ip = "unknown"
    payload = _json.dumps({"host": hostname, "ip": local_ip})
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        client.exec_command(f"echo '{payload}' > {path}", timeout=5)
        client.close()
    except Exception:
        pass


def unregister_client(settings: dict, profile: dict, hostname: str) -> None:
    """Remove our heartbeat file from the remote machine (called on disconnect)."""
    path = _client_file(profile.get("name", "Default"), hostname)
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        client.exec_command(f"rm -f {path}", timeout=5)
        client.close()
    except Exception:
        pass


def list_clients(settings: dict, profile: dict,
                 control_port: int, info_port: int,
                 stale_secs: int = 90,
                 heartbeat_payload: str = "") -> list:
    """Return sorted list of unique client IPs currently connected.

    Combines two sources:
    - ``ss`` output for live ZMQ connections (authoritative for active TCP).
    - Heartbeat files whose mtime is within *stale_secs* (catches clients
      that are connected but currently idle between polls).

    If *heartbeat_payload* is non-empty, the caller's heartbeat file is
    refreshed in the same SSH session (avoids a second connection).

    Returns a sorted list of unique IP strings.
    """
    import json as _json
    glob  = _client_glob(profile.get("name", "Default"))
    # ss -tn columns: State RecvQ SendQ Local Peer
    # We filter rows where the LOCAL address ends with :control_port or :info_port
    # (i.e. the server side) so we only count clients for THIS profile's ports,
    # not clients of other profiles whose peer port happens to match.
    heartbeat_cmd = ""
    if heartbeat_payload:
        hb_path = _client_file(profile.get("name", "Default"),
                               _json.loads(heartbeat_payload).get("host", "unknown"))
        heartbeat_cmd = f"echo '{heartbeat_payload}' > {hb_path}; "
    cmd = (
        heartbeat_cmd
        + f"find /tmp -maxdepth 1 -name '{glob.split('/')[-1]}' "
        f"-mmin -{stale_secs // 60 + 1} -exec cat {{}} \\; 2>/dev/null; "
        f"echo '---'; "
        f"ss -tn 2>/dev/null | awk '$4 ~ /:{control_port}$/ || $4 ~ /:{info_port}$/ {{print}}'"
    )
    try:
        client = _get_client(_settings_for_profile(settings, profile))
        _, stdout, _ = client.exec_command(cmd, timeout=8)
        output = stdout.read().decode()
        client.close()
    except Exception:
        return []

    ips: set = set()
    section = "files"
    for line in output.splitlines():
        if line.strip() == "---":
            section = "ss"
            continue
        if section == "files":
            try:
                d = _json.loads(line)
                if d.get("ip"):
                    ips.add(d["ip"])
            except Exception:
                pass
        else:
            parts = line.split()
            if len(parts) >= 5:
                peer = parts[4]
                ip = peer.rsplit(":", 1)[0].strip("[]")
                # Normalise IPv4-mapped IPv6 (::ffff:a.b.c.d → a.b.c.d)
                if ip.lower().startswith("::ffff:"):
                    ip = ip[7:]
                if ip and ip != "*":
                    ips.add(ip)
    return sorted(ips)
