"""One-shot Mac receiver and NAS-side SSH forced command for Apps verification."""

import argparse
import base64
import fcntl
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.request import Request, urlopen
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from core.apps_mac_exchange import (
    APP, BUILD_OR_RUN_ERROR, MAX_MESSAGE, SHA, digest, extract, failure_names, read_json, request_id, validate_result,
    write_json,
)
from core.apps_mac_runner import TrialRunner
from core.apps_work import STAGES as APPS_WORK, board, clean_progress
from core.apps_ios_install import KIND as IOS_INSTALL_BUILD, check_manifest as check_install_manifest
from core import apps_mac_setup
from core.company_mac_jobs import ARTIFACT_MAX, CAPTURE, JOBS, RENDER, artifact, summary as company_summary

MAILBOX_COMMAND = "mac-mailbox-v1"


class MailboxSSHError(Exception):
    """An allowlisted diagnostic without remote stderr or connection details."""


def ssh_failure_type(stderr):
    message = stderr.lower()
    reasons = (
        (b"operation not permitted", "network-access-denied"),
        (b"no route to host", "network-unreachable"),
        (b"network is unreachable", "network-unreachable"),
        (b"connection refused", "connection-refused"),
        (b"timed out", "connection-timeout"),
        (b"could not resolve hostname", "hostname-lookup"),
        (b"host key verification failed", "host-key-verification"),
        (b"remote host identification has changed", "host-key-verification"),
        (b"permission denied", "authentication-or-key-access"),
        (b"no such identity", "key-file-unavailable"),
        (b"bad configuration option", "ssh-configuration"),
        (b"mailbox command required", "mailbox-command-rejected"),
        (b"invalid mailbox request", "mailbox-request-rejected"),
        (b"connection closed", "connection-closed"),
        (b"connection reset", "connection-closed"),
    )
    return next((kind for phrase, kind in reasons if phrase in message), "ssh-exit-unknown")


def live_mission(root, manifest):
    scope = manifest.get("scope")
    mission_id = scope.get("mission") if scope else manifest.get("mission")
    if mission_id is None:
        return True
    if not isinstance(mission_id, str) or not apps_mac_setup.MISSION.fullmatch(mission_id):
        return False
    app = manifest.get("target") if manifest.get("stage") == "setup" else manifest.get("app")
    try:
        mission = read_json(root.parent / "data" / "missions" / f"{mission_id}.json")
        if (mission.get("mission_id") != mission_id or mission.get("source") != f"apps:{app}"
                or mission.get("stop_requested")):
            return False
        if manifest.get("stage") == IOS_INSTALL_BUILD:
            check_install_manifest(manifest)
            step = mission["steps"][-1]
            final = step["result"]
            if (mission.get("status") != "DONE" or final["review_verdict"] != "pass"
                    or final["final_state"] != "PASS"):
                return False
            trial_dir = root / manifest["trial_id"]
            changed = read_json(trial_dir / "request.json")
            result = validate_result(read_json(trial_dir / "result.json"), changed)
            return (changed["stage"] == "changed" and changed["scope"] == scope
                    and changed["sourceSha256"] == manifest["source_sha256"]
                    and result == final["mac_trial"] and result["status"] == "passed")
        return mission.get("status") in ("RUNNING", "BLOCKED")
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return False


def publish_activity(config, row):
    send_snapshot(config, "apps_mac_activity", row["updated_at"], {"run": row})


def publish_progress(config, root):
    """Send the board only when it changed. False means the site refused it and the Mac should ask again."""
    rows = board(root)
    shown = json.dumps([{key: value for key, value in row.items() if key != "updated"} for row in rows], ensure_ascii=False, sort_keys=True)
    sha, sent = digest(shown.encode()), root / "board-sent.json"
    with (root / "board.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if sent.exists() and read_json(sent).get("sha256") == sha:
            return True
        try:
            send_snapshot(config, "apps_progress", time.time(), {"apps": rows}, timeout=8)
        except (OSError, ValueError, KeyError):
            return False
        write_json(sent, {"sha256": sha})
    return True


def send_snapshot(config, kind, stamp, data, timeout=1):
    from buttons import env_values

    env = env_values(config)
    origin = env["PAPERCODE_INGEST_URL"].rstrip("/").removesuffix("/v1")
    body = dict(kind=kind, source="apps-mac-mailbox", generated_at=datetime.fromtimestamp(stamp, timezone.utc).isoformat(), data=data)
    request = Request(origin + "/v1/ops/snapshot", json.dumps(body).encode(), method="POST",
                      headers={"Content-Type": "application/json",
                               "Authorization": "Bearer " + env["PAPERCODE_OPS_TOKEN"]})
    with urlopen(request, timeout=timeout) as response:
        response.read(4096)


def mailbox_call(root, message, activity_config=None):
    action = message["action"]
    if action == "list":
        manifests = []
        for path in sorted(root.glob("*/request.json")):
            directory = path.parent
            if not ((directory / "result.json").exists() or (directory / "superseded").exists()):
                manifest = read_json(path)
                if live_mission(root, manifest):
                    manifests.append(manifest)
        return manifests
    directory = root / request_id(message["request"])
    if (directory / "superseded").exists():
        raise ValueError("superseded request")
    manifest = read_json(directory / "request.json")
    if message.get("sourceSha256") != manifest["sourceSha256"]:
        raise ValueError("unexpected request hash")
    if action == "fetch":
        if not live_mission(root, manifest):
            raise ValueError("Mac mission has ended")
        return base64.b64encode((directory / "source.zip").read_bytes()).decode("ascii")
    if action == "progress":
        write_json(directory / "progress.json", clean_progress(message["progress"]))
        control = directory / "control.json"
        return {"stored": True, "control": read_json(control) if control.exists() else [],
                "sent": publish_progress(activity_config, root) if activity_config else True}
    if action == "activity":
        from core.apps_mac_activity import clean
        row = clean(message["activity"], manifest)
        with (directory / "activity.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = directory / "activity.json"
            old = read_json(path) if path.exists() else {}
            if not old or (old["status"] != "finished" and row["updated_at"] >= old["updated_at"]):
                write_json(path, row)
            else:
                return {"stored": True}
        if row["stage"] == IOS_INSTALL_BUILD and row["status"] == "finished":
            return {"stored": True}  # Publish only once the validated result is available.
        if activity_config:
            try:
                publish_activity(activity_config, row)
            except (OSError, ValueError, KeyError):
                # The existing mailbox and trial verification remain authoritative.
                pass
        return {"stored": True}
    if action == "result":
        result = validate_result(message["result"], manifest)
        # Lock through the conditional write so a retried upload never replaces evidence.
        with (directory / "result.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = directory / "result.json"
            if path.exists() and read_json(path) != result:
                raise ValueError("conflicting result")
            if not path.exists():
                write_json(path, result)
        if manifest.get("stage") == APPS_WORK["apps-mac-dev"] and activity_config:
            publish_progress(activity_config, root)
        if manifest.get("stage") == IOS_INSTALL_BUILD:
            from core.apps_mac_activity import clean
            try:
                activity = directory / "activity.json"
                with (directory / "activity.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    row = clean(read_json(activity), manifest)
                    row.update(status="finished", build_status=result["status"], exit_code=int(result["status"] != "succeeded"))
                    write_json(activity, row)
                if activity_config:
                    publish_activity(activity_config, row)
            except (OSError, ValueError, KeyError, TypeError):
                pass  # Activity reporting must not affect delivery of the validated result.
        return {"stored": True}
    raise ValueError("invalid action")


def ssh_call(host, message, config_path=None):
    cli = ["/usr/bin/ssh"]
    if config_path:
        cli.extend(["-F", config_path])
    try:
        result = subprocess.run(
            [*cli, "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=5", "--",
             host, MAILBOX_COMMAND],
            input=json.dumps(message).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=2 if message.get("action") == "activity" else 35,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise MailboxSSHError("connection-timeout") from None
    except OSError:
        raise MailboxSSHError("ssh-executable-unavailable") from None
    if result.returncode:
        raise MailboxSSHError(ssh_failure_type(result.stderr))
    reply = result.stdout
    if len(reply) > MAX_MESSAGE:
        raise MailboxSSHError("mailbox-response-size")
    try:
        return json.loads(reply)
    except ValueError:
        raise MailboxSSHError("mailbox-response-format") from None


def execute(app, folder, activity=None):
    from core.process_runner import ProcessTreeRunner
    from core.verifier import Verifier

    command = app["command"]
    if not isinstance(command, list) or not command or not Path(command[0]).is_absolute():
        raise ValueError("locally approved absolute command required")
    isolated = folder / ".director-test"
    isolated.mkdir()
    home = isolated / "home"
    tmp = isolated / "tmp"
    home.mkdir()
    tmp.mkdir()
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin", "HOME": str(home), "TMPDIR": str(tmp),
           "LANG": "en_US.UTF-8"}
    # The old Android script changes into its own directory. Stage the trusted Mac copy beside the source.
    if app.get("trusted_script"):
        source = Path(app["trusted_script"])
        if not source.is_absolute() or not source.is_file() or source.is_symlink():
            raise ValueError("invalid local test script")
        script = folder / ".director-test.sh"
        with script.open("xb") as stream:
            stream.write(source.read_bytes())
        command = [*command, str(script)]
    timeout = min(900, max(1, int(app.get("timeout", 600))))
    if activity:
        from core.apps_mac_activity import PROGRAMS
        name = Path(command[0]).name
        activity.program = name if name in PROGRAMS else "빌드 도구"
        activity.started = time.time()
    result = ProcessTreeRunner.run(argv=command, cwd=str(folder), env=env, timeout=timeout, no_output_timeout=timeout,
                                   **({"on_heartbeat": activity.heartbeat, "heartbeat_interval": 5} if activity else {}))
    if activity:
        if activity.pid == os.getpid():
            activity.pid = result.pid
        activity.finish(result.exit_code)
    counts = Verifier._parse_test_counts(result.stdout + "\n" + result.stderr)
    if not counts["total"] and app.get("trusted_pass_line") in result.stdout.splitlines():
        counts["passed"] = 1
    if result.timed_out:
        status = "timeout"
    elif result.exit_code or not counts["passed"] or counts["failed"]:
        status = "failed"
    else:
        status = "passed"
    from core.apps_release import TESTS
    output = result.stdout + "\n" + result.stderr
    cases = {name: "PASS" for name in TESTS if re.search(
        r"^Test Case '[^'\n]*[ .]" + name + r"\]?' passed \(", output, re.M)}
    failures = failure_names(output) if status != "passed" else []
    if status != "passed" and not failures:
        failures = [BUILD_OR_RUN_ERROR]   # the build or the runner failed before any test reported
    return {"status": status, "passed": counts["passed"], "failed": counts["failed"],
            **({"cases": cases} if cases else {}), **({"failures": failures} if failures else {})}


def execute_company(kind, settings, folder):
    from core.process_runner import ProcessTreeRunner

    output = folder / ("output.mov" if kind == CAPTURE else "output.mp4")
    if kind == CAPTURE:
        helper = Path(settings["capture_helper"])
        if not helper.is_absolute() or helper.name != "company-window-capture":
            raise ValueError("local window-only capture helper required")
        command = [str(helper), settings["bundle_id"], settings["window_title"], str(output)]
    else:
        ffmpeg = Path(settings["ffmpeg"])
        if not ffmpeg.is_absolute() or ffmpeg.name != "ffmpeg":
            raise ValueError("local FFmpeg path required")
        command = [str(ffmpeg), "-nostdin", "-protocol_whitelist", "file", "-f", "mov",
                   "-i", str(folder / "input.mp4"), "-t", "120", "-vf",
                   "scale=1280:1920:force_original_aspect_ratio=decrease:force_divisible_by=2",
                   "-c:v", "libx264", "-c:a", "aac", "-fs", str(ARTIFACT_MAX), str(output)]
    timeout = JOBS[kind][1]
    result = ProcessTreeRunner.run(argv=command, cwd=str(folder), env={"PATH": "/usr/bin:/bin"},
                                   timeout=timeout, no_output_timeout=timeout)
    if result.timed_out:
        return {"status": "timeout"}
    if result.exit_code or not output.is_file() or output.stat().st_size > ARTIFACT_MAX:
        return {"status": "failed"}
    evidence = {"artifact": base64.b64encode(output.read_bytes()).decode("ascii")}
    artifact(evidence)
    return {"status": "passed", "passed": 1, **evidence}


def receive_one(manifest, apps, state, trial, call, setup=None):
    """setup: (config_path, templates) when this Mac accepts new-app Mac-use approvals."""
    app, rid, sha = (manifest[key] for key in ("app", "request", "sourceSha256"))
    request_id(rid)
    is_setup = app == apps_mac_setup.SETUP
    if not APP.fullmatch(app) or not SHA.fullmatch(sha) or (app not in apps and not (is_setup and setup)):
        return "unregistered"
    if manifest.get("stage") == IOS_INSTALL_BUILD:
        from core.apps_ios_runner import receive

        return receive(manifest, apps[app], state, trial, call)
    if app in APPS_WORK:
        from core.apps_orca import receive as receive_work

        return receive_work(manifest, apps[app], state, trial, call)
    identity = {"request": rid, "sourceSha256": sha}
    result_path = state / (rid + ".json")
    if result_path.exists():
        result = validate_result(read_json(result_path), manifest)
        call({"action": "result", **identity, "result": result})
        return "uploaded"
    expires = datetime.fromisoformat(manifest["expiresAt"])
    summary = manifest["changeSummary"]
    if expires.tzinfo is None or not isinstance(summary, str) or not 1 <= len(summary) <= 500:
        raise ValueError("invalid request metadata")
    company = app in JOBS
    if company != (manifest.get("stage") == "company") or is_setup != (manifest.get("stage") == apps_mac_setup.STAGE):
        raise ValueError("wrong Mac job type")
    if company and summary != company_summary(app, summary.split(" · ", 1)[0]):
        raise ValueError("wrong company Mac approval description")
    target = apps_mac_setup.target(manifest, setup[1]) if is_setup else None
    scope = manifest.get("scope")
    if scope:
        if (company or is_setup or manifest.get("stage") not in ("baseline", "changed")
                or scope["platform"] != manifest.get("platform")
                or apps_mac_setup.scope_policy(app, scope["platform"], apps[app]["source"], scope["mission"]) != scope["policy"]):
            raise ValueError("wrong Mac mission source scope")
    approval = {}
    evidence = {"app": app, **identity, "approvedAt": None, "passed": 0, "failed": 0}
    registered = (
        {"decision": "expired" if datetime.now(timezone.utc) >= expires else "wait"} if company or scope else
        trial.request(app, rid, expires, source={"sourceSha256": sha, "changeSummary": summary})
    )

    def run():
        from core.apps_mac_activity import Activity
        activity = Activity(manifest, state, call) if not company else None
        if activity and is_setup:
            activity.record()
        evidence["approvedAt"] = approval["approved_at"]
        evidence["status"] = "failed"
        try:
            with tempfile.TemporaryDirectory(prefix="mac-test-", dir=state) as temporary:
                folder = Path(temporary)
                encoded = call({"action": "fetch", **identity})
                allow = (["capture.txt" if app == CAPTURE else "input.mp4"] if company else
                         [apps_mac_setup.PAYLOAD] if is_setup else apps[app]["source"])
                extract(base64.b64decode(encoded, validate=True), sha, folder, allow)
                if is_setup:
                    if manifest.get("mission"):
                        body = read_json(folder / apps_mac_setup.PAYLOAD)
                        if apps_mac_setup.scope_policy(*target, body["source"], manifest["mission"]) != manifest["policy"]:
                            raise ValueError("setup source scope does not match approval")
                    apps_mac_setup.apply(setup[0], folder, *target, setup[1])
                    evidence.update(status="passed", passed=1, failed=0)
                else:
                    settings = apps[app]
                    if scope:
                        remaining = int((approval["expires_at"] - datetime.now(timezone.utc)).total_seconds())
                        if remaining <= 0:
                            raise ValueError("Mac mission approval expired")
                        settings = {**settings, "timeout": min(remaining, settings.get("timeout", 600))}
                    evidence.update(execute_company(app, settings, folder) if company else execute(settings, folder, activity))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            print("Mac 시험 소스 또는 실행 확인 실패", file=sys.stderr)
        finally:
            if activity and (activity.pending is None or activity.pending["status"] != "finished"):
                activity.finish(int(evidence["status"] != "passed") if is_setup else None)
            write_json(result_path, evidence)

    decision = "expired" if registered.get("decision") == "expired" else trial.claim(
        app, rid, expires, lambda: False, run, record=approval.update, source_sha=sha, **({"scope": scope} if scope else {}),
    )
    if decision in ("expired", "consumed") or ((company or is_setup) and decision == "hold"):
        evidence["status"] = decision
        write_json(result_path, evidence)
    if result_path.exists():
        result = validate_result(read_json(result_path), manifest)
        call({"action": "result", **identity, "result": result})
    return decision


def approval_settings(config):
    if "approval_settings_plist" in config:
        with Path(config["approval_settings_plist"]).open("rb") as stream:
            existing = plistlib.load(stream)["EnvironmentVariables"]
        origin, token = existing["APPS_MAC_INGEST"], existing["APPS_MAC_TOKEN"]
    else:
        origin = config["approval_origin"]
        token = Path(config["approval_token_file"]).read_text().strip()
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("trusted HTTPS approval origin required")
    if not isinstance(token, str) or not token:
        raise ValueError("Mac approval credential missing")
    return origin, token


def tick(config, mailbox_transport=None, config_path=None):
    state = Path(config["state"])
    if not state.is_absolute() or state.is_symlink() or state.stat().st_mode & 0o077:
        raise ValueError("private Mac state directory required")
    with (state / "tick.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        def call(message):
            if mailbox_transport is not None:
                return mailbox_transport(message)
            return ssh_call(config["ssh_host"], message, config.get("ssh_config"))

        templates = config.get("setup_templates")
        setup = (config_path, templates) if config_path and isinstance(templates, dict) and templates else None
        manifests = [item for item in call({"action": "list"})
                     if item["app"] in config["apps"] or (setup and item["app"] == apps_mac_setup.SETUP)]
        if not manifests:
            return
        origin, token = approval_settings(config)
        trial = TrialRunner(origin, token, state / "consumed.sqlite3")
        trial.require_source_approval()
        for manifest in manifests:
            try:
                decision = receive_one(manifest, config["apps"], state, trial, call, setup)
            except MailboxSSHError as exc:
                print(f"Mac 시험 전달함 접속 유형: {exc}", file=sys.stderr)
                continue
            except (OSError, ValueError, KeyError):
                print("Mac 시험 요청 처리 실패", file=sys.stderr)
                continue
            if decision in ("run", "uploaded"):
                break


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["mailbox", "tick"])
    parser.add_argument("path", type=Path)
    parser.add_argument("--activity-conf", type=Path, help="NAS ops.env for live activity publishing")
    args = parser.parse_args()
    os.umask(0o077)
    if args.mode == "tick":
        try:
            tick(read_json(args.path), config_path=args.path)
        except MailboxSSHError as exc:
            parser.exit(2, f"Mac 시험 전달함 접속 유형: {exc}\n")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            parser.exit(2, "Mac 시험 예약을 확인하세요.\n")
    else:
        if os.environ.get("SSH_ORIGINAL_COMMAND") != MAILBOX_COMMAND:
            parser.exit(2, "mailbox command required\n")
        payload = sys.stdin.buffer.read(MAX_MESSAGE + 1)
        if len(payload) > MAX_MESSAGE:
            parser.exit(2, "oversized mailbox request\n")
        try:
            response = mailbox_call(args.path, json.loads(payload), args.activity_conf)
        except (KeyError, OSError, TypeError, ValueError):
            parser.exit(2, "invalid mailbox request\n")
        print(json.dumps(response, ensure_ascii=False))


if __name__ == "__main__":
    main()
