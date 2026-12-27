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
  participant Screens as screens-cache
  participant Key as 캐시 키
  participant Editor as 에디터 화면 테스트

  Trigger->>Plan: 판·모드·이전 태그 결정
  alt dry_run=true
    Plan-->>Trigger: 다음 판 요약 출력
  else 문서·워크플로·파이썬 도구만 변경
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
      GH->>MinIO: 업로드 파일 확인
      Build->>Notes: 태그·파일 정보
      Notes->>GH: 커밋 비교·PR 본문 조회
      GH-->>Notes: 릴리즈 노트·화면 비교
      Notes->>Notes: 바뀐 기준 화면 조회([screens])
      Notes-->>GH: 본문·콘솔 링크 발행 (제목=TAG)
    opt 개발판(dev)
      GH->>MinIO: keep_dev 초과 객체 삭제
      GH->>GH: 초과 Release·태그 삭제
      GH->>MinIO: 릴리스 없는 폴더 삭제(24시간 경과)
    end
    opt [screens] 설정 (기본 브랜치)
      GH-)Screens: publish 가 screens-cache.yml 실행 요청
      Note over Trigger,GH: 릴리스 종료
      Screens->>Key: 셰이더 입력 해시 비교
      alt 같고 7일 이내
        Key-->>Screens: 최신, 갱신 생략
      else 다르거나 오래됨
        Key-->>Screens: 갱신 필요
        Screens->>Editor: 빌드·화면 테스트
        Editor-->>Screens: 새 캐시
        Screens->>Key: 캐시 교체 뒤 키 저장
      end
    end
  end
```
