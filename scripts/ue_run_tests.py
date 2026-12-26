#!/usr/bin/env python3
"""UE 자동화 테스트 워커 분산 실행 CLI (컨테이너·로컬 공용, 표준 라이브러리 전용)."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 워커 수 계산 상수. 근거는 854개 테스트를 16코어에서 6개로 돌린 실측
WORKER_CORES = 2.5  # 6개 합계 평균 8.4·최대 13.8코어 (워커당 1.4~2.3)
WORKER_GIB = 3.5  # 추가 워커 전용 메모리 최대 3.2 GiB (컨트롤러는 4.2 GiB)
RESERVE_GIB = 4.5  # CI 실측: OS·러너·Docker 3.3 GiB + 컨트롤러 추가분 1.0 GiB
MAX_WORKERS = 8  # 워커마다 시작 고정비(35초)가 있어 더 늘려도 실행 시간(6개에서 85초)이 거의 그대로

EXIT_OK = 0
EXIT_TEST_FAILURE = 1
EXIT_RUN_FAILURE = 3

READY_MARK = b"Engine is initialized. Leaving FEngineLoop::Init()"
CONTROLLER = "controller"
COMMON_ARGS = (
    "-Messaging",
    # UDP 는 첫 결과 메시지가 사라져 컨트롤러가 끝없이 대기
    "-UDPMESSAGING_TRANSPORT_ENABLE=0",
    "-unattended",
    "-NullRHI",
    "-NoSound",
    "-NoUI",
    "-nosplash",
    "-nopause",
    "-forcelogflush",
)
# 다른 에디터와 같이 쓰는 공유 프로세스라 종료 대상에서 제외
SHARED_PROCESSES = ("zenserver", "zenserver.exe")
MAX_REPORT_BYTES = 64 * 1024 * 1024
# 대기 조회 지점 (테스트 주입용)
sleep = time.sleep


class RunError(Exception):
    """테스트 실패가 아닌 실행 실패."""


@dataclass
class Settings:
    """실행 한 번의 입력. 시간은 초."""

    editor: list[str]
    project: Path
    test_filter: str
    results: Path
    work: Path
    workers: int
    ready_timeout: float = 600.0
    timeout: float = 3600.0
    stall_timeout: float = 300.0  # 가장 긴 테스트 17초와 에셋 첫 로드를 넉넉히 덮는 값
    max_restarts: int = 5
    poll: float = 1.0


# --- 워커 수 ---


def worker_count(cores: int, memory_gib: float) -> int:
    """코어·메모리로 정한 프로세스 수(컨트롤러 포함), 최소 1."""
    by_cores = int(cores // WORKER_CORES)
    by_memory = int((memory_gib - RESERVE_GIB) // WORKER_GIB)
    return max(1, min(by_cores, by_memory, MAX_WORKERS))


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
        (name, ctypes.c_uint64)
        for name in (
            "total",
            "available",
            "page",
            "page_free",
            "virtual",
            "virtual_free",
            "extended",
        )
    ]


def _cgroup_number(name: str) -> list[str]:
    try:
        return Path("/sys/fs/cgroup", name).read_text(encoding="utf-8").split()
    except OSError:
        return []


def machine_cores() -> int:
    """이 프로세스가 쓸 수 있는 논리 코어 수."""
    affinity = getattr(os, "sched_getaffinity", None)
    cores = len(affinity(0)) if affinity else os.cpu_count() or 1
    quota = _cgroup_number("cpu.max")
    if len(quota) == 2 and quota[0] != "max":
        cores = min(cores, max(1, int(quota[0]) // int(quota[1])))
    return cores


def machine_memory_gib() -> float:
    """전체 물리 메모리(GiB). cgroup 상한이 더 작으면 그 값."""
    if hasattr(ctypes, "windll"):
        status = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise RunError("메모리 크기 조회 실패: GlobalMemoryStatusEx")
        return status.total / 2**30
    total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    limit = _cgroup_number("memory.max")
    if limit and limit[0] != "max":
        total = min(total, int(limit[0]))
    return total / 2**30


# --- 프로세스 ---


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("usage", ctypes.c_uint32),
        ("pid", ctypes.c_uint32),
        ("heap", ctypes.c_size_t),
        ("module", ctypes.c_uint32),
        ("threads", ctypes.c_uint32),
        ("parent", ctypes.c_uint32),
        ("priority", ctypes.c_long),
        ("flags", ctypes.c_uint32),
        ("name", ctypes.c_wchar * 260),
    ]


def process_table() -> dict[int, tuple[int, int, str]]:
    """pid 별 (부모 pid, 프로세스 그룹, 이름). Windows 의 그룹은 0."""
    table: dict[int, tuple[int, int, str]] = {}
    if hasattr(ctypes, "windll"):
        kernel = ctypes.windll.kernel32
        kernel.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        snapshot = ctypes.c_void_p(kernel.CreateToolhelp32Snapshot(2, 0))
        entry = _ProcessEntry(size=ctypes.sizeof(_ProcessEntry))
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            table[entry.pid] = (entry.parent, 0, entry.name)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        kernel.CloseHandle(snapshot)
        return table
    for folder in Path("/proc").glob("[0-9]*"):
        try:
            text = (folder / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        head, _, tail = text.rpartition(")")
        fields = tail.split()
        table[int(folder.name)] = (int(fields[1]), int(fields[2]), head.partition("(")[2])
    return table


def tree_members(table: dict[int, tuple[int, int, str]], roots: set[int]) -> set[int]:
    """roots 와 그 자손(같은 프로세스 그룹 포함). 공유 프로세스와 그 자손 제외."""
    found = set(roots)
    while True:
        added = {
            pid
            for pid, (parent, group, name) in table.items()
            if pid not in found
            and (parent in found or group in roots)
            and name.lower() not in SHARED_PROCESSES
        }
        if not added:
            return found
        found |= added


def kill_trees(processes: Sequence[subprocess.Popen]) -> None:
    """직접 띄운 프로세스 트리만 종료."""
    if not processes:
        return
    force = getattr(signal, "SIGKILL", signal.SIGTERM)
    roots = {process.pid for process in processes}
    exited = {process.pid for process in processes if process.poll() is not None}
    for pid in tree_members(process_table(), roots) - exited:
        try:
            os.kill(pid, force)
        except OSError:
            continue
    for process in processes:
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            print(
                f"::warning title=ue_run_tests::프로세스 종료 실패: pid {process.pid}",
                file=sys.stderr,
            )


def command_line(args: Sequence[str]) -> str | list[str]:
    """Popen 명령. Windows 의 UE 는 공백 있는 값을 `-이름="값"` 형태로만 온전히 읽음."""
    if not hasattr(subprocess, "STARTUPINFO"):
        return list(args)
    parts = []
    for arg in args:
        if '"' in arg:
            raise RunError(f"인자 조립 실패: 큰따옴표 포함 ({arg})")
        if " " not in arg:
            parts.append(arg)
        elif arg.startswith("-") and "=" in arg:
            name, _, value = arg.partition("=")
            parts.append(f'{name}="{value}"')
        else:
            parts.append(f'"{arg}"')
    return " ".join(parts)


def editor_args(settings: Settings, name: str, session: str, port: int) -> list[str]:
    """프로세스 하나의 에디터 인자. name 이 controller 면 테스트 실행과 리포트 인자 포함."""
    side = "Listen" if name == CONTROLLER else "Connect"
    args = [
        *settings.editor,
        str(settings.project),
        *COMMON_ARGS,
        f"-SessionId={session}",
        f"-TcpMessaging{side}=127.0.0.1:{port}",
        f"-InstanceName={name}",
        f"-UserDir={settings.work / name}",
        f"-abslog={log_path(settings, name)}",
    ]
    if name == CONTROLLER:
        args += [
            f"-ExecCmds=Automation RunTests {settings.test_filter}; Quit",
            "-TestExit=Automation Test Queue Empty",
            f"-ReportExportPath={settings.results}",
        ]
        if settings.workers > 1:
            # 다른 워커의 로그를 되풀이 출력해, 컨트롤러에서 도는 테스트가 자기 오류로 셈
            args.append("-LogCmds=LogAutomationController off")
    return args


def log_path(settings: Settings, name: str) -> Path:
    """프로세스별 로그 경로. 결과 폴더 아래라 리포트와 함께 업로드."""
    return settings.results / "logs" / f"{name}.log"


def free_port() -> int:
    """비어 있는 TCP 포트. 임시 포트와 겹치지 않는 범위에서 선택."""
    for port in random.sample(range(20000, 40000), 50):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RunError("TCP 포트 확보 실패: 20000~39999 에서 50회 시도")


# --- 실행 ---


class Cluster:
    """워커와 컨트롤러의 시작·감시·정리."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.session = uuid.uuid4().hex.upper()
        self.port = free_port()
        self.processes: dict[str, subprocess.Popen] = {}
        self.retired: list[subprocess.Popen] = []
        self.restarts = 0
        self.startup_seconds = 0.0
        self.run_seconds = 0.0
        self.started = time.monotonic()

    def launch(self, name: str) -> None:
        log_path(self.settings, name).unlink(missing_ok=True)
        command = command_line(editor_args(self.settings, name, self.session, self.port))
        try:
            self.processes[name] = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=True,  # POSIX 전용: 트리 정리용 프로세스 그룹
            )
        except OSError as exc:
            raise RunError(f"{name} 시작 실패: {exc}") from exc
        print(f"{name} 시작 (pid {self.processes[name].pid})", flush=True)

    def _check_time(self) -> None:
        if time.monotonic() - self.started > self.settings.timeout:
            raise RunError(f"전체 시간 상한 초과: {self.settings.timeout:.0f}초")

    def _restart(self, name: str, code: int) -> None:
        if self.restarts >= self.settings.max_restarts:
            raise RunError(f"{name} 시작 중 종료(코드 {code}): 다시 띄우기 {self.restarts}회 소진")
        self.restarts += 1
        print(
            f"::warning title=ue_run_tests::{name} 시작 중 종료(코드 {code}), 다시 시작 {self.restarts}회째"
        )
        kill_trees([self.processes[name]])
        self.retired.append(self.processes[name])
        log = log_path(self.settings, name)
        if log.is_file():
            log.replace(log.with_name(f"{name}.restart{self.restarts}.log"))
        self.launch(name)

    def start_workers(self) -> None:
        """추가 워커를 띄우고 모두 엔진 초기화를 마칠 때까지 대기."""
        names = [f"worker{index}" for index in range(1, self.settings.workers)]
        for name in names:
            self.launch(name)
        ready: set[str] = set()
        while True:
            for name in names:
                code = self.processes[name].poll()
                if code is not None:
                    ready.discard(name)
                    self._restart(name, code)
                elif name not in ready:
                    log = log_path(self.settings, name)
                    if log.is_file() and READY_MARK in log.read_bytes():
                        ready.add(name)
                        print(f"{name} 준비 완료", flush=True)
            if len(ready) == len(names):
                break
            self._check_time()
            if time.monotonic() - self.started > self.settings.ready_timeout:
                waiting = ", ".join(name for name in names if name not in ready)
                raise RunError(
                    f"워커 준비 시간 초과({self.settings.ready_timeout:.0f}초): {waiting}"
                )
            sleep(self.settings.poll)
        self.startup_seconds = time.monotonic() - self.started

    def _log_bytes(self) -> int:
        """모든 프로세스 로그 크기의 합. 어느 워커든 진행 중이면 커짐."""
        logs = (log_path(self.settings, name) for name in self.processes)
        return sum(log.stat().st_size for log in logs if log.is_file())

    def run_controller(self) -> int:
        """컨트롤러를 띄워 끝날 때까지 감시하고 종료 코드 반환. 로그는 표준 출력으로 전달."""
        self.launch(CONTROLLER)
        launched = last_growth = time.monotonic()
        offset = written = 0
        log = log_path(self.settings, CONTROLLER)
        try:
            while True:
                code = self.processes[CONTROLLER].poll()
                offset = _echo(log, offset)
                size = self._log_bytes()
                if size != written:
                    written, last_growth = size, time.monotonic()
                dead = [
                    f"{name}(코드 {process.returncode})"
                    for name, process in self.processes.items()
                    if name != CONTROLLER and process.poll() is not None
                ]
                if dead:
                    raise RunError(f"실행 중 워커 종료: {', '.join(dead)}")
                if code is not None:
                    return code
                self._check_time()
                if time.monotonic() - last_growth > self.settings.stall_timeout:
                    raise RunError(
                        f"멈춤: 모든 로그가 {self.settings.stall_timeout:.0f}초 동안 그대로"
                    )
                sleep(self.settings.poll)
        finally:
            self.run_seconds = time.monotonic() - launched

    def pids(self) -> dict[int, str]:
        return {process.pid: name for name, process in self.processes.items()}

    def close(self) -> None:
        kill_trees([*self.processes.values(), *self.retired])


def _echo(log: Path, offset: int) -> int:
    """로그의 새 부분 출력 후 다음 위치 반환."""
    try:
        with log.open("rb") as file:
            file.seek(offset)
            data = file.read()
    except FileNotFoundError:
        return offset
    if data:
        sys.stdout.flush()
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    return offset + len(data)


# --- 판정 ---


def judge(index: Path, launched: int, controller_code: int, pids: dict[int, str]) -> dict[str, Any]:
    """리포트로 정한 상태와 워커 분배. 상태: ok·test_failure·run_failure."""
    result: dict[str, Any] = {"joined": 0, "tests": 0, "tests_per_worker": {}}
    problems: list[str] = []
    result["problems"] = problems
    try:
        if index.stat().st_size > MAX_REPORT_BYTES:
            raise ValueError(f"{MAX_REPORT_BYTES:,}바이트 초과")
        data = json.loads(index.read_text(encoding="utf-8-sig"))
        tests = data["tests"]
        devices = {
            device["instance"]: str(device.get("instanceName", "")) for device in data["devices"]
        }
        used = Counter(guid for test in tests for guid in test.get("deviceInstance") or [])
        states = Counter(test.get("state") for test in tests)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        problems.append(
            f"테스트 리포트 없음 또는 손상 (컨트롤러 종료 코드 {controller_code}): {exc}"
        )
        result["status"] = "run_failure"
        return result

    per_worker: dict[str, int] = {}
    for guid, instance_name in devices.items():
        # instanceName 은 `<호스트>-<pid>` 형식
        pid = instance_name.rpartition("-")[2]
        name = pids.get(int(pid)) if pid.isdigit() else None
        per_worker[name or instance_name or guid] = used.get(guid, 0)
    result.update(joined=len(devices), tests=len(tests), tests_per_worker=per_worker)

    if not tests:
        problems.append("실행된 테스트 0건")
    if len(devices) < launched:
        problems.append(f"잡힌 워커 부족: {launched}개 시작, {len(devices)}개 참여")
    # 테스트가 적으면 빠른 워커가 여러 개를 가져갈 수 있어 절반까지만 요구
    needed = min(launched, max(1, len(tests) // 2))
    working = sum(1 for count in used.values() if count)
    if working < needed:
        problems.append(f"테스트를 받은 워커 부족: {needed}개 이상 필요, {working}개")
    unfinished = states["NotRun"] + states["InProcess"]
    if unfinished:
        problems.append(f"끝나지 않은 테스트 {unfinished}건")
    failed = len(tests) - states["Success"] - unfinished
    if not problems and not failed and controller_code != 0:
        problems.append(f"테스트는 모두 성공, 컨트롤러 종료 코드 {controller_code}")

    result["failed"] = failed
    result["status"] = "run_failure" if problems else "test_failure" if failed else "ok"
    return result


def run(settings: Settings) -> dict[str, Any]:
    """워커 분산 실행 한 번. 결과 요약을 `<results>/run.json` 에도 기록."""
    (settings.results / "logs").mkdir(parents=True, exist_ok=True)
    index = settings.results / "index.json"
    # 이전 실행의 결과를 이번 것으로 읽지 않게 삭제
    for stale in (index, settings.results / "run.json"):
        stale.unlink(missing_ok=True)
    outcome: dict[str, Any] = {"status": "run_failure", "problems": ["중단"]}
    cluster = None
    try:
        cluster = Cluster(settings)
        cluster.start_workers()
        code = cluster.run_controller()
        outcome = judge(index, settings.workers, code, cluster.pids())
    except (RunError, OSError) as exc:
        outcome = {"status": "run_failure", "problems": [str(exc)]}
    finally:
        if cluster is not None:
            cluster.close()
            outcome.update(
                restarts=cluster.restarts,
                startup_seconds=round(cluster.startup_seconds, 1),
                run_seconds=round(cluster.run_seconds, 1),
            )
        summary = {"ok": outcome["status"] == "ok", "launched": settings.workers, **outcome}
        text = json.dumps(summary, ensure_ascii=False)
        (settings.results / "run.json").write_text(text + "\n", encoding="utf-8")
    return summary


# --- CLI ---


def default_editor(engine: Path) -> Path:
    """엔진 폴더(`.../Engine`)의 커맨드라인 에디터."""
    if hasattr(ctypes, "windll"):
        return engine / "Binaries" / "Win64" / "UnrealEditor-Cmd.exe"
    return engine / "Binaries" / "Linux" / "UnrealEditor-Cmd"


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"1 이상 필요 ({value})")
    return number


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="UE 자동화 테스트를 에디터 여러 개에 나눠 실행",
        epilog=(
            '예: python ue_run_tests.py --engine "C:\\Program Files\\Epic Games\\UE_5.9\\Engine" '
            "--project D:/Game/Game.uproject --filter Game. --results D:/out "
            "(종료 코드: 0 성공, 1 테스트 실패, 2 사용법 오류, 3 실행 실패)"
        ),
    )
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--engine", type=Path, help="엔진의 Engine 폴더")
    where.add_argument("--editor", type=Path, help="UnrealEditor-Cmd 실행 파일")
    parser.add_argument("--project", type=Path, required=True, help=".uproject 경로")
    parser.add_argument("--filter", required=True, help="Automation RunTests 필터")
    parser.add_argument("--results", type=Path, required=True, help="리포트·로그 폴더")
    parser.add_argument(
        "--work", type=Path, help="워커별 UserDir 폴더 (기본: 임시 폴더, 끝나면 삭제)"
    )
    parser.add_argument(
        "--workers", type=_positive, help="컨트롤러 포함 프로세스 수 (기본: 코어·메모리로 계산)"
    )
    parser.add_argument(
        "--ready-timeout", type=float, default=Settings.ready_timeout, help="워커 준비 상한(초)"
    )
    parser.add_argument("--timeout", type=float, default=Settings.timeout, help="전체 상한(초)")
    parser.add_argument(
        "--stall-timeout",
        type=float,
        default=Settings.stall_timeout,
        help="모든 로그가 그대로면 멈춤으로 보는 시간(초)",
    )
    return parser


def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def _utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    editor = (args.editor or default_editor(args.engine)).resolve()
    if not editor.is_file():
        parser.error(f"에디터 실행 파일 없음: {editor}")
    if not args.project.is_file():
        parser.error(f"프로젝트 파일 없음: {args.project}")

    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)

    work = args.work or Path(tempfile.mkdtemp(prefix="ue-run-tests-"))
    try:
        workers = args.workers
        if workers is None:
            cores, memory = machine_cores(), machine_memory_gib()
            workers = worker_count(cores, memory)
            print(f"워커 {workers}개 (코어 {cores}, 메모리 {memory:.1f} GiB)")
        summary = run(
            Settings(
                editor=[str(editor)],
                project=args.project.resolve(),
                test_filter=args.filter,
                results=args.results.resolve(),
                work=work.resolve(),
                workers=workers,
                ready_timeout=args.ready_timeout,
                timeout=args.timeout,
                stall_timeout=args.stall_timeout,
            )
        )
    except KeyboardInterrupt:
        print(
            "::error title=ue_run_tests::중단 신호 수신, 띄운 프로세스 정리 완료", file=sys.stderr
        )
        return EXIT_RUN_FAILURE
    except (RunError, OSError) as exc:
        print(f"::error title=ue_run_tests::실행 실패: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILURE
    finally:
        if args.work is None:
            shutil.rmtree(work, ignore_errors=True)

    print(json.dumps(summary, ensure_ascii=False))
    for problem in summary["problems"]:
        print(f"::error title=ue_run_tests::{problem}", file=sys.stderr)
    codes = {"ok": EXIT_OK, "test_failure": EXIT_TEST_FAILURE}
    return codes.get(summary["status"], EXIT_RUN_FAILURE)


if __name__ == "__main__":
    _utf8_streams()
    raise SystemExit(main())
