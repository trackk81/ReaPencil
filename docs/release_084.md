# ReaPencil 0.8.84

오브젝트·그룹·Display Layer를 숨기거나 다시 표시할 때 발생하던 뷰포트 프리징을 완전히 해결한 핫픽스 릴리스입니다.

## 주요 변경 사항

- **오브젝트·그룹 숨김/표시 프리징 제거 (GPU `scopeTexture` 즉시 마스킹)**:
  - `H` / `Ctrl+H` / Channel Box `Visibility` / `Shift+H` / `Ctrl+Z` 실행 시 전체 씬 지오메트리를 재구축하던 문제를 수정했습니다.
  - 이미 로드된 오브젝트와 상위 그룹의 숨김·표시는 지오메트리 재계산 없이 OpenMaya `MDagPath.isVisible()` 상태를 GPU `scopeTexture` 마스크로 즉시 반영합니다 (557개 메시 씬 기준 16~20초 → **~5~8 ms**).
  - Display Layer 가시성(`visibility` / `drawOverride`) 및 `Isolate Select` 변경도 즉시 외곽선·그림자에 반영됩니다.
  - 프리뷰 시작 시점부터 원래 숨겨져 있던 오브젝트를 새로 켤 때만 기존 캐시된 메시 익스포트를 재사용해 증분 추가 로드합니다.
- **0.8.83 기능 및 최적화 전체 포함**:
  - Arnold `aiToon` 실시간 뷰포트 면 쉐이딩 (`reaPencilToon.mll` + `ai_toon_surface.ogsfx`)
  - VRAM 절감(16-bit half-float 텍스처, 8-bit 알파 마스크) 및 렌더러 전환/씬 교체 시 GPU 메모리 자동 해제
  - 대형 씬 초기 전환 가속, 리깅 드래그 실시간 외곽선 추적, 스무스(`1`/`3`번 키) 전환 외곽선 동기화

## 설치

Windows x64 / Maya 2025용입니다. 아래 **ReaPencil-0.8.84-Maya2025-Windows-x64.zip** 전체를 풀고 `INSTALL.cmd`를 실행한 뒤 Maya를 다시 시작하세요. 기존 설치본은 ReaPencil 메뉴의 **업데이트 확인…**을 사용할 수도 있습니다. GitHub의 Source code ZIP은 설치 패키지가 아닙니다.
