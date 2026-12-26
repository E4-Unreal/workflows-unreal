"""화면 테스트 실행·판정·교체(ue_screens.py)와 [screens] 설정 테스트. 에디터는 가짜 프로세스."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import ue_config
import ue_screens

PYTHON = getattr(sys, "_base_executable", sys.executable)
SCREENS = {
    "map": "/Game/Maps/L_Main",
    "filter": "GameScreens.",
    "titles": "Game/Test/Screenshots/L_Main/titles.json",
}
RAW = {"uproject": "Game/Game.uproject", "ci": {"targets": ["Win64"]}, "screens": SCREENS}
LEGACY = {
    "map": "/Game/Maps/L_Main",
    "exec": "scalability 3,Game.Capture {out} ko",
    "baseline": "docs/ui/screens",
    "titles": "docs/ui/screens/titles.json",
}
BASELINE = "Game/Test/Screenshots/L_Main"
RHI = "Windows/D3D12_SM6"


def _png(path: Path, size: tuple[int, int] = (64, 36), shade: int = 90) -> None:
    width, height = size

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = zlib.compress((b"\0" + bytes([shade]) * width * 3) * height)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        ue_screens.PNG_SIGNATURE + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


def _link_folder(link: Path, target: Path) -> None:
    """폴더 링크. Windows 는 권한이 필요 없는 정션."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


# --- [screens] 설정 ---


def test_config_derives_engine_baseline_folder() -> None:
    assert ue_config.parse_config(RAW)["screens"] == {**SCREENS, "baseline": BASELINE}
    top = ue_config.parse_config({**RAW, "uproject": "Game.uproject"})["screens"]
    assert top["baseline"] == "Test/Screenshots/L_Main"


def test_config_legacy_form_still_loads(capsys: pytest.CaptureFixture[str]) -> None:
    """옛 형식이어도 배포·변경 분류는 동작. 화면 검사만 filter 가 없어 실패."""
    config = ue_config.parse_config({**RAW, "screens": {**LEGACY, "max_ratio": 0.0005}})
    assert config["screens"] == {
        "map": LEGACY["map"],
        "filter": "",
        "baseline": "docs/ui/screens",
        "titles": "docs/ui/screens/titles.json",
    }
    assert "::warning" in capsys.readouterr().err


def test_config_new_form_ignores_old_keys(capsys: pytest.CaptureFixture[str]) -> None:
    screens = {**SCREENS, "baseline": "docs/ui/screens", "max_ratio": 0.5}
    assert ue_config.parse_config({**RAW, "screens": screens})["screens"]["baseline"] == BASELINE
    assert "baseline, max_ratio" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("screens", "match"),
    [
        *(
            ({**SCREENS, "filter": value}, "screens.filter")
            for value in ("", "A; Quit", "A,B", 'A"', "A -log", "A=B")
        ),
        ({**SCREENS, "titles": "../titles.json"}, "screens.titles"),
        ({**SCREENS, "titles": "docs/titles.txt"}, "screens.titles"),
        ({**SCREENS, "map": "/Game/Main -log"}, "screens.map"),
        ({**SCREENS, "map": "Main"}, "screens.map"),
        ({**SCREENS, "extra": 1}, "허용되지 않은 키"),
        ({**LEGACY, "baseline": "../out"}, "screens.baseline"),
        ({"map": SCREENS["map"], "filter": "A."}, "필수 항목 누락 titles"),
        ({"map": SCREENS["map"], "baseline": "docs"}, "필수 항목 누락 exec, titles"),
    ],
)
def test_config_rejects_invalid_screens(screens: dict[str, Any], match: str) -> None:
    with pytest.raises(ue_config.ConfigError, match=match):
        ue_config.parse_config({**RAW, "screens": screens})


def test_config_screens_needs_win64() -> None:
    with pytest.raises(ue_config.ConfigError, match="Win64"):
        ue_config.parse_config({"uproject": "A.uproject", "screens": SCREENS})


# --- 판정 ---


class Case:
    """저장소(기준 화면)와 run 결과(out)를 만드는 도우미."""

    def __init__(self, root: Path) -> None:
        self.repo = root / "repo"
        self.out = root / "out"
        self.result = root / "result"
        self.summary = root / "summary.md"
        self.tests: list[dict[str, Any]] = []
        config = self.repo / ".github/config/ue.toml"
        config.parent.mkdir(parents=True)
        lines = ['uproject = "Game/Game.uproject"', "[ci]", 'targets = ["Win64"]', "[screens]"]
        lines += [f"{key} = {json.dumps(value)}" for key, value in SCREENS.items()]
        config.write_text("\n".join(lines), encoding="utf-8")
        (self.repo / "Game").mkdir()
        (self.repo / "Game/Game.uproject").write_text("{}", encoding="utf-8")
        (self.repo / BASELINE).mkdir(parents=True)
        (self.repo / SCREENS["titles"]).write_text('{"01_main": "첫 | 화면"}', encoding="utf-8")

    def approved(self, name: str, size: tuple[int, int] = (64, 36)) -> Path:
        folder = self.repo / BASELINE / name / RHI
        _png(folder / "Approved.png", size)
        (folder / "Approved.json").write_text("{}", encoding="utf-8")
        return folder

    def ran(
        self,
        name: str,
        *,
        state: str = "Success",
        size: tuple[int, int] = (64, 36),
        messages: tuple[tuple[str, str], ...] = (),
        compared: bool = True,
    ) -> None:
        """리포트의 테스트 하나. compared 면 비교 결과 파일도 만듦."""
        artifacts = []
        if compared:
            # 엔진은 기준이 없는 장면에도 지난 실행의 Approved.png 를 내보낼 수 있음
            stale = not (self.repo / BASELINE / name).exists()
            folder = f"artifacts/x/L_Main/{name}/{RHI}"
            _png(self.out / "report" / folder / "Incoming.png", size, shade=10)
            (self.out / "report" / folder / "Incoming.json").write_text('{"w":1}', encoding="utf-8")
            files = {"unapproved": f"{folder}/Incoming.png"}
            if state != "Success" or stale:
                for key, filename in (("approved", "Approved.png"), ("difference", "Delta.png")):
                    _png(self.out / "report" / folder / filename, size)
                    files[key] = f"{folder}/{filename}"
            artifacts.append({"type": "Comparison", "files": files})
        entries = [{"event": {"type": kind, "message": text}} for kind, text in messages]
        self.tests.append(
            {
                "fullTestPath": f"GameScreens.{name}",
                "state": state,
                "entries": entries,
                "artifacts": artifacts,
            }
        )

    def check(self, *, report: bool = True) -> tuple[int, dict[str, Any]]:
        (self.out / "report").mkdir(parents=True, exist_ok=True)
        if report:
            (self.out / "report/index.json").write_text(
                json.dumps({"tests": self.tests}), encoding="utf-8-sig"
            )
        run = {"ok": True, "attempts": 2, "retries": ["CPU 렌더러 장치 제거"], "seconds": 9}
        (self.out / "run.json").write_text(json.dumps(run), encoding="utf-8")
        (self.out / "ue.log").write_text("엔진 로그", encoding="utf-8")
        args = ["check", "--repo", str(self.repo), "--out", str(self.out)]
        code = ue_screens.main([*args, "--result", str(self.result), "--summary", str(self.summary)])
        saved = self.result / "result.json"
        return code, json.loads(saved.read_text(encoding="utf-8"))


@pytest.fixture
def case(tmp_path: Path) -> Case:
    return Case(tmp_path)


def test_check_passes_when_every_baseline_scene_matches(case: Case) -> None:
    for name in ("01_main", "02_menu"):
        case.approved(name)
        case.ran(name)
    code, verdict = case.check()
    assert (code, verdict["ok"], verdict["failed"]) == (0, True, [])
    assert not (case.result / "failed").exists() and not (case.result / "baseline").exists()
    assert (case.result / "ue.log").is_file()
    text = case.summary.read_text(encoding="utf-8")
    assert "시도 2회" in text and "CPU 렌더러 장치 제거" in text


@pytest.mark.parametrize(
    ("approved", "ran", "reason"),
    [
        pytest.param((64, 36), {"size": (32, 18)}, "화면 크기 32x18, 기준 64x36", id="size"),
        pytest.param((64, 36), {"state": "Fail"}, "테스트 상태 Fail", id="different"),
        pytest.param(
            (64, 36),
            {"state": "Fail", "messages": (("Error", "화면이 다름"),)},
            "화면이 다름",
            id="engine-message",
        ),
        pytest.param(
            (64, 36),
            {"messages": (("Warning", "New Screenshot '01_main' was discovered!"),)},
            "기준에 없는 새 화면",
            id="new-screenshot-warning",
        ),
        pytest.param((64, 36), {"compared": False}, "화면 비교 결과 없음", id="not-compared"),
        pytest.param((64, 36), {"state": "Skipped"}, "테스트 상태 Skipped", id="skipped"),
        pytest.param(None, {}, "기준 화면 없음", id="no-baseline"),
    ],
)
def test_check_blocks_silent_pass(
    case: Case, approved: tuple[int, int] | None, ran: dict[str, Any], reason: str
) -> None:
    case.approved("02_menu")
    case.ran("02_menu")
    if approved:
        case.approved("01_main", approved)
    case.ran("01_main", **ran)
    code, verdict = case.check()
    assert (code, verdict["failed"]) == (1, ["01_main"])
    problems = [p for s in verdict["scenes"] if s["name"] == "01_main" for p in s["problems"]]
    assert any(reason in problem for problem in problems), problems
    assert "`01_main`" in case.summary.read_text(encoding="utf-8")


def test_check_fails_when_a_baseline_scene_did_not_run(case: Case) -> None:
    case.approved("01_main")
    case.approved("02_menu")
    case.ran("01_main")
    code, verdict = case.check()
    assert (code, verdict["failed"]) == (1, ["02_menu"])


def test_check_fails_on_scene_folder_without_image(case: Case) -> None:
    case.approved("01_main").joinpath("Approved.png").unlink()
    case.ran("01_main")
    code, verdict = case.check()
    assert (code, verdict["failed"]) == (1, ["01_main"])


def test_check_exports_comparison_and_accept_updates_baseline(case: Case) -> None:
    case.approved("01_main")
    case.approved("02_menu")
    case.ran("01_main", state="Fail")
    case.ran("02_menu")
    case.ran("03_new")
    code, verdict = case.check()
    assert (code, verdict["failed"]) == (1, ["01_main", "03_new"])
    failed = case.result / "failed/01_main"
    assert sorted(p.name for p in failed.iterdir()) == ["after.png", "before.png", "diff.png"]
    received = case.result / "baseline"
    assert sorted(p.name for p in received.iterdir()) == ["01_main", "03_new"]
    assert [p.name for p in (case.result / "failed/03_new").iterdir()] == ["after.png"]
    assert sorted(p.name for p in (received / "03_new" / RHI).iterdir()) == [
        "Approved.json",
        "Approved.png",
    ]
    assert "첫 \\| 화면" in case.summary.read_text(encoding="utf-8")

    baseline = case.repo / BASELINE
    old = (baseline / "01_main" / RHI / "Approved.png").read_bytes()
    accept = ["accept", "--repo", str(case.repo), "--from", str(case.result)]
    assert ue_screens.main([*accept, "03_new", "--dry-run"]) == 0
    assert not (baseline / "03_new").exists()
    assert ue_screens.main([*accept, "03_new", "02_menu"]) == 1  # 받은 화면이 없는 장면
    assert not (baseline / "03_new").exists()
    assert ue_screens.main([*accept, "03_new"]) == 0
    assert (baseline / "03_new" / RHI / "Approved.png").read_bytes() == (
        received / "03_new" / RHI / "Approved.png"
    ).read_bytes()
    assert (baseline / "03_new" / RHI / "Approved.json").is_file()
    assert (baseline / "01_main" / RHI / "Approved.png").read_bytes() == old


@pytest.mark.parametrize(
    ("index", "match"),
    [
        pytest.param(None, "리포트 없음 또는 손상", id="no-report"),
        pytest.param("{", "리포트 없음 또는 손상", id="broken"),
        pytest.param('{"tests": []}', "실행된 화면 테스트 0건", id="zero-tests"),
        pytest.param('{"tests": [{"fullTestPath": "Other.a"}]}', "화면 테스트가 아닌", id="other"),
    ],
)
def test_check_fails_without_usable_report(case: Case, index: str | None, match: str) -> None:
    case.approved("01_main")
    if index is not None:
        (case.out / "report").mkdir(parents=True)
        (case.out / "report/index.json").write_text(index, encoding="utf-8")
    code, verdict = case.check(report=False)
    assert code == 1 and not verdict["ok"]
    assert any(match in problem for problem in verdict["problems"]), verdict["problems"]


def test_check_fails_without_any_baseline(case: Case) -> None:
    case.ran("01_main")
    code, verdict = case.check()
    assert code == 1
    assert any("기준 화면 없음" in problem for problem in verdict["problems"])


def test_check_rejects_paths_leaving_the_report(case: Case, tmp_path: Path) -> None:
    case.approved("01_main")
    case.ran("01_main", state="Fail")
    secret = tmp_path / "secret.png"
    _png(secret)
    case.tests[0]["artifacts"][0]["files"]["unapproved"] = "../../secret.png"
    code, verdict = case.check()
    assert code == 1
    assert not (case.result / "baseline").exists()
    assert any("읽기 실패" in p for p in verdict["scenes"][0]["problems"])


def test_check_rejects_linked_report(case: Case, tmp_path: Path) -> None:
    case.approved("01_main")
    case.ran("01_main")
    (case.out / "report").mkdir(exist_ok=True)
    (case.out / "report/index.json").write_text(json.dumps({"tests": case.tests}), encoding="utf-8")
    outside = tmp_path / "outside"
    shutil.move(case.out / "report", outside)
    _link_folder(case.out / "report", outside)
    args = ["check", "--repo", str(case.repo), "--out", str(case.out)]
    assert ue_screens.main([*args, "--result", str(case.result)]) == 1
    verdict = json.loads((case.result / "result.json").read_text(encoding="utf-8"))
    assert any("링크" in problem for problem in verdict["problems"])


def test_check_refuses_result_folder_over_inputs(case: Case) -> None:
    approved = case.approved("01_main")
    args = ["check", "--repo", str(case.repo), "--out", str(case.out)]
    for result in (case.out, case.repo / "Game", approved):
        assert ue_screens.main([*args, "--result", str(result)]) == 1
    assert (approved / "Approved.png").is_file()


def test_legacy_config_fails_run_and_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CFG", json.dumps(ue_config.parse_config({**RAW, "screens": LEGACY})))
    base = ["--config-env", "CFG", "--repo", str(tmp_path), "--out", str(tmp_path / "out")]
    assert ue_screens.main(["run", *base]) == 1
    assert ue_screens.main(["check", *base, "--result", str(tmp_path / "result")]) == 1
    assert "filter 필요" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


# --- 실행 ---


def test_engine_args(tmp_path: Path) -> None:
    screens = ue_config.parse_config(RAW)["screens"]
    out = tmp_path / "out"
    assert " ".join(ue_screens.engine_args("G.uproject", screens, out)) == (
        "G.uproject /Game/Maps/L_Main -game -warp -RenderOffscreen -unattended -nosplash -nosound"
        " -windowed -ResX=1920 -ResY=1080 -ForceRes -dpcvars=r.AntiAliasingMethod=2,r.Nanite=0"
        " -UseFixedTimeStep -FPS=30 -forcelogflush -Messaging"
        " -ini:Engine:[/Script/Engine.AutomationTestSettings]:DefaultInteractiveFramerate=0"
        f" -abslog={out / 'ue.log'} -ReportExportPath={out / 'report'}"
        " -ExecCmds=ShowFlag.Rendering 0,Automation RunTests GameScreens.; Quit"
    )


def test_run_dry_run_resolves_editor(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    case = Case(tmp_path)
    engine = tmp_path / "Engine"
    args = ["run", "--repo", str(case.repo), "--out", str(case.out), "--engine", str(engine)]
    assert ue_screens.main([*args, "--dry-run"]) == 1  # 에디터 없음
    editor = ue_screens.ue_run_tests.default_editor(engine)
    editor.parent.mkdir(parents=True)
    editor.write_bytes(b"")
    capsys.readouterr()
    assert ue_screens.main([*args, "--dry-run"]) == 0
    assert "Automation RunTests GameScreens." in json.loads(capsys.readouterr().out)["command"]
    assert not case.out.exists()


FAKE = """
import pathlib, sys, time
out, plan = pathlib.Path(sys.argv[1]), sys.argv[2].split(",")
count = out / "starts"
starts = int(count.read_text(encoding="utf-8")) if count.exists() else 0
count.write_text(str(starts + 1))
behavior = plan[min(starts, len(plan) - 1)]
log = {
    "removed": "with error DXGI_ERROR_DEVICE_REMOVED\\nFPlatformMisc::RequestExit(1)",
    "cut": "Finished distance field build",
    "ended": "FPlatformMisc::RequestExit(0)",
    "fatal": "Fatal error: Assertion failed",
    "report": "FPlatformMisc::RequestExit(0)",
    "report_removed": "DXGI_ERROR_DEVICE_REMOVED",
    "hang": "start",
}[behavior]
(out / "ue.log").write_text(log)
if behavior == "hang":
    time.sleep(60)
if behavior.startswith("report"):
    (out / "report").mkdir()
    (out / "report/index.json").write_text("{}")
"""


def _run(tmp_path: Path, plan: str, **changes: Any) -> tuple[dict[str, Any], Path]:
    out = tmp_path / "out"
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE, encoding="utf-8")
    values: dict[str, Any] = {"timeout": 60.0, "stall_timeout": 30.0, "poll": 0.05, **changes}
    command = [PYTHON, str(fake), str(out), plan]
    return ue_screens.run_game(ue_screens.RunSettings(command, out, **values)), out


@pytest.mark.parametrize(
    ("plan", "ok", "attempts"),
    [
        pytest.param("report", True, 1, id="first-try"),
        pytest.param("removed,report", True, 2, id="device-removed"),
        pytest.param("cut,report", True, 2, id="log-cut"),
        pytest.param("removed", False, 6, id="attempt-limit"),
        pytest.param("ended,report", False, 1, id="ended-without-report"),
        pytest.param("fatal,report", False, 1, id="assertion"),
        pytest.param("report_removed,report", True, 1, id="report-exists"),
    ],
)
def test_run_retries_only_when_it_died_without_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], plan: str, ok: bool, attempts: int
) -> None:
    summary, out = _run(tmp_path, plan)
    assert (summary["ok"], summary["attempts"]) == (ok, attempts)
    assert (out / "starts").read_text(encoding="utf-8") == str(attempts)
    assert len(summary["retries"]) == attempts - 1
    assert capsys.readouterr().err.count("::warning") == attempts - 1
    kept = sorted(path.name for path in out.glob("ue-attempt*.log"))
    assert kept == [f"ue-attempt{n}.log" for n in range(1, attempts)]
    assert json.loads((out / "run.json").read_text(encoding="utf-8")) == summary
    assert bool(summary["problem"]) is not ok


@pytest.mark.parametrize(
    ("changes", "problem"),
    [({"timeout": 1.0}, "상한"), ({"stall_timeout": 1.0}, "멈춤")],
)
def test_run_stops_a_hung_editor_without_retry(
    tmp_path: Path, changes: dict[str, float], problem: str
) -> None:
    summary, _ = _run(tmp_path, "hang,report", **changes)
    assert not summary["ok"] and summary["attempts"] == 1
    assert problem in summary["problem"]
    assert summary["seconds"] < 30


def test_run_drops_previous_report(tmp_path: Path) -> None:
    (tmp_path / "out/report").mkdir(parents=True)
    (tmp_path / "out/report/index.json").write_text("{}", encoding="utf-8")
    summary, out = _run(tmp_path, "ended")
    assert not summary["ok"]
    assert not (out / "report").exists()


# --- PowerShell ---


def _powershell(script: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, **env},
        timeout=120,
    )


windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows 컨테이너용 PowerShell 스크립트"
)


@windows_only
def test_runner_script_rejects_legacy_config_before_docker(tmp_path: Path) -> None:
    config = ue_config.parse_config({**RAW, "screens": LEGACY})
    done = _powershell(
        SCRIPTS_DIR / "ue_screens_run.ps1",
        {"CONFIG_JSON": json.dumps(config), "SCREENS_DIR": str(tmp_path / "screens")},
    )
    assert done.returncode == 2, done.stdout + done.stderr
    assert not (tmp_path / "screens").exists()


@windows_only
def test_container_script_runs_engine_python(tmp_path: Path) -> None:
    """엔진 자리에 이 PC 의 파이썬과 cmd.exe 를 두고 컨테이너 스크립트를 실제로 실행."""
    case = Case(tmp_path)
    engine = tmp_path / "Engine"
    (engine / "Binaries/Win64").mkdir(parents=True)
    (engine / "Binaries/ThirdParty/Python3").mkdir(parents=True)
    _link_folder(engine / "Binaries/ThirdParty/Python3/Win64", Path(PYTHON).parent)
    shutil.copy(os.environ["COMSPEC"], engine / "Binaries/Win64/UnrealEditor-Cmd.exe")
    source = (SCRIPTS_DIR / "ue_screens_container.ps1").read_text(encoding="utf-8-sig")
    source = source.replace("C:\\UnrealEngine\\Engine", str(engine))
    source = source.replace("C:\\workspace", str(case.repo))
    scripts = tmp_path / "scripts"
    shutil.copytree(SCRIPTS_DIR, scripts)
    (scripts / "ue_screens_container.ps1").write_text(source, encoding="utf-8-sig")
    # 이 PC 의 에디터가 띄운 캐시 서버를 기다리지 않게 함
    screens = (scripts / "ue_screens.py").read_text(encoding="utf-8")
    (scripts / "ue_screens.py").write_text(
        screens.replace("zen_wait=args.zen_wait", "zen_wait=0"), encoding="utf-8"
    )
    done = _powershell(
        scripts / "ue_screens_container.ps1",
        {
            "CONFIG_JSON": json.dumps(ue_config.parse_config(RAW)),
            "UE_SCREENS_OUT": str(case.out),
            "UE_SCREENS_TARGET": "",
        },
    )
    assert done.returncode == 1, done.stdout + done.stderr
    run = json.loads((case.out / "run.json").read_text(encoding="utf-8"))
    assert (run["ok"], run["attempts"]) == (False, 1)


def test_ci_workflow_judges_screens_even_after_a_failed_run() -> None:
    text = (SCRIPTS_DIR.parent / ".github/workflows/ue-ci.yml").read_text(encoding="utf-8")
    start = text.index("- name: 화면 테스트 (CPU 렌더링)")
    block = text[start : text.index("- name: 촬영 컨테이너·캐시 사본 정리")]
    judge = block[block.index("- name: 화면 테스트 판정") :]
    assert "!cancelled() && steps.screens.outcome != 'skipped'" in judge
    assert "ue_screens.py check" in judge
    assert "continue-on-error" not in block
    assert "exit 0" not in block  # 실행 실패를 성공으로 바꾸지 않음
