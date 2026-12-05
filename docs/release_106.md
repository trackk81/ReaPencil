# ReaPencil 1.0.6

**포스트 프로세싱 창 Maya 네이티브 도킹(`workspaceControl`)** 지원과 **`ReaPencil Preview`에서 모든 라이트 사용(`7`) 해제 시 렌더러 유지 및 라인 프리뷰 계속 표시**를 포함한 UX 개선 업데이트입니다.

## 주요 변경 사항
- **포스트 프로세싱 창 Maya 네이티브 도킹 지원 (`workspaceControl`)**:
  - 포스트 프로세싱 창을 Attribute Editor · Outliner · Channel Box처럼 Maya 어디든 드래그해 탭이나 좌/우/하단 패널로 도킹하고 경계선으로 너비/높이를 자유롭게 조절할 수 있습니다.
  - 도킹 위치를 Maya 워크스페이스에 자동 기억하며(`retain=True` + `uiScript` 복원), 창을 닫거나 다시 열 때 선택 볼륨 감지 콜백을 깔끔하게 관리합니다.
- **모든 라이트 사용(`7`) 해제 시 `ReaPencil Preview` 렌더러 유지 + 라인 프리뷰 계속 표시**:
  - `ReaPencil Preview` 모드에서 **모든 라이트 사용(`7`)**을 꺼도 Maya 상단 렌더러 메뉴가 `Viewport 2.0`으로 바뀌지 않고 **`ReaPencil Preview`에 그대로 유지**됩니다.
  - 쉐이딩만 고속 Viewport 2.0 패스로 전환되어 RTX · `aiToon` 부하를 0으로 낮추면서, **ReaPencil 라인 프리뷰 외곽선은 뷰포트 위에 계속 표시**됩니다.
  - `7` 키를 다시 켜면 RTX · `aiToon`이 즉시 복귀하며, `VRAM 해제` 모드 선택 시에도 렌더러 변경 없이 RTX GPU 메모리만 안전하게 비웁니다.
