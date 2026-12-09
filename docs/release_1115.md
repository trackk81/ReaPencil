# ReaPencil 1.1.15

실시간 **3D 디스플레이스먼트 맵(UDIM · VDM · AutoBump)** 지원과 **체인 노말/범프 파이프라인**을 추가하고, 재생·타임라인 스크럽 중 **카메라 게이트(필름/해상도 게이트·게이트 마스크)** 사라짐 버그와 자유 카메라(`near=0.1`) 이동 시 **도트·노이즈 아티팩트**를 근본 해결했습니다.

## 주요 변경 사항

### 1. 실시간 3D 디스플레이스먼트 맵 & Arnold AutoBump 지원 (`toon_viewport.py`, `viewport_preview_toon.cpp`)
- **스칼라 + 벡터 디스플레이스먼트(VDM) & UDIM EXR 지원**: `shadingEngine.displacementShader`에 연결된 `displacementShader` · `aiDisplacementShader` · `aiVectorMap`(Object / Tangent / World 공간)과 부호 있는 FP16 EXR UDIM 타일을 실시간으로 로드합니다.
- **실제 3D 지오메트리 변위 + 적응형 Phong 곡면 세분화**: UV/UDIM 심 크랙 방지 웰딩과 변위 후 면적 가중 스무스 노말 재계산을 적용해 실루엣과 그림자까지 실제 3D 입체로 표현하며, 저폴리 메시(`aiSubdivType` / `aiSubdivIterations` 포함)에는 자동으로 Phong 곡면 1→4 세분화를 수행합니다.
- **애니메이션 메시 고속 FMA 업데이트**: Alembic·스킨 등 변형 애니메이션 메시도 초기 추출 시 변위량을 캐싱해 재생 중 프레임당 `<0.1ms` FMA 연산으로 실시간 변위를 유지합니다.
- **Arnold `aiDispAutobump` 자동 합성**: `aiDispAutobump`이 활성화된 메시는 디스플레이스먼트 맵에서 마이크로 디테일 노말을 생성해 기존 `normalCamera`와 UDIM 타일별로 RNM 합성합니다.

### 2. 노말맵 & 범프 파이프라인 보강 (`toon_viewport.py`, `rtx_pathtracer.hlsl`, `ai_toon_surface.ogsfx`)
- **체인 노말/범프(`aiNormalMap -> aiBump2d.normal`) 지원**: 노말맵 위에 범프맵이 연쇄 연결된 머티리얼 그래프를 재귀 평가해 **RNM(Reoriented Normal Mapping)**으로 정밀 합성합니다.
- **`aiBump3d` 지원 및 `aiNormalMap` 속성 완전 반영**: `invertX` / `invertY` / `invertZ` / `colorToSigned` 옵션을 반영하고, Arnold `aiBump2d.bumpHeight`의 물리 기울기 스케일을 보정했습니다.
- **미러 UV 비트랜전트 방향(`bSign`) 수정**: DXR 패스트레이서(`rtx_pathtracer.hlsl`)와 VP2 셰이더(`ai_toon_surface.ogsfx`) 모두에서 미러 UV 메시의 노말 방향 반전 현상을 수정했습니다.

### 3. 재생/스크럽/DLSS-FG 중 카메라 게이트·게이트 마스크 사라짐 수정 (`viewport_preview_toon.cpp`)
- **순수 OpenGL 2D 카메라 게이트 패스 추가 (`~0.1ms`)**: 재생·타임라인 스크럽·DLSS 프레임 생성 서브프레임 중 실행되는 `RtxFastOverlayPass`에서 `MFnCamera::getViewingFrustum` / `getRenderingFrustum` 기반으로 **Resolution Gate · Film Gate · Gate Mask(색상/불투명도) · Safe Action · Safe Title**을 Maya 네이티브와 픽셀·색상 오차 없이 렌더링합니다.
- `Show -> HUD`(`kExcludeHUD`) 토글과 일치하도록 처리하고, 그리드·카메라·라이트·로케이터를 모두 숨긴 뷰포트에서도 게이트가 생략되지 않도록 `skipEmptyOv` 조건을 보완했습니다.

### 4. 카메라 이동·재생·스크럽 노이즈 개선 및 `near=0.1` 도트 아티팩트 해결 (`rtx_engine.h`, `rtx_engine.cpp`, `rtx_pathtracer.hlsl`, `rtx_denoise.hlsl`, `viewport_preview_toon.cpp`)
- **카메라 상대 FP64 레이 역투영(`invViewProjRel` + `gCamRayOrigin`)**: `persp` 등 `near=0.1` 카메라로 자유 이동 시 FP32 역행렬 정밀도 손실로 10×10 픽셀 단위로 도트/블록화되던 아티팩트를 완전히 제거했습니다.
- **오브젝트·변형 모션 벡터 & Reversed-Z DLSS-RR 깊이 버퍼**: 변형 버텍스(`t17` `gPrevDynVertices`)와 인스턴스 이전 행렬(`t18` `gPrevInstanceWorld`)로 정확한 모션 벡터를 생성하고 Reversed-Z(`DepthInverted`) 깊이를 DLSS Ray Reconstruction에 전달합니다.
- **스크럽 DOF 스노우스톰 방지 · Bayer 블루노이즈 · 볼륨 포그 시간축 재투영**: 타임라인 스크럽 시 물리 DOF 대신 무노이즈 GPU 보케 Post-DOF로 자동 전환하고, 시공간 Bayer 블루노이즈 RNG 및 볼륨 포그 시간축 재투영(`Mode 0x380`)을 적용했습니다.

## 검증 요약
- Maya 2025 네이티브 플러그인(`plug-ins/2025/reaPencilToon.mll`) 및 DXR 1.1 셰이더(`rtx_pathtracer.dxil`, `rtx_denoise.dxil`) 경고·에러 0건 빌드
- 단위 테스트 전 스위트 통과 (`test_displacement_normal_gate.py`, `test_rtx_motion_vectors.py`, `test_dlss_frame_gen.py`, `test_udim.py`, `test_post_process.py`, `test_updates.py` 등)
- Maya 2025 실측 (`blender-5.0-splash_arnold.mb`, Real-Time 24fps, UDIM 3D 디스플레이스먼트 + 게이트 마스크 활성 상태):
  - 실시간 재생: `FG 끄기` **24.00 FPS**, `FG 자동` **118.09 FPS** (`ov=0.10ms`)
  - 스페이스바 4분할 → 단일 복귀 후: `FG 끄기` **24.01 FPS**, `FG 자동` **118.04 FPS** (성능 저하 0%)
  - 움직임 화질: 순수 DLSS-RR 재생 **38.66 dB**, 오빗 **33.02 dB**, 타임라인 스크럽 **32.59 dB**
  - 시각 검증: 게이트 마스크 정지/스크럽/DLSS-FG 픽셀·색상 100% 일치, 저폴리 20×14 구체 Phong 세분화 3D 디스플레이스먼트 실루엣·그림자 및 체인 노말맵 확인
