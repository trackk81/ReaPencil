# ReaPencil 1.1.7

Smooth Mesh Preview(`3`번 키)와 브러시 맵·오브젝트 교차선(Viewport Intersections)을 함께 켠 씬에서 메쉬를 편집할 때 발생하던 4가지 심각한 CPU/GPU 병목을 근본 해결한 성능 업데이트입니다.

## 주요 변경 사항

### 1. 드래그 중 오브젝트 교차선 지연(`defer_cross`)이 브러시 맵 씬에서도 정상 동작하도록 수정 (`retained_viewport.py`)
- **원인**: `retained_viewport._prepare()`의 `defer_cross` 조건에 `and not item.get('_maps_configured')`가 걸려 있어, 라인셋에 브러시 맵(`intersection` Width 맵 등)이 하나라도 설정된 씬에서는 버텍스 드래그 중 교차선 지연 최적화가 무력화되고 마우스 틱마다 전체 교차선·UV 계산이 강제 실행되었습니다.
- **해결**: `_maps_configured` 활성화 여부와 무관하게 드래그·재생 중에는 `defer_cross`가 정상 동작하도록 수정해, 드래그 중에는 교차선 비용을 `0 ms`로 유지하고 마우스 릴리스 시점에 한 번만 정확히 갱신합니다.

### 2. OpenCL 교차 삼각형 ID 직접 출력 및 `preview_maps.cross_uv()` 고속화 (`gpu_retained_kernels.py`, `gpu_geometry.py`, `gpu_paged.py`, `preview_maps.py`, `retained_viewport.py`)
- **원인**: 브러시 맵이 연결된 교차선의 UV를 보간하기 위해 `preview_maps.cross_uv()` → `closest_triangles()`가 매 갱신마다 Python에서 변형된 메쉬의 전체 버텍스·트라이앵글을 `.tolist()`로 변환해 임시 `MFnMesh`와 CPU `MMeshIntersector` BVH를 처음부터 재구축하며 프레임당 `346 ~ 377 ms`를 소모했습니다.
- **해결**: OpenCL `retained_intersections` / `retained_page_intersections` 커널이 교차 세그먼트를 생성한 정확한 삼각형 쌍(`cross_source_tris`)을 직접 출력하고, `PagedGPUScene`이 이를 증분 갱신·페이지 간 교차·툼스톤 경로까지 일관되게 유지해 `cross_sources`로 전달하도록 확장했습니다. `preview_maps.cross_uv()`는 임시 메쉬·인터섹터 생성 없이 순수 NumPy 인덱싱으로 즉시 UV를 보간합니다.

### 3. Smooth Mesh Preview(`3`번 키) `outSmoothMesh` 캐시 프로브 오작동 해결 (`gpu_viewport.py`)
- **원인**: 초기 `outSmoothMesh` 검증이 첫 버텍스 이동 시점에 지연 실행되면서 `getTriangles()`(삼각화 결과) 완전 일치를 비교했습니다. 변형된 스무스 메쉬는 쿼드 페이스 토폴로지와 버텍스 좌표가 100% 동일한데도 일부 쿼드의 내부 대각선 삼각화 방향만 바뀌면서 프로브가 영구 실패(`smooth_plug = None`)했고, 이후 매 드래그 프레임마다 캐시 없는 CPU `generateSmoothMesh()` 풀 서브디비전(`~180 ~ 200 ms`)으로 폴백되었습니다.
- **해결**: `numVertices`와 폴리곤 페이스 토폴로지(`getVertices()`의 `face_counts`/`flat`) 기준으로 검증하도록 수정해 Maya의 캐시된 OpenSubdiv `outSmoothMesh` 플러그를 정상 재사용합니다.

### 4. `preview_maps.route_edges()` 불필요한 대용량 배열 복사 제거 (`preview_maps.py`, `retained_viewport.py`)
- **원인**: `_maps_configured`가 활성화된 패스에서는 맵을 사용하지 않는 Outline/Crease 스타일도 매 프레임 `route_edges()`가 내부 템플릿 배열(`topology10`, `normal0/1`, `points`, `parameters` 등 ~100 MB) 전체를 팬시 인덱싱 복사하고, `retained_viewport`에서 `parameters`를 한 번 더 `.copy()`해 `40 ~ 45 ms`를 소모했습니다.
- **해결**: 단일 오너 전체 에지 패스의 zero-copy 처리, `bitwise_or.reduce` 기반 미사용 피처 비트 스킵, 필수 필드 한정 슬라이싱 및 스칼라 패킹(`_dynamic_zero`)을 적용했습니다.

## 성능·정확도 검증 요약 (RTX 5090 / Maya 2025, 18.6만 스무스 페이스 / 37.2만 트라이앵글 메쉬, 교차선 ON + 브러시 맵 + 스무스 프리뷰 `3`번 키 lv2)
- **`live.update()`**: `173 ~ 200 ms` → **`7.9 ~ 8.9 ms`** (**~22×**)
- **`preview_maps.route_edges()`**: `40 ~ 45 ms` → **`2.0 ~ 2.6 ms`** (**~19×**)
- **`preview_maps.cross_uv()`**: `346 ~ 377 ms` → **`7.4 ~ 7.7 ms`** (**~48×**)
- **버텍스 드래그 1프레임 합계 (`defer_cross`)**: `~580 ~ 620 ms` (≈ 1.6 FPS) → **`16.8 ~ 19.4 ms`** (≈ 55~60 FPS, **~35×**)
- **마우스 릴리스 (교차선 BVH + GPU 교차 + 맵 UV 전체 포함)**: `~580 ~ 620 ms` → **`37.6 ~ 40.5 ms`** (**~15×**)
- **정확도 검증**: 기존 `MMeshIntersector` 대비 교차선 타깃 **11,351 / 11,351 (100.00%) 일치**, UV 최대 오차 **`0.00000`**, `outSmoothMesh` vs `generateSmoothMesh` 버텍스 최대 오차 **`0.000000000000`**, 단위 테스트 **26 / 26 통과**
