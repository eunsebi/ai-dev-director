#!/opt/venv/bin/python
"""Check both subscriptions immediately before starting a model CLI."""

import os
import sys
import time
from pathlib import Path

from core.apps_flow import quota_hold
from core.env_utils import get_sanitized_env
from core.subscription_limits import external_apps_snapshot


name = Path(sys.argv[0]).name
args = sys.argv[1:]
if args != ["--version"] and args != ["auth", "status"] and args != ["login", "status"]:
    reason = quota_hold(external_apps_snapshot(), time.time())
    if reason:
        sys.exit("USAGE_LIMIT_GUARD: " + reason)
    if name == "claude":
        args = ["--effort", "low", *args]
    else:
        # The proposal builder supplies source in the prompt and applies the diff
        # itself. Shell tools would need a second namespace inside Docker.
        args = ["-c", 'model_reasoning_effort="low"', "--disable", "shell_tool",
                "--disable", "unified_exec", "--disable", "shell_snapshot", *args]

executable = "/opt/cli/node_modules/.bin/" + name
os.execve(executable, [executable, *args], get_sanitized_env())
