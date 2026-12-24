"""One-shot iPhone build for a reviewed source bundle, running only on the Mac."""

import base64
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.apps_ios_install import OWNER_ERRORS, check_manifest, identity, validate
from core.apps_ios_project import integrate, static_package
from core.apps_mac_activity import Activity, PROGRAMS
from core.apps_mac_exchange import extract, read_json, write_json
from core.apps_mac_setup import scope_policy
from core.apps_worker import confined
from core.process_runner import ProcessTreeRunner


class BuildError(Exception):
    detail = ""  # compiler messages for the worker who repairs it


def run_tool(argv, folder, activity, deadline, env):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BuildError("timeout")
    name = Path(argv[0]).name
    activity.program = name if name in PROGRAMS else "빌드 도구"
    activity.record()
    result = ProcessTreeRunner.run(argv, cwd=str(folder), env=env, timeout=remaining,
                                   no_output_timeout=remaining, on_heartbeat=activity.heartbeat,
                                   heartbeat_interval=5)
    activity.pid = result.pid or activity.pid
    if result.timed_out:
        raise BuildError("timeout")
    return result


def confined_swift(place, *command):
    """`swift ...` on code an AI wrote: argv and environment with every cache and the home folder inside `place`."""
    home, cache = Path(place) / "home", str(Path(place) / "modules")
    home.mkdir(mode=0o700, exist_ok=True)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home), "LANG": "en_US.UTF-8", "TMPDIR": str(place),
           "CLANG_MODULE_CACHE_PATH": cache, "SWIFTPM_MODULECACHE_OVERRIDE": cache}
    if os.environ.get("DEVELOPER_DIR"):
        env["DEVELOPER_DIR"] = os.environ["DEVELOPER_DIR"]
    # SwiftPM cannot start its own sandbox inside this one.
    return confined(["/usr/bin/xcrun", "swift", command[0], "--disable-sandbox", *command[1:]], place), env


def fix_manifest(folder, activity, deadline):
    """xcodebuild runs Package.swift as a program, with the owner's files readable. So it is read here, inside the limits,
    and xcodebuild gets a plain copy of the result: no plugin, macro, dependency or compiler flag, and no code of the app."""
    if list(folder.glob("Package@swift*")):
        raise ValueError("version-specific package manifest")
    shutil.rmtree(folder / ".swiftpm", ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix="apps-package-", dir=folder.parent) as scratch:
        copy = Path(scratch) / "source"
        copy.mkdir()
        shutil.copyfile(folder / "Package.swift", copy / "Package.swift")
        argv, env = confined_swift(scratch, "package", "dump-package")
        dumped = run_tool(argv, copy, activity, deadline, env)
    if dumped.exit_code:
        raise ValueError("unreadable package manifest")
    text = static_package(json.loads(dumped.stdout))
    (folder / "Package.swift").write_text(text, encoding="utf-8")


def compiler_errors(result, folder):
    """The app's own compile errors. `swift test` runs on the Mac, so code only for the iPhone fails here for the first time."""
    rows = [line.strip() for line in (result.stdout + "\n" + result.stderr).splitlines() if re.search(r"\berror: ", line)]
    places = (str(Path(folder).resolve()) + "/", str(folder) + "/")
    return "\n".join(dict.fromkeys(row.replace(places[0], "").replace(places[1], "")[:200] for row in rows))[:500]


def signing_failure(result):
    output = (result.stdout + "\n" + result.stderr).lower()
    if any(text in output for text in ("no devices", "no registered devices", "not registered", "not trusted",
                                       "developer mode", "register a device")):
        return "device_unavailable"
    if any(text in output for text in ("requires a development team", "no accounts", "no profiles for",
                                       "provisioning profile", "signing certificate", "personal team")):
        return "signing_unconfigured"
    return "build_failed"


def verify_signed(app, widget, app_key, env, activity, deadline, folder):
    for product, bundle_id in ((app, f"app.papercode.{app_key}"), (widget, f"app.papercode.{app_key}.widget")):
        if product is None:
            continue
        try:
            info = plistlib.loads((product / "Info.plist").read_bytes())
            if info["CFBundleIdentifier"] != bundle_id or not (product / "embedded.mobileprovision").is_file():
                raise ValueError
        except (OSError, ValueError, KeyError, plistlib.InvalidFileException):
            raise BuildError("verification_failed") from None
    # codesign verifies nested extensions too. Output is never published.
    verified = run_tool(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)],
                        folder, activity, deadline, env)
    if verified.exit_code:
        raise BuildError("verification_failed")
    profiles = []
    for product in filter(None, (app, widget)):
        decoded = run_tool(["/usr/bin/security", "cms", "-D", "-i", str(product / "embedded.mobileprovision")],
                           folder, activity, deadline, env)
        try:
            if decoded.exit_code:
                raise ValueError
            profile = plistlib.loads(decoded.stdout.encode())
            expiration = profile["ExpirationDate"].replace(tzinfo=timezone.utc)
            creation = profile["CreationDate"].replace(tzinfo=timezone.utc)
            expected_id = plistlib.loads((product / "Info.plist").read_bytes())["CFBundleIdentifier"]
            entitlements = profile["Entitlements"]
            team = profile["TeamIdentifier"][0]
            if (not timedelta() < expiration - creation <= timedelta(days=7)
                    or expiration <= datetime.now(timezone.utc) or not profile.get("ProvisionedDevices")
                    or entitlements.get("get-task-allow") is not True
                    or entitlements["application-identifier"] != f"{team}.{expected_id}"):
                raise ValueError
            profiles.append((team, set(profile["ProvisionedDevices"])))
        except (ValueError, KeyError, IndexError, TypeError, plistlib.InvalidFileException):
            raise BuildError("personal_team_required") from None
    if widget and (profiles[0][0] != profiles[1][0] or not profiles[0][1] & profiles[1][1]):
        raise BuildError("personal_team_required")


def build(folder, state, manifest, activity, budget):
    deadline = time.monotonic() + budget
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8"}
    if os.environ.get("DEVELOPER_DIR"):
        env["DEVELOPER_DIR"] = os.environ["DEVELOPER_DIR"]
    team = os.environ.get("APPS_IOS_DEVELOPMENT_TEAM")
    if not team or not re.fullmatch(r"[A-Z0-9]{10}", team):
        raise BuildError("signing_unconfigured")
    if any((folder / name).exists() for name in ("derived", "Install.xcodeproj", "InstallEntry")):
        raise BuildError("integration_unsupported")
    # The tests run on a copy, so they cannot change the reviewed source that is signed below.
    with tempfile.TemporaryDirectory(prefix="apps-test-", dir=folder.parent) as scratch:
        copy = Path(scratch) / "source"
        shutil.copytree(folder, copy, symlinks=True)
        argv, limits = confined_swift(scratch, "test")
        tested = run_tool(argv, copy, activity, deadline, limits)
    if tested.exit_code or not re.search(r"Executed [1-9]\d* tests?, with 0 failures", tested.stdout + tested.stderr):
        raise BuildError("tests_failed")
    assets = folder / "Sources/InstallApp/Assets.xcassets"
    if assets.is_dir():
        from core.apps_release import TESTS
        required = manifest.get("tests") or TESTS
        lines = (tested.stdout + tested.stderr).splitlines()
        if not all(any(name in line and "passed" in line for line in lines) for name in required):
            raise BuildError("tests_failed")
    try:
        project = integrate(folder, manifest["app_key"], manifest.get("name"))
        fix_manifest(folder, activity, deadline)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise BuildError("integration_unsupported") from None
    derived = folder / "derived"
    command = ["/usr/bin/xcodebuild", "-project", str(project), "-scheme", "InstallApp",
               "-destination", "generic/platform=iOS", "-derivedDataPath", str(derived),
               "-allowProvisioningUpdates"]
    if team:
        command.append(f"DEVELOPMENT_TEAM={team}")
    result = run_tool([*command, "build"], folder, activity, deadline, env)
    if result.exit_code:
        error = BuildError(signing_failure(result))
        error.detail = compiler_errors(result, folder) if str(error) == "build_failed" else ""
        raise error
    app = derived / "Build/Products/Release-iphoneos/InstallApp.app"
    widget = app / "PlugIns/InstallWidget.appex"
    if assets.is_dir() and not (app / "Assets.car").is_file():
        raise BuildError("verification_failed")
    if not any((folder / "Sources/InstallWidget").glob("*.swift")) and not (folder / "InstallEntry/Widget.swift").exists():
        widget = None
    verify_signed(app, widget, manifest["app_key"], env, activity, deadline, folder)
    target = state / "ios-install-builds" / manifest["app_key"] / manifest["mission_id"] / manifest["build_fingerprint"]
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Preserve the signed bundle layout, executable modes and extended attributes on extraction.
    with tempfile.TemporaryDirectory(dir=target) as temporary:
        archive = Path(temporary) / "install.zip"
        packed = run_tool(["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app), str(archive)],
                          folder, activity, deadline, env)
        if packed.exit_code:
            raise BuildError("verification_failed")
        with archive.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        artifact = target / archive.name
        archive.replace(artifact)
    return {"artifact_sha256": sha, "artifact_path": str(artifact)}


def receive(manifest, settings, state, trial, call):
    check_manifest(manifest)
    scope = manifest["scope"]
    if scope_policy(manifest["app_key"], "ios", settings["source"], manifest["mission_id"]) != scope["policy"]:
        raise ValueError("wrong approved iOS source scope")
    transport = {"request": manifest["request"], "sourceSha256": manifest["sourceSha256"]}
    path = state / (manifest["request"] + ".json")
    if path.exists():
        call({"action": "result", **transport, "result": validate(read_json(path), manifest)})
        return "uploaded"
    expires = datetime.fromisoformat(manifest["expiresAt"])
    if expires.tzinfo is None:
        raise ValueError("missing install request expiration")
    approval = {}
    activity = Activity(manifest, state, call)
    evidence = dict(identity(manifest), signing="personal_team", started_at=datetime.now(timezone.utc).isoformat(),
                    artifact_path=None, artifact_sha256=None)

    def finish(error=None):
        outcome = "succeeded" if error is None else "needs_owner" if error in OWNER_ERRORS else "failed"
        evidence.update(status=outcome, error_kind=error, finished_at=datetime.now(timezone.utc).isoformat(),
                        pid=activity.pid)
        write_json(path, validate(evidence, manifest))
        activity.finish(int(error is not None))

    def run():
        activity.record()
        try:
            budget = min(900, int(settings.get("timeout", 900)),
                         (min(expires, approval["expires_at"]) - datetime.now(timezone.utc)).total_seconds())
            if budget <= 0:
                raise BuildError("approval_expired")
            with tempfile.TemporaryDirectory(dir=state, prefix="ios-install-") as temporary:
                folder = Path(temporary)
                data = base64.b64decode(call({"action": "fetch", **transport}), validate=True)
                extract(data, manifest["source_sha256"], folder, settings["source"])
                budget = min(budget, (min(expires, approval["expires_at"]) - datetime.now(timezone.utc)).total_seconds())
                evidence.update(build(folder, state, manifest, activity, budget))
        except BuildError as exc:
            finish(str(exc))
        except (OSError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError):
            finish("source_invalid")
        else:
            finish()

    decision = ("expired" if datetime.now(timezone.utc) >= expires else
                trial.claim(manifest["app_key"], manifest["request"], expires, lambda: False, run,
                            record=approval.update, source_sha=manifest["sourceSha256"], scope=scope))
    if decision in ("expired", "consumed"):
        finish("approval_expired" if decision == "expired" else "interrupted")
    if path.exists():
        call({"action": "result", **transport, "result": validate(read_json(path), manifest)})
    return decision
