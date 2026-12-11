"""Start or stop the read-only web console from the short NAS cron (auto_start_tick.py).

Up only while a Director job container runs (button, auto start or an operator's
`compose run director …`); stopped on the first tick without one. The console also
exits on its own (console_ro.py), so a missed tick never leaves it running.
"""

import subprocess

import buttons
import quota_tick

CONSOLE = buttons.CONSOLE


def mission_running(names):
    """A Director job container: the named cron jobs or a manual `compose run director`."""
    return bool(set(names) & set(buttons.OTHER_JOBS)) or any(
        name.startswith("apps-director-director-run-") for name in names)


def tick(env_file, control, home):
    """One pass. Returns True when the console state changed (the snapshot is then republished)."""
    names = buttons.container_names()
    up, want = CONSOLE in names, mission_running(names)
    if want and not up:
        subprocess.run([*quota_tick.DOCKER, "compose", "--env-file", str(env_file),
                        "-f", str(quota_tick.HERE / "compose.console.yaml"),
                        "run", "-d", "--rm", "--name", CONSOLE, "console"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)
    elif up and not want:
        subprocess.run([*quota_tick.DOCKER, "stop", "-t", "5", CONSOLE],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)
    else:
        return False
    buttons.publish(control, home, want, force=True, console=want)
    return True
