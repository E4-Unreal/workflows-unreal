# E4-Unreal/workflows-unreal

UE 5.x 컨테이너 기반 공용 재사용 CI/CD 워크플로 저장소입니다. 호출 저장소는 짧은 호출 파일(`pr.yml`, `release.yml`, `prune.yml`)과 `.github/config/ue.toml` 설정 파일만 둡니다.

구조와 실행 흐름은 [docs/diagrams](docs/diagrams/README.md)에 있습니다.

## 구성

| 경로 | 역할 |
|---|---|
| `.github/workflows/ue-ci.yml` | PR 병합 검사(`prepare` → `plan` → `test-linux` / 선택 `test-win64`) 및 squash 병합 |
| `.github/workflows/ue-release.yml` | `main` 개발판(최신 N개 보관)·버전 자동 주입·정식판 캐시 기반 재빌드·태그 push 전체 빌드·MinIO 업로드 |
| `.github/workflows/ue-prune-dev.yml` | 오래된 개발판 Release·태그·S3 객체 수동 정리 (`ue.toml` 연동) |
| `.github/workflows/build-ue-windows-image.yml` | UE Windows 컨테이너 이미지 빌드 |
| `.github/workflows/sync-ue-image.yml` | UE Linux 컨테이너 이미지 미러링 |
| `scripts/ue_config.py` | `.github/config/ue.toml` 파싱 및 스키마 검증 (`--no-check-uproject` 지원) |
| `scripts/ue_init_repo.py` | 새 언리얼 프로젝트 초기 도입 파일(`ue.toml`, 호출 워크플로, `actionlint.yaml`, PR 양식) 생성 및 변수/시크릿 진단 |
| `scripts/ue_inject_version.py` | 패키징 전 `Config/DefaultGame.ini` `ProjectVersion` 안전 주입 |
| `scripts/ue_release_plan.py` | 시작 조건 및 판 정보 기반 실행 모드·이전 판 태그 결정 |
| `scripts/ue_release_notes.py` | 이전 판 이후 병합된 PR 의 릴리즈 노트·화면 비교를 모아 Release 본문 생성 |
| `scripts/ue_test_report.py` | UE `TestResults/index.json` 판정, JUnit XML 변환, Step Summary 마크다운 요약 (`[ci] skip_markers` 가 있으면 건너뜀 수 집계) |
| `scripts/ue_test_proof.py` | PR 테스트 통과 기록 저장(`record`)·배포 전 조회(`check`) |
| `scripts/ue_artifacts.py` | S3(MinIO) 멀티파트 업로드·개발판 정리 |
| `scripts/ue_create_tag.sh` | 정식 Release 직전 주석 태그 `vX.Y.Z` 생성 |

## `.github/config/ue.toml` 예시

```toml
uproject = "MyGame/MyGame.uproject"
test_filter = "MyGame."
lfs = true

[ci]
targets = ["Linux"]
run_tests = true
skip_markers = ["건너뜀(GPU 없음)"]  # 선택. 이 문구로 시작하는 Info 를 남긴 성공 테스트를 건너뜀으로 집계

[release]
targets = ["Win64", "Linux"]
configuration = "Shipping"
keep_dev = 5
artifacts_bucket = "unreal"
run_tests = true

[engine]
linux_variant = "dev-slim"
windows_variant = "dev-minimal"

[cache]
enabled = true
ddc = true
ubt = true  # true·false 또는 켤 타겟 배열(예: ["Linux"])
windows_cache_root = "D:\\ue-cache"

[runners]
light = "arc-linux-low"
linux = "arc-linux-xlarge"
windows = "vm-windows-xlarge"
```

## 새 프로젝트 도입

```bash
python3 scripts/ue_init_repo.py \
  --repo ../MyGame \
  --uproject MyGame/MyGame.uproject \
  --gh-repo E4-Unreal/MyGame \
  --dry-run
```

생성되는 `release.yml`의 `on.push.tags`에는 개발판 태그(`v0.X.Y.devN-g<sha7>`) 재실행을 막는 `'!v*.dev*'` 제외 패턴이 반드시 포함되어야 합니다.

## 캐시 및 아티팩트 정책

- **대용량 아티팩트**: 패키징 결과물(`.zip`·`.tar.gz`)은 사설 S3(MinIO) 저장소에 멀티파트로 업로드하고, GitHub Release 본문에 다운로드 링크와 `SHA256SUMS` 파일을 첨부합니다. 압축 해제 시 최상위 폴더명은 파일명(확장자 제외)과 동일한 `<ProjectName>-<Target>-<Configuration>-<Tag>`(예: `DigitalTwin-Win64-Shipping-v0.1.0.dev343-g4368213`)로 정규화됩니다.
- **Release 제목**: 정식판·개발판 모두 태그 그대로(`vX.Y.Z`, `vX.Y.Z.devN-g<sha>`) 사용하며, 개발판은 GitHub Release의 `Pre-release` 플래그로 구분합니다.
- **Release 본문**: 이전 판 태그부터 이번 커밋까지의 squash 커밋 제목 끝 `(#번호)`로 PR 을 찾아 `변경 내용` → `화면 비교` → `포함된 PR` → 이전 판 비교 링크 → `다운로드` 순서로 적습니다. 정식판은 이전 정식판부터 모읍니다.
  - PR 본문의 `## 릴리즈 노트` 절에 `- 추가: …`, `- 개선: …`, `- 수정: …`, `- 제거: …` 형식으로 적은 줄을 분류별로 옮깁니다. 절이 없으면 PR 제목으로 대신합니다(`feat`→추가, `fix`→수정, `perf`·`refactor`→개선, 그 밖은 PR 목록에만). PR 이 30개를 넘으면 제목만 적습니다.
  - PR 본문의 `## 화면 비교` 절은 최근 PR 부터 최대 10쌍을 옮기고, 같은 저장소 `docs/ui/changes/` 이미지 주소의 ref 를 병합 커밋 sha 로 바꿉니다.
  - 호출 저장소 `release.yml` 의 `jobs.release.permissions` 에 `contents: write` 와 `pull-requests: read` 가 필요합니다. 비공개 저장소에서 `pull-requests: read` 가 없으면 PR 제목만 나오며, 조회에 실패해도 다운로드 절은 발행됩니다.
- **정식판 재빌드 및 버전 주입**: 모든 개발판(`v0.X.Y.devN-g<sha7>`)·정식판(`vX.Y.Z`) 빌드 전 `scripts/ue_inject_version.py`로 `Config/DefaultGame.ini`의 `ProjectVersion`을 갱신합니다. 정식판은 UBT·DDC 캐시 기반 재빌드로 `pak` 안에 정식 버전이 정확히 포함됩니다.
- **개발판 보관**: `keep_dev`(기본 5개) 초과 개발판은 `(major, minor, patch, devN)` 숫자 순서로 정렬해 오래된 것부터 Release·태그·S3 객체를 정리합니다. `vX.Y.Z` 정식판은 보호됩니다.
- **DDC / UBT 캐시**: Linux는 `UE_SharedDataCachePath`/`UE_LocalDataCachePath`(밑줄), Windows는 `UE-SharedDataCachePath`/`UE-LocalDataCachePath`(하이픈)를 사용합니다. PR은 `base + head` 병합 트리에서 공유 DDC 읽기 전용·로컬 쓰기 DDC·UBT 캐시(`linux-${configuration}` / `win64-${configuration}`) 읽기 복사로 실행하며 UBT 캐시를 갱신하지 않습니다. `main` 성공 시에만 `.new` → `.prev` 백업 교체(중단 복구 포함)로 UBT 캐시를 갱신합니다.
- **UBT 캐시 OS 별 설정**: `[cache] ubt` 는 `true`(모두)·`false`(모두 끔) 외에 타겟 배열을 받습니다. 캐시 복사가 컴파일 단축보다 오래 걸리는 OS 만 끌 때 씁니다(예: Win64 를 빼고 `["Linux"]`).
- **Win64 PR 검사**: `[ci] targets` 에 `"Win64"` 를 넣으면 PR 에서 Linux 와 나란히 Win64 에디터 빌드·NullRHI 테스트를 돌리고, 둘 다 통과해야 병합합니다. Windows 러너가 한 대라 새 프로젝트 기본값은 `["Linux"]` 입니다.
- **배포 테스트 생략**: PR 테스트가 통과하면 OS 별로 러너 로컬 캐시(`/ue-ddc/proof/`, `<windows_cache_root>\proof\`)에 기록을 남깁니다. 배포 때 소스 트리·UE 이미지·`test_filter`·공용 워크플로 커밋이 모두 같은 기록이 있으면 자동화 테스트만 건너뛰고 원래 PR 실행 주소를 요약에 남깁니다(에디터 컴파일·패키징은 그대로). 기록이 없거나 30일이 지났거나 `clean_cache = true` 면 배포에서 테스트합니다. 기록은 러너 노드별이라 PR 과 배포가 다른 노드에서 돌면 다시 테스트합니다.
- **개발판 생략**: 기본 브랜치 push 에서 가장 가까운 조상 릴리스 태그(정식판·개발판) 이후 바뀐 파일이 모두 `docs/`, `.github/workflows/`, `*.md`(모든 폴더) 이면 개발판을 만들지 않습니다. 기준 태그가 없거나 비교에 실패하면 배포하며, 정식판·수동 실행·이미 배포된 커밋의 재실행에는 적용하지 않습니다. 테스트나 패키지가 `.md` 파일을 읽는 프로젝트라면 그 변경만으로는 개발판이 나오지 않는 점에 주의합니다.
- **컴파일 병렬도**: UBT 가 코어 수와 액션당 메모리(2 GB)로 정합니다. 예전 `engine.max_parallel_actions` 는 효과가 없어 더 쓰지 않으며, 기존 `ue.toml` 에 남아 있어도 오류는 나지 않습니다.
- **Git LFS & 비공개 서브모듈**: `lfs = true`(기본값)로 체크아웃하며, `SUBMODULES_TOKEN` 선택 시크릿을 주면 비공개 플러그인 서브모듈까지 체크아웃한 뒤 컨테이너 실행 전 자격증명 헤더를 제거합니다.

## 필수 변수·시크릿 (호출 저장소)

- Variables: `UE_REGISTRY`, `ARTIFACTS_ENDPOINT`
- Secrets: `UE_REGISTRY_USER`, `UE_REGISTRY_TOKEN`, `ARTIFACTS_ACCESS_KEY`, `ARTIFACTS_SECRET_KEY`
- 선택 Secrets: `DIST_APP_ID`, `DIST_APP_PRIVATE_KEY` (PR 자동 병합 후 `release.yml` 자동 실행용 GitHub App), `SUBMODULES_TOKEN` (비공개 플러그인 서브모듈 체크아웃용)
