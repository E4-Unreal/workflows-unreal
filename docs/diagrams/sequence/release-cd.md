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
  participant Proof as 통과 기록
  participant MinIO as NAS MinIO
  participant Notes as ue_release_notes
  participant GH as GitHub Release

  Trigger->>Plan: 판·모드·이전 태그 결정
  alt dry_run=true
    Plan-->>Trigger: 다음 판 요약 출력
  else 문서·워크플로만 변경
    Plan-->>Trigger: 개발판 생략
  else 개발판 또는 정식판
    Build->>Proof: 통과 키 조회
    Proof-->>Build: 있음 / 없음
    Plan->>Inject: ProjectVersion 주입(LABEL)
    Inject-->>Build: DefaultGame.ini 갱신
    Build->>Build: 에디터 컴파일
    opt 통과 기록 없음
      Build->>Build: NullRHI 테스트
    end
    Build->>Build: 패키징·폴더명 정규화
    Build->>MinIO: 멀티파트 업로드
      Build->>Notes: 태그·파일 정보
      Notes->>GH: 커밋 비교·PR 본문 조회
      GH-->>Notes: 릴리즈 노트·화면 비교
      Notes->>Notes: 바뀐 기준 화면 조회([screens])
      Notes-->>GH: 본문 발행 (제목=TAG)
    opt 개발판(dev)
      GH->>MinIO: keep_dev 초과 객체 삭제
      GH->>GH: 초과 Release·태그 삭제
    end
    opt [screens] 설정 (기본 브랜치)
      GH->>Build: 발행 뒤 화면 촬영 셰이더 캐시 갱신
    end
  end
```
