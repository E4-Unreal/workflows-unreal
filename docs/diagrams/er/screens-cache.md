# 공유 화면 캐시 저장 형식

```mermaid
---
title: 공유 화면 캐시 저장 형식
---
erDiagram
  LATEST_JSON ||--|| CACHE_TAR : "object"
  LATEST_JSON {
    string object "묶음 경로"
    string key "셰이더 입력 해시"
    string sha256 "묶음 해시"
    int bytes "캐시 크기 (byte)"
    float saved_at "저장 시각 (epoch 초)"
  }
  CACHE_TAR {
    file ddc "압축 없는 tar"
  }
```
