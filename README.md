# E4-Unreal/workflows-unreal

UE 5.x 컨테이너 기반 공용 재사용 CI/CD 워크플로 저장소입니다. 호출 저장소는 짧은 호출 파일(`pr.yml`, `release.yml`, `prune.yml`, `[screens]` 저장소는 `screens-cache.yml`)과 `.github/config/ue.toml` 설정 파일만 둡니다.

구조와 실행 흐름은 [docs/diagrams](docs/diagrams/README.md)에 있습니다.

## 구성

| 경로 | 역할 |
|---|---|
| `.github/workflows/ue-ci.yml` | PR 병합 검사(`prepare` → `plan` → `test-linux` / 선택 `test-win64` / 선택 `test-python` / 선택 `build-linux-server`·`build-win64-server`) 및 squash 병합. 초안에서 통과한 같은 조합은 검사 생략 |
| `.github/workflows/ue-release.yml` | `main` 개발판(최신 N개 보관)·버전 자동 주입·정식판 캐시 기반 재빌드·태그 push 전체 빌드·MinIO 업로드 |
| `.github/workflows/ue-screens-cache.yml` | 발행 뒤 화면 테스트용 셰이더 캐시 갱신. 셰이더 입력이 같으면 생략 |
| `.github/workflows/ue-prune-dev.yml` | 오래된 개발판 Release·태그·S3 객체와 릴리스 없는 개발판 폴더 수동 정리 (`ue.toml` 연동) |
| `.github/workflows/build-ue-windows-image.yml` | UE Windows 컨테이너 이미지 빌드 |
| `.github/workflows/sync-ue-image.yml` | UE Linux 컨테이너 이미지 미러링 |
| `scripts/ue_dvc_pull.py` | `ue.toml [dvc] targets` 를 S3(MinIO)에서 내려받기 |
| `scripts/ue_config.py` | `.github/config/ue.toml` 파싱 및 스키마 검증 (`--no-check-uproject` 지원) |
| `scripts/ue_changes.py` | PR 의 언리얼 검사 생략(문서·파이썬만 변경) 판정 (`[changes]` 저장소만). 릴리스의 개발판 생략도 같은 규칙 |
| `scripts/ue_python_tests.py` | `[python] tests` 명령 실행·결과 요약 |
| `scripts/ue_init_repo.py` | 새 언리얼 프로젝트 초기 도입 파일(`ue.toml`, 호출 워크플로, `actionlint.yaml`, PR 양식) 생성 및 변수/시크릿 진단 |
| `scripts/ue_inject_version.py` | 패키징 전 `Config/DefaultGame.ini` `ProjectVersion` 안전 주입 |
| `scripts/ue_release_plan.py` | 시작 조건 및 판 정보 기반 실행 모드·이전 판 태그 결정 |
| `scripts/ue_release_notes.py` | 이전 판 이후 병합된 PR 의 릴리즈 노트·화면 비교를 모아 Release 본문 생성 |
| `scripts/ue_screens.py` | 화면 테스트 실행(`run`)·판정(`check`)·기준 화면 교체(`accept`), 엔진 실행 인자 정의 (`[screens]` 저장소만) |
| `scripts/ue_screens_cache.py` | 화면 테스트용 셰이더 캐시 사본 만들기(`restore`)·원본 교체(`save`)·갱신 필요 판정(`fresh`). 선택으로 러너들이 함께 쓰는 S3 캐시 사용 |
| `scripts/ue_screens_run.ps1`, `scripts/ue_screens_container.ps1` | 러너에서 화면 테스트 컨테이너 실행, 컨테이너 안 준비와 `ue_screens.py run` 호출 |
| `scripts/ue_run_tests.py`, `scripts/ue_run_tests.ps1` | 자동화 테스트를 에디터 여러 개에 나눠 실행(Win64). 컨테이너 안에서 엔진에 든 파이썬으로 실행 |
| `scripts/ue_test_report.py` | UE `TestResults/index.json` 판정, JUnit XML 변환, Step Summary 마크다운 요약 (`[ci] skip_markers` 가 있으면 건너뜀 수 집계) |
| `scripts/ue_test_proof.py` | PR 테스트 통과 기록 저장(`record`)·배포 전 조회(`check`) |
| `scripts/ue_pr_pass.py` | 초안 PR 검사 통과 조합의 커밋 상태(`ci-verified`) 기록(`record`)·조회(`check`) |
| `scripts/ue_artifacts.py` | S3(MinIO) 멀티파트 업로드·발행 전 파일 확인·개발판 정리 |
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
# 선택. UE 컨테이너 진입 전 러너 호스트(app 폴더)에서 실행할 사전 빌드 명령 (명시 시 빈 문자열 불가)
# pre_build_linux = "python3 tools/bundle_step2glb.py --platform Linux --self-test"
# pre_build_windows = "python tools/bundle_step2glb.py --platform Win64 --self-test"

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

# 선택. 있으면 PR 마다 화면 테스트를 돌려 기준 화면과 비교 (ci.targets 에 "Win64" 필요)
[screens]
map = "/Game/Maps/L_Main"
filter = "MyGameScreens."  # 화면 테스트 이름 앞부분. test_filter 에 걸리지 않는 이름
titles = "MyGame/Test/Screenshots/L_Main/titles.json"  # {"01_main": "첫 화면"}

# 선택. 이 경로만 바뀐 PR 은 검사 생략
[changes]
docs = ["docs/**", "**/*.md"]
# 선택. 패키지에 들어가지 않는 파이썬 도구. 문서와 이 목록만 바뀌면 언리얼 검사·개발판 생략, 파이썬 테스트만 실행
python_only = ["tools/**", "scripts/**"]
# 선택. 언리얼 테스트·빌드가 읽는 경로. 하나라도 바뀌면 위 두 목록과 무관하게 전체 검사·배포
unreal_inputs = ["tools/data/**", "docs/planning/**"]

# 선택. PR 검사에서 차례로 실행할 파이썬 테스트 (셸 없이 실행)
[python]
tests = ["uvx --with pytest-xdist pytest -q -n auto tests"]

# 선택. 전용 데디케이티드 서버(TargetType.Server) 빌드·패키징 대상 (생략 시 비활성)
# 선택. 큰 에셋을 DVC 로 둔 저장소만 (아래 "DVC 에셋" 절)
# [dvc]
# enabled = true                      # 기본 false
# targets = ["MyGame/Content"]        # 저장소 안 상대 경로만 (끝 / 없이)

# 선택. 전용 서버
# [server]
# targets = ["Linux"]  # 허용: "Linux", "Win64" (Win64 는 build-ue-windows-image.yml with_server=true 이미지 필요)
```

## 변경 종류별 검사 생략과 파이썬 테스트

CI 는 변경 종류로 테스트를 골라 돌리지 않습니다. 문서만 바뀌었으면 언리얼 검사·화면 촬영·파이썬 테스트를 모두 생략하고, 문서와 `python_only` 만 바뀌었으면 언리얼 검사·화면 촬영만 생략하며, 그 밖에는 전부 돌립니다. 판정은 `plan` job 이 base 와 병합본의 차이(이름 변경은 삭제와 추가로 분리)로 하고, 워크플로 `paths` 필터는 쓰지 않습니다.

- 문서 생략 조건 (모두 참): PR 번호가 있음, `run_windows_test`·`clean_cache` 가 꺼짐, `[changes] docs` 가 있음, 바뀐 파일이 1개 이상, 모든 파일이 목록에 맞음.
- 파이썬 생략 조건 (모두 참): 위 조건에서 목록만 `docs` + `python_only` 로 넓힘, `python_only` 와 `[python] tests` 가 있음.
- 목록에 맞아도 전체 검사: `unreal_inputs` 에 맞는 파일(대소문자 무시), 기준 화면 폴더(`<프로젝트>/Test/Screenshots/<맵 이름>`) 아래 파일과 `titles` 파일(대소문자 무시), `.github/config/ue.toml`.
- 글롭은 `**`(0개 이상 폴더)와 `*`(`/` 를 넘지 않음)만 해석하고 대소문자를 구분합니다. 나머지 문자는 그대로 비교합니다.
- `python_only`·`unreal_inputs` 는 새 키라, 이 판보다 앞선 `v1` 은 오류로 거부합니다. `v1` 이 옮겨진 뒤 추가합니다.
- 모르면 전체를 돕니다. 변경 목록 조회에 실패하면 검사가 실패해 병합되지 않습니다.
- `test-python` 은 `runners.light` 러너에서 20분 안에 돌고, 시크릿·서브모듈·LFS 없이 읽기 권한만 씁니다. 명령 하나가 실패해도 나머지를 실행합니다. `uv` 가 없으면 설치합니다.
- Windows 작업과 Linux 배포의 사전 빌드도 `uv` 가 없으면 설치합니다. Windows 러너에는 러너 계정의 `~/.local/bin` 에 남아 다음 실행이 다시 씁니다(`scripts/ue_setup_uv.ps1`).

## 기준 화면 검사

`[screens]` 를 켜면 `test-win64` 가 자동화 테스트 뒤 GPU 없이(`-warp`) 게임을 띄워 화면 테스트를 돌립니다. 그림 비교는 엔진 내장 스크린샷 비교가 합니다. 절이 없는 저장소에서는 아무것도 달라지지 않습니다.

프로젝트 쪽 약속:

- 화면 하나가 자동화 테스트 하나(`<filter><장면>`)이고, 장면 이름은 영문·숫자·`_`·`-` 입니다. 스크린샷 이름도 장면 이름으로 줍니다.
- 테스트 이름은 `test_filter`(NullRHI 로직 테스트)에 걸리지 않게 하고 `NonNullRHI` 로 등록합니다.
- 허용 오차·해상도 확인은 테스트 코드가 정합니다.
- 기준 화면은 엔진이 정하는 `<프로젝트>/Test/Screenshots/<맵 이름>/<장면>/<플랫폼>/<렌더러>/Approved.png`·`.json` 입니다.

판정은 `ue_screens.py check` 가 합니다. 다음이면 실패해 병합되지 않습니다: 리포트 없음, 실행 0건, 기준 장면이 실행되지 않음, 기준 없는 장면, 테스트가 성공이 아님, 비교 결과 없음, `New Screenshot` 경고, 받은 화면과 기준의 크기 차이. Step Summary 에 장면별 이유가 나오고, `Unreal-Screens-Win64` artifact 에 `failed/<장면>/`(이전·이후·차이 그림), `baseline/`(받은 PNG·json, 기준 폴더 구조), 로그, `result.json` 이 올라갑니다.

`ue_screens.py run` 은 리포트 없이 죽은 때만(CPU 렌더러의 장치 제거 `DEVICE_REMOVED`, 종료 기록 없이 끊김) 모두 6번까지 다시 띄웁니다. 비교 실패는 다시 돌리지 않습니다. 전체 상한은 40분(모든 시도 합), 로그가 15분 동안 그대로면 멈춤으로 끊습니다. 횟수와 이유는 요약과 `result.json` 에 남고 실패한 시도의 로그는 `ue-attempt<번호>.log` 입니다.

```bash
# 1. 에디터를 빌드한 뒤 실행 (엔진은 .uproject 의 EngineAssociation 으로 찾음)
uv run --script scripts/ue_screens.py run --repo ../MyGame --out D:/shots/run1
# 2. 판정
uv run --script scripts/ue_screens.py check --repo ../MyGame --out D:/shots/run1 --result D:/shots/result
# 3. 의도한 변화만 장면 이름을 적어 교체 (모두 바꾸는 옵션 없음). 없앤 장면은 기준 폴더를 직접 삭제
uv run --script scripts/ue_screens.py accept 01_main 05_devices --repo ../MyGame --from D:/shots/result
```

- CI 결과로 기준을 만들 때는 `gh run download <실행 id> -n Unreal-Screens-Win64 -D <폴더>` 후 `accept ... --from <폴더>` 입니다. CPU 렌더링은 PC 마다 화면이 조금 다를 수 있어 CI 에서 받은 화면을 기준으로 삼는 것이 안전합니다.
- 옛 형식(`exec`·`baseline`, `filter` 없음)의 `[screens]` 는 설정 읽기·배포·릴리즈 노트는 되지만 PR 의 화면 검사가 실패합니다. 화면 테스트를 추가하는 PR 에서 함께 바꿉니다. `max_*` 키는 더 쓰지 않습니다.
- 셰이더 캐시는 `<windows_cache_root>\screens-ddc\<저장소>` 에 둡니다. PR 은 사본만 쓰고, 갱신은 기본 브랜치 발행 뒤의 별도 실행이 합니다. 러너가 여러 대면 아래 [공유 화면 캐시](#공유-화면-캐시-선택)로 한 러너가 갱신한 캐시를 함께 씁니다.

### 셰이더 캐시 갱신

`publish` job 이 끝에서 `gh workflow run screens-cache.yml` 을 요청하고 릴리스는 바로 끝납니다. 요청이 실패하면(호출 파일 없음, 권한 없음) 경고만 남기고 발행은 성공합니다. `[screens]` 저장소는 다음 두 가지를 둡니다.

`release.yml` 의 `jobs.release.permissions` 에 `actions: write` 추가, 그리고 `.github/workflows/screens-cache.yml`:

```yaml
name: screens-cache

on:
  workflow_dispatch:

permissions:
  contents: read

jobs:
  screens-cache:
    uses: E4-Unreal/workflows-unreal/.github/workflows/ue-screens-cache.yml@v1
    permissions:
      contents: read
    with:
      registry: ${{ vars.UE_REGISTRY }}
      artifacts_endpoint: ${{ vars.ARTIFACTS_ENDPOINT }}
      workflows_ref: v1
    secrets:
      UE_REGISTRY_USER: ${{ secrets.UE_REGISTRY_USER }}
      UE_REGISTRY_TOKEN: ${{ secrets.UE_REGISTRY_TOKEN }}
      # 비공개 서브모듈이 있는 저장소만
      SUBMODULES_TOKEN: ${{ secrets.SUBMODULES_TOKEN }}
      # 공유 화면 캐시를 쓰는 저장소만
      UE_CACHE_ACCESS_KEY: ${{ secrets.UE_CACHE_WRITE_ACCESS_KEY }}
      UE_CACHE_SECRET_KEY: ${{ secrets.UE_CACHE_WRITE_SECRET_KEY }}
```

- 갱신 전에 셰이더 입력의 해시를 비교합니다. 입력은 git 트리의 `*.usf`·`*.ush`·`*.uasset`·`*.umap`·`*.uproject`·`*.uplugin`·모든 `Config/` 폴더 파일, `[screens]` 값, 서브모듈 커밋, 컨테이너 이미지 ID 입니다.
- 해시가 같고 저장한 지 7일 이내면 빌드·화면 테스트를 생략합니다. 키(`screens-ddc\<저장소>.key.json`)는 캐시 교체에 성공한 뒤에만 쓰고, 판정에 실패하면 갱신합니다.
- C++ 만 고쳐 새 셰이더 조합이 생기면 최대 7일 동안 PR 의 화면 테스트가 그 조합을 다시 컴파일합니다(화면 판정은 그대로).
- 갱신이 실패하면 `screens-cache` 실행이 실패로 표시됩니다. 발행 결과는 그대로이고 PR 검사는 옛 캐시로 동작합니다. 바로 다시 돌리려면 `gh workflow run screens-cache.yml` 을 실행합니다.

### 공유 화면 캐시 (선택)

비공개 S3(MinIO) 버킷 `ue-cache` 에 캐시를 올려 모든 Windows 러너가 같은 캐시로 시작하게 합니다. `ue-ci.yml` 과 `ue-screens-cache.yml` 에 다음을 모두 넘길 때만 켜지고, 넘기지 않으면 러너 캐시만 씁니다.

| 재사용 워크플로 | 종류 | `pr.yml` 에서 넘길 값 | `screens-cache.yml` 에서 넘길 값 |
|---|---|---|---|
| `artifacts_endpoint` | 입력 | `vars.ARTIFACTS_ENDPOINT` | `vars.ARTIFACTS_ENDPOINT` |
| `UE_CACHE_ACCESS_KEY` | 시크릿 | `secrets.UE_CACHE_READ_ACCESS_KEY` | `secrets.UE_CACHE_WRITE_ACCESS_KEY` |
| `UE_CACHE_SECRET_KEY` | 시크릿 | `secrets.UE_CACHE_READ_SECRET_KEY` | `secrets.UE_CACHE_WRITE_SECRET_KEY` |

- 화면 테스트는 공유 캐시 → 러너 캐시 → 빈 캐시 순서로 시작합니다. 접속 실패·접근 거부·해시 불일치·180초 초과 등 어떤 이유로든 공유 캐시를 쓰지 못하면 경고를 남기고 다음 순서로 가며, 그 때문에 검사가 실패하지는 않습니다. `boto3` 를 내려받지 못해도 같습니다. 출처(`shared`·`local`·`none`)·크기·준비 시간은 Step Summary 에 나옵니다.
- 갱신 판정은 러너 캐시 대신 공유 캐시의 `latest.json` 에 적힌 해시와 시각으로 합니다. 판정에 실패하면 갱신합니다.
- 갱신은 러너 캐시를 바꾼 뒤 묶음(`screens-ddc/<저장소>/<해시>-<실행 id>-<시도 번호>.tar`)을 올리고 마지막에 `latest.json` 을 바꿉니다. 업로드가 실패하면 `screens-cache` 실행이 실패하고 이전 `latest.json` 이 남습니다. 묶음은 최근 2개만 둡니다(옛 묶음 삭제 실패는 경고).
- 갱신 때 공유 캐시가 20 GB 를 넘으면 받지 않고 빈 캐시에서 다시 만듭니다.
- 해시에 컨테이너 이미지 ID 가 들어가므로 러너마다 이미지가 다르면 매번 갱신합니다. `셰이더 입력 키 비교` 단계 로그의 이미지 ID 로 비교합니다.
- 키는 화면 테스트·키 비교·교체 단계에만 넘기고 컨테이너를 띄우기 전에 지웁니다. 읽기·쓰기 키를 나눠도 저장소에 push 할 수 있는 사람은 워크플로를 고쳐 둘 다 꺼낼 수 있으므로, 이 분리는 실수를 막는 용도입니다.

## DVC 에셋 (선택)

`ue.toml` 의 `[dvc] enabled = true` 인 저장소만 빌드·테스트·파이썬 검사·패키지·화면 캐시 job 이 `targets` 를 내려받습니다(`scripts/ue_dvc_pull.py`, `dvc[s3]` 3.67.1 고정, 폴더는 `--recursive`). 절이 없거나 꺼져 있으면 해당 step 은 건너뜁니다.

호출 저장소에 필요한 것:

- 커밋된 `.dvc/config` 의 기본 원격(`[core] remote`)과 `url = s3://버킷/경로`. CI 는 이 두 값만 읽고, 내려받는 동안 설정 파일 전체를 새로 써서 `endpointurl`·`profile` 같은 나머지 값과 `config.local` 은 쓰지 않습니다.
- 접속 주소는 입력 `artifacts_endpoint`(변수 `ARTIFACTS_ENDPOINT`).
- 읽기 전용 키 시크릿 `DVC_ACCESS_KEY`·`DVC_SECRET_KEY` 를 `pr.yml`·`release.yml`(화면 캐시를 쓰면 `screens-cache.yml`도)의 `secrets:` 로 전달합니다. 없으면 job 이 실패하며, fork·Dependabot PR 은 시크릿을 받지 못해 실패합니다.
- `dvc import`(`deps` 가 있는 `.dvc`)는 거부합니다.
- 키는 내려받기 step 의 환경에만 둡니다. 다만 같은 job 에서 뒤에 도는 PR 코드(파이썬 테스트·빌드)가 러너 관리자 권한을 얻으면 러너 프로세스 메모리에서 읽을 수 있고, push 권한이 있는 사람은 워크플로를 고쳐 꺼낼 수 있습니다. 그래서 `dvc` 버킷만 읽는 키를 씁니다.

`[dvc]` 를 모르는 이전 `v1` 은 설정 검증에서 실패하므로, `v1` 이 이 기능을 포함한 판으로 옮겨진 뒤에 켭니다.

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
- **다운로드 링크**: `ue-release.yml` 의 선택 입력 `artifacts_console_url`(호출 저장소 변수 `ARTIFACTS_CONSOLE_URL`)로 링크 종류를 정합니다.
  - 있으면 MinIO 콘솔의 다운로드 주소입니다. 버킷이 비공개여도 콘솔에 로그인한 브라우저에서 누르면 바로 받아집니다. 로그인하지 않았으면 오류 화면이 나오므로, 본문의 콘솔 링크로 로그인한 뒤 다시 누릅니다.
  - 없으면 `artifacts_endpoint` 의 S3 주소이고, 버킷이 익명 공개일 때만 받아집니다.
  - 콘솔의 다운로드 주소는 공식 문서로 보장된 API 가 아닙니다. MinIO 업데이트로 링크가 깨지면 콘솔 화면에서 직접 받습니다.
- **Release 제목**: 정식판·개발판 모두 태그 그대로(`vX.Y.Z`, `vX.Y.Z.devN-g<sha>`) 사용하며, 개발판은 GitHub Release의 `Pre-release` 플래그로 구분합니다.
- **Release 본문**: 이전 판 태그부터 이번 커밋까지의 squash 커밋 제목 끝 `(#번호)`로 PR 을 찾아 `변경 내용` → `화면 비교` → `포함된 PR` → 이전 판 비교 링크 → `다운로드` 순서로 적습니다. 정식판은 이전 정식판부터 모읍니다.
  - PR 본문의 `## 릴리즈 노트` 절에 `- 추가: …`, `- 개선: …`, `- 수정: …`, `- 제거: …` 형식으로 적은 줄을 분류별로 옮깁니다. 절이 없으면 PR 제목으로 대신합니다(`feat`→추가, `fix`→수정, `perf`·`refactor`→개선, 그 밖은 PR 목록에만). PR 이 30개를 넘으면 제목만 적습니다.
  - PR 본문의 `## 화면 비교` 절은 최근 PR 부터 최대 10쌍을 옮기고, 같은 저장소 `docs/ui/changes/` 이미지 주소의 ref 를 병합 커밋 sha 로 바꿉니다.
  - `[screens]` 저장소는 두 판 사이에 바뀐 기준 화면의 이전·이후를 `화면 비교` 맨 앞에 자동으로 싣습니다. 이전 판의 기준이 옛 JPG 폴더에만 있으면(그 판의 `ue.toml` `baseline`) 그 그림이 이전 화면입니다. PR 본문의 `## 화면 비교` 와 합쳐 최대 10개이고, 넘는 장면은 이름만 적습니다.
  - 호출 저장소 `release.yml` 의 `jobs.release.permissions` 에 `contents: write` 와 `pull-requests: read` 가 필요합니다(`[screens]` 저장소는 `actions: write` 도). 비공개 저장소에서 `pull-requests: read` 가 없으면 PR 제목만 나오며, 조회에 실패해도 다운로드 절은 발행됩니다.
- **정식판 재빌드 및 버전 주입**: 모든 개발판(`v0.X.Y.devN-g<sha7>`)·정식판(`vX.Y.Z`) 빌드 전 `scripts/ue_inject_version.py`로 `Config/DefaultGame.ini`의 `ProjectVersion`을 갱신합니다. 정식판은 UBT·DDC 캐시 기반 재빌드로 `pak` 안에 정식 버전이 정확히 포함됩니다.
- **개발판 보관**: `keep_dev`(기본 5개) 초과 개발판은 `(major, minor, patch, devN)` 숫자 순서로 정렬해 오래된 것부터 Release·태그·S3 객체를 정리합니다. `vX.Y.Z` 정식판은 보호됩니다. 정리는 개발판을 발행한 뒤와 `prune.yml` 수동 실행 때만 합니다.
  - 대응하는 Release 가 없는 개발판 폴더(발행에 실패했거나 Release 를 손으로 지운 판)도 가장 최근 파일이 24시간을 넘었으면 지웁니다. 24시간이 지나지 않은 폴더는 결과 JSON 의 `orphans.recent` 에 나옵니다.
  - 정식판 폴더와 개발판 이름이 아닌 폴더는 Release 가 없어도 지우지 않습니다. Release 목록 조회에 실패하면 아무것도 지우지 않습니다.
  - 실패한 발행의 작업만 다시 돌리려면 24시간 안에 합니다. 그 뒤에는 먼저 올린 파일이 정리돼 발행 전 파일 확인에서 실패할 수 있으며, 이때는 전체 작업을 다시 돌립니다.
- **DDC / UBT 캐시**: Linux는 `UE_SharedDataCachePath`/`UE_LocalDataCachePath`(밑줄), Windows는 `UE-SharedDataCachePath`/`UE-LocalDataCachePath`(하이픈)를 사용합니다. PR은 `base + head` 병합 트리에서 공유 DDC 읽기 전용·로컬 쓰기 DDC·UBT 캐시(`linux-${configuration}` / `win64-${configuration}`, `[server]` 는 `linux-server-${configuration}` / `win64-server-${configuration}`) 읽기 복사로 실행하며 UBT 캐시를 갱신하지 않습니다. `main` 성공 시에만 `.new` → `.prev` 백업 교체(중단 복구 포함)로 UBT 캐시를 갱신합니다.
- **전용 데디케이티드 서버 (`[server]`)**: 선택 절로 생략 시 기존 저장소와 동일하게 동작합니다. 켜면 `ue-ci.yml` 이 `build-linux-server`/`build-win64-server` 를 병렬 실행해 `merge` 게이트에 반영하고, `ue-release.yml` 이 `<Project>Server-<OS>-<Configuration>-<Tag>` 아티팩트를 MinIO 와 릴리스 노트/`SHA256SUMS` 에 발행합니다. Win64 서버는 `build-ue-windows-image.yml` 의 `with_server=true`(`-set:WithServer=true`)로 빌드된 이미지가 필요합니다(기본 이미지는 서버 지원이 꺼져 있음).
- **에셋 목록 캐시(Win64)**: 에디터 시작 때의 에셋 전체 훑기를 줄이려고 `Intermediate/CachedAssetRegistry` 를 `<windows_cache_root>\assetreg\<저장소>\<엔진 버전>\win64` 에 보관합니다. `[cache] enabled` 를 따르며 PR 은 읽기만, 기본 브랜치 릴리스가 패키징 성공 뒤 교체합니다. 엔진이 파일별 수정 시각으로 검증해 달라진 파일은 다시 읽고, `clean_cache = true` 면 읽지 않습니다.
- **호스트 사전 빌드 훅**: `[release]` 의 `pre_build_linux`·`pre_build_windows` 를 지정하면 서브모듈 갱신·자격증명 제거 뒤, UE 컨테이너 실행 전(`Linux` 는 `chown` 전)에 러너 호스트의 `app` 폴더에서 실행합니다. 환경 변수 `UE_PREBUILD_CACHE_DIR`(Linux: `/ue-ddc` 가 있으면 `/ue-ddc/prebuild/<저장소>`, 없으면 `${RUNNER_TEMP}/ue-prebuild-cache`; Win64: `<windows_cache_root>\prebuild\<저장소>`; `[server]` job 은 이름 뒤에 `-server` 를 붙여 클라이언트 job 과 분리), `REPO_NAME`, `CLEAN_CACHE`, `RELEASE_TAG` 를 전달합니다. 생략하면 빈 문자열(건너뜀)이며, TOML 에 직접 적을 때는 비어 있지 않은 문자열이어야 합니다.
- **UBT 캐시 OS 별 설정**: `[cache] ubt` 는 `true`(모두)·`false`(모두 끔) 외에 타겟 배열을 받습니다. 캐시 복사가 컴파일 단축보다 오래 걸리는 OS 만 끌 때 씁니다(예: Win64 를 빼고 `["Linux"]`).
- **Win64 PR 검사**: `[ci] targets` 에 `"Win64"` 를 넣으면 PR 에서 Linux 와 나란히 Win64 에디터 빌드·NullRHI 테스트를 돌리고, 둘 다 통과해야 병합합니다. Windows 러너가 한 대라 새 프로젝트 기본값은 `["Linux"]` 입니다.
- **Win64 테스트 워커 분산**: `scripts/ue_run_tests.py` 가 에디터 N개(컨트롤러 포함)를 내장 TCP 메시징으로 묶어 테스트를 나눠 실행합니다. N 은 러너의 코어·메모리로 계산하며(16코어에서 메모리 16 GiB 면 3, 32 GiB 면 6) `ue.toml` 설정은 없습니다. 계산식과 상수의 근거는 스크립트 머리에 있습니다. 리포트의 참여 워커가 시작한 수보다 적거나 워커가 도중에 끝나거나 모든 프로세스의 로그가 5분 동안 그대로면 실패합니다. 종료 코드는 테스트 실패 1, 실행 실패 3 입니다. 워커별 로그는 `TestResults/logs/`, 요약은 `TestResults/run.json` 과 Step Summary 에 남습니다. Linux 검사는 에디터 1개 그대로입니다. 로컬 실행:
  `python scripts/ue_run_tests.py --engine "C:\Program Files\Epic Games\UE_5.9\Engine" --project <프로젝트>.uproject --filter <필터> --results <폴더>` (`--workers` 로 수 지정)
- **초안 검사 재사용**: 초안 PR 의 검사가 모두 통과하면 head 커밋에 `ci-verified` 상태(`base=<main> wf=<공용 워크플로 커밋>`, 통과 실행 링크)를 남깁니다. 초안을 해제한 실행에서 아래가 모두 맞으면 검사를 생략하고 바로 병합합니다.
  - 최신 `ci-verified` 가 성공이고 작성자가 `github-actions[bot]`
  - 기록의 main·공용 워크플로 커밋이 지금과 같고, 기록이 7일 이내(같은 태그의 엔진 이미지 교체 대비)
  - 기록 뒤에 같은 main 의 `merge-queue` 검사 실패(`failed base=...`)가 없음

  강제로 다시 검사하려면 실행 화면의 "Re-run all jobs" 를 쓰거나 `run_windows_test`·`clean_cache` 로 실행합니다. 조회에 실패하면 전체 검사를 합니다. 기록의 `wf` 는 `workflows_ref` 의 커밋이므로 호출 파일의 `uses: ...@<ref>` 와 `workflows_ref` 를 같은 값으로 둡니다(기본 둘 다 `v1`). 초안 검사가 **도는 중에** 해제하면 그 실행이 취소되고 처음부터 다시 돕니다.
- **배포 테스트 생략**: PR 테스트가 통과하면 OS 별로 러너 로컬 캐시(`/ue-ddc/proof/`, `<windows_cache_root>\proof\`)에 기록을 남깁니다. 배포 때 소스 트리·UE 이미지·`test_filter`·공용 워크플로 커밋이 모두 같은 기록이 있으면 자동화 테스트만 건너뛰고 원래 PR 실행 주소를 요약에 남깁니다(에디터 컴파일·패키징은 그대로). 기록이 없거나 30일이 지났거나 `clean_cache = true` 면 배포에서 테스트합니다. 기록은 러너 노드별이라 PR 과 배포가 다른 노드에서 돌면 다시 테스트합니다.
- **개발판 생략**: 기본 브랜치 push 에서 가장 가까운 조상 릴리스 태그(정식판·개발판) 이후 바뀐 파일이 모두 문서면 개발판을 만들지 않습니다. 문서는 `[changes]` 가 있으면 PR 검사와 같은 규칙(`docs` + `python_only`, `unreal_inputs`·기준 화면·`ue.toml` 제외)에 `.github/workflows/` 를 더한 것이고, 절이 없으면 `docs/`, `.github/workflows/`, `*.md`(모든 폴더)입니다. 실행 요약에 비교한 태그와 문서 밖 첫 변경 경로를 적습니다. 기준 태그가 없거나 비교에 실패하면 배포하며, 정식판·수동 실행·이미 배포된 커밋의 재실행에는 적용하지 않습니다. 테스트나 패키지가 `.md` 파일을 읽는 프로젝트라면 그 변경만으로는 개발판이 나오지 않는 점에 주의합니다.
- **컴파일 병렬도**: UBT 가 코어 수와 액션당 메모리(2 GB)로 정합니다. 예전 `engine.max_parallel_actions` 는 효과가 없어 더 쓰지 않으며, 기존 `ue.toml` 에 남아 있어도 오류는 나지 않습니다.
- **Git LFS & 비공개 서브모듈**: `lfs = true`(기본값)로 체크아웃하며, `SUBMODULES_TOKEN` 선택 시크릿을 주면 비공개 플러그인 서브모듈까지 체크아웃한 뒤 컨테이너 실행 전 자격증명 헤더를 제거합니다.

## 필수 변수·시크릿 (호출 저장소)

- Variables: `UE_REGISTRY`, `ARTIFACTS_ENDPOINT`
- 선택 Variables: `ARTIFACTS_CONSOLE_URL` (아티팩트 버킷이 비공개일 때 Release 다운로드 링크에 쓸 MinIO 콘솔 주소)
- Secrets: `UE_REGISTRY_USER`, `UE_REGISTRY_TOKEN`, `ARTIFACTS_ACCESS_KEY`, `ARTIFACTS_SECRET_KEY`
- `[dvc]` 저장소 Secrets: `DVC_ACCESS_KEY`, `DVC_SECRET_KEY` (읽기 전용)
- 선택 Secrets: `DIST_APP_ID`, `DIST_APP_PRIVATE_KEY` (PR 자동 병합 후 `release.yml` 자동 실행용 GitHub App), `SUBMODULES_TOKEN` (비공개 플러그인 서브모듈 체크아웃용), `UE_CACHE_READ_ACCESS_KEY`·`UE_CACHE_READ_SECRET_KEY` (`pr.yml` 의 공유 화면 캐시 읽기), `UE_CACHE_WRITE_ACCESS_KEY`·`UE_CACHE_WRITE_SECRET_KEY` (`screens-cache.yml` 의 공유 화면 캐시 갱신)
