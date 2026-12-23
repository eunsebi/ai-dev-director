"""Claude Code PreToolUse hook for Apps workers: stay inside the app folder and the approved work.

Usage: python3 apps_guard.py <folder>. Exit code 2 blocks the tool call and tells the worker why.
"""

import json
import re
import sys
from pathlib import Path

OUTSIDE = re.compile(r"\b(?:git\s+(?:push|remote|config\s+--global)|gh\s|sudo\s|launchctl\s|orca\s|ssh\s|scp\s|rsync\s|security\s|osascript\s|crontab\s"
                     r"|xcrun\s+(?:altool|notarytool|devicectl)|brew\s|npm\s+(?:i|install)\s+-g)|rm\s+-\w*r\w*\s+(?:/|~|\$HOME|\.\.)")


def problem(root, tool, value):
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = Path(str(value.get("file_path") or value.get("notebook_path") or ""))
        path = (path if path.is_absolute() else root / path).resolve()
        return "" if path.is_relative_to(root) else "앱 폴더 밖의 파일은 고칠 수 없습니다"
    if tool == "Bash" and OUTSIDE.search(str(value.get("command", ""))):
        return "승인 범위 밖의 명령입니다(업로드·배포·설치·앱 폴더 밖 변경 금지)"
    return ""


def main():
    try:
        row = json.load(sys.stdin)
        reason = problem(Path(sys.argv[1]).resolve(), row.get("tool_name"), row.get("tool_input") or {})
    except (ValueError, IndexError, AttributeError):
        reason = "작업 범위를 확인할 수 없습니다"
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
