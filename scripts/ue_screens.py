#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""화면 자동화 테스트의 실행·판정·기준 화면 교체 CLI ([screens] 설정 사용, 표준 라이브러리 전용).

비교는 엔진 내장 스크린샷 비교가 하고, 여기서는 게임 실행(CPU 렌더링)과 조용한 통과를 막는 판정만 담당.
`run` 은 컨테이너 안에서 엔진에 든 파이썬으로도 실행.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ue_config
import ue_run_tests

SCENE_RE = re.compile(r"[A-Za-z0-9_-]+")
# 비교 결과 경로의 <플랫폼>, <렌더러_기능 수준> 폴더 이름
FOLDER_RE = re.compile(r"[A-Za-z0-9_]+")
MAX_SCENES = 200
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_JSON_BYTES = 64 * 1024 * 1024
MAX_TITLES_BYTES = 1024 * 1024
MAX_LOG_BYTES = 64 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# 엔진이 비교 결과로 내보내는 파일 종류와 결과 폴더의 이름
COMPARISON_FILES = {"approved": "before.png", "unapproved": "after.png", "difference": "diff.png"}
# 새 기준을 만들 때 옮기는 파일. 결과 폴더의 `baseline/` 는 기준 폴더와 같은 구조
BASELINE_FILES = ("Approved.png", "Approved.json")
NEW_SCREENSHOT_MARK = "New Screenshot"

EXIT_OK = 0
EXIT_FAILURE = 1

# WARP 장치 제거가 여섯 번에 한 번꼴로 나(대부분 엔진 시작 때) 여러 번 시도
MAX_ATTEMPTS = 6
DEVICE_REMOVED_RE = re.compile(rb"DEVICE_REMOVED|GPU crash detected")
# 정상 종료든 오류든 엔진이 끝나며 남기는 기록. 하나도 없으면 이유를 못 남기고 끊긴 것
ENDED_RE = re.compile(
    rb"RequestExit|Fatal error|Assertion failed|Critical error|Unhandled Exception|Log file closed"
)
# 대기 조회 지점 (테스트 주입용)
sleep = time.sleep


class ScreensError(RuntimeError):
    """실행·판정·교체 실패."""


def _utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)


def _annotate(level: str, message: str) -> None:
    line = " ".join(message.split()).replace("%", "%25")
    print(f"::{level} title=ue_screens::{line}", file=sys.stderr, flush=True)


# --- 파일 접근: PR 이 만든 파일을 컨테이너 밖에서 읽으므로 링크·크기·경로 제한 ---


def _reject_link(path: Path) -> os.stat_result:
    """심볼릭 링크·정션이면 거부하고 lstat 결과 반환."""
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if stat.S_ISLNK(info.st_mode) or reparse:
        raise ScreensError(f"{path} 읽기 거부: 심볼릭 링크 또는 정션")
    return info


def inner_path(root: Path, relative: str) -> Path:
    """root 안 경로. `..`·중간 링크·밖으로 풀리는 경로 거부."""
    base = root.resolve()
    parts = [part for part in relative.replace("\\", "/").split("/") if part not in ("", ".")]
    if ".." in parts:
        raise ScreensError(f"{relative} 읽기 거부: 상위 폴더 참조")
    path = base
    for part in parts:
        path = path / part
        try:
            _reject_link(path)
        except FileNotFoundError:
            break
    path = base.joinpath(*parts)
    if not path.resolve().is_relative_to(base):
        raise ScreensError(f"{relative} 읽기 거부: {root} 밖 경로")
    return path


def read_file(path: Path, limit: int) -> bytes:
    """링크가 아닌 일반 파일을 크기 상한 안에서 읽기."""
    info = _reject_link(path)
    if not stat.S_ISREG(info.st_mode):
        raise ScreensError(f"{path} 읽기 거부: 일반 파일 아님")
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ScreensError(f"{path} 읽기 거부: {limit:,}바이트 초과")
    return data


def read_json(path: Path, limit: int = MAX_JSON_BYTES) -> Any:
    try:
        return json.loads(read_file(path, limit).decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ScreensError(f"{path.name} 읽기 실패: {exc}") from exc


def png_size(data: bytes) -> tuple[int, int]:
    """PNG 머리의 (너비, 높이)."""
    if len(data) < 24 or not data.startswith(PNG_SIGNATURE) or data[12:16] != b"IHDR":
        raise ScreensError("PNG 형식 아님")
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


# --- 실행 ---


def engine_args(project: str, screens: dict[str, Any], out: Path) -> list[str]:
    """로컬·CI 공통 엔진 인자. 화면 차이를 막기 위해 여기서만 정의."""
    return [
        project,
        screens["map"],
        "-game",
        # TSR 은 CPU 렌더링에서 셰이더 생성 실패, Nanite 는 건물 누락
        "-warp",
        "-RenderOffscreen",
        "-unattended",
        "-nosplash",
        "-nosound",
        "-windowed",
        "-ResX=1920",
        "-ResY=1080",
        "-ForceRes",
        "-dpcvars=r.AntiAliasingMethod=2,r.Nanite=0",
        "-UseFixedTimeStep",
        "-FPS=30",
        "-forcelogflush",  # 갑자기 죽어도 마지막 줄까지 남김
        "-Messaging",  # -game 은 없으면 자동화 메시지가 꺼짐
        # 없으면 시작에서 프레임률이 오르기를 600초 대기
        "-ini:Engine:[/Script/Engine.AutomationTestSettings]:DefaultInteractiveFramerate=0",
        f"-abslog={out / 'ue.log'}",
        f"-ReportExportPath={out / 'report'}",
        f"-ExecCmds=ShowFlag.Rendering 0,Automation RunTests {screens['filter']}; Quit",
    ]


def _registry_engine(association: str) -> str | None:
    """설치된 엔진 경로를 레지스트리에서 조회 (런처 설치와 직접 등록 모두)."""
    try:
        import winreg
    except ImportError:
        return None
    places = (
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Epic Games\Unreal Engine\Builds", association),
        (
            winreg.HKEY_LOCAL_MACHINE,
            rf"SOFTWARE\EpicGames\Unreal Engine\{association}",
            "InstalledDirectory",
        ),
    )
    for hive, key, value in places:
        try:
            with winreg.OpenKey(hive, key) as handle:
                return str(winreg.QueryValueEx(handle, value)[0])
        except OSError:
            continue
    return None


def find_editor(project: Path, engine: Path | None) -> Path:
    """UnrealEditor-Cmd 경로. engine 은 `Engine` 폴더, 없으면 .uproject 의 EngineAssociation 으로 조회."""
    if engine is None:
        data = json.loads(project.read_text(encoding="utf-8-sig"))
        association = str(data.get("EngineAssociation", "")).strip()
        found = _registry_engine(association) if association else None
        if found is None:
            raise ScreensError(f"엔진 {association!r} 조회 실패: --engine 으로 Engine 폴더 지정 필요")
        engine = Path(found) / "Engine"
    executable = ue_run_tests.default_editor(engine)
    if not executable.is_file():
        raise ScreensError(f"엔진 조회 실패: {executable} 없음")
    return executable


@dataclass
class RunSettings:
    """실행 한 번의 입력. 시간은 초."""

    command: list[str]
    out: Path
    timeout: float = 2400.0  # 모든 시도가 나눠 쓰는 상한
    stall_timeout: float = 900.0  # 셰이더 캐시가 없는 첫 컴파일이 길어 넉넉히
    attempts: int = MAX_ATTEMPTS
    poll: float = 5.0
    zen_wait: float = 0.0


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _watch(settings: RunSettings, deadline: float) -> str:
    """에디터 한 번 실행. 스스로 끝나면 빈 문자열, 끊었으면 이유."""
    log = settings.out / "ue.log"
    command = ue_run_tests.command_line(settings.command)
    with (settings.out / "stdout.log").open("wb") as stdout:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=True,  # POSIX 전용: 트리 정리용 프로세스 그룹
        )
        try:
            started = last_growth = reported = time.monotonic()
            written = 0
            while process.poll() is None:
                sleep(settings.poll)
                now = time.monotonic()
                size = _size(log) + _size(settings.out / "stdout.log")
                if size != written:
                    written, last_growth = size, now
                if now > deadline:
                    return f"전체 시간 상한 {settings.timeout:.0f}초 초과"
                if now - last_growth > settings.stall_timeout:
                    return f"멈춤: 로그가 {settings.stall_timeout:.0f}초 동안 그대로"
                if now - reported >= 60:
                    reported = now
                    print(f"실행 {now - started:.0f}초, 로그 {written:,}바이트", flush=True)
            return ""
        finally:
            ue_run_tests.kill_trees([process])


def _wait_shared_processes(seconds: float) -> None:
    """캐시 서버가 파일을 닫은 뒤 재시도·컨테이너 종료."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        names = {name.lower() for _, _, name in ue_run_tests.process_table().values()}
        if not names.intersection(ue_run_tests.SHARED_PROCESSES):
            return
        sleep(2)


def _retry_reason(out: Path, stopped: str) -> str:
    """리포트 없이 죽어 다시 띄울 이유. 다시 띄우지 않으면 빈 문자열."""
    try:
        log = read_file(out / "ue.log", MAX_LOG_BYTES)
    except (ScreensError, OSError):
        return ""
    if DEVICE_REMOVED_RE.search(log):
        return "CPU 렌더러 장치 제거"
    if not stopped and not ENDED_RE.search(log):
        return "종료 기록 없이 끊김"
    return ""


def _keep_attempt(out: Path, attempt: int) -> None:
    """실패한 시도의 로그 보관. 남은 자식이 잡고 있어도 되도록 이동 대신 복사."""
    for name in ("ue.log", "stdout.log"):
        source = out / name
        if source.is_file():
            shutil.copyfile(source, out / name.replace(".log", f"-attempt{attempt}.log"))
            try:
                source.unlink()
            except OSError:
                continue  # 다음 시도가 덮어씀


def run_game(settings: RunSettings) -> dict[str, Any]:
    """게임을 띄워 화면 테스트 실행. 리포트 없이 죽은 때만 다시 시도. 결과는 `<out>/run.json` 에도 기록.

    ok 는 리포트 생성 여부. 테스트 성패 판정은 `check`.
    """
    out = settings.out
    report = out / "report"
    out.mkdir(parents=True, exist_ok=True)
    # 이전 실행의 결과를 이번 것으로 읽지 않게 삭제
    if report.exists():
        _reject_link(report)
        shutil.rmtree(report)
    for stale in (*out.glob("*.log"), out / "run.json"):
        stale.unlink(missing_ok=True)

    started = time.monotonic()
    deadline = started + settings.timeout
    retries: list[str] = []
    problem = ""
    attempt = 1
    while True:
        print(f"화면 테스트 실행 {attempt}/{settings.attempts}", flush=True)
        stopped = _watch(settings, deadline)
        _wait_shared_processes(settings.zen_wait)
        if (report / "index.json").is_file():
            break
        reason = _retry_reason(out, stopped)
        if not reason or attempt >= settings.attempts or time.monotonic() >= deadline:
            problem = stopped or reason or "리포트 없이 종료"
            break
        retries.append(reason)
        _annotate("warning", f"리포트 없이 끊겨 다시 실행 {attempt}회째: {reason}")
        _keep_attempt(out, attempt)
        if report.exists():
            shutil.rmtree(report)
        attempt += 1

    summary = {
        "ok": not problem,
        "attempts": attempt,
        "retries": retries,
        "problem": problem,
        "seconds": round(time.monotonic() - started),
    }
    (out / "run.json").write_text(json.dumps(summary, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary


# --- 판정 ---


def baseline_scenes(folder: Path) -> dict[str, list[Path]]:
    """기준 폴더의 장면별 Approved.png 목록. 그림이 없는 장면 폴더는 빈 목록."""
    if not folder.is_dir():
        return {}
    _reject_link(folder)
    scenes: dict[str, list[Path]] = {}
    for scene in sorted(folder.iterdir()):
        if not scene.is_dir():
            continue
        _reject_link(scene)
        if not SCENE_RE.fullmatch(scene.name):
            raise ScreensError(f"{scene.name!r} 읽기 거부: 장면 이름은 영문·숫자·_- 만 허용")
        scenes[scene.name] = sorted(scene.glob("*/*/Approved.png"))
    if len(scenes) > MAX_SCENES:
        raise ScreensError(f"{folder} 읽기 거부: 장면 {MAX_SCENES}개 초과")
    return scenes


def load_titles(repo: Path, relative: str) -> dict[str, str]:
    """장면 이름별 제목."""
    titles = read_json(inner_path(repo, relative), MAX_TITLES_BYTES)
    if not isinstance(titles, dict) or not all(isinstance(v, str) for v in titles.values()):
        raise ScreensError(f"장면 제목 {relative} 검증 실패: 이름과 제목 문자열의 객체 필요")
    return titles


def _entries(test: dict[str, Any]) -> list[tuple[str, str]]:
    """리포트 테스트 항목의 (종류, 문구)."""
    found = []
    for entry in test.get("entries") or []:
        event = entry.get("event") or {}
        found.append((str(event.get("type", "")), str(event.get("message", ""))))
    return found


def _comparisons(test: dict[str, Any]) -> list[dict[str, str]]:
    """비교 결과 파일 목록 (리포트 폴더 기준 상대 경로)."""
    found = []
    for artifact in test.get("artifacts") or []:
        files = artifact.get("files") or {}
        if artifact.get("type") == "Comparison" and files.get("unapproved"):
            found.append({str(key): str(value) for key, value in files.items()})
    return found


def _copy(report: Path, relative: str, target: Path) -> None:
    data = read_file(inner_path(report, relative), MAX_IMAGE_BYTES)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _export_failed(
    report: Path, name: str, files: dict[str, str], result: Path, *, has_baseline: bool
) -> None:
    """실패 장면의 이전·이후·차이 그림과 새 기준 후보(받은 PNG·json) 저장."""
    for key, filename in COMPARISON_FILES.items():
        # 기준이 없는 장면의 이전·차이 파일은 엔진이 지난 실행에서 남긴 것일 수 있음
        relative = files.get(key) if has_baseline or key == "unapproved" else None
        if relative and inner_path(report, relative).is_file():
            _copy(report, relative, result / "failed" / name / filename)
    incoming = files["unapproved"].replace("\\", "/")
    rhi = incoming.split("/")[-3:-1]  # <플랫폼>/<렌더러_기능 수준>
    if len(rhi) != 2 or not all(FOLDER_RE.fullmatch(part) for part in rhi):
        raise ScreensError(f"{name} 비교 결과 경로 형식 오류: {incoming!r}")
    target = result / "baseline" / name / rhi[0] / rhi[1]
    _copy(report, incoming, target / BASELINE_FILES[0])
    metadata = incoming.removesuffix(".png") + ".json"
    if inner_path(report, metadata).is_file():
        _copy(report, metadata, target / BASELINE_FILES[1])


def _scene_problems(
    test: dict[str, Any] | None, images: list[Path] | None, report: Path
) -> list[str]:
    """장면 하나의 실패 이유. 비어 있으면 통과."""
    if test is None:
        return ["기준 화면은 있으나 실행되지 않음"]
    problems = []
    if not images:
        problems.append("기준 화면 없음")
    state = str(test.get("state", ""))
    events = _entries(test)
    if state != "Success":
        errors = [message for kind, message in events if kind == "Error"]
        problems.append(errors[0] if errors else f"테스트 상태 {state or '없음'}")
    if any(NEW_SCREENSHOT_MARK in message for _, message in events):
        problems.append("기준에 없는 새 화면")
    comparisons = _comparisons(test)
    if not comparisons:
        problems.append("화면 비교 결과 없음")
    for files in comparisons:
        try:
            size = png_size(read_file(inner_path(report, files["unapproved"]), MAX_IMAGE_BYTES))
            sizes = {png_size(read_file(image, MAX_IMAGE_BYTES)) for image in images or []}
        except (ScreensError, OSError) as exc:
            problems.append(f"그림 읽기 실패: {exc}")
            continue
        if sizes and size not in sizes:
            expected = ", ".join(f"{w}x{h}" for w, h in sorted(sizes))
            problems.append(f"화면 크기 {size[0]}x{size[1]}, 기준 {expected}")
    return problems


def _report_tests(report: Path, prefix: str) -> dict[str, dict[str, Any]]:
    """리포트의 장면 이름별 테스트 항목."""
    if not report.exists():
        raise ScreensError("report 폴더 없음")
    _reject_link(report)
    tests = {}
    for test in read_json(inner_path(report, "index.json"))["tests"]:
        path = str(test["fullTestPath"])
        name = path.removeprefix(prefix).lstrip(".")
        if not path.startswith(prefix) or not SCENE_RE.fullmatch(name):
            raise ScreensError(f"화면 테스트가 아닌 항목: {path!r}")
        tests[name] = test
    return tests


def judge(
    out: Path, baseline: Path, prefix: str, titles: dict[str, str], result: Path
) -> dict[str, Any]:
    """실행 결과를 기준 장면과 대조. 실패 장면의 그림은 result 폴더에 저장."""
    verdict: dict[str, Any] = {"ok": False, "scenes": [], "failed": [], "problems": [], "run": None}
    try:
        verdict["run"] = read_json(inner_path(out, "run.json"))
    except (ScreensError, OSError) as exc:
        verdict["problems"].append(f"실행 기록 없음: {exc}")
    expected = baseline_scenes(baseline)
    if not expected:
        verdict["problems"].append(f"기준 화면 없음: {baseline.name} 폴더에 장면 없음")
    try:
        tests = _report_tests(out / "report", prefix)
    except (ScreensError, OSError, KeyError, TypeError, AttributeError) as exc:
        verdict["problems"].append(f"테스트 리포트 없음 또는 손상: {exc}")
        return verdict
    if not tests:
        verdict["problems"].append("실행된 화면 테스트 0건")

    for name in sorted(expected.keys() | tests.keys()):
        test = tests.get(name)
        problems = _scene_problems(test, expected.get(name), out / "report")
        verdict["scenes"].append(
            {"name": name, "title": titles.get(name, name), "problems": problems}
        )
        comparisons = _comparisons(test) if test else []
        if problems and comparisons:
            try:
                _export_failed(
                    out / "report",
                    name,
                    comparisons[-1],
                    result,
                    has_baseline=bool(expected.get(name)),
                )
            except (ScreensError, OSError) as exc:
                problems.append(f"그림 저장 실패: {exc}")
    verdict["failed"] = [scene["name"] for scene in verdict["scenes"] if scene["problems"]]
    verdict["ok"] = bool(verdict["scenes"]) and not verdict["failed"] and not verdict["problems"]
    return verdict


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|").replace("<", "&lt;")[:200]


def render_summary(verdict: dict[str, Any]) -> str:
    """실패 장면과 이유를 적은 Step Summary 마크다운."""
    lines = ["## 기준 화면 검사", ""]
    run = verdict.get("run") or {}
    if run:
        lines += [f"실행 {run.get('seconds', 0)}초, 시도 {run.get('attempts', 0)}회", ""]
    if run.get("retries"):
        reasons = ", ".join(run["retries"])
        lines += [f"리포트 없이 끊겨 {len(run['retries'])}번 다시 실행: {_cell(reasons)}", ""]
    if run.get("problem"):
        lines += [f"- 실행 실패: {_cell(run['problem'])}"]
    lines += [f"- {_cell(problem)}" for problem in verdict["problems"]]
    failed = [scene for scene in verdict["scenes"] if scene["problems"]]
    if verdict["scenes"]:
        lines += ["", f"장면 {len(verdict['scenes'])}개 중 {len(failed)}개 실패"]
    if failed:
        lines += ["", "| 장면 | 제목 | 이유 |", "|---|---|---|"]
        for scene in failed:
            reason = "; ".join(scene["problems"])
            lines.append(f"| `{scene['name']}` | {_cell(scene['title'])} | {_cell(reason)} |")
        guide = (
            "artifact 의 `failed/<장면>/` 에 이전·이후·차이 그림, `baseline/` 에 받은 화면. "
            "의도한 변화면 artifact 를 받아 `ue_screens.py accept <장면> --from <받은 폴더>`, "
            "없앤 장면이면 기준 폴더 삭제"
        )
        lines += ["", guide]
    return "\n".join([*lines, ""])


# --- 하위 명령 ---


def _load(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    """전체 설정과 [screens] 절."""
    if args.config_env:
        try:
            config = json.loads(os.environ[args.config_env])
        except (KeyError, ValueError) as exc:
            raise ScreensError(f"환경 변수 {args.config_env} 설정 읽기 실패: {exc}") from exc
    else:
        config = ue_config.load_config(args.repo)
    screens = config.get("screens")
    if not screens:
        raise ScreensError("ue.toml 에 [screens] 절 없음")
    if not screens.get("filter"):
        raise ScreensError(ue_config.SCREENS_NEEDS_FILTER)
    return config, screens


def command_run(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    """게임을 띄워 화면 테스트 실행."""
    config, screens = _load(args)
    project = args.repo.resolve() / config["uproject"]
    out = args.out.resolve()
    command = [str(find_editor(project, args.engine)), *engine_args(str(project), screens, out)]
    if args.dry_run:
        return {"command": ue_run_tests.command_line(command), "dry_run": True}, True
    summary = run_game(
        RunSettings(command, out, timeout=args.timeout_minutes * 60, zen_wait=args.zen_wait)
    )
    if not summary["ok"]:
        _annotate("error", f"화면 테스트 실행 실패: {summary['problem']}")
    return summary, summary["ok"]


def command_check(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    """실행 결과 판정."""
    _, screens = _load(args)
    baseline = inner_path(args.repo, screens["baseline"])
    out, result = args.out.resolve(), args.result.resolve()
    # 결과 폴더를 비우므로 입력과 겹치지 않아야 함
    if any(result.is_relative_to(p) or p.is_relative_to(result) for p in (out, baseline)):
        raise ScreensError(f"결과 폴더 {args.result} 사용 불가: 실행·기준 폴더와 겹침")
    if args.result.exists():
        _reject_link(args.result)
        shutil.rmtree(args.result)
    result.mkdir(parents=True)
    if args.out.exists():
        _reject_link(args.out)
    for log in sorted(out.glob("*.log")):
        try:
            (result / log.name).write_bytes(read_file(log, MAX_LOG_BYTES))
        except (ScreensError, OSError) as exc:
            _annotate("warning", f"로그 복사 실패: {exc}")
    titles = load_titles(args.repo, screens["titles"])
    verdict = judge(out, baseline, screens["filter"], titles, result)
    (result / "result.json").write_text(
        json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as file:
            file.write(render_summary(verdict))
    if not verdict["ok"]:
        reasons = [*verdict["problems"]]
        reasons += [
            f"{scene['name']}: {scene['problems'][0]}"
            for scene in verdict["scenes"]
            if scene["problems"]
        ]
        _annotate("error", f"화면 검사 실패: {' / '.join(reasons[:10]) or '장면 없음'}")
    return verdict, verdict["ok"]


def command_accept(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    """이름을 적은 장면만 기준 화면으로 교체."""
    _, screens = _load(args)
    folder = inner_path(args.repo, screens["baseline"])
    source = args.source / "baseline"
    names = list(dict.fromkeys(args.scenes))
    found: dict[str, list[tuple[str, bytes]]] = {}
    for name in names:
        if not SCENE_RE.fullmatch(name):
            raise ScreensError(f"장면 이름 형식 오류: {name!r}")
        scene = inner_path(source, name)
        files = [
            (path.relative_to(scene).as_posix(), read_file(path, MAX_IMAGE_BYTES))
            for path in sorted(scene.glob("*/*/Approved.*"))
            if path.name in BASELINE_FILES
        ]
        if not any(relative.endswith(".png") for relative, _ in files):
            raise ScreensError(f"기준 화면 교체 실패: {source} 에 {name} 화면 없음")
        found[name] = files

    if not args.dry_run:  # 모두 읽은 뒤 쓰기 시작
        for name, files in found.items():
            for relative, data in files:
                target = inner_path(folder, f"{name}/{relative}")
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(f"{target.name}.tmp")
                temporary.write_bytes(data)
                os.replace(temporary, target)
    return {"accepted": names, "baseline": str(folder), "dry_run": args.dry_run}, True


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="화면 자동화 테스트 실행·판정·기준 화면 교체 (ue.toml [screens] 사용)",
        epilog=(
            "예: uv run --script scripts/ue_screens.py run --repo ../MyGame --out D:/shots; "
            "... check --repo ../MyGame --out D:/shots --result D:/result "
            "(종료 코드: 0 성공, 1 실패, 2 사용법 오류)"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_text: str, handler: Any) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help_text, description=help_text)
        command.set_defaults(handler=handler)
        command.add_argument("--repo", type=Path, default=Path("."), help="대상 저장소 루트")
        command.add_argument(
            "--config-env",
            help="ue.toml 대신 ue_config.py 출력 JSON 을 읽을 환경 변수 이름 (CI 용)",
        )
        return command

    run = add("run", "게임을 띄워 화면 테스트 실행 (에디터 빌드는 미리 필요)", command_run)
    run.add_argument("--out", type=Path, required=True, help="리포트·로그를 쓸 폴더")
    run.add_argument("--engine", type=Path, help="엔진의 Engine 폴더 (기본: .uproject 로 조회)")
    run.add_argument("--timeout-minutes", type=float, default=40, help="시간 제한 (기본 40)")
    run.add_argument(
        "--zen-wait", type=float, default=0, help="실행 뒤 zenserver 종료 대기(초, 컨테이너용)"
    )
    run.add_argument("--dry-run", action="store_true", help="실행하지 않고 명령만 출력")

    check = add("check", "run 결과를 기준 화면과 대조해 판정", command_check)
    check.add_argument("--out", type=Path, required=True, help="run 이 쓴 폴더")
    check.add_argument("--result", type=Path, required=True, help="판정 JSON·실패 그림 폴더 (비움)")
    check.add_argument("--summary", type=Path, help="GITHUB_STEP_SUMMARY 파일")

    accept = add("accept", "적은 장면만 기준 화면으로 교체", command_accept)
    accept.add_argument("scenes", nargs="+", metavar="장면", help="장면 이름 (예: 01_observe)")
    accept.add_argument(
        "--from", dest="source", type=Path, required=True, help="check 의 결과 폴더 (CI artifact)"
    )
    accept.add_argument("--dry-run", action="store_true", help="쓰지 않고 대상만 출력")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        result, ok = args.handler(args)
    except (ScreensError, ue_config.ConfigError, ue_run_tests.RunError, OSError, ValueError) as exc:
        _annotate("error", str(exc))
        return EXIT_FAILURE
    print(json.dumps(result, ensure_ascii=False))
    return EXIT_OK if ok else EXIT_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())
