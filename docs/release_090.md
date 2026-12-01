# ReaPencil 0.9.0

ReaPencil Preview의 **전반적인 실시간 퍼포먼스(디폼·버텍스/토폴로지 편집·UV 편집·셰이더 편집·GPU 패스트레이싱·VP2 오버레이)를 40~69% 이상 대폭 최적화**한 대규모 성능 릴리스입니다. (Arnold 라이팅·볼륨 포그 화질 100% 유지)

## 핵심 성능 향상 (RTX 4070 · 1280×720 · DLSS-RR · 40만 폴리곤 기준)

| 워크플로우 | 최적화 전 (`tot`) | 최적화 후 (`tot`) | 개선율 | 비고 |
|---|---:|---:|---:|---|
| **4캐릭터 스킨 디폼 (130K tris)** | 14.12 ms | **7.89 ms** (최저 7.10 ms) | **-44.1%** | 영속 스레드풀 + 무복사 `getRawNormals` |
| **정적 메쉬 UV 편집 (32K tris)** | 12.16 ms | **4.96 ms** (최저 4.48 ms) | **-59.2%** | BLAS 리핏 없는 인플레이스 UV 패치 + 실시간 반영 |
| **첫 버텍스 편집 프로모션 (32K tris)** | 25.56 ms | **12.87 ms** | **-49.6%** | Overlay 전용 BLAS 분리(리그 BLAS 재빌드 제거), `rtxSync` -55% |
| **연속 버텍스 드래그 (32K tris)** | 7.76 ms | **5.37 ms** (최저 5.02 ms) | **-30.8%** | Overlay 전용 BLAS 리핏 + `renderFrame` 단일 커맨드리스트 융합 |
| **토폴로지 편집 (`polyExtrude` 32K)** | 26.11 ms | **16.41 ms** | **-37.2%** | 벌크 `MFnMesh` 추출 + 영속 스테이징 버퍼 재사용, `rtxSync` -52% |
| **셰이더 스칼라 드래그** | 7.86 ms | **5.41 ms** (최저 5.13 ms) | **-31.2%** | 무대기 머티리얼 스테이징(`rtxSync` 1.12 → **0.01 ms**, 112배) |
| **프로시저럴 램프·HSV·레이어 드래그** | 20.39 ms | **6.32 ms** (최저 6.12 ms) | **-69.0%** | 1D 램프 베이킹 + VP2 `OverlayPass` 셰이더 베이크 제거(`ov` -96%) |
| **멀티 라이트·볼륨 포그 씬 (`hardliht.mb`)** | 17.55 ms | **10.51 ms** (최저 9.79 ms) | **-40.1%** | 비편향 Stratified Ring 광원 샘플링 + spp 연동 볼륨 샘플 분배 |

## 주요 변경 사항

### 1. GPU 엔진 & 커맨드리스트 무대기(Zero-Stall) 파이프라인 (`rtx_engine.h`, `rtx_engine.cpp`)
- **무대기 머티리얼 업데이트**: 스칼라 재질 변경 시 `waitGpu()` 없이 영속 스테이징 버퍼(`matStagingBuf`)에 기록하고 `renderFrame()`의 단일 커맨드리스트에 복사 명령을 융합했습니다(`rtxSync`: `1.12 ms → 0.01 ms`).
- **Overlay 전용 BLAS 리핏 & 리그 BLAS 보존**: 정적 메쉬 편집 시 기존 리그 캐릭터의 `dynBlas`를 재빌드하지 않고(`reuseExistingDyn = true`), 편집 메쉬만 전용 `overlayBlasRecords`에서 고속 리핏합니다.
- **정적/동적 UV 전용 무-BLAS 패치 (`uvOnly` / `updateStaticVerticesRange`)**: UV 편집 시 BLAS/TLAS 리핏을 완전히 건너뛰고 버텍스 버퍼의 UV만 부분 갱신해 실시간으로 텍스처 이동이 반영됩니다.
- **영속 스테이징 버퍼 재사용**: `updateOverlay()`와 `updateDynamicAndOverlay()`에서 `matStagingBuf` 및 `ovVbStaging`을 재사용해 편집 중 Upload-heap 재할당을 제거했습니다.

### 2. CPU 메쉬 추출·디폼·VP2 오버레이 최적화 (`viewport_preview_toon.cpp`)
- **영속 워커 스레드풀 (`RtxWorkerPool`) & 무복사 법선/벌크 추출**: 매 프레임 스레드 생성/소멸을 제거하고 `MFnMesh::getRawNormals()` 무복사 경로 및 `extractMeshToRtxGroup` / `hashUvArrays`의 벌크 `.get()` 추출을 적용했습니다.
- **VP2 `OverlayPass` 불필요한 셰이더 베이킹 제거**: `objectSetOverride()`와 `displayModeOverride() → kWireFrame`을 적용해 프로시저럴 셰이더 편집 및 멀티 라이트 씬에서 VP2 오버레이 비용을 최대 96%(`11.89 ms → 0.44 ms`) 절감했습니다.

### 3. Python 셰이더 동기화 최적화 (`toon_viewport.py`)
- **스칼라 속성 고속 패치 (`_patch_pbr_scalar_spec`)**: 연결 변경이 없는 `aiStandardSurface` 스칼라 파라미터 수정 시 전체 그래프 재추출·텍스처 재디코딩을 생략합니다.
- **1D 램프 베이킹 & 단일 작업 스레드풀 스킵**: 회전 없는 U/V 램프는 1D(`256×1` / `1×256`)로 고속 베이킹하며, 작업이 1개 이하일 때 `ThreadPoolExecutor` 생성을 생략합니다.

### 4. DXR 1.1 패스트레이서 셰이더 최적화 (`rtx_pathtracer.hlsl`)
- **단일 `RayQuery` 동적 플래그 & 비트스캔 블로커**: 씬에 반투명/알파 재질이 없을 때(`sceneFlags & 1 == 0`) 하드웨어 불투명 섀도우 가속 플래그를 자동 적용하고, `firstbitlow()` 비트스캔으로 활성 라이트 블로커만 순회합니다.
- **비편향 Stratified Ring 다중 광원 샘플링 & spp 연동 볼륨 샘플 분배**: VGPR 레지스터 스필 없는 단일 루프 구조로 36개 이상의 멀티 라이트 및 볼륨 포그 씬에서도 Arnold와 동일한 비편향 화질을 유지하면서 렌더 시간을 대폭 단축했습니다.
