# 개발판·정식판 릴리스 및 승격 흐름

```mermaid
---
title: 개발판·정식판 릴리스 및 승격 흐름
---
sequenceDiagram
  participant Trigger as push / dispatch / tag
  participant Plan as plan
  participant Build as build-test-package
  participant Promote as promote-check
  participant MinIO as NAS MinIO
  participant GH as GitHub Release

  Trigger->>Plan: 판·모드 결정
  alt dry_run=true
    Plan-->>Trigger: 다음 판 요약 출력
  else 개발판 또는 전체 빌드
    Plan->>Build: Linux·Win64 병렬
    Build->>Build: 캐시 복원·컴파일·테스트·패키징·캐시 갱신
    Build->>MinIO: 멀티파트 업로드
    Build-->>GH: 태그·Release(다운로드 링크)
    opt 개발판(dev)
      GH->>MinIO: 5개 초과 객체 삭제
      GH->>GH: 초과 Release·태그 삭제
    end
  else main 정식판 승격
    Plan->>Promote: 개발판 존재 확인
    Promote->>MinIO: s3.copy 멀티파트 승격
    Promote->>GH: 주석 태그 vX.Y.Z·정식 Release
  end
```
