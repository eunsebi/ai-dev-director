"""Default trusted verification for a newly registered Apps project (runs inside the NAS job image).

The registry points new projects at this Director-owned script, so the builder cannot
change the command itself. Run from the project worktree. It runs the tests the NAS
image can execute (Python unittest, Node's built-in test runner), rejects tracked
credential files, and prints one `N passed, M failed` line for the verifier. A project
with no runnable tests fails, so the first mission has to add them. Swift and Android
builds are verified on the Mac through the separate `mac_source` handoff.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

TIMEOUT = 600
CREDENTIAL = re.compile(
    r"(^|/)(\.env(\..*)?|\.netrc|\.npmrc|\.pypirc|id_[a-z0-9]+|GoogleService-Info\.plist|google-services\.json"
    r"|.*\.(pem|key|p12|p8|pfx|keystore|jks|mobileprovision))$", re.I)
PY_TEST = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
NODE_TEST = re.compile(r"(^|/)[^/]*\.test\.(c|m)?js$")


def tracked(root):
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         capture_output=True, timeout=30, check=True).stdout
    return [os.fsdecode(name) for name in out.split(b"\0") if name]


def run(argv, root):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "NODE_OPTIONS"))}
    result = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=TIMEOUT, env=env)
    return result.returncode, result.stdout + result.stderr


def python_tests(root, files):
    if not any(PY_TEST.search(name) and not name.startswith(".") for name in files):
        return None
    code, output = run([sys.executable, "-m", "unittest", "discover", "-t", ".", "-s", ".", "-p", "test_*.py", "-v"], root)
    code2, output2 = (0, "")
    if any(re.search(r"_test\.py$", name) for name in files):
        code2, output2 = run([sys.executable, "-m", "unittest", "discover", "-t", ".", "-s", ".", "-p", "*_test.py", "-v"], root)
    ran = sum(int(n) for n in re.findall(r"^Ran (\d+) tests?", output + "\n" + output2, re.M))
    failed = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d+)", output + output2))
    if (code or code2) and not failed:
        failed = 1
    return ran - failed if ran >= failed else 0, failed, output + output2


def node_tests(root, files):
    names = [name for name in files if NODE_TEST.search(name) and not name.startswith(".")]
    if not names:
        return None
    code, output = run(["node", "--test", "--test-reporter=tap", *names], root)
    passed = sum(int(n) for n in re.findall(r"^# pass (\d+)$", output, re.M))
    failed = sum(int(n) for n in re.findall(r"^# fail (\d+)$", output, re.M))
    if code and not failed:
        failed = 1
    return passed, failed, output


def main():
    root = Path.cwd()
    files = tracked(root)
    leaked = sorted(name for name in files if CREDENTIAL.search(name))
    if leaked:
        print("credential-like files must not be in the project: " + ", ".join(leaked[:10]))
        print("0 passed, 1 failed")
        return 1
    passed = failed = 0
    details = []
    for suite in (python_tests, node_tests):
        result = suite(root, files)
        if result is None:
            continue
        ok, bad, output = result
        details.append(output[-4000:])
        passed, failed = passed + ok, failed + bad
    if not details:
        print("0 passed, 1 failed")
        print("No NAS-runnable tests (Python unittest or node --test) found. Add tests for the main and failure paths.")
        return 1
    # The verifier reads the first count it sees, so the summary comes first and runner
    # summaries in the details are reworded.
    print(f"{passed} passed, {failed} failed")
    for output in details:
        print(re.sub(r"\b(Ran|passed|failed)\b", lambda m: m[1].upper(), output))
    return 0 if failed == 0 and passed > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
