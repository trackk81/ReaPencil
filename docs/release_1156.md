# ReaPencil 1.1.56

## Brush Studio 1.8 내장 통합 · 도킹 지원 · 실시간 GPU 바깥 외곽선 포스트 프로세싱

Brush Studio 1.8을 ReaPencil 메뉴에 네이티브 통합하고, 레퍼런스 대응 2단계 UI와 Maya 도킹(`workspaceControl`), 그리고 실시간 뷰포트 바깥 외곽선 포스트 프로세싱을 추가한 릴리스입니다.

### 핵심 기능 및 수정

- **ReaPencil 메뉴 통합 및 아이콘 추가 (`ui.py`, `post_process.py`, `icons/`)**:
  - **ReaPencil → 포스트 프로세싱…** 및 바로 아래 **Brush Studio** 메뉴 항목에 전용 아이콘을 추가했습니다.
  - Brush Studio 1.8 전체 런타임(OSL 셰이더, Arnold 확장 DLL/MTD, UI/모델)을 `reatoon/brush_studio/`에 내장했습니다.
- **레퍼런스 대응 2단계 Brush Studio 워크플로 & Maya 도킹 (`brush_studio/src/setmodel.py`, `setpanel.py`)**:
  - 1번 창(Brush Studio 컨테이너 목록)에서 네임스페이스/레퍼런스 단위로 브러쉬 스튜디오를 관리하고, 항목 선택 또는 `Add` 시 2번 창(셋 + 소속 메시 + 4탭 상세 설정)이 열립니다.
  - 1번 창과 2번 창 모두 Maya 네이티브 `workspaceControl`로 동작하여 Attribute Editor, Outliner, 포스트 프로세싱 등 Maya UI 어디든 자유롭게 도킹·분리할 수 있습니다.
- **실시간 GPU 바깥 외곽선 포스트 프로세싱 (`viewport_preview_toon.cpp`, `post_process.py`, `toon_viewport.py`)**:
  - 기존 Arnold 전용이던 Brush Studio 바깥 외곽선(Brush Outline)을 ReaPencil 실시간 GPU 포스트 프로세싱 패스로 이전해 뷰포트에서 즉시 확인할 수 있습니다.
  - 특정 오브젝트 또는 Brush Studio 셋만 대상으로 지정할 수 있으며, **단선 / 겹선 / 러프 스케치** 프리셋, 오프셋, 선 굵기, 손 떨림, 선 끊김, 프레임 보일(다시 그리기)을 실시간 제어합니다.
  - GPU JFA 거리장 계산 시 오브젝트 내부 픽셀을 분리 처리하여 단선(한 번 그리기) 모드에서 안쪽 이중선이 그려지던 문제를 해결했습니다.
- **Brush Studio 프리뷰 정적 평가 수정 (`osl_scene_extract.py`)**:
  - `.message` 소유권 링크 및 패스스루 컨테이너 노드(`network`, `objectSet`, `transform`, 라이트)가 셰이딩 타임 의존성으로 오판되어 Brush Studio 스타일이 프리뷰에서 빠지던 문제를 수정했습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.56-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
