# 언리얼 CI/CD 컨테이너 구성도 (C4)

```mermaid
---
title: 언리얼 CI/CD 컨테이너 구성도 (C4)
---
flowchart TB
  dev["<b>개발자</b><br/>[Person]"]
  subgraph callers["호출 저장소 [Software System]"]
    cfg["<b>ue.toml</b><br/>[Container: TOML]<br/>프로젝트·캐시·테스트 설정"]
    entry["<b>호출 워크플로</b><br/>[Container: YAML]<br/>pr·release·prune<br/>screens-cache"]
  end
  subgraph shared["workflows-unreal [Software System]"]
    ci["<b>ue-ci.yml</b><br/>[Container: Actions]<br/>PR 병합·테스트·자동 병합"]
    rel["<b>ue-release.yml</b><br/>[Container: Actions]<br/>테스트·패키징·릴리스"]
    screens["<b>ue-screens-cache.yml</b><br/>[Container: Actions]<br/>화면 셰이더 캐시 갱신"]
    prune["<b>ue-prune-dev.yml</b><br/>[Container: Actions]<br/>개발판 수동 정리"]
    scripts["<b>보조 스크립트</b><br/>[Container: Python]<br/>설정·계획·리포트·S3"]
    proof["<b>ue_test_proof.py</b><br/>[Container: Python CLI]<br/>통과 기록·조회"]
    prpass["<b>ue_pr_pass.py</b><br/>[Container: Python CLI]<br/>PR 통과 조합"]
    init["<b>ue_init_repo.py</b><br/>[Container: Python CLI]<br/>새 프로젝트 초기 도입"]
  end
  cache[("<b>러너 로컬 캐시</b><br/>[Container: Disk]<br/>DDC·UBT·통과 기록·화면 캐시")]
  e4act["<b>E4-Actions</b><br/>[External System]<br/>version·pr-ops"]
  reg[("<b>내부 레지스트리</b><br/>[External System]<br/>UE 이미지")]
  minio[("<b>NAS MinIO</b><br/>[External System]<br/>대용량 아티팩트 S3")]
  shcache[("<b>ue-cache 버킷</b><br/>[External System]<br/>공유 화면 캐시")]
  ghrel["<b>GitHub Releases</b><br/>[External System]<br/>링크·SHA256·태그"]
  ghstatus["<b>GitHub 커밋 상태</b><br/>[External System]<br/>ci-verified"]

  dev -->|PR·수동 실행| entry
  dev -->|"로그인 후 다운로드 [HTTPS]"| minio
  dev -.->|신규 도입 CLI| init
  init -.->|템플릿 생성| cfg
  init -.->|워크플로 생성| entry
  entry -->|설정 읽기| cfg
  entry -->|"호출 [workflow_call]"| ci
  entry -->|"호출 [workflow_call]"| rel
  entry -.->|"수동 호출 [dispatch]"| prune
  entry -->|"호출 [workflow_call]"| screens
  rel -.->|"발행 뒤 실행 요청 [dispatch]"| entry
  screens -->|실행| scripts
  screens -->|"키 비교·교체 [파일]"| cache
  screens -->|"키 비교·교체 [S3]"| shcache
  screens -->|"pull [Docker]"| reg
  ci -->|"읽기 [S3]"| shcache
  ci -->|실행| scripts
  rel -->|실행| scripts
  ci -->|통과 기록| proof
  rel -->|통과 조회| proof
  proof -->|"읽기·쓰기 [파일]"| cache
  ci -->|조회·기록| prpass
  prpass -->|"읽기·쓰기 [API]"| ghstatus
  prune -->|실행| scripts
  prune -->|설정 읽기| cfg
  ci -->|"마운트 [DDC·UBT]"| cache
  rel -->|"마운트 [DDC·UBT]"| cache
  ci -->|"액션 [uses @v2]"| e4act
  rel -->|"판 계산 [uses @v1]"| e4act
  ci -->|"pull [Docker]"| reg
  rel -->|"pull [Docker]"| reg
  rel -->|"멀티파트·정리 [S3]"| minio
  prune -->|"객체 삭제 [S3]"| minio
  rel -->|"생성·정리 [API]"| ghrel
  prune -->|"삭제 [API]"| ghrel
```
