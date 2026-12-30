#!/usr/bin/env python3
"""호출 저장소 .github/config/ue.toml 파싱 및 스키마 검증 CLI."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

ALLOWED_TARGETS = ("Linux", "Win64")
ALLOWED_CONFIGS = ("Shipping", "Development")

TOP_KEYS = {
    "uproject",
    "test_filter",
    "lfs",
    "ci",
    "release",
    "engine",
    "cache",
    "runners",
    "screens",
    "changes",
    "python",
    "server",
    "dvc",
}
SECTION_KEYS: dict[str, set[str]] = {
    "ci": {"targets", "run_tests", "skip_markers"},
    "release": {
        "targets",
        "configuration",
        "keep_dev",
        "artifacts_bucket",
        "run_tests",
        "pre_build_linux",
        "pre_build_windows",
    },
    "engine": {"linux_variant", "windows_variant", "max_parallel_actions"},
    "cache": {"enabled", "ddc", "ubt", "windows_cache_root"},
    "runners": {"light", "linux", "windows"},
    # exec·baseline·max_* 는 더 쓰지 않는 키. 기존 ue.toml 호환용으로만 받음
    "screens": {"map", "filter", "titles", "exec", "baseline", "max_ratio", "max_tile_ratio", "max_strong_tile_ratio"},
    "changes": {"docs", "python_only", "unreal_inputs"},
    "python": {"tests"},
    "server": {"targets"},
    "dvc": {"enabled", "targets"},
}

SCREENS_MAP_RE = re.compile(r"/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)+")
# 콘솔 명령(Automation RunTests)에 넣는 값이라 구분 문자 제외
SCREENS_FILTER_RE = re.compile(r"[A-Za-z0-9_.+-]+")
SCREENS_LEGACY_KEYS = ("exec", "baseline", "max_ratio", "max_tile_ratio", "max_strong_tile_ratio")
SCREENS_NEEDS_FILTER = (
    "[screens] 에 filter 필요: exec·baseline 촬영 방식은 지원 종료, 화면 자동화 테스트를 추가하고 "
    'filter = "<테스트 이름 앞부분>" 지정'
)
REPO_PATH_PART_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?")


class ConfigError(ValueError):
    """ue.toml 스키마 또는 값 오류."""


def _utf8_streams() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _check_unknown_keys(mapping: dict[str, Any], allowed: set[str], scope: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ConfigError(f"{scope} 검증 실패: 허용되지 않은 키 {', '.join(unknown)}")


def _require_str(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{field} 검증 실패: 문자열 필요")
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise ConfigError(f"{field} 검증 실패: 빈 문자열 불가")
    return cleaned


def _require_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{field} 검증 실패: 불리언 필요")
    return value


def _require_pos_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{field} 검증 실패: 양의 정수 필요")
    return value


def _require_targets(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{field} 검증 실패: 비어 있지 않은 배열 필요")
    seen: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in ALLOWED_TARGETS:
            raise ConfigError(
                f"{field} 검증 실패: 허용되지 않은 타겟 {item!r} (허용: {', '.join(ALLOWED_TARGETS)})"
            )
        if item not in seen:
            seen.append(item)
    return seen


def _ubt_targets(value: Any) -> list[str]:
    """UBT 캐시를 켤 타겟. 불리언은 모든 타겟에 같은 값."""
    if isinstance(value, bool):
        return list(ALLOWED_TARGETS) if value else []
    return _require_targets(value, "cache.ubt")


def _require_str_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list):
        raise ConfigError(f"{field} 검증 실패: 문자열 배열 필요")
    return [_require_str(item, field) for item in value]


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    val = raw.get(name, {})
    if not isinstance(val, dict):
        raise ConfigError(f"[{name}] 검증 실패: 테이블 형식 필요")
    _check_unknown_keys(val, SECTION_KEYS[name], f"[{name}]")
    return val


def _require_entries(raw: dict[str, Any], name: str, key: str) -> list[str]:
    """선택 절의 필수 문자열 배열. 비어 있으면 오류."""
    value = _section(raw, name).get(key)
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{name}.{key} 검증 실패: 비어 있지 않은 문자열 배열 필요")
    return _require_str_list(value, f"{name}.{key}")


def _require_repo_path(value: Any, field: str) -> str:
    """저장소 안 정규화된 상대 경로만 허용 (`..`·절대 경로·드라이브 문자·역슬래시 거부)."""
    path = _require_str(value, field)
    if not all(REPO_PATH_PART_RE.fullmatch(part) for part in path.split("/")):
        raise ConfigError(
            f"{field} 검증 실패: 저장소 기준 상대 경로 필요, 영문·숫자·_.- 와 / 만 허용 ({path!r})"
        )
    return path


def _screens(raw: dict[str, Any], ci_targets: list[str], uproject: str) -> dict[str, Any]:
    """기준 화면 검사 설정.

    filter 가 없는 옛 형식(exec·baseline)은 배포·변경 분류가 계속 동작하도록 받고,
    화면 검사에서만 실패.
    """
    screens = _section(raw, "screens")
    legacy = "filter" not in screens
    required = {"map", "titles"} | ({"exec", "baseline"} if legacy else set())
    missing = sorted(required - set(screens))
    if missing:
        raise ConfigError(f"[screens] 검증 실패: 필수 항목 누락 {', '.join(missing)}")
    if "Win64" not in ci_targets:
        raise ConfigError('[screens] 검증 실패: ci.targets 에 "Win64" 필요 (Win64 검사에서만 촬영)')

    map_name = _require_str(screens["map"], "screens.map")
    if not SCREENS_MAP_RE.fullmatch(map_name):
        raise ConfigError(f"screens.map 검증 실패: /Game/... 형식 필요 ({map_name!r})")
    titles = _require_repo_path(screens["titles"], "screens.titles")
    if not titles.endswith(".json"):
        raise ConfigError(f"screens.titles 검증 실패: .json 확장자 필요 ({titles})")

    if legacy:
        print(f"::warning title=ue_config::{SCREENS_NEEDS_FILTER}", file=sys.stderr)
        test_filter = ""
        baseline = _require_repo_path(screens["baseline"], "screens.baseline")
    else:
        ignored = [key for key in SCREENS_LEGACY_KEYS if key in screens]
        if ignored:
            print(
                f"::warning title=ue_config::[screens] 의 {', '.join(ignored)} 는 더 쓰지 않음 "
                "(기준 위치는 엔진이 정하고 허용 오차는 화면 테스트에서 지정)",
                file=sys.stderr,
            )
        test_filter = _require_str(screens["filter"], "screens.filter")
        if not SCREENS_FILTER_RE.fullmatch(test_filter):
            raise ConfigError(
                f"screens.filter 검증 실패: 영문·숫자·_.+- 만 허용 ({test_filter!r})"
            )
        # 엔진 스크린샷 비교의 기준 위치: <프로젝트>/Test/Screenshots/<맵 이름>
        project_dir = uproject.rpartition("/")[0]
        parts = [project_dir, "Test/Screenshots", map_name.rpartition("/")[2]]
        baseline = "/".join(part for part in parts if part)
    return {
        "map": map_name,
        "filter": test_filter,
        "baseline": baseline,
        "titles": titles,
    }


def _dvc_targets(raw: dict[str, Any]) -> list[str]:
    """[dvc] 를 켰을 때 내려받을 경로. 꺼져 있으면 빈 목록."""
    dvc = _section(raw, "dvc")
    enabled = _require_bool(dvc.get("enabled", False), "dvc.enabled")
    targets = [
        _require_repo_path(item, "dvc.targets")
        for item in _require_str_list(dvc.get("targets", []), "dvc.targets")
    ]
    if not enabled:
        return []
    if not targets:
        raise ConfigError("dvc.targets 검증 실패: enabled = true 면 비어 있지 않은 배열 필요")
    return targets


def parse_config(raw: dict[str, Any], repo_root: Path | None = None) -> dict[str, Any]:
    """원시 TOML 딕셔너리 검증 및 기본값 채움."""
    _check_unknown_keys(raw, TOP_KEYS, "ue.toml 최상위")

    if "uproject" not in raw:
        raise ConfigError("uproject 검증 실패: 필수 항목 누락")
    uproject = _require_str(raw["uproject"], "uproject").replace("\\", "/")
    if not uproject.endswith(".uproject"):
        raise ConfigError(f"uproject 검증 실패: .uproject 확장자 필요 ({uproject})")
    if repo_root is not None:
        uproj_file = repo_root / uproject
        if not uproj_file.is_file():
            raise ConfigError(f"uproject 조회 실패: 파일 없음 ({uproject})")

    project_name = Path(uproject).stem
    test_filter = _require_str(raw.get("test_filter", f"{project_name}."), "test_filter")
    lfs = _require_bool(raw.get("lfs", True), "lfs")

    ci = _section(raw, "ci")
    release = _section(raw, "release")
    engine = _section(raw, "engine")
    cache = _section(raw, "cache")
    runners = _section(raw, "runners")

    ci_targets = _require_targets(ci.get("targets", ["Linux"]), "ci.targets")
    ci_run_tests = _require_bool(ci.get("run_tests", True), "ci.run_tests")
    # 건너뜀으로 셀 Info 문구의 앞부분. CI·릴리스 리포트가 함께 사용
    skip_markers = _require_str_list(ci.get("skip_markers", []), "ci.skip_markers")
    rel_targets = _require_targets(release.get("targets", ["Win64", "Linux"]), "release.targets")
    release_run_tests = _require_bool(release.get("run_tests", True), "release.run_tests")
    pre_build_linux = (
        _require_str(release["pre_build_linux"], "release.pre_build_linux")
        if "pre_build_linux" in release
        else ""
    )
    pre_build_windows = (
        _require_str(release["pre_build_windows"], "release.pre_build_windows")
        if "pre_build_windows" in release
        else ""
    )
    configuration = _require_str(release.get("configuration", "Shipping"), "release.configuration")
    if configuration not in ALLOWED_CONFIGS:
        raise ConfigError(
            f"release.configuration 검증 실패: {configuration!r} (허용: {', '.join(ALLOWED_CONFIGS)})"
        )
    keep_dev = _require_pos_int(release.get("keep_dev", 5), "release.keep_dev")
    artifacts_bucket = _require_str(
        release.get("artifacts_bucket", "unreal"), "release.artifacts_bucket"
    )

    linux_variant = _require_str(engine.get("linux_variant", "dev-slim"), "engine.linux_variant")
    windows_variant = _require_str(
        engine.get("windows_variant", "dev-minimal"), "engine.windows_variant"
    )
    # 더 쓰지 않는 키. 기존 ue.toml 호환용으로 형식만 검증
    _require_pos_int(engine.get("max_parallel_actions", 4), "engine.max_parallel_actions")

    cache_enabled = _require_bool(cache.get("enabled", True), "cache.enabled")
    cache_ddc = _require_bool(cache.get("ddc", True), "cache.ddc")
    ubt_targets = _ubt_targets(cache.get("ubt", True))
    cache_ubt_linux = cache_enabled and "Linux" in ubt_targets
    cache_ubt_win64 = cache_enabled and "Win64" in ubt_targets
    windows_cache_root = _require_str(
        cache.get("windows_cache_root", r"D:\ue-cache"), "cache.windows_cache_root"
    )

    runner_light = _require_str(runners.get("light", "arc-linux-low"), "runners.light")
    runner_linux = _require_str(runners.get("linux", "arc-linux-xlarge"), "runners.linux")
    runner_windows = _require_str(runners.get("windows", "vm-windows-xlarge"), "runners.windows")

    config = {
        "uproject": uproject,
        "project_name": project_name,
        "test_filter": test_filter,
        "lfs": lfs,
        "ci_targets": ci_targets,
        "ci_run_tests": ci_run_tests,
        "skip_markers": skip_markers,
        "release_targets": rel_targets,
        "release_run_tests": release_run_tests,
        "release_pre_build_linux": pre_build_linux,
        "release_pre_build_windows": pre_build_windows,
        "configuration": configuration,
        "keep_dev": keep_dev,
        "artifacts_bucket": artifacts_bucket,
        "linux_variant": linux_variant,
        "windows_variant": windows_variant,
        "cache_enabled": cache_enabled,
        "cache_ddc": cache_ddc and cache_enabled,
        "cache_ubt_linux": cache_ubt_linux,
        "cache_ubt_win64": cache_ubt_win64,
        # v1 이동 순간 옛 워크플로 YAML 이 새 파서를 받을 때용
        "cache_ubt": cache_ubt_linux and cache_ubt_win64,
        "windows_cache_root": windows_cache_root,
        "runner_light": runner_light,
        "runner_linux": runner_linux,
        "runner_windows": runner_windows,
    }
    if "screens" in raw:  # 절이 없는 저장소의 출력은 그대로 유지
        config["screens"] = _screens(raw, ci_targets, uproject)
    if "changes" in raw:
        config["changes_docs"] = _require_entries(raw, "changes", "docs")
        for key in ("python_only", "unreal_inputs"):
            if key in raw["changes"]:
                config[f"changes_{key}"] = _require_entries(raw, "changes", key)
    if "python" in raw:
        config["python_tests"] = _require_entries(raw, "python", "tests")
    if "server" in raw:
        server = _section(raw, "server")
        server_targets = _require_targets(server.get("targets", ["Linux"]), "server.targets")
        config["server"] = {"targets": server_targets}
    if "dvc" in raw:
        dvc_targets = _dvc_targets(raw)
        if dvc_targets:  # 꺼진 저장소의 출력은 그대로 유지
            config["dvc_targets"] = dvc_targets
    return config


def load_config(
    repo_root: Path,
    config_rel: str = ".github/config/ue.toml",
    *,
    check_uproject: bool = True,
) -> dict[str, Any]:
    """저장소 내 ue.toml 파일 로드 및 검증."""
    cfg_path = repo_root / config_rel
    if not cfg_path.is_file():
        raise ConfigError(f"설정 파일 조회 실패: {config_rel} 없음")
    try:
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"설정 파일 파싱 실패: {exc}") from exc
    return parse_config(raw, repo_root=repo_root if check_uproject else None)


def build_parser() -> argparse.ArgumentParser:
    """CLI 인자 파서 생성."""
    parser = argparse.ArgumentParser(
        description="호출 저장소 .github/config/ue.toml 검증 및 JSON 출력 CLI",
        epilog="예: python3 scripts/ue_config.py --repo . --github-output $GITHUB_OUTPUT (종료 코드: 0 성공, 1 검증 실패, 2 사용법 오류)",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="대상 저장소 루트 경로")
    parser.add_argument(
        "--config",
        default=".github/config/ue.toml",
        help="저장소 기준 설정 파일 상대 경로",
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        default=None,
        help="GITHUB_OUTPUT 파일 경로 (지정 시 config=<json> 기록)",
    )
    parser.add_argument(
        "--no-check-uproject",
        action="store_true",
        help=".uproject 파일 존재 여부 검사를 건너뜀 (sparse-checkout 등)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점."""
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.repo, args.config, check_uproject=not args.no_check_uproject)
    except ConfigError as exc:
        print(f"::error title=ue_config::{exc}", file=sys.stderr)
        return 1

    payload = json.dumps(cfg, ensure_ascii=False, separators=(",", ":"))
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"config={payload}\n")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
