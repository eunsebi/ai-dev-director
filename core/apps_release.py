"""Completion checks for iPhone missions created from an approved UI."""
import json
import re
from pathlib import Path

REVIEW = "ICON_OK SCREENS_OK DATA_OK"
TESTS = ("testReleaseIcon", "testReleaseScreens", "testReleaseDataScope")
INSTRUCTIONS = ("승인된 iPhone 출시 명세를 대조한다. InstallCore 패키지 제품과 Sources/InstallApp 진입점, "
                "Sources/InstallApp/Assets.xcassets/AppIcon.appiconset 아래 Contents.json과 1024px PNG, "
                "승인 화면명과 이동 및 데이터 범위를 검증하는 XCTest " + ", ".join(TESTS) +
                "를 작성한다. 독립 검토자는 각 구현과 시험을 확인한 경우에만 summary에 " + REVIEW +
                " 및 근거를 기재한다. 아이콘·화면·출시 범위 미달은 최종 통과 금지.")


def commercial(goal):
    return "\n목업 SHA256: " in goal and "\n기획 확정: " in goal


def missing(goal, result, review):
    if not commercial(goal):
        return []
    problems = []
    if (review.get("verdict") != "pass" or REVIEW not in str(review.get("summary", ""))
            or review.get("p0") or review.get("p1")):
        problems.append("아이콘·화면·데이터 독립 검토")
    counts = result.get("tests") or {}
    if result.get("final_state") != "PASS" or counts.get("passed", 0) < 3 or counts.get("failed") != 0:
        problems.append("출시 시험")
    if not result.get("worktree_path"):
        return problems + ["격리 결과"]
    root = Path(result["worktree_path"])
    icon = root / "Sources/InstallApp/Assets.xcassets/AppIcon.appiconset"
    try:
        entries = json.loads((icon / "Contents.json").read_text())["images"]
        names = [e["filename"] for e in entries if e.get("size") == "1024x1024" and e.get("filename")]
        if not names or Path(names[0]).name != names[0]:
            raise ValueError
        with (icon / names[0]).open("rb") as stream:
            header = stream.read(24)
        if not header.startswith(b"\x89PNG\r\n\x1a\n") or header[16:] != b"\0\0\4\0" * 2:
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        problems.append("1024px 앱 아이콘")
    def sources(folder):
        return "\n".join(f.read_text(errors="replace") for f in (root / folder).rglob("*.swift")
                         if not f.is_symlink() and f.is_file() and f.stat().st_size <= 2000000)
    source, tests = sources("Sources"), sources("Tests")
    names = re.findall(r"^화면: ([^|\n]+)\|", goal, re.M)
    if len(set(names)) < 3 or any(name not in source for name in names):
        problems.append("화면 목록")
    if not re.search(r"^출시 범위: .{4,}$", goal, re.M) or not re.search(r"^확보 방법: .{4,}$", goal, re.M):
        problems.append("출시 데이터 범위")
    for test in TESTS:
        if not re.search(r"\bfunc\s+" + test + r"\s*\(", tests):
            problems.append(test)
    return problems
