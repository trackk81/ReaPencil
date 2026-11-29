# ReaPencil 0.8.83

일반 **ReaPencil Preview**에 Arnold `aiToon` 실시간 뷰포트 면 쉐이딩을 추가하고, 대형 씬의 VRAM 사용량·초기 전환 속도·리깅/선택 인터랙션·뷰포트 프레임을 대폭 최적화했습니다.

## 주요 변경 사항

- **Arnold `aiToon` 실시간 뷰포트 면 쉐이딩 (`reaPencilToon.mll` + `ai_toon_surface.ogsfx`)**:
  - MtoA `drawdb`와 충돌하지 않는 `MRenderOverride` 구조로 ReaPencil은 외곽선만, `reaPencilToon`은 면 쉐이딩만 전담합니다.
  - 직접 `aiToon` 및 스튜디오 레이어드 네트워크(`aiMatte` → `aiLayerRgba` / `aiLayerShader`)의 베이스/섀도우 톤맵, 이방성 GGX 스페큘러, 림/오버블렌드 레이어, `samplerInfo.facingRatio` 램프, 3D 투영(`projection` + `place3dTexture`), 투명/유리 패스, 디렉셔널 라이트 실시간 그림자를 지원합니다.
  - `Renderer → ReaPencil Preview □` 옵션창에서 `aiToon` 면 쉐이딩, 그림자 ON/OFF 및 해상도(1024/2048/4096)를 즉시 전환할 수 있습니다.
- **VRAM 대폭 절감 및 자동 해제**:
  - 2D 텍스처 16-bit half-float(`kR16G16B16A16_FLOAT`), 1채널 `kR8_UNORM` 알파 마스크, 동일 소스 텍스처 중복 제거, OpenCL 페이지 자동 해제를 적용했습니다.
  - Viewport 2.0 / Arnold 등 다른 렌더러로 전환하거나 씬을 열/새로 만들 때 ReaPencil + `aiToon` GPU 리소스를 자동으로 즉시 해제합니다.
- **대형 씬 초기 전환 가속 및 프리징 제거**:
  - 오브젝트/버텍스 선택 시 셰이더볼·혼합 페이스 셰이딩엔진으로 발생하던 선택 프리징을 해결했습니다.
  - 리깅 컨트롤러·조인트 드래그(Parallel Evaluation Mode 포함) 시 외곽선이 실시간으로 따라오며, 이전 포즈 교차선 잔상을 제거했습니다.
  - 뷰포트 교차선 기본값을 OFF로 전환(옵션창에서 언제든 토글 가능, 최종 CPU/Arnold 렌더는 무영향)하고, 텍스처 디코딩·에지 후보 계산을 멀티스레드 병렬화해 대형 씬 초기 전환 시간을 크게 줄였습니다.
  - 드래그 중 섀도우맵 갱신 유예, C++ 정적 프레임 Python 호출 제거, `MRenderItem` 증분 갱신, 평탄 대각선 에지 제거, 셰이더 하드웨어 8× Aniso·4-tap PCF 경량화를 적용했습니다.
- **스무스 메시(`1`/`3`번 키) 전환 외곽선 동기화 수정**:
  - `displaySmoothMesh` 변경 시 일반 메시 감시가 누락되던 `kWorld` 필터 버그를 수정해 스무스 ON/OFF 전환 즉시 외곽선이 메시에 정확히 맞춰 갱신됩니다.

## 설치

Windows x64 / Maya 2025용입니다. 아래 **ReaPencil-0.8.83-Maya2025-Windows-x64.zip** 전체를 풀고 `INSTALL.cmd`를 실행한 뒤 Maya를 다시 시작하세요. 기존 설치본은 ReaPencil 메뉴의 **업데이트 확인…**을 사용할 수도 있습니다. GitHub의 Source code ZIP은 설치 패키지가 아닙니다.
