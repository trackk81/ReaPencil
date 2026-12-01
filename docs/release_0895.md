# ReaPencil 0.8.95

대규모 씬에서의 **오브젝트 추가·실시간 쉐이더 수정 속도(최대 13~15배)** 와 **초기 뷰포트 렌더러 전환 속도(최대 5~6배)** 를 화질 저하 없이 대폭 개선했습니다.

## 주요 변경 사항

### 1. 증분 쉐이더·메시 동기화 (오브젝트 추가 / 실시간 쉐이더 편집 가속)
- ShadingEngine별 추출 결과 캐시(`_sg_spec_cache`)와 역방향 노드 의존성 맵(`_node_to_sgs`)을 도입하여, 오브젝트를 추가·복제·삭제하거나 쉐이더 속성을 수정할 때 전체 씬의 쉐이더를 다시 평가하지 않고 **변경된 ShadingEngine만 선택적으로 재추출**합니다.
- 노드 변경 콜백 감시(`_watch_toon_nodes`)도 전체 재등록 대신 새로 추가된 노드만 증분 등록하도록 개선했습니다.
- C++ RTX 엔진에 정적 메시별 추출 지오메트리 캐시(`gRtxMeshGeomCache`)를 추가하여, 메시 1개를 추가할 때 변경되지 않은 나머지 메시의 `MFnMesh` 추출을 건너뜁니다.
- 테스트 씬(977 메시 / 127만 삼각형 / 153 SG) 기준 오브젝트 추가 시 Python `sync`가 `8.95s → 0.066s`(136배 단축), 총 추가 반응 시간이 `9.84s → 0.65~0.77s`(13~15배 단축)로 개선되었습니다.

### 2. 초기 렌더러 전환 가속 (3단계 병렬 평가 + 네이티브 C++ 이미지 가속 + SIMD FP16 업로드)
- `file+place2dTexture` / `ramp` → `remapHsv` / `remapValue` → `layeredTexture` 쉐이더 그래프를 12스레드 병렬 Wave로 사전 평가하고, 동기화 패스 내 평가 캐시(`_sync_eval_cache`)로 중복 그래프 탐색을 제거했습니다.
- 병목이던 `place2dTexture` 리샘플링(`rp_toon_resample_place2d`), `layeredTexture` 인플레이스 합성(`rp_toon_blend_layer`), `remapHsv`(`rp_toon_remap_hsv_rgba`)를 GIL 없는 네이티브 C++ 함수로 구현하여 `place2dTexture` 처리 속도를 최대 45배 단축했습니다.
- DLSS Ray Reconstruction 활성 시 불필요한 OIDN 초기화를 실제 필요 시점까지 지연(lazy init)하고, RTX 텍스처 FP32→FP16 변환 및 GPU 업로드를 **F16C SIMD + 8스레드 병렬(32장 배치)**로 가속했습니다.
- 동일 대규모 씬 기준 초기 `sync`가 `36.96s → 5.24s`(7.1배 단축), 초기 GPU 업로드+BVH가 `1.52s → 0.65s`(2.3배 단축)로 크게 줄어들었습니다.
