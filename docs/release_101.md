# ReaPencil 1.0.1

초대형 씬 재생 중 변형 메시(`FAST_UPDATE`)·초기 동기화·DXR 셰이더 파이프라인을 대폭 가속하고, `samplerInfo` 노드 그래프(`facingRatio` 개별 채널 연결 및 `pointObj/pointWorld` 좌표 마스크)의 Arnold 일치도를 개선한 업데이트입니다.

## 주요 변경 사항
- **재생 중 변형 메시(`FAST_UPDATE`) 및 DXR TLAS 인플레이스 리핏 가속 (약 20배 단축)**:
  - `extractDynamicBlasMesh()`가 병렬 워커에서 DXR 버텍스/노멀을 직접 패킹해 L1 캐시 효율을 높이고 중복 스테이징 복사를 제거했습니다.
  - 인스턴스 수가 동일한 프레임에서는 `D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PERFORM_UPDATE` 인플레이스 TLAS 리핏을 수행하고, 정적 디포머·오브젝트 캐싱을 강화했습니다 (`fsf_ep01_c047_ani_v01_r04.mb` 기준 `FAST_UPDATE` `17–19 ms → 0.7–0.9 ms`, `setup()` `38–40 ms → 4.4–5.9 ms`).
- **초기 씬 동기화 및 텍스처 베이크 C++ 멀티스레드 이관**:
  - 16스레드 스레드 안전 워커 풀(`RtxWorkerPool`)로 `rp_toon_set_texture`, 리샘플링, `remapHsv` (RGB/RGBA), `remapValue`, u8 디코딩을 병렬화했습니다.
  - 네이티브 C++ 씬 메시 스캐너(`rp_toon_scan_scene_meshes()`)를 추가해 Python 초기 메시/셰이딩 그룹 순회 비용을 대폭 줄였습니다.
- **DXR 패스트레이서 셰이더 및 VP2 오버레이 최적화**:
  - 불투명 전용 섀도우 `RayQuery` 패스트패스, 다중 광원 간접 바운스용 Weighted RIS(단일 섀도우 레이), 재생 중 SSS/섀도우/SphQuad 캡을 적용했습니다.
  - VP2 `OverlayPass`의 불필요한 딥 카피를 제거하고 선택 와이어프레임이 비어 있을 때 드로우 패스를 건너뜁니다.
- **`samplerInfo` 노드 그래프 및 `remapHsv` 정확도 수정**:
  - `remapHsv`, `remapColor`, `luminance`, `reverse`, `setRange`, `clamp`, `aiRange`가 복합 플러그(`color`/`value`/`input`)뿐 아니라 `colorR/G/B`, `inputX/Y/Z` 등 개별 채널 연결(`samplerInfo.facingRatio → remapHsv.colorR/G/B → luminance → transmission` 등)도 실시간 DXR 동적 LUT로 정확히 추출하도록 일반화했습니다.
  - `samplerInfo` 출력 플러그를 `facingRatio`, `flippedNormal`, `pointWorldX/Y/Z`, `pointObjX/Y/Z`로 정확히 분기하고, `pointWorld/pointObj` 좌표 마스크(`remapValue`/`aiRange`/`setRange`)를 HLSL 선형 투영 1D LUT로 지원했습니다.
  - `multiplyDivide` / `gammaCorrect`의 동적 체인 패스스루 및 `remapHsv`의 `V == 0` 엣지 케이스(`outputMin`/커브 `V(0) > 0`)를 C++/Python 양쪽에서 수정했습니다.
