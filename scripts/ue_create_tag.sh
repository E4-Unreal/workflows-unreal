#!/usr/bin/env bash
# 정식 Release 직전 주석 태그 vX.Y.Z 생성 스크립트 (동일 커밋 멱등, 다른 커밋 실패)
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "사용법 오류: $0 <태그 vX.Y.Z> <커밋 SHA>" >&2
  exit 2
fi

TAG="$1"
TARGET_SHA="$2"

if [[ ! "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "태그 형식 검증 실패: $TAG (vX.Y.Z 필요)" >&2
  exit 2
fi

EXISTING_SHA=""
if git rev-parse --verify --quiet "refs/tags/${TAG}^{commit}" >/dev/null; then
  EXISTING_SHA="$(git rev-parse "refs/tags/${TAG}^{commit}")"
fi

if [ -n "$EXISTING_SHA" ]; then
  if [ "$EXISTING_SHA" = "$TARGET_SHA" ]; then
    echo "태그 이미 동일 커밋 가리킴: ${TAG} -> ${TARGET_SHA}"
    exit 0
  fi
  echo "태그 충돌 실패: ${TAG} 가 다른 커밋(${EXISTING_SHA})을 가리킴 (요청: ${TARGET_SHA})" >&2
  exit 1
fi

git -c user.name="github-actions[bot]" \
    -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
    tag -a "$TAG" "$TARGET_SHA" -m "$TAG"
git push origin "refs/tags/${TAG}"
echo "정식 주석 태그 생성 완료: ${TAG} -> ${TARGET_SHA}"
