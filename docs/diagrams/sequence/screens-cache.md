# 공유 화면 캐시 받기와 갱신

```mermaid
---
title: 공유 화면 캐시 받기와 갱신
---
sequenceDiagram
  participant PR as PR 화면 테스트
  participant Up as 캐시 갱신 (main)
  participant S3 as ue-cache 버킷
  participant Disk as 러너 로컬 캐시
  participant Ed as 에디터 컨테이너

  PR->>S3: latest.json 조회 (읽기 계정)
  alt 공유 캐시 있음
    S3-->>PR: 묶음 + SHA256
    PR->>PR: 해시 확인·풀기
  else 조회·검증 실패
    PR->>Disk: 로컬 캐시 복사
  end
  PR->>Ed: 사본으로 화면 테스트
  Note over Up,S3: 배포 발행 뒤
  Up->>S3: 셰이더 입력 키 비교
  alt 같고 7일 이내
    S3-->>Up: 갱신 생략
  else 다름·오래됨·없음
    Up->>Ed: 빌드·화면 테스트
    Ed-->>Up: 새 캐시
    Up->>Disk: 로컬 캐시 교체
    Up->>S3: 묶음 업로드 (쓰기 계정)
    Up->>S3: latest.json 교체
    Up->>S3: 옛 묶음 삭제 (최근 2개 보관)
  end
```
