# ReaPencil 0.8.97

ReaPencil Preview의 **전반적인 뷰포트 반응 속도를 50% 이상 대폭 개선**하고, **Quad Draw · Use Default Material** 지원 및 **Arnold(`aiStandardSurface`) 메쉬 실시간 편집 동기화**를 수정했습니다.

## 주요 변경 사항

### 1. 뷰포트 반응 속도 50%+ 대폭 개선 & 메모리 3.3GB 절감 (`viewport_preview_toon.cpp`, `rtx_engine.cpp`, `toon_viewport.py`)
- **최초 렌더러 전환 (`-59.8%`, `9.00s → 3.62s`)**: 백그라운드 비동기 DXR 1.1 / DLSS 프리초기화(`rp_toon_preinit_rtx_async`), C++ 네이티브 HDR 로더, OpenMaya 고속 그래프 순회 및 텍스처 FP16(F16C SIMD) 파이프라인으로 전환 시간과 메모리 사용량(`-3.3 GB`)을 크게 줄였습니다.
- **메쉬 추가 (`-57.3%`, `0.75s → 0.32s`)**: 베이스 Static BLAS를 재구축하지 않는 증분 `OVERLAY` BLAS 경로를 도입했습니다.
- **쉐이더 할당 (`-72.1%`, `1.45s → 0.40s`)**: 전체 메쉬 쉐이더 교체 시 베이스 BLAS의 삼각형 머티리얼 인덱스만 GPU에서 패치(`RtxTriMatPatch`)합니다.
- **쉐이더 속성 실시간 수정 (`-56.3%`, `0.62s → 0.27s`)**: BVH 재구축 없이 머티리얼/텍스처 버퍼만 증분 갱신(`FAST_MAT 1ms`)합니다.

### 2. Quad Draw & Use Default Material(온리 디폴트 메테리얼) 네이티브 지원 (`viewport_preview_toon.cpp`)
- **Quad Draw 모드**: `PostToolChanged` 및 프레임 단위 `currentCtx` 감지로 Quad Draw 진입 시 `aiToon`·`aiStandardSurface`·`layeredTexture` 등의 눈부신 흰색 표현을 자동으로 Maya Viewport 2.0 네이티브 기본 회색(`kDefaultMaterial`)으로 전환합니다. 이미지 플레인과 파란 리토포 메쉬/검은 와이어프레임이 그대로 유지되며, 툴 종료 시 즉시 원래 ReaPencil Preview로 복귀합니다.
- **Use Default Material 버튼**: 각 뷰포트 패널의 `M3dView::usingDefaultMaterial()` 상태를 직접 반영하여 버튼을 켤 때만 모든 툰/RTX 쉐이더를 제거하고 전체 기본 회색 재질로 표시합니다. (와이어프레임 전용 `4`키 모드도 지원)

### 3. Arnold(`aiStandardSurface`) 메쉬 실시간 편집 동기화 수정 (`viewport_preview_toon.cpp`)
- `computeMeshPoseHash()`를 8개 샘플링에서 **전체 버텍스 64비트 고속 해시**로 교체하고, `OVERLAY` 고속 경로에서도 베이스 Static/Dynamic 메쉬의 버텍스 및 토폴로지(`numVertices`/`numPolygons`) 변경을 검증하도록 수정했습니다.
- 이제 `aiStandardSurface`가 적용된 메쉬에서 단일 버텍스 이동, 페이스 익스트루드, 베벨, 엣지 루프 추가 등 모든 편집이 DXR RTX 뷰포트에 즉시 반영됩니다.
