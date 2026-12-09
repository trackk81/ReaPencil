# ReaPencil 1.1.14

Maya Real-Time 플레이백에서 **NVIDIA DLSS 프레임 생성(Auto / 2x~6x)** 성능과 안정성을 전면 개편하고, 뷰포트 리사이즈 시 검은 화면 버그 및 스페이스바 4분할 전환 후 FPS 급락 버그를 해결했습니다.

## 주요 변경 사항

### 1. 100% Zero-Copy GPU DLSS 프레임 생성 파이프라인 (`rtx_engine.h`, `rtx_engine.cpp`, `viewport_preview_toon.cpp`)
- **CPU 왕복 및 GPU 대기 제거**: 기존 프레임당 약 91ms를 소모하던 `glReadPixels` → CPU 업로드 → `waitGpu()` → `glTexSubImage2D` 경로를 DX12↔OpenGL 공유 텍스처(`GL_EXT_memory_object` + 타임라인 세마포어) 및 전용 DX12 FG 커맨드 리스트(`fgCmdAlloc`/`fgCmdList`) 기반 **Zero-Copy GPU** 경로로 전면 교체했습니다 (`subMs = 0.4~0.8ms`).
- **Full-Viewport FG 및 Direct RTX FG 양쪽 적용**: 볼륨 포그·카메라 DOF·포스트프로세스가 포함된 전체 뷰포트 FG와 순수 RTX 경로 모두 Zero-Copy로 동작합니다.
- **Real-Time 프레임 스킵 무한 리셋 수정**: Maya Real-Time 재생 중 정상적인 정방향/역방향 프레임 스킵(`Δframe > 2.5`)에서 매 프레임 `Reset=1`이 발생해 보간 프레임이 전혀 생성되지 않던(`gen=0`) 버그를 수정했습니다.
- **무거운 씬 `자동(Auto)` 예산 캡 및 서브프레임 페이싱 개선** (`dlss_fg.py`, `viewport_preview_toon.cpp`): 실제 프레임 렌더 시간 EMA를 반영해 서브프레임 표시 간격을 조절하고 드롭(`dropped=0`) 없이 부드럽게 출력합니다.

### 2. DLSS 프레임 생성 시 검은 화면 방지 (`viewport_preview_toon.cpp`, `rtx_engine.cpp`)
- **뷰포트 리사이즈 시 FBO 텍스처 ID 재사용 버그 수정**: 설정창 도킹/리사이즈 등으로 공유 텍스처가 재할당될 때 OpenGL이 동일한 `GLuint` ID를 재사용해도 `gFullFgZcFbo`가 새 텍스처를 반드시 다시 바인딩하도록 모노토닉 세대 번호(`generation`) 비교를 추가했습니다.
- **`DLSSG.OutputDisableInterpolation` GPU 폴백**: 컷 전환·루프 점프 등에서 DLSS-G가 보간 비활성 플래그를 세울 때 검은 화면 대신 원본 프레임을 GPU 셰이더(`decodePso`)에서 즉시 출력합니다.
- **리사이즈/멀티 패널 보호**: `setup()`에서 뷰포트 크기·패널 일치 여부를 검증하고, OpenGL 샘플러 객체(`glBindSampler`) 간섭을 차단했습니다.

### 3. 스페이스바 4분할 전환 후 92ms `OverlayPass` 급락 근본 해결 (`viewport_preview_toon.cpp`)
- **순수 OpenGL `RtxFastOverlayPass` 추가 (`~0.1ms`)**: 스페이스바 4분할 뷰포트(`top`/`front`/`side`)를 한 번 열었다 닫으면 Maya VP2가 씬의 변형 메시와 파티클 인스턴서를 전역 VP2 렌더 아이템으로 등록해 `OverlayPass`(`MSceneRender`)가 매 프레임 85~92ms씩 걸리던 문제를 해결했습니다.
- 플레이백·타임라인 스크러빙·DLSS-FG 서브프레임 중에는 순수 OpenGL 경량 오버레이(`~0.1ms`)로 그리드·카메라·라이트·로케이터·조인트·NURBS 커브를 직접 그리며, 정지 시에는 기존 Maya 매니퓰레이터/기즈모가 그대로 유지됩니다.
- `OverlayPass` 제외 마스크에도 `kExcludeParticleInstancers | kExcludeNParticles`를 추가했습니다.

## 검증 요약
- Maya 2025 네이티브 플러그인(`plug-ins/2025/reaPencilToon.mll`) 경고·에러 0건 빌드
- 단위 테스트 33/33 통과 (`test_dlss_frame_gen.py`, `test_udim.py`, `test_updates.py`, `test_post_process.py`)
- Maya 2025 실측 (`blender-5.0-splash_arnold.mb`, Real-Time 24fps):
  - 기본 UI 오버레이 ON: `FG 끄기` **8.65 → 24.0 FPS**, `FG 자동` **5.06 → 124.3~126.0 FPS** (`zc=1, dropped=0`)
  - 스페이스바 4분할 → 단일 복귀 후: `FG 끄기` **24.0 FPS**, `FG 자동` **125.5~126.0 FPS** (성능 저하 0%)
  - 연속 리사이즈 + 루프 구간 테스트: `FG 2x / 자동` 검은 프레임 **0건**, 실제 OpenGL 프레임버퍼 캡처 시각 검증 통과
