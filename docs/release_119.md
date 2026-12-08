# ReaPencil 1.1.9

브러시 맵 실시간 반응 속도 대폭 개선, Hypershade 드래그 드롭 자동 활성화, DX12 RTX(DLSS) 및 VP2 오목 교차선 끊김/자글거림 해결, 그리고 두께 맵 활성화 시 선폭 팽창 버그를 수정한 업데이트입니다.

## 주요 변경 사항

### 1. 램프·브러시 맵 실시간 조절 속도 최대 180배 향상 (`maya_brush_maps.py`, `preview_maps.py`, `retained_viewport.py`)
- **원인**: 램프(`ramp`) 값을 조절할 때마다 256×256(65,536개) `colorAtPoint` 샘플링을 수행하고, 전체 뷰포트 패스 및 지오메트리 재빌드를 유발해 인터랙션이 크게 지연되었습니다.
- **해결**:
  - 순수 1D/대칭형 Maya `ramp`(Type 0~5)에 고속 1D 샘플링 경로(`_sample_fast_ramp`)를 추가해 `ramp2` 기준 `232.9ms → 1.27ms`(약 183배), `ramp1` 기준 `314.5ms → 2.42ms`(약 130배)로 단축했습니다.
  - 복잡한 2D 텍스처 네트워크는 드래그 중 64×64 고속 프리뷰 후 150ms 디바운스 정밀 갱신으로 처리합니다.
  - 텍스처 속성 변경 시 지오메트리·패스를 재빌드하지 않고 GPU 텍스처만 즉시 갱신(`refresh_dirty`)하도록 최적화했습니다.

### 2. Hypershade 맵 슬롯 드래그 드롭 시 자동 체크 및 기존 맵 보존 (`brush_ui.py`, `brush_map_ui.py`)
- **원인**: Hypershade에서 브러시 맵 슬롯으로 노드를 중클릭 드래그 드롭해도 `맵 사용(Use color/width map)` 체크박스가 자동으로 켜지지 않았고, 이후 수동으로 체크하면 기존 연결 대신 새 파일 노드를 생성해 덮어썼습니다.
- **해결**:
  - `.outColor`/`.oc` 및 `.message`/`.msg` 드롭을 모두 인식하고 `connectionChange` `scriptJob`으로 자동 연결 정규화 및 체크박스 자동 활성화를 처리합니다.
  - 체크박스 수동 활성화 시에도 이미 연결된 텍스처가 있으면 새로 생성하지 않고 그대로 유지합니다.

### 3. 뷰포트 오목 교차선 자글거림·점선 끊김 해결 (`viewport_preview_toon.cpp`, `rtx_engine.h/.cpp`, `viewport_retained227.cpp`, `retained_*.ogsfx`)
- **원인**:
  - **DX12 RTX + DLSS(Quality/Balanced/Performance/UltraPerf)**: 저해상도 깊이 버퍼(`uDepthTex`)를 100% 해상도로 복원할 때 오목 교차선 경계에서 완만한 쪽 기울기만 선택하고 1-spp Halton 깊이 지터를 보정하지 않아, 저해상도 텍셀 경계마다 교차선이 주기적으로 끊어지거나 자글거렸습니다.
  - **VP2 / MSAA**: 오목하게 만나는 교차선에서는 양쪽 면이 모두 카메라 쪽으로 다가와 주변 2×2 깊이 샘플이 모두 `lineZ`보다 앞쪽에 놓이면서 픽셀이 불규칙적으로 탈락했습니다.
- **해결**:
  - DX12 RTX `RtxCompositePass`에 **오목 교차선·실루엣 보존 2D 분리형 구간 선형 깊이 복원(`interpDepth1D`)**과 **DLSS 깊이 지터(`uDepthJitter`) 보정**을 추가했습니다. (100% 네이티브 해상도·배경·재투영 프레임은 빠른 경로 유지, 얇은 겹침 메쉬 비침 0건 유지)
  - `reaPencilDraw227.mll`이 MSAA 유무와 관계없이 `planeMatrix`를 상시 전달하도록 수정하고, 6개 뷰포트 라인 셰이더에 오목 평면 밸리 검증(`concaveValleyVisible`) 및 `!hasSceneDepth` 폴백 보정을 추가했습니다.

### 4. 두께 맵(`Use width map`) 체크 시 선이 2배로 두꺼워지는 버그 수정 (`renderer.py`, `retained_viewport.py`)
- **원인**: `renderer.py`에서 CPU 프로파일 스무딩용 선폭 보정(`2×` 또는 `+2px`)이 두께 맵 활성화 시에도 적용되어, 순수 흰색(1.0) 맵을 연결해도 뷰포트 선폭이 2배(`1.5 → 3.0px`), CPU 렌더 선폭도 과도하게 두꺼워졌습니다.
- **해결**:
  - 두께 맵 활성화 조건을 CPU 프로파일 스무딩 보정에서 분리해, 흰색(1.0) 맵 연결 시 뷰포트와 CPU/Arnold 렌더 모두 원래 선폭을 정확히 유지하도록 수정했습니다.
  - 뷰포트 프리뷰에서는 CPU 스무딩 보정값이 아닌 원본 선폭(`_preview_width`)을 사용하도록 통일했습니다.

## 검증 요약 (Maya 2025 `mayapy` + NVIDIA OpenGL / DX12 RTX)
- `line02.ma` 램프 샘플링: `ramp2` `232.9ms → 1.27ms` (`max_err=0.00000`), `ramp1` `314.5ms → 2.42ms` (`max_err=0.00000`)
- `line02.ma` DX12 RTX + DLSS 67%/58%/50%/33% 및 지터 프레임: 교차선·실루엣 통과율 **100.0%** 복구, 0.05cm 얇은 겹침 메쉬 비침 **0%**
- `line02.ma` 두께 맵 ON(흰색 1.0) vs OFF: 뷰포트 `1.5px → 1.5px`, CPU `1.5px → 1.5px` 완전 일치
- 수정된 6개 `.ogsfx` 셰이더 및 `RtxCompositePass` GLSL 330 셰이더 NVIDIA OpenGL 드라이버 컴파일 통과, `reaPencilDraw227.mll` 및 `reaPencilToon.mll` 빌드 완료
