#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow==13.0.0", "psutil>=5.9"]
# ///
"""CPU 렌더링 게임 화면 촬영·기준 화면 비교·교체 CLI ([screens] 설정 사용)."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import ue_config
import ue_warp

if TYPE_CHECKING:
    from PIL import Image

LUMA_THRESHOLD = 16  # 채널별 밝기 차가 이 값을 넘으면 다른 화소
STRONG_THRESHOLD = 32  # 이 값을 넘으면 세게 바뀐 화소. 3D 배경의 흔들림은 대부분 이보다 약함
TILE = 32
JPEG_QUALITY = 88
PANEL_WIDTH = 1280

SCENE_RE = re.compile(r"[A-Za-z0-9_-]+")
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}
MAX_SCENES = 200
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_PIXELS = 4096 * 4096
MAX_TITLES_BYTES = 1024 * 1024
MAX_LOG_BYTES = 64 * 1024 * 1024

LOG_NAMES = ("ue.log", "stdout.log")
# WARP 장치 제거가 여섯 번에 한 번꼴로 나(대부분 엔진 시작 때) 여러 번 시도. ue_screens_container.ps1 과 같은 값
MAX_ATTEMPTS = 5
DEVICE_REMOVED_RE = re.compile(rb"DEVICE_REMOVED|GPU crash detected")
# 정상 종료든 오류든 엔진이 끝나며 남기는 기록. 하나도 없으면 이유를 못 남기고 끊긴 것
ENDED_RE = re.compile(
    rb"RequestExit|Fatal error|Assertion failed|Critical error|Unhandled Exception|Log file closed"
)
# 실제로 불린 WARP 버전. 파일 버전이라 뒤에 .0 이 붙음
WARP_VERSION_RE = re.compile(rb"D3D10Warp Version: ([0-9.]+)")
DEFAULT_WARP_CACHE = Path.home() / ".cache/ue-screens-warp"
RESULT_NAME = "result.json"
# 콘솔 명령은 공백·쉼표로 나뉘므로 출력 폴더에 쓸 수 없음
OUT_RE = re.compile(r"[A-Za-z0-9_.:/~-]+")
STATUS_TEXT = {
    "same": "같음",
    "changed": "바뀜",
    "missing": "촬영에 없음",
    "new": "기준에 없음",
    "error": "읽기 실패",
}


class ScreensError(RuntimeError):
    """촬영·비교·교체 실패."""


class Difference(NamedTuple):
    """두 화면의 차이."""

    ratio: float  # 다른 화소의 전체 비율
    tile_ratio: float  # 가장 나쁜 칸의 비율
    strong_tile_ratio: float  # 세게 바뀐 화소만 센 가장 나쁜 칸의 비율
    tile: tuple[int, int]  # 그 칸의 왼쪽 위 화소 좌표


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _annotate(level: str, message: str) -> None:
    line = " ".join(message.split()).replace("%", "%25")
    print(f"::{level} title=ue_screens::{line}", file=sys.stderr)


# --- 파일 접근: PR 이 만든 파일을 컨테이너 밖에서 읽으므로 링크·크기·이름 제한 ---


def _reject_link(path: Path) -> os.stat_result:
    """심볼릭 링크·정션이면 거부하고 lstat 결과 반환."""
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if stat.S_ISLNK(info.st_mode) or reparse:
        raise ScreensError(f"{path} 읽기 거부: 심볼릭 링크 또는 정션")
    return info


def repo_path(repo: Path, relative: str) -> Path:
    """저장소 안 경로. 중간 폴더가 링크이거나 저장소 밖으로 풀리면 거부."""
    root = repo.resolve()
    path = root
    for part in relative.split("/"):
        path = path / part
        try:
            _reject_link(path)
        except FileNotFoundError:
            break
    path = root.joinpath(*relative.split("/"))
    if not path.resolve().is_relative_to(root):
        raise ScreensError(f"{relative} 읽기 거부: 저장소 밖 경로")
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


def list_scenes(folder: Path, suffix: str) -> dict[str, Path]:
    """폴더 바로 아래 그림을 장면 이름으로 색인 (그림 아닌 파일 무시)."""
    if not folder.exists():
        return {}
    _reject_link(folder)
    scenes: dict[str, Path] = {}
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if path.suffix != suffix or not SCENE_RE.fullmatch(path.stem):
            raise ScreensError(
                f"{path.name!r} 읽기 거부: 이름은 영문·숫자·_- 와 확장자 {suffix} 만 허용"
            )
        scenes[path.stem] = path
    if len(scenes) > MAX_SCENES:
        raise ScreensError(f"{folder} 읽기 거부: 장면 {MAX_SCENES}개 초과")
    return scenes


def load_titles(repo: Path, relative: str) -> dict[str, str]:
    """장면 이름별 제목."""
    path = repo_path(repo, relative)
    try:
        titles = json.loads(read_file(path, MAX_TITLES_BYTES).decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ScreensError(f"장면 제목 {relative} 읽기 실패: {exc}") from exc
    if not isinstance(titles, dict) or not all(isinstance(v, str) for v in titles.values()):
        raise ScreensError(f"장면 제목 {relative} 검증 실패: 이름과 제목 문자열의 객체 필요")
    return titles


# --- 그림 비교 ---


def decode_image(data: bytes, image_format: str) -> Image.Image:
    """크기를 먼저 확인한 뒤 RGB 로 풀기."""
    from PIL import Image

    with Image.open(io.BytesIO(data), formats=[image_format]) as image:
        width, height = image.size
        if width * height > MAX_IMAGE_PIXELS:
            raise ScreensError(f"그림 읽기 거부: {width}x{height} 크기 초과")
        return image.convert("RGB")


def encode_jpeg(image: Image.Image) -> bytes:
    """기준 화면 형식으로 인코딩. accept·check 공용이라 같은 화면은 차이 0."""
    buffer = io.BytesIO()
    image.save(
        buffer, "JPEG", quality=JPEG_QUALITY, subsampling="4:2:0", optimize=False, progressive=False
    )
    return buffer.getvalue()


def load_shot(path: Path) -> bytes:
    """촬영한 PNG 를 기준 화면과 같은 JPEG 로 변환."""
    return encode_jpeg(_load(path, "PNG"))


def _load(path: Path, image_format: str) -> Image.Image:
    data = read_file(path, MAX_IMAGE_BYTES)
    try:
        return decode_image(data, image_format)
    except ScreensError:
        raise
    except Exception as exc:  # 깨진 그림은 디코더마다 예외가 다름
        raise ScreensError(f"{path.name} 그림 읽기 실패: {exc}") from exc


def _changed_mask(
    before: Image.Image, after: Image.Image, threshold: int = LUMA_THRESHOLD
) -> Image.Image:
    from PIL import ImageChops

    red, green, blue = ImageChops.difference(before, after).split()
    # 밝기가 같은 색 변화도 잡도록 채널 중 가장 큰 차이 사용
    largest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    return largest.point([255 if value > threshold else 0 for value in range(256)])


def _worst_tile(mask: Image.Image) -> tuple[float, tuple[int, int]]:
    """다른 화소의 비율이 가장 높은 칸의 비율과 위치."""
    tiles = mask.convert("F").reduce(TILE)  # 가장자리 칸은 남은 화소만으로 평균
    values = tiles.tobytes()
    ratios = memoryview(values).cast("f")
    index = max(range(len(ratios)), key=ratios.__getitem__)
    row, column = divmod(index, tiles.width)
    return ratios[index] / 255, (column * TILE, row * TILE)


def compare_images(before: Image.Image, after: Image.Image) -> Difference:
    """전체 비율과 가장 나쁜 칸의 비율들 계산. 크기가 다르면 모두 다른 것으로 취급."""
    if before.size != after.size:
        return Difference(1.0, 1.0, 1.0, (0, 0))
    mask = _changed_mask(before, after)
    ratio = mask.histogram()[255] / (mask.width * mask.height)
    tile_ratio, tile = _worst_tile(mask)
    strong_ratio, strong_tile = _worst_tile(_changed_mask(before, after, STRONG_THRESHOLD))
    return Difference(ratio, tile_ratio, strong_ratio, strong_tile if strong_ratio else tile)


def _panel(image: Image.Image) -> Image.Image:
    height = max(1, round(image.height * PANEL_WIDTH / image.width))
    return image.resize((PANEL_WIDTH, height))


def side_by_side(
    before: Image.Image | None, after: Image.Image | None, difference: Difference | None
) -> Image.Image:
    """이전·지금·차이를 왼쪽부터 놓은 그림. 없는 쪽은 검은 칸."""
    from PIL import Image, ImageDraw, ImageFilter

    marked = None
    if before and after and difference and before.size == after.size:
        mask = _changed_mask(before, after).filter(ImageFilter.MaxFilter(5))
        marked = after.convert("L").point([value * 2 // 5 for value in range(256)]).convert("RGB")
        marked.paste((255, 40, 40), mask=mask)
        x, y = difference.tile
        box = (x - 4, y - 4, x + TILE + 4, y + TILE + 4)
        ImageDraw.Draw(marked).rectangle(box, outline=(255, 220, 0), width=3)
    panels = [_panel(image) if image else None for image in (before, after, marked)]
    height = max(panel.height for panel in panels if panel)
    canvas = Image.new("RGB", (PANEL_WIDTH * len(panels), height))
    for index, panel in enumerate(panels):
        if panel:
            canvas.paste(panel, (index * PANEL_WIDTH, 0))
    return canvas


# --- 엔진 실행 ---


def engine_args(
    project: str, screens: dict[str, Any], out: str, warp_dll: str | None = None
) -> list[str]:
    """로컬·CI 공통 엔진 인자. 화면 차이를 막기 위해 여기서만 정의."""
    out = out.replace("\\", "/").rstrip("/")
    if not OUT_RE.fullmatch(out):
        raise ScreensError(f"출력 폴더 {out!r} 사용 불가: 영문·숫자·_.:/~- 만 허용 (공백 불가)")
    log = out.replace("/", "\\") + "\\ue.log"
    if bool(screens.get("warp")) != bool(warp_dll):
        raise ScreensError("엔진 인자 생성 실패: [screens] warp 설정과 WARP DLL 경로가 함께 필요")
    warp = []
    if warp_dll:
        # 엔진이 공백에서 값을 자름
        if not OUT_RE.fullmatch(warp_dll.replace("\\", "/")):
            raise ScreensError(f"WARP DLL 경로 {warp_dll!r} 사용 불가: 공백·특수 문자 불가")
        warp = [f"-WarpDll={warp_dll}"]
    return [
        project,
        screens["map"],
        "-game",
        # TSR 은 CPU 렌더링에서 셰이더 생성 실패, Nanite 는 건물 누락
        "-warp",
        *warp,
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
        f"-abslog={log}",
        f"-ExecCmds={screens['exec'].replace('{out}', out)}",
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


def find_engine(project: Path, override: Path | None) -> Path:
    """UnrealEditor-Cmd 경로. 인자가 없으면 .uproject 의 EngineAssociation 으로 조회."""
    root = override
    if root is None:
        data = json.loads(project.read_text(encoding="utf-8-sig"))
        association = str(data.get("EngineAssociation", "")).strip()
        found = _registry_engine(association) if association else None
        if found is None:
            raise ScreensError(f"엔진 {association!r} 조회 실패: --engine 으로 설치 폴더 지정 필요")
        root = Path(found)
    executable = root / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
    if not executable.is_file():
        raise ScreensError(f"엔진 조회 실패: {executable} 없음")
    return executable


def _kill_tree(pid: int) -> None:
    """이 프로세스와 자손만 종료."""
    import psutil

    try:
        root = psutil.Process(pid)
        tree = [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        return
    killed = []
    for process in tree:
        try:
            # 다른 에디터도 함께 쓰는 캐시 서버. 쓰는 곳이 없으면 스스로 종료
            if process.name().lower().startswith("zenserver"):
                continue
            process.kill()
            killed.append(process)
        except psutil.Error:
            continue
    psutil.wait_procs(killed, timeout=10)


def run_process(command: list[str], stdout: Path, timeout: float) -> bool:
    """창 없이 실행하고 끝날 때까지 대기. 시간 제한에 걸리면 트리를 종료하고 True."""
    with stdout.open("wb") as file:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=file,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(process.pid)
            process.wait(timeout=30)
            return True
        except BaseException:
            _kill_tree(process.pid)
            raise
    return False


def _interrupted(out: Path) -> bool:
    """WARP 장치 제거로 끊겼거나 종료 기록 없이 끊긴 촬영인지 로그로 판정."""
    try:
        log = read_file(out / "ue.log", MAX_LOG_BYTES)
    except (ScreensError, OSError):
        return False
    return bool(DEVICE_REMOVED_RE.search(log)) or not ENDED_RE.search(log)


def _warp_mismatch(out: Path, version: str) -> str | None:
    """지정한 WARP 가 실제로 쓰였는지 로그로 확인. 다르면 이유 반환."""
    try:
        log = read_file(out / "ue.log", MAX_LOG_BYTES)
    except FileNotFoundError:
        return "ue.log 없음"
    loaded = {match.decode() for match in WARP_VERSION_RE.findall(log)}
    if loaded == {f"{version}.0"}:
        return None
    return f"기대 {version}, 실제 {', '.join(sorted(loaded)) or '기록 없음'}"


def _attempt_log(name: str, attempt: int) -> str:
    """실패한 시도의 로그 이름 (ue.log, 1 → ue-attempt1.log)."""
    return name.replace(".log", f"-attempt{attempt}.log")


def _failed_attempts(out: Path) -> list[int]:
    """로그가 남은 실패한 시도 번호."""
    return [n for n in range(1, MAX_ATTEMPTS) if (out / _attempt_log(LOG_NAMES[0], n)).exists()]


def _clear_attempt(out: Path, attempt: int) -> None:
    """찍다 만 PNG 를 지우고 실패한 시도의 로그 보관. 남은 자식 프로세스가 잡고 있어도 되도록 이동 대신 복사."""
    for shot in list_scenes(out, ".png").values():
        shot.unlink()
    for name in LOG_NAMES:
        shutil.copyfile(out / name, out / _attempt_log(name, attempt))
        try:
            (out / name).unlink()
        except OSError:
            continue  # 다음 시도가 덮어씀


def run_capture(command: list[str], out: Path, timeout: float) -> tuple[bool, int]:
    """촬영 실행 후 (시간 초과 여부, 시도 횟수) 반환. 끊긴 촬영만 남은 시간 안에서 재시도."""
    deadline = time.monotonic() + timeout
    for attempt in range(1, MAX_ATTEMPTS):
        for name in LOG_NAMES:
            (out / _attempt_log(name, attempt)).unlink(missing_ok=True)
    attempt = 1
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        if run_process(command, out / "stdout.log", remaining):
            return True, attempt
        if attempt == MAX_ATTEMPTS or time.monotonic() >= deadline or not _interrupted(out):
            return False, attempt
        _clear_attempt(out, attempt)
        log = out / _attempt_log(LOG_NAMES[0], attempt)
        _annotate("warning", f"엔진이 도중에 끊겨 다시 촬영, 실패한 로그: {log}")
        attempt += 1


# --- 하위 명령 ---


def _load_screens(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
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
    return config, screens


def command_engine_args(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    """컨테이너에 환경 변수로 넘길 엔진 인자 한 줄 생성."""
    config, screens = _load_screens(args)
    project = args.workspace.rstrip("\\/") + "\\" + config["uproject"].replace("/", "\\")
    return {"args": subprocess.list2cmdline(engine_args(project, screens, args.out, args.warp_dll))}, True


def command_warp(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    """[screens] warp 버전의 DLL 을 캐시에 준비."""
    _, screens = _load_screens(args)
    version = screens.get("warp")
    if not version:
        raise ScreensError("ue.toml [screens] 에 warp 버전 없음")
    return {"version": version, "dll": str(ue_warp.prepare(version, args.cache))}, True


def command_capture(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    """로컬 엔진으로 촬영."""
    config, screens = _load_screens(args)
    project = args.repo.resolve() / config["uproject"]
    out = args.out.resolve()
    warp = screens.get("warp")
    dll = None
    if warp:
        path = args.warp_cache.resolve() / warp / ue_warp.DLL_NAME
        dll = str(path if args.dry_run else ue_warp.prepare(warp, args.warp_cache.resolve()))
    command = [
        str(find_engine(project, args.engine)),
        *engine_args(str(project), screens, str(out), dll),
    ]
    if args.dry_run:
        return {"command": subprocess.list2cmdline(command), "dry_run": True}, True

    if list_scenes(out, ".png"):
        raise ScreensError(f"촬영 거부: {out} 에 이전 PNG 있음, 빈 폴더 지정 필요")
    out.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    timed_out, attempts = run_capture(command, out, args.timeout_minutes * 60)
    shots = sorted(list_scenes(out, ".png"))
    if timed_out:
        _annotate("error", f"촬영 실패: {args.timeout_minutes:g}분 초과로 종료")
    elif not shots:
        _annotate("error", f"촬영 실패: PNG 없음, {out / 'ue.log'} 확인 필요")
    result = {
        "out": str(out),
        "shots": shots,
        "timed_out": timed_out,
        "attempts": attempts,
        "seconds": round(time.monotonic() - start),
    }
    return result, bool(shots) and not timed_out


def _check_scene(
    name: str, baseline: Path | None, shot: Path | None, screens: dict[str, Any], report: Path
) -> dict[str, Any]:
    scene: dict[str, Any] = {"name": name, "ratio": None, "worst_tile_ratio": None}
    try:
        before = _load(baseline, "JPEG") if baseline else None
        after = decode_image(load_shot(shot), "JPEG") if shot else None
    except (ScreensError, OSError) as exc:
        return scene | {"status": "error", "message": str(exc)}

    difference = None
    if before is None:
        scene["status"] = "new"
    elif after is None:
        scene["status"] = "missing"
    else:
        difference = compare_images(before, after)
        changed = (
            difference.ratio > screens["max_ratio"]
            or difference.tile_ratio > screens["max_tile_ratio"]
            or difference.strong_tile_ratio > screens["max_strong_tile_ratio"]
        )
        scene |= {
            "status": "changed" if changed else "same",
            "ratio": round(difference.ratio, 6),
            "worst_tile_ratio": round(difference.tile_ratio, 6),
            "worst_strong_tile_ratio": round(difference.strong_tile_ratio, 6),
            "worst_tile": list(difference.tile),
        }
    if scene["status"] != "same":
        image = f"{name}.jpg"
        (report / image).write_bytes(encode_jpeg(side_by_side(before, after, difference)))
        scene["image"] = image
    return scene


def _prepare_report(report: Path, shots: Path, baseline: Path) -> None:
    """결과 폴더 준비. 지난 실행의 그림만 삭제."""
    if report.resolve() in (shots.resolve(), baseline.resolve()):
        raise ScreensError(f"결과 폴더 {report} 사용 불가: 촬영·기준 폴더와 달라야 함")
    report.mkdir(parents=True, exist_ok=True)
    if (report / RESULT_NAME).is_file():
        for path in (*report.glob("*.jpg"), report / RESULT_NAME):
            path.unlink()


def _copy_logs(shots: Path, report: Path) -> None:
    """엔진 로그를 결과 폴더로 복사. 컨테이너가 쓴 폴더를 그대로 올리지 않기 위한 처리."""
    failed = [_attempt_log(name, n) for n in _failed_attempts(shots) for name in LOG_NAMES]
    for name in (*LOG_NAMES, *failed):
        try:
            (report / name).write_bytes(read_file(shots / name, MAX_LOG_BYTES))
        except FileNotFoundError:
            continue
        except (ScreensError, OSError) as exc:
            _annotate("warning", f"로그 복사 실패: {exc}")


def _percent(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.3f}%"


def render_summary(result: dict[str, Any]) -> str:
    """실패한 장면을 적은 Step Summary 마크다운."""
    failed = [scene for scene in result["scenes"] if scene["status"] != "same"]
    lines = ["## 기준 화면 검사", ""]
    if result.get("warp_error"):
        lines += [f"지정한 WARP 로 찍지 않음: {result['warp_error']}", ""]
    if result["attempts"] > 1:
        lines += [f"엔진이 도중에 끊겨 {result['attempts']}번째 시도에서 촬영 (실패한 로그: `ue-attempt*.log`)", ""]
    if not result["scenes"]:
        return "\n".join([*lines, "기준 화면과 촬영한 화면이 모두 없음", ""])
    lines += [f"장면 {len(result['scenes'])}개 중 {len(failed)}개 다름", ""]
    if failed:
        lines += ["| 장면 | 제목 | 결과 | 전체 | 가장 나쁜 칸 |", "|---|---|---|---|---|"]
        for scene in failed:
            title = " ".join(scene["title"].split()).replace("|", "\\|").replace("<", "&lt;")
            lines.append(
                f"| `{scene['name']}` | {title} | {STATUS_TEXT[scene['status']]} "
                f"| {_percent(scene['ratio'])} | {_percent(scene['worst_tile_ratio'])} |"
            )
        lines += [
            "",
            "그림은 왼쪽부터 이전·지금·차이. 의도한 변화면 로컬에서 그 장면만 "
            + "`ue_screens.py accept`, 없앤 장면이면 기준 파일 삭제",
        ]
    return "\n".join([*lines, ""])


def command_check(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    """촬영 결과를 기준 화면과 비교."""
    _, screens = _load_screens(args)
    folder = repo_path(args.repo, screens["baseline"])
    _prepare_report(args.report, args.shots, folder)
    if args.shots.exists():
        _reject_link(args.shots)
        _copy_logs(args.shots, args.report)
    baseline = list_scenes(folder, ".jpg")
    shots = list_scenes(args.shots, ".png")
    titles = load_titles(args.repo, screens["titles"])

    warp_error = _warp_mismatch(args.shots, screens["warp"]) if screens.get("warp") else None
    scenes = []
    for name in sorted(baseline.keys() | shots.keys()):
        scene = _check_scene(name, baseline.get(name), shots.get(name), screens, args.report)
        scenes.append(scene | {"title": titles.get(name, name)})
    failed = [scene["name"] for scene in scenes if scene["status"] != "same"]
    ok = bool(scenes) and not failed and not warp_error
    result = {
        "ok": ok,
        "failed": failed,
        "attempts": len(_failed_attempts(args.shots)) + 1,
        "max_ratio": screens["max_ratio"],
        "max_tile_ratio": screens["max_tile_ratio"],
        "max_strong_tile_ratio": screens["max_strong_tile_ratio"],
        "scenes": scenes,
        "report": str(args.report),
    }
    if warp_error:
        result["warp_error"] = warp_error
    (args.report / RESULT_NAME).write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as file:
            file.write(render_summary(result))
    if warp_error:
        _annotate("error", f"지정한 WARP 로 찍지 않음: {warp_error}")
    if failed or not scenes:
        _annotate("error", f"기준 화면과 다름: {', '.join(failed) or '장면 없음'}")
    return result, ok


def command_accept(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    """이름을 적은 장면만 기준 화면으로 교체."""
    _, screens = _load_screens(args)
    folder = repo_path(args.repo, screens["baseline"])
    shots = list_scenes(args.shots, ".png")
    names = list(dict.fromkeys(args.scenes))
    missing = [name for name in names if name not in shots]
    if missing:
        raise ScreensError(f"기준 화면 교체 실패: 촬영에 없는 장면 {', '.join(missing)}")
    encoded = {name: load_shot(shots[name]) for name in names}  # 모두 읽은 뒤 쓰기 시작

    if not args.dry_run:
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in encoded.items():
            handle, temporary = tempfile.mkstemp(dir=folder, suffix=".tmp")
            try:
                with os.fdopen(handle, "wb") as file:
                    file.write(data)
                os.replace(temporary, folder / f"{name}.jpg")
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
    return {"accepted": names, "baseline": str(folder), "dry_run": args.dry_run}, True


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="CPU 렌더링 게임 화면 촬영·기준 화면 비교·교체 (ue.toml [screens] 사용)",
        epilog=(
            "예: uv run --script scripts/ue_screens.py check --repo ../MyGame --shots D:/shots "
            "--report D:/report (종료 코드: 0 성공, 1 실패 또는 화면 다름, 2 사용법 오류)"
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

    capture = add("capture", "로컬 엔진으로 촬영 (에디터 빌드는 미리 필요)", command_capture)
    capture.add_argument("--out", type=Path, required=True, help="PNG 를 쓸 폴더 (공백 불가)")
    capture.add_argument("--engine", type=Path, help="엔진 설치 폴더 (예: C:/.../UE_5.9)")
    capture.add_argument("--timeout-minutes", type=float, default=40, help="시간 제한 (기본 40)")
    capture.add_argument(
        "--warp-cache",
        type=Path,
        default=DEFAULT_WARP_CACHE,
        help="[screens] warp 의 DLL 캐시 폴더 (공백 불가, 기본 ~/.cache/ue-screens-warp)",
    )
    capture.add_argument("--dry-run", action="store_true", help="실행하지 않고 명령만 출력")

    engine = add("engine-args", "컨테이너에 넘길 엔진 인자 출력", command_engine_args)
    engine.add_argument("--workspace", required=True, help="컨테이너 안 저장소 폴더")
    engine.add_argument("--out", required=True, help="컨테이너 안 PNG 폴더")
    engine.add_argument("--warp-dll", help="컨테이너 안 WARP DLL 경로 ([screens] warp 가 있을 때)")

    warp = add("warp", "[screens] warp 버전의 DLL 을 받아 캐시에 준비", command_warp)
    warp.add_argument("--cache", type=Path, required=True, help="DLL 캐시 폴더")

    check = add("check", "촬영 결과를 기준 화면과 비교", command_check)
    check.add_argument("--shots", type=Path, required=True, help="촬영 PNG 폴더")
    check.add_argument("--report", type=Path, required=True, help="결과 JSON·비교 그림 폴더")
    check.add_argument("--summary", type=Path, help="GITHUB_STEP_SUMMARY 파일")

    accept = add("accept", "적은 장면만 기준 화면으로 교체", command_accept)
    accept.add_argument("scenes", nargs="+", metavar="장면", help="장면 이름 (예: 01_observe)")
    accept.add_argument("--shots", type=Path, required=True, help="촬영 PNG 폴더")
    accept.add_argument("--dry-run", action="store_true", help="쓰지 않고 대상만 출력")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        result, ok = args.handler(args)
    except (ScreensError, ue_config.ConfigError, ue_warp.WarpError, OSError, ValueError) as exc:
        _annotate("error", str(exc))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
