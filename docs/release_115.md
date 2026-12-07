# ReaPencil 1.1.5

하이폴리 메쉬(수십만 페이스)에서 **`Mesh > Separate`** 실행 직후 수 분~10분 이상 프리징이 발생하던 근본 원인을 해결한 긴급 성능·안정화 업데이트입니다.

## 주요 변경 사항

### 1. C++ / Python `MFnMesh::getConnectedShaders()` $O(F^2)$ 프리징 근본 해결 (`viewport_preview_toon.cpp`, `mesh_surface.py`)
- **원인**: Maya의 `Mesh > Separate` (`polySeparate -ch 1`)는 히스토리용 `groupParts.inputComponents`에 페이스 범위를 압축하지 않고 개별 페이스 엔트리(`f[0]`, `f[1]`, …, `f[N-1]`)를 그대로 기록합니다. 이 상태의 메쉬에 `MFnMesh::getConnectedShaders()`를 호출하면 Maya 내부에서 $O(F^2)$로 동작해 40만 페이스 메쉬 기준 **1회 호출에만 ~75–77초**가 소요되고, 뷰포트·라인·알파 경로에서 연쇄 호출되며 10분 이상 프리징이 발생했습니다.
- **해결**: 씬 데이터나 히스토리를 일절 수정하지 않는 순수 읽기 전용 $O(F)$ 직접 플러그 조회(`instObjGroups[inst]` / `objectGroups[k].objectGrpCompList`)로 C++(`getMeshConnectedShadersFast`) 및 Python 공용 헬퍼(`mesh_surface.connected_shaders`)를 구현해 코드베이스 전체 12곳의 `getConnectedShaders()` 호출을 전면 교체했습니다.
- 빈 슬롯·덮어씌워진 슬롯 필터링, 멀티 셰이더, 인스턴스별 셰이더, 디포머·Combine·Extract·Separate 히스토리 등 15종 엣지 케이스에서 Maya 원본 결과와 100% 동일하게 동작합니다.

### 2. Separate 직후 중복 `sync()` 제거 및 대량 페이스 셋 조회 최적화 (`toon_viewport.py`, `alpha_boundary.py`, `post_process.py`, `rtx_engine.cpp`)
- `toon_viewport.sync()` 완료 시 대기 중인 ShadingEngine 멤버 스냅샷(`_sync_pending_sg_snapshots`)을 동기화해, Separate 직후 `_flush_sg_checks()`가 방금 끝난 씬 스캔과 뷰포트 리프레시를 중복 실행하지 않도록 수정했습니다.
- `alpha_boundary.selected_meshes()` 및 `post_process.find_selected_volume_box()`에서 `cmds.sets(sg, q=True)`가 수십만 개의 페이스 문자열을 반환할 때 노드 이름을 중복 제거해 불필요한 반복 조회를 방지했습니다.
- `rtx_engine.cpp`의 non-DLSS 스텁에 누락되어 있던 `DlssFgBackend::releaseFeature()`를 보완했습니다.

## 성능 개선 요약 (Maya 2025, 43만 페이스 `TableFBXASC032cloth` 3쉘 Separate 기준)
- **C++ 전체 씬 메쉬 스캔 (`rp_toon_scan_scene_meshes`, Separate 후)**: `74,985.2 ms` → **`3.75 ms`** (**20,000×**)
- **C++ 전체 씬 메쉬 스캔 (Separate 전)**: `7.96 ms` → **`0.42 ms`** (**19×**)
- **Python 셰이더 조회 (`connected_shaders`, 40만 페이스 쉘)**: `77,420.7 ms` → **`15.96 ms`** (엔진 전용 조회 **`0.52 ms`**)
- **Alpha 의존성 스캔 (`viewport_alpha.split_dependencies`)**: `~77,421 ms` → **`0.93 ms`**
- **52만 페이스 10쉘(`CatFBXASC032Helmet`) 추가 Separate 후 전체 스캔**: **`7.50 ms`**
