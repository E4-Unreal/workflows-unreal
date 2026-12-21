# 개발판·정식판 버전 주입 및 릴리스 흐름

```mermaid
---
title: 개발판·정식판 버전 주입 및 릴리스 흐름
---
sequenceDiagram
  participant Trigger as push / dispatch / tag
  participant Plan as plan
  participant Inject as ue_inject_version
  participant Build as build-test-package
  participant MinIO as NAS MinIO
  participant GH as GitHub Release

  Trigger->>Plan: 판·모드 결정
  alt dry_run=true
    Plan-->>Trigger: 다음 판 요약 출력
  else 개발판 또는 정식판
    Plan->>Inject: ProjectVersion 주입(LABEL)
    Inject-->>Build: DefaultGame.ini 갱신
    Build->>Build: LFS·캐시 복원·컴파일·(선택) 테스트·패키징·캐시 갱신
    Build->>Build: 최상위 폴더명 정규화 (Project-Target-Config-Tag)
    Build->>MinIO: 멀티파트 업로드
    Build-->>GH: 태그·Release 발행 (제목=TAG)
    opt 개발판(dev)
      GH->>MinIO: keep_dev 초과 객체 삭제
      GH->>GH: 초과 Release·태그 삭제
    end
  end
```
