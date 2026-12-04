# ReaPencil 0.9.8

초대형 프록시 씬(3,500만+ 삼각형) 실시간 RTX 렌더링 지원, 다중 인스턴스 `aiStandIn` 누락 수정, `.ass` 내부 Arnold 셰이더 그래프(`remapHsv`·`lambert`·`layer_rgba`) 패리티 개선 및 대형 메시 크래시 수정 릴리스입니다.

## 수정 및 추가 사항
- **초대형 프록시 씬(3,500만+ 삼각형 / 1,000+ 텍스처) 실시간 RTX 아키텍처 개선**:
  - `RtxVertex` 구조체를 40B → 28B(Octahedral SNORM16 노멀, FP16 UV1)로 압축하고, C++ 측 프록시 지오메트리 제로-카피 참조(`extGeom` / `rp_toon_rtx_proxy_reuse_asset`)를 도입해 대용량 `.ass` 씬의 RAM 피크를 대폭 절감했습니다.
  - 128MB 청크 스트리밍 GPU 업로드와 단일 공유 스크래치 기반 순차 DXR 1.1 BLAS 빌드 및 하드웨어 컴팩션(`COMPACT`)을 적용했습니다.
  - 24비트 `InstanceID` 한계(1,677만 삼각형 오버플로)를 제거하고 32비트 `StructuredBuffer<uint> gInstanceFirstTri (t12)`를 도입해 최대 42.9억 삼각형을 지원하며, Bindless 텍스처 상한을 512 → 2,048개로 확장했습니다.
- **인스턴스 `aiStandIn` / `gpuCache` / `mayaUsdProxyShape` 다중 배치 누락 수정**:
  - `proxy_scene_signature()`와 `sync_proxies_to_cpp()`에서 `allPaths=True`로 모든 인스턴스 DAG 경로를 수집하도록 수정해, 동일 `.ass`를 수백 개 인스턴스로 배치한 배경 씬에서도 에셋은 1회만 로드하고 모든 인스턴스를 DXR 1.1 TLAS에 빠짐없이 렌더링합니다.
- **Arnold `.ass` 내부 셰이더 그래프 패리티 확장**:
  - Maya `remapHsv`가 내보내는 `color_convert`(RGB↔HSV), `range`(컴포넌트 서브링크 `input.r/.g/.b`), `ramp_float`(채널별 `comp` 링크 및 `u`/`v` 타입), `complement`, `color_correct` 확장 파라미터를 완전 지원합니다.
  - `layer_rgba`에 `hard_light`·`overlay`·`soft_light`·`exclusion`·`difference`·`divide`·`color_dodge`·`color_burn` 블렌드 모드와 `mix` 채널 선택을 추가하고, `lambert`·`toon`/`aiToon` 셰이더도 그래프 평가를 거치도록 통합했습니다.
  - `.ass` 내부 `image`의 `color_space="auto"`가 8비트 PNG/JPG에서 linear로 오인되던 문제를 sRGB(EXR/HDR은 linear)로 디코딩하도록 수정했습니다.
- **대형 메시 `getRawNormals` 범위 초과 크래시(`0xC0000005`) 수정**:
  - `extractMeshToRtxGroup` 및 `updateDynamicVerts`에서 `MFnMesh::getRawNormals()` 버퍼 크기(`numNormals`) 검증을 추가해 공유 노멀 메시에서의 메모리 접근 위반을 방지했습니다.
