# PR 검사 및 자동 병합 흐름

```mermaid
---
title: PR 검사 및 자동 병합 흐름
---
sequenceDiagram
  participant Dev as 개발자
  participant PR as pr.yml
  participant Prep as pr-prepare
  participant Plan as plan
  participant Test as test-linux / win64
  participant Shot as 화면 촬영
  participant Py as test-python
  participant Merge as pr-merge
  participant Proof as 통과 기록

  Dev->>PR: PR 생성·수정
  PR->>Prep: 제목·Draft 검증
  Prep-->>PR: base_sha, head_sha
  PR->>Plan: 병합·ue.toml 검증
  Plan-->>PR: 설정·이미지 태그
  opt 문서만 변경이 아니고 [python] 설정
    PR->>Py: base+head 머지
    Py-->>PR: 테스트 결과 요약
  end
  Note over Plan,Test: 문서만 변경이면 test job 모두 생략
  PR->>Test: base+head 머지·LFS·서브모듈
  Test->>Test: 컴파일
  par 테스트
    Test->>Test: NullRHI 테스트
  and [screens] 설정 (win64)
    Test-)Shot: 빌드 완료 표시
    Shot->>Shot: 작업 폴더 사본에서 촬영
    Shot-->>Test: 화면·종료 코드
  end
  Test->>Proof: 통과 키 저장
  opt [screens] 설정 (win64)
    Test->>Test: 기준 화면 비교
  end
  Test-->>PR: JUnit 리포트·요약
  PR->>Merge: App 토큰 squash 병합
  alt main 먼저 이동
    Merge-->>PR: dispatch 재검사
  else 병합 성공
    Merge-->>Dev: main 반영 완료
  end
```
