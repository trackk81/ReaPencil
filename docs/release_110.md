# ReaPencil 1.1.0

대규모 애니메이션 씬(8,500+ 메시, 238만 트라이앵글, 320+ 스킨 클러스터)에서의 **ReaPencil 라인(Lines ON) 재생 프리징 문제를 근본적으로 해결**하고, **DX12 RTX 툰/PBR 및 DLSS Frame Generation 재생 성능을 대폭 가속**한 대규모 최적화 업데이트입니다.

## 주요 변경 사항

### 1. ReaPencil 라인(Lines ON) 대형 씬 최적화 (~58배 재생 가속)
- **스킨드 메시 오탐 토폴로지 리빌드 차단 (`viewport.py`)**:
  - 타임라인 이동/재생 시 스킨드 메시에서 `MPolyMessage.addPolyTopologyChangedCallback`이 매 프레임 오탐 발화되어 전체 씬을 20초씩 재구축하던 문제를 수정했습니다. 실제 `(정점, 폴리곤, 에지)` 수 변화가 없을 때는 일반 변형 갱신만 수행합니다.
- **C++ 고속 에지 변환 & Crease 판정 (`reaPencilDraw227.mll`)**:
  - 강체 애니메이션 메시용 `rt_transform_edges` (C++ 4×4 행렬 + 3×3 여인수 노멀 변환)와 변형/비균일 스케일 메시용 `rt_edge_positions_crease` (C++ Newell 폴리곤 노멀 + Crease 각도 판정)를 추가했습니다.
  - 기본 스타일(`crease=40°`)에서도 동적 메시 100%가 C++ 고속 경로를 타도록 개선했습니다.
- **정적/동적 블록 분리 및 OGSFX 셰이더 캐싱 (`retained_viewport.py`, `viewport_retained227.cpp`)**:
  - 정적 배경 메시와 동적 애니메이션 메시를 별도 리테인드 블록으로 분리해, 재생 중 정적 메시를 100% GPU `rt_reuse`로 재사용합니다.
  - 스타일별 컴파일된 `MShaderInstance`를 `std::shared_ptr` 캐시로 공유하고, `submit()` 내부 중복 `_set_style()` 호출을 제거해 프레임당 드로우 아이템/셰이더 오버헤드를 대폭 줄였습니다.
- **애니메이션 Visibility GPU 토글 및 재생 중 교차선 자동 지연 (`maya_scene.py`, `view_scope.py`)**:
  - 애니메이션 `.visibility` 키가 걸린 메시를 초기 익스포트에 포함해 `rt_scope` GPU 텍스처로 1ms대에 가시성을 전환(리빌드 0회)합니다.
  - 타임라인 재생/스크럽 중 OpenCL 교차선 계산을 자동 지연하고 재생 정지 시 자동으로 플러시합니다.
  - `PackedPolygons` / NumPy `material_ids` / 셰이더 조회 공유 및 콜백 경량화로 초기 활성화 시간(-28%)과 등록 콜백 수(-37%)를 줄였습니다.

### 2. DX12 RTX 뷰포트 & DLSS Frame Generation 대형 씬 가속
- **DX12 메가씬 재생 2.5배 가속 (`rtx_engine.cpp`, `viewport_preview_toon.cpp`)**:
  - 동적 스킨드/애니메이션 메시 동기화, TLAS/BLAS 갱신, 텍스처 및 DLSS-FG 2x 파이프라인 오버헤드를 대폭 절감했습니다.
- **반투명 툰 셰이더 G-Buffer 정합성 수정 (`rtx_pathtracer.hlsl`)**:
  - 반투명 툰 표면(예: 발광/반투명 검신)이 뒤쪽 PBR 표면을 통과할 때 알베도·거칠기·깊이 가이드를 보존하도록 수정해 DLSS-RR/디노이저 환경에서도 100% 시각적 일관성을 유지합니다.

## 실측 성능 (Maya 2025, RTX 4070, 8,504 메시 / 238만 트라이앵글 / 320 `skinCluster`)
- **Lines ON 타임라인 재생**: ~19,500 ms (0.05 FPS) → **339.4 ms (2.9 FPS)** — **~58배 가속** (`prepare_ms` 19,500 ms → **121.1 ms**, 리빌드 0회)
- **Lines ON 카메라 오빗 (377만 세그먼트)**: **22.9 ms (43.6 FPS)** (최대 스파이크 167.8 ms → 37.7 ms)
- **Lines OFF 타임라인 재생 (FG OFF)**: 315.9 ms → **124.0 ms (8.1 FPS)** — **2.5배 가속** (네이티브 VP2 191.3 ms 대비 1.5배 빠름)
- **Lines OFF 타임라인 재생 (DLSS-FG 2x)**: **~14.1 체감 FPS** (`gen=14, presented=14, dropped=0`)
- **Lines OFF 카메라 오빗 / 정지 수렴**: **15.4 ms (64.8 FPS)** / **8.54 ms (117.1 FPS)**
