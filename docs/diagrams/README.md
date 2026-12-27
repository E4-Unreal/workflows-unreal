# 구조도

## 목적

UE 5.x 컨테이너 이미지 기반으로 언리얼 C++ 프로젝트의 PR 병합 검사·자동 병합·자동화 테스트·패키징·사설 S3(MinIO) 업로드 및 릴리스를 제공하는 재사용 워크플로(`E4-Unreal/workflows-unreal`)의 구조와 실행 흐름이다.

## 구조도

### c4/

- [c4/overview.md](c4/overview.md): 언리얼 CI/CD 컨테이너 구성도 (C4)

### sequence/

- [sequence/pr-ci.md](sequence/pr-ci.md): PR 검사 및 자동 병합 흐름
- [sequence/release-cd.md](sequence/release-cd.md): 개발판·정식판 버전 주입 및 릴리스 흐름
- [sequence/screens-cache.md](sequence/screens-cache.md): 공유 화면 캐시 받기와 갱신

### er/

- [er/screens-cache.md](er/screens-cache.md): 공유 화면 캐시 저장 형식
