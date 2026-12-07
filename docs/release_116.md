# ReaPencil 1.1.6

ReaPencil을 켠 상태에서 하이폴리 메쉬를 편집(버텍스 드래그·토폴로지 수정·UV 편집)할 때 발생하던 프레임 저하, 정적 메쉬 연필 라인 미갱신, 그리고 멀티 스레드 워커 풀 크래시(`0xC0000409`)를 근본 해결한 대규모 성능·안정화 업데이트입니다.

## 주요 변경 사항

### 1. `RtxWorkerPool` 스레드 경쟁 상태 크래시(`0xC0000409`) 근본 수정 (`viewport_preview_toon.cpp`)
- **원인**: `RtxWorkerPool::parallelFor()`에서 깨어나던 워커 스레드가 아직 작업에 진입하기 전에 `activeWorkers == 0` 조건이 조기 만족되면, 메인 스레드가 `curTask = nullptr`로 초기화하면서 뒤늦게 깨어난 워커가 빈 `std::function`을 호출해 `std::bad_function_call` (`ucrtbase.dll` `0xC0000409`) 크래시가 발생했습니다.
- **해결**: `cvWork.notify_all()` 호출 직전에 락 내부에서 `pendingWorkers = workers.size()`를 선설정하고, 작업 함수 포인터(`const std::function<void(uint32_t)>* curTask = &fn`)를 안전하게 유지해 모든 워커가 세대 작업을 완료한 뒤에만 `parallelFor()`가 반환되도록 수정했습니다.
- **검증**: 50,000회 연속 초단기 `parallelFor()` 스트레스 테스트에서 경쟁 상태·크래시 0건 확인.

### 2. 하이폴리 메쉬 편집 시 RTX 131K 오버레이 한도 제거 및 GPU 전송·BLAS 최적화 (`rtx_engine.h`, `rtx_engine.cpp`, `viewport_preview_toon.cpp`)
- **동적 오버레이 버퍼 확장 (`growOverlayBuffers`)**: 기존 131K 버텍스/트라이앵글 오버레이 한도를 초과할 때 전체 씬 `uploadScene()`으로 폴백되던 병목을 제거하고, GPU `CopyBufferRegion`으로 오버레이 꼬리 영역만 동적 확장하도록 개선했습니다.
- **DXR 1.1 BLAS `VertexCount` 고정 (`DynBlasRecord::blasVertexCount`)**: 정적/인스턴스 BLAS는 `dynVertStart`, 동적 BLAS는 `overlayVertStart`에 `VertexCount`를 고정해, 오버레이 버퍼가 확장된 이후에도 기존 BLAS `PERFORM_UPDATE` 불변식을 완벽히 유지합니다.
- **영구 매핑 스테이징 & 스크래치 재사용**: `ovIbStaging` / `ovTmStaging` 영구 업로드 버퍼와 `ovBlasScratch` 재사용을 도입하고, `beginOverlayStaging()` / `commitOverlayStaging()`을 통해 워커 풀에서 스테이징 버퍼로 직접 기록함으로써 토폴로지·버텍스 편집 시 프레임당 WDDM 메모리 할당을 제거했습니다.
- **최소 변경 버텍스 범위 업로드 & 해싱·UV 최적화**: 4-way 언롤 병렬 버텍스 해싱(`hashRawPointsFast`)을 적용하고, 부분 버텍스 드래그 시 변경된 최소 버텍스 구간만 갱신·업로드하도록 최적화했습니다. 3D 인터랙션 드래그 중 불필요한 UV 재해싱은 스로틀링하며 UV 에디터 편집 시에는 즉시 반영합니다.
- **모델링 중복 드로우 제거 및 병렬 엣지 중복 제거**: `OverlayPass::displayModeOverride()`에서 RTX/오버레이 활성 시 `kWireFrame`을 유지해 VP2 셰이딩 재평가를 방지하고, `RtxSelectionWirePass`가 `gModelingToolActive` 또는 `hiliteList` 메쉬를 중복 그리지 않도록 수정했습니다. 선택 와이어프레임 엣지 중복 제거를 64-버킷 병렬 라딕스 파티션으로 가속하고, N-gon이 섞인 메쉬에서도 트라이/쿼드 페이스는 고속 직결 경로로 추출하도록 개선했습니다.
- **`RtxEngine` 종료 안정화**: `Impl::shutdown()`에서 `FreeLibrary(hD3d12)` 호출 전 `meshLightTriBuf` 언맵·해제가 누락되어 있던 기존 결함을 함께 수정했습니다.

### 3. 정적 메쉬 버텍스 편집 시 연필 라인 고정 버그 수정 및 Python 파이프라인 최적화 (`retained_geometry.py`, `gpu_viewport.py`, `viewport.py`, `retained_viewport.py`)
- **정적 메쉬 연필 라인 실시간 반영**: `inMesh`가 연결되지 않은 정적 메쉬에 `rigid_template`이 캐시되어 있을 때 버텍스를 이동해도 연필 라인이 갱신되지 않던 문제를 해결했습니다.
  - `gpu_viewport.LiveScene.update()`가 `dirty_all` 발생 시에도 `explicit_dirty`를 생략하지 않도록 수정하고, 버텍스 편집 시 해당 메쉬를 `deformable = True`, `_has_rigid_edge_template = False`로 승격하며 `retained_normals`를 무효화합니다.
  - `retained_geometry.candidates()`가 `_deformable` 전환 시 캐시된 `rigid_template`을 즉시 제거하고, `viewport.py`에서 `pnts`/`pt`/`outMesh`/`inMesh`/`tweaks` 변경 시 `mark_deformable_node()`를 호출합니다.
- **대형 씬 선택 감시 & 불필요한 UV 재익스포트 차단**: 1,024개 초과 대형 씬에서도 현재 선택 메쉬에 `addNodeDirtyPlugCallback`을 부착해 즉시 변경을 감지하고, `alpha_boundary`/`_gpu_alpha`나 UV 브러시 맵이 비활성 상태일 때는 `uvSet` 변경에 의한 전체 메쉬 재익스포트를 건너뜁니다.
- **토폴로지 편집 툼스톤 메모리 해제**: 증분 토폴로지 편집으로 교체된 이전 메쉬 엔트리의 `_gpu_topology`, `_native_evaluated`, `faces`, `triangles`, `edge_cache`를 즉시 해제해 메모리 누적을 방지합니다.

## 성능·안정성 검증 요약 (RTX 5090 / Maya 2025)
- **437K 버텍스 / 871K 트라이앵글 오버레이 동적 확장 (`updateDynamicAndOverlay` + `growOverlayBuffers`, 구 131K 한도 초과)**: **`23.40 ms`**
- **437K 버텍스 메쉬 부분 128-버텍스 드래그 리핏 + RTX 렌더 (`beginOverlayStaging` → `renderFrame`)**: **`0.70 ms`**
- **확장 후 기존 동적 BLAS `PERFORM_UPDATE` + RTX 렌더**: **`0.82 ms`**
- **477K 버텍스 / 952K 트라이앵글 2차 토폴로지 편집 (영구 스테이징, 버퍼 재할당 0회)**: **`10.51 ms`**
- **431,600 페이스(864,514 유니크 엣지) 선택 와이어프레임 엣지 중복 제거**: `39.40 ms` → **`9.22 ms`** (**4.3×**, 결과 100% 일치)
- **`RtxWorkerPool` 50,000회 연속 병렬 작업 스트레스 테스트**: **`1,425.3 ms`**, 크래시·레이스 **0건**
