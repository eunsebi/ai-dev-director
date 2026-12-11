"""Process read-only web console requests in the existing short NAS cron."""

import fcntl
import json
import subprocess
import time

import buttons
import quota_tick

CONSOLE = buttons.CONSOLE
FORCE_SECONDS = 60 * 60
PEEK_SQL = """
SELECT coalesce((SELECT json_build_object('id', id, 'kind', kind, 'status', status,
    'claimed_at', floor(extract(epoch FROM claimed_at)))
    FROM ops_actions
    WHERE kind IN ('apps_director_console_on', 'apps_director_console_off')
      AND status IN ('queued', 'running')
    ORDER BY requested_at LIMIT 1), 'null'::json)
"""


def mission_running(names):
    """A Director job container: the named cron jobs or a manual compose run."""
    return bool(set(names) & set(buttons.OTHER_JOBS)) or any(
        name.startswith("apps-director-director-run-") for name in names)


def stop():
    subprocess.run([*quota_tick.DOCKER, "stop", "-t", "5", CONSOLE],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)


def start(env_file, until):
    env = ["-e", f"DIRECTOR_CONSOLE_FORCED_UNTIL={until}"] if until else []
    subprocess.run([*quota_tick.DOCKER, "compose", "--env-file", str(env_file),
                    "-f", str(quota_tick.HERE / "compose.console.yaml"),
                    "run", "-d", "--rm", "--name", CONSOLE, *env, "console"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)


def save_policy(path, policy):
    staging = path.with_suffix(".tmp")
    staging.write_text(json.dumps(policy), encoding="utf-8")
    staging.replace(path)


def tick(env_file, control, home):
    """One pass. A claimed request is retried with its original deadline after interruption."""
    with (control / "console-tick.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return reconcile(env_file, control, home)


def reconcile(env_file, control, home):
    action = quota_tick.read_database(PEEK_SQL)
    if action and action["status"] == "queued":
        if not buttons.claim(action["id"]):
            return False
        # Use the committed claim timestamp on both the first attempt and any retry.
        action = quota_tick.read_database(PEEK_SQL)
    names = buttons.container_names()
    active, up = mission_running(names), CONSOLE in names
    policy_path = control / "console-policy.json"
    policy = buttons.load(policy_path) or {}
    until = policy.get("until")
    now = time.time()
    if action and policy.get("id") != action["id"]:
        new_until = None
        if action["kind"] == "apps_director_console_on":
            new_until = until if until and until > now else int(action["claimed_at"]) + FORCE_SECONDS
            # Replace the automatic container so the new one has its own hard deadline.
            if up and new_until != until:
                stop()
                up = False
        policy = {"id": action["id"], "until": new_until}
        save_policy(policy_path, policy)
        until = new_until

    changed = up != (CONSOLE in names)
    if policy and (not until or until <= now):
        if up:
            stop()
            up = False
            changed = True
        # A manual stop or expiry closes the console for the rest of this mission.
        if not active and not action:
            policy_path.unlink()
    elif not up and (until or active):
        start(env_file, until)
        up = True
        changed = True
    # In automatic mode the container watchdog closes it after three idle minutes.
    if changed or action:
        buttons.publish(control, home, active, force=True, console=up)
    if action:
        expired = action["kind"] == "apps_director_console_on" and not up
        summary = "웹 콘솔 켜짐" if up else "웹 콘솔 켜기 시간 만료" if expired else "웹 콘솔 꺼짐"
        buttons.finish(action["id"], not expired, summary)
    return changed
