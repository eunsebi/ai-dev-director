"""Open a reviewed app in its own iPhone simulator and take one picture per approved screen.

One shot: the device is made for this run and removed at the end, so nothing stays resident and no other simulator is touched."""

import json
import os
import re
import shutil
import time
from pathlib import Path

from core.apps_ios_project import integrate
from core.apps_ios_runner import BuildError, compiler_errors, fix_manifest, run_tool

PREFIX = "paperCode Apps "                                   # only devices with this name are ever removed
MODELS = ("iPhone 17e", "iPhone 16e", "iPhone 17", "iPhone 16")  # 390 pt wide first: the approved pictures are 390x844
SETTLE = 4                                                   # seconds until a screen stands still
# A simulator app is not kept inside a container the way it is on a real iPhone.
OUTSIDE = re.compile(r"\"/(?:Users|private|Volumes|etc|var)/|\bdlopen\b|\bposix_spawn|\bpopen\(|\bNSTask\b|SIMULATOR_HOST_HOME|/bin/(?:sh|bash|zsh)")


class ToolError(Exception):
    """The simulator itself did not work. Not the app's fault."""


class Quiet:
    pid, program = os.getpid(), ""

    def record(self): pass

    def heartbeat(self, *_, **__): pass


def pick(listing):
    """(device type, runtime) for the newest iOS that has one of the wanted models."""
    runtimes = [row for row in listing["runtimes"] if row.get("isAvailable") and row.get("platform", "iOS") == "iOS" and ".iOS-" in row["identifier"]]
    for runtime in sorted(runtimes, key=lambda row: [int(part) for part in row["version"].split(".")], reverse=True):
        known = {row["name"]: row["identifier"] for row in runtime.get("supportedDeviceTypes", [])}
        for model in MODELS:
            if model in known:
                return known[model], runtime["identifier"]
    raise ToolError("iPhone 시뮬레이터 없음")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def show(folder, app, name, numbers, out, budget, *, tool=run_tool, sleep=time.sleep, running=alive):
    """Pictures `first.png` and `<number>.png` in `out`. BuildError: the app is wrong. ToolError: the simulator is."""
    activity, deadline = Quiet(), time.monotonic() + budget
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8"}
    if os.environ.get("DEVELOPER_DIR"):
        env["DEVELOPER_DIR"] = os.environ["DEVELOPER_DIR"]
    for path in sorted(folder.glob("Sources/**/*.swift")):
        if OUTSIDE.search(path.read_text(encoding="utf-8", errors="replace")):
            raise broken("앱 밖의 파일이나 프로그램에 닿는 코드", str(path.relative_to(folder)))
    try:
        project = integrate(folder, app, name)
        fix_manifest(folder, activity, deadline)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise BuildError("integration_unsupported") from None
    built = tool(["/usr/bin/xcodebuild", "-project", str(project), "-scheme", "InstallApp", "-destination", "generic/platform=iOS Simulator",
                  "-derivedDataPath", str(folder / "derived"), "ARCHS=arm64", "CODE_SIGNING_ALLOWED=NO", "build"], folder, activity, deadline, env)
    product = folder / "derived/Build/Products/Release-iphonesimulator/InstallApp.app"
    if built.exit_code or not product.is_dir():
        (out.parent / "simulator-build.log").write_text((built.stdout + "\n" + built.stderr)[-200_000:], encoding="utf-8")
        reasons = compiler_errors(built, folder)
        if not reasons:  # the build tool stopped by itself: nothing for the app's worker to repair, so it is run again
            raise ToolError("시뮬레이터용 빌드가 오류 표시 없이 끝남")
        raise broken("시뮬레이터용 빌드 실패", reasons)

    def simctl(*args, check=True):
        done = tool(["/usr/bin/xcrun", "simctl", *args], folder, activity, deadline, env)
        if check and done.exit_code:
            raise ToolError(f"simctl {args[0]} 실패")
        return done.stdout

    for rows in json.loads(simctl("list", "devices", "-j"))["devices"].values():
        for row in rows:
            if row["name"].startswith(PREFIX):  # left by a run that was cut off
                simctl("delete", row["udid"], check=False)
    model, runtime = pick(json.loads(simctl("list", "runtimes", "-j")))
    device = simctl("create", PREFIX + app, model, runtime).strip()
    bundle = f"app.papercode.{app}"
    try:
        simctl("bootstatus", device, "-b")
        simctl("status_bar", device, "override", "--time", "9:41", "--batteryState", "charged", "--batteryLevel", "100", check=False)
        simctl("ui", device, "appearance", "light", check=False)
        simctl("install", device, str(product))
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)

        def picture(label, *args):
            started = re.search(r": (\d+)\s*$", simctl("launch", "--terminate-running-process", device, bundle, *args,
                                                      "-AppleLanguages", "(ko)", "-AppleLocale", "ko_KR", check=False))
            if not started:
                raise broken("시뮬레이터에서 앱이 열리지 않음", label)
            sleep(SETTLE)
            if not running(int(started[1])):
                raise broken("시뮬레이터에서 앱이 바로 꺼짐", label)
            simctl("io", device, "screenshot", str(out / f"{label}.png"))
            tool(["/usr/bin/sips", "--resampleWidth", "780", str(out / f"{label}.png")], folder, activity, deadline, env)

        picture("first")
        for number in numbers:
            picture(number, "-approvedScreen", number)
    finally:
        # A run out of time must still remove its device.
        deadline = max(deadline, time.monotonic() + 60)
        simctl("shutdown", device, check=False)
        simctl("delete", device, check=False)
    return sorted(path.name for path in out.glob("*.png"))


def broken(reason, detail=""):
    error = BuildError(reason)
    error.detail = detail
    return error
