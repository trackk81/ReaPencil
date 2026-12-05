# ReaPencil 1.0.7

**외곽선 이펙트 합성 순서 개선(Fog · DOF · 포스트 프로세싱 · DLSS 프레임 생성 통합)**, **볼륨 박스 빈 배경 렌더링 및 실루엣 선택선**, **도킹 패널 최소화 검은 영역 수정**, **Isolate Select 및 Hypershade 안정화**를 포함한 업데이트입니다.

## 주요 변경 사항
- **ReaPencil 외곽선 합성 순서 개선 + 토글 옵션 (`이펙트 이전 외곽선 적용`)**:
  - 기본 상태에서 ReaPencil 외곽선이 볼륨 포그, 카메라 DOF(보케 흐림), 포스트 프로세싱, 풀-뷰포트 DLSS 프레임 생성 **이전에** 합성되어, 3D 메시와 함께 자연스럽게 포그에 묻히고 DOF로 흐려지며 DLSS 프레임 생성 보간에도 어긋나지 않습니다.
  - 리깅 컨트롤러 · 조인트 · 라이트 · 그리드 · 선택 와이어프레임 · HUD는 이펙트 이후에 선명하게 유지됩니다.
  - 기존 동작을 원할 경우 **ReaPencil Preview Settings** 또는 **포스트 프로세싱 창**의 `이펙트 이전 외곽선 적용` 옵션으로 언제든 전환할 수 있습니다.
- **선택된 볼륨 메시(`aiStandardVolume`) 실루엣 외곽선 전용 표시**:
  - 세분화가 많은 볼륨 박스/스피어를 선택해 포스트 프로세싱을 조절할 때 내부 와이어프레임이 볼륨을 가리지 않도록, 시점 기준 외곽 실루엣과 날카로운 모서리만 표시합니다.
- **빈 배경 위 `aiStandardVolume` 볼륨 박스 정상 렌더링**:
  - 볼륨 박스 뒤에 3D 오브젝트가 없는 빈 뷰포트 배경 영역에서도 DXR 볼륨 레이가 `gAccumVolFog` 및 깊이 인식 디노이저를 거쳐 정상적으로 렌더링됩니다.
- **도킹된 포스트 프로세싱 패널 최소화/접기 시 검은 영역 수정**:
  - 전체 화면 GL 패스(`ClearBackground`, `RtxComposite`, `RtxVolFog`, `CameraDof`, `PostProcess`)에 `glViewport`와 `GL_SCISSOR_TEST` 상태를 명시하고, `workspaceControl`의 레이아웃 속성과 접기/펼치기 리프레시를 보강했습니다.
- **Isolate Select 완벽 수정 및 Hypershade 호환성 보강**:
  - Maya 2025에서 `MFrameContext::renderingDestination()`이 `"hyperShadePanel1"` 등을 반환해도 실제 `modelPanel` / `active3dView`의 Isolate Select 상태를 안정적으로 유지하도록 수정했습니다.
  - 리깅 캐릭터, 이동/변형된 메시, 볼륨 박스(`gRtxDynBindings` / `gRtxOverlayDynBindings`)까지 Isolate Select 시 즉시 숨겨지며, 정적 BLAS 숨김도 DXR 1.1 스펙에 맞는 유한 `(0,0,0)` 퇴화 삼각형으로 처리합니다.
  - 포스트 프로세싱 `workspaceControl` 생성/편집 시 Maya MEL `setParent`를 보존하고, Hypershade 등 비-`modelPanel` 대상이 뷰포트 오버라이드 감시에 등록되지 않도록 보호했습니다.
