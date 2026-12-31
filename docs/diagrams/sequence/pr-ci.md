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
  participant Py as test-python
  participant Merge as pr-merge
  participant Proof as 통과 기록
  participant Status as 커밋 상태

  Dev->>PR: PR 생성·수정·초안 해제
  PR->>Prep: 제목·Draft 검증
  Prep-->>PR: base_sha, head_sha
  PR->>Plan: 통과 조합 조회
  Plan->>Status: ci-verified 읽기
  Status-->>Plan: head·base·워크플로
  alt 같은 조합 통과
    Plan-->>PR: 검사 생략
  else 기록 없음·불일치
    PR->>Plan: 병합·ue.toml 검증
    Plan-->>PR: 설정·이미지 태그
    opt 문서만 변경이 아니고 [python] 설정
      PR->>Py: base+head 머지
      Py-->>PR: 테스트 결과 요약
    end
    Note over Plan,Test: 문서만 변경이면 test job 모두 생략
    PR->>Test: base+head 머지·LFS·서브모듈
    Test->>Test: 컴파일·NullRHI 테스트
    Test->>Proof: 통과 키 저장
    opt [screens] 설정 (win64)
      Test->>Test: 화면 테스트(엔진 비교)·결과 판정
    end
    Test-->>PR: JUnit 리포트·요약
  end
  alt 초안
    PR->>Status: ci-verified 기록
  else 초안 아님
    PR->>Merge: App 토큰 squash 병합
    alt main 먼저 이동
      Merge-->>PR: dispatch 재검사
    else 병합 성공
      Merge-->>Dev: main 반영 완료
    end
  end
```
