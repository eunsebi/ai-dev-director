"""Relay the Mac console's quota response once over SSH without publishing a port."""

import argparse
import shlex
import subprocess
from pathlib import PurePosixPath
from urllib.request import urlopen


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("ssh_host")
    parser.add_argument("limits_dir", type=PurePosixPath)
    args = parser.parse_args()
    if not args.limits_dir.is_absolute():
        parser.error("limits_dir must be absolute")
    with urlopen("http://127.0.0.1:8081/ops/limits", timeout=5) as response:
        payload = response.read()

    remote = (
        "umask 077; "
        f"cd {shlex.quote(str(args.limits_dir))} && "
        'temp=$(mktemp .snapshot.XXXXXXXX) && cat > "$temp" && mv "$temp" snapshot.json'
    )
    subprocess.run(
        ["ssh", "-oBatchMode=yes", "-oConnectTimeout=5", "--", args.ssh_host, remote],
        input=payload, timeout=10, check=True,
    )


if __name__ == "__main__":
    main()
