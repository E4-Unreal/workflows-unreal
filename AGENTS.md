# AGENTS.md

`E4-Unreal/workflows-unreal`은 UE 5.x 컨테이너 기반 공용 재사용 CI/CD 워크플로 저장소다.

## 브랜치 및 반영 방식

- 기본 브랜치: `ci`
- 반영 방식: `pr`
- 커밋 메시지는 Conventional Commits(한국어 제목, 명사형 종결)를 따른다.

## `@v1` 이동 태그 규칙

- 호출 저장소가 쓰는 `@v1`은 이동 태그다.
- `ci`에 병합하면 `E4-Unreal/workflows-unreal-sandbox`의 `ship-v1.yml`이 자동 검증(`pytest`·`actionlint`·`ue-ci.yml`) 후 `vX.Y.Z` 주석 태그를 달고 `v1`을 자동으로 옮긴다.
- 손으로 태그를 달거나 `v1`을 강제 이동하지 않는다.
  - 15분마다 확인한다. 바로 시작하려면 병합 직후 `gh workflow run ship-v1.yml -R E4-Unreal/workflows-unreal-sandbox`를 실행하고 완료까지 확인한다.
  - 검증이 실패하거나 주 판이 오르는 변경(`!`·`BREAKING CHANGE`)이면 `v1`은 그대로 두고 `workflows-unreal-sandbox`에 안내 이슈가 열린다.
  - 옮긴 뒤 문제가 드러나면 `v1`을 바로 앞 `vX.Y.Z` 커밋으로 되돌리고 알린다.
