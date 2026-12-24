"""One Apps worker, started by a runner (core/apps_runners.py). It runs one AI once, in that AI's write sandbox, and ends.

Usage: python3 apps_worker.py <job.json>

`orca agent launch` starts an AI with every permission check off (the owner's own setting), so an
unattended job uses this instead: no trust or permission windows can appear, and files outside the
app folder cannot be written. While it runs it holds a lock on the workspace. That lock is the only
sign of life the Mac receiver trusts, and it disappears with the process, however that ends.
"""

import fcntl
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.apps_mac_exchange import write_json  # noqa: E402
from core.apps_runners import boot  # noqa: E402

IDLE = 30 * 60      # no output for this long: the AI hangs
SAFE = 120          # a stop request waits this long for the running command
PATH = ":".join((str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"))
KEEP = ("HOME", "USER", "LOGNAME", "LANG", "TERM", "TMPDIR", "SHELL", "__CF_USER_TEXT_ENCODING")
ANSWER = "\n\n명령은 실행할 수 없다. 파일 읽기 도구만 쓰고 파일은 하나도 쓰지 않는다. 결과 파일 대신, 마지막 답변으로 위 형식의 JSON 하나만 출력한다."


def common(folder):
    """The repository data of the app. For a feature workspace it lies in the app's main folder."""
    done = subprocess.run(["/usr/bin/git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=folder, capture_output=True, text=True, timeout=20)
    return done.stdout.strip() or f"{folder}/.git"


def private():
    """Everything in the home folder except what the tools themselves need."""
    home = Path.home()
    rows = [path for path in home.iterdir() if path.name not in (".claude", ".claude.json", ".local", ".cache", "Library", ".CFUserTextEncoding")]
    return sorted(map(str, [*rows, home / "Library/Keychains", home / "Library/Mobile Documents", home / "Library/Application Support"]))


def confined(argv, place):
    """argv under macOS's own sandbox, for code an AI wrote: writes only in `place` and temporary files, no network,
    no private files, and no way to have another program do it (`open` starts apps outside the sandbox)."""
    def paths(kind, rows):
        return " ".join(f"({kind} {json.dumps(str(row), ensure_ascii=False)})" for row in rows)
    place, home = Path(place).resolve(), Path.home()
    closed = [*private(), home / ".claude", home / ".claude.json"]
    profile = ("(version 1)(allow default)(deny appleevent-send)(deny lsopen)(deny network*)(allow network* (local unix))"
               f"(deny file-write*)(allow file-write* {paths('subpath', (place, Path(tempfile.gettempdir()).resolve(), '/dev'))})"
               f"(deny file-read* {paths('subpath', closed)})(allow file-read-metadata {paths('literal', place.parents)})"
               f"(allow file-read* {paths('subpath', (place,))})")
    return ["/usr/bin/sandbox-exec", "-p", profile, *argv]


def claude(job, binary, scratch):
    """Edits stay in the folder by the guard hook, commands by Claude Code's own OS sandbox. No other settings or MCP servers load.

    The temporary folder is open because Xcode's build system saves every file through it."""
    folder = job["path"]
    hook = {"type": "command", "command": f"'{sys.executable}' '{Path(__file__).with_name('apps_guard.py')}' '{folder}'"}
    settings = {
        "hooks": {"PreToolUse": [{"matcher": "Write|Edit|MultiEdit|NotebookEdit|Bash|Read|Glob|Grep", "hooks": [hook]}]},
        "sandbox": {"enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
                    "filesystem": {"allowWrite": [str(Path(tempfile.gettempdir()).resolve())], "denyWrite": [f"{folder}/.git", common(folder)], "denyRead": private(), "allowRead": [folder, common(folder)]}, "network": {"allowedDomains": []}}}
    path = Path(scratch) / "settings.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    return [binary, "-p", "--output-format", "stream-json", "--verbose", "--setting-sources", "", "--settings", str(path), "--strict-mcp-config",
            "--no-chrome", "--permission-mode", "acceptEdits", "--disallowedTools", "WebFetch,WebSearch,Agent,Task",
            *(["--model", job["model"]] if job.get("model") else []), *(["--effort", job["effort"]] if job.get("effort") else [])]


def codex(job, binary, scratch):
    """Codex's own OS sandbox: writes only in the folder and temporary files, .git read-only, other folders unreadable, no network."""
    places = {":minimal": "read", ":tmpdir": "write", "/Applications": "read", "/opt/homebrew": "read", str(Path(binary).resolve().parent): "read",
              common(job["path"]): "read"}
    files = ",".join(f"{json.dumps(name, ensure_ascii=False)}={json.dumps(mode)}" for name, mode in places.items())
    return [binary, "exec", "--json", "--ignore-user-config", "--ignore-rules", "-C", job["path"], "-c", 'default_permissions="apps"',
            "-c", f'permissions.apps.filesystem={{{files},":workspace_roots"={{"."="write"}}}}', "-c", "permissions.apps.network={enabled=false}", "-c", 'approval_policy="never"',
            *(["-m", job["model"]] if job.get("model") else []),
            *(["-c", f'model_reasoning_effort="{job["effort"]}"'] if job.get("effort") else []), "-"]


def antigravity(job, binary, scratch):
    """Its own sandbox does not promise where files are written, so macOS forbids every write but its own data. Review only."""
    home, temp = Path.home().resolve(), Path(tempfile.gettempdir()).resolve()
    places = " ".join(f'(subpath "{path}")' for path in (home / ".gemini", home / "Library/Caches", home / "Library/Logs", temp, temp.parent, "/dev"))
    profile = f'(version 1)(allow default)(deny appleevent-send)(deny lsopen)(deny file-write*)(allow file-write* {places})'
    return ["/usr/bin/sandbox-exec", "-p", profile, binary, "--mode", "plan", "--sandbox", "--output-format", "text",
            *(["--model", job["model"]] if job.get("model") else []), "-p", job["prompt"] + ANSWER]


TOOLS = {"claude": ("claude", claude), "codex": ("codex", codex), "antigravity": ("agy", antigravity)}


def environment(folder):
    env = {key: os.environ[key] for key in KEEP if key in os.environ}
    # The sandbox closes the shared compiler caches, so they move into the app's ignored build folder.
    cache = str(Path(folder) / ".build" / "modules")
    return dict(env, PATH=PATH, CLANG_MODULE_CACHE_PATH=cache, SWIFTPM_MODULECACHE_OVERRIDE=cache, GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_GLOBAL="/dev/null")


def events(line, running):
    """Follow one output line: which commands are running now, and one short line for the terminal."""
    try:
        row = json.loads(line)
    except ValueError:
        return line.strip()[:300]
    if not isinstance(row, dict):
        return ""
    item = row.get("item") if isinstance(row.get("item"), dict) else None
    if item:  # Codex
        if row.get("type") == "item.started":
            running.add(item.get("id"))
        elif row.get("type") == "item.completed":
            running.discard(item.get("id"))
        return str(item.get("text") or (item.get("command") if row.get("type") == "item.started" else "") or "")[:300]
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    shown = []
    for part in message.get("content") if isinstance(message.get("content"), list) else []:  # Claude
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "tool_use":
            running.add(part.get("id"))
            value = part.get("input") or {}
            shown.append(f"[{part.get('name')}] {value.get('description') or value.get('file_path') or value.get('command') or ''}"[:200])
        elif kind == "tool_result":
            running.discard(part.get("tool_use_id"))
        elif kind == "text":
            shown.append(str(part.get("text"))[:300])
    if row.get("type") in ("error", "turn.failed") or row.get("is_error"):
        shown.append(str(row.get("message") or row.get("error") or row.get("result") or row.get("type"))[:300])
    return "\n".join(shown)


def remember(path, child):
    """Note the AI's process group, so it can still be ended when this wrapper is force-killed."""
    born = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(child.pid)], capture_output=True, text=True, timeout=20, env={"LC_ALL": "C"}).stdout.split()
    write_json(Path(path), {"group": child.pid, "born": " ".join(born), "boot": boot()})


def end(child):
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(child.pid, sig)
            child.wait(wait)
        except (ProcessLookupError, PermissionError):
            return
        except subprocess.TimeoutExpired:
            continue


def follow(child, stop):
    """Returns (stopped, output). A stop request ends the AI between two commands, never in the middle of a file change."""
    running, output, last, asked, buffer = set(), [], time.monotonic(), None, b""
    with selectors.DefaultSelector() as wait:
        wait.register(child.stdout, selectors.EVENT_READ)
        while True:
            if wait.select(timeout=1):
                chunk = os.read(child.stdout.fileno(), 65536)
                if not chunk:
                    child.wait()
                    return False, "".join(output)
                last, buffer = time.monotonic(), buffer + chunk
                *lines, buffer = buffer.split(b"\n")
                for raw in lines:
                    line = raw.decode("utf-8", "replace")
                    output = (output + [line + "\n"])[-400:]
                    shown = events(line, running)
                    if shown:
                        print(shown, flush=True)
            now = time.monotonic()
            if stop.exists():
                asked = asked or now
                if not running or now - asked > SAFE:
                    end(child)
                    return True, "".join(output)
            if now - last > IDLE:
                print("응답이 없어 끝냄", flush=True)
                end(child)
                return False, "".join(output)


def answer(output):
    """The last JSON object of a plain answer."""
    text = output.rstrip()
    for start in (match.start() for match in re.finditer(r"\{", text)):
        try:
            row, _ = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("status"):
            return row
    return None


def main(path):
    os.umask(0o077)
    job = json.loads(Path(path).read_text(encoding="utf-8"))
    lock = open(job["lock"], "a")
    for _ in range(6):  # the receiver also touches the lock for a moment when it looks for a living worker
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            time.sleep(0.5)
    else:
        print("이 폴더에서 다른 작업자가 일하는 중이라 시작하지 않음")
        return 3
    done, stop, finished = Path(job["signal"]), Path(job["stop"]), Path(job["ended"])
    if done.exists() or finished.exists() or stop.exists():
        print("이미 끝났거나 멈춘 작업이라 시작하지 않음")
        return 3
    name, command = TOOLS[job["agent"]]
    binary = shutil.which(name, path=PATH)
    code, stopped = 127, False
    if binary:
        with tempfile.TemporaryDirectory(prefix="apps-worker-") as scratch:
            typed = job["agent"] != "antigravity"
            child = subprocess.Popen(command(job, binary, scratch), cwd=job["path"], env=environment(job["path"]), start_new_session=True,
                                     stdin=subprocess.PIPE if typed else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            # Closing the terminal must not leave the AI running without a lock.
            for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: (end(child), os._exit(1)))
            if job.get("ai"):
                remember(job["ai"], child)
            if typed:
                child.stdin.write(job["prompt"].encode())
                child.stdin.close()
            stopped, output = follow(child, stop)
            end(child)
            code = child.returncode
            row = None if typed or stopped else answer(output)
            if row:
                done.write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
    else:
        print(f"{name} 명령을 찾지 못함")
    finished.write_text(json.dumps({"code": code, "stopped": stopped}), encoding="utf-8")
    lock.close()
    if job.get("receiver"):
        # Wake the two-minute receiver now, so the next step and the board do not wait for its next turn.
        subprocess.run(["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{job['receiver']}"], capture_output=True, timeout=20, check=False)
    print("작업자 종료")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
