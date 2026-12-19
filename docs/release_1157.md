# ReaPencil 1.1.57

## 멀티 아웃라인 세트 · 원거리 깊이 가림/거리 비례 축소 · 라이브 뷰어 포스트 프로세싱 전체 지원 · 전체 재질 확장 · 한/영 UI 통합

Brush Outline을 오브젝트별로 분리 관리하는 **아웃라인 세트**, 원거리 선형 깊이 가림 및 **카메라 거리 비례 축소**, **라이브 뷰어(DX12) 포스트 프로세싱 전체 지원 및 메뉴 아이콘**, **Arnold/Maya 전체 재질 브러쉬 지원 확장**, **한글/영문 전체 UI 정리**를 포함한 릴리스입니다.

### 핵심 기능 및 수정

- **브러쉬 바깥 외곽선 — 멀티 아웃라인 세트 (Outline Sets) (`viewport_preview_toon.cpp`, `post_process.py`, `toon_viewport.py`, `setpanel.py`)**:
  - 포스트 프로세싱 **4. 바깥 외곽선**에 독립된 여러 세트를 생성·복제·이름 변경(더블클릭)·ON/OFF·순서 변경(`↑`/`↓`)·삭제할 수 있는 **아웃라인 세트** 목록을 추가했습니다.
  - 서로 다른 세트에 넣은 오브젝트는 외곽선이 합쳐지지 않고 각각 독립 렌더링되며, 같은 세트에 넣은 오브젝트는 통합 실루엣으로 그려집니다.
  - Brush Studio의 **현재 셋 메시 보내기** 클릭 시 해당 셋 이름으로 아웃라인 세트를 자동 생성/연결합니다.
- **원거리 선형 깊이(Linear Depth) 3D 가림 & 카메라 거리 비례 축소 (`viewport_preview_toon.cpp`, `post_process.py`)**:
  - 카메라 투영 행렬 기반 선형 깊이 비교를 적용해 원거리 줌아웃 상태에서도 뒤쪽 오브젝트의 외곽선이 앞쪽 오브젝트 위로 뚫고 나오지 않습니다.
  - 세트별 **`카메라 거리 비례 축소 (Distance Scale)`** + **`기준 거리` / `현재 거리`** 1클릭 스냅 기능을 추가해 멀어질수록 오프셋과 선 굵기가 자연스럽게 축소됩니다.
- **라이브 뷰어 포스트 프로세싱 전체 복구 & DX12 멀티 세트 브러쉬 외곽선 (`live_viewer.py`, `live_viewer.cpp`, `live_display.h`, `live_outline.h`, `live_outline.hlsl`)**:
  - 라이브 뷰어 `fx` 파일의 프레임당 float 간격 불일치(60 vs 46)를 수정해 2프레임 이상에서도 블룸·컬러 그레이딩·톤 매핑·안개·비네팅·그레인·샤픈·색수차가 모두 정상 적용되도록 복구했습니다.
  - DXR 1.1 Inline RayQuery + GPU JFA 컴퓨트 셰이더(`live_outline.dxil`)를 추가해 라이브 뷰어 실시간 프리뷰와 오프라인 PNG/EXR/MP4 출력 모두에서 멀티 아웃라인 세트·선형 깊이 가림·거리 비례 축소를 지원합니다.
  - ReaPencil 메뉴의 **라이브 뷰어** 항목 앞에 전용 아이콘([live_viewer.png](scripts/reatoon/icons/live_viewer.png))을 추가했습니다.
- **Brush Studio & ReaPencil 전체 Arnold/Maya 재질 지원 확장 (`brush_studio/src/setsource.py`, `setgraph.py`, `osl_scene_extract.py`, `shader_graph_compiler.py`, `toon_viewport.py`)**:
  - `aiMatte`, `aiFlat`, `aiToon`, `aiCarPaint`, `aiStandardHair`, `aiWireframe`, `aiShadowMatte`, `aiLayerShader`, `aiMixShader`, `aiTwoSided`, `aiSwitch`, `aiRaySwitch`, `aiPassthrough`, `aiWrite*`, `openPBRSurface`, `surfaceShader` 등 전체 Arnold·Maya 재질에 브러쉬 적용을 지원하고, OSL `Pigment` 슬라이더 드래그 시 색상이 변질되던 문제를 수정했습니다.
- **전체 메뉴 및 UI 한글/영문 로컬라이징 통합 정리 (`i18n.py`, `ui_strings.py`, `ui.py`, `post_process.py`, `brush_studio/src/setpanel.py`)**:
  - ReaPencil 메인 메뉴, 포스트 프로세싱, Brush Studio 1·2번 창, 라이브 뷰어, 업데이트 UI 전체의 한글/영문 번역을 정리하고 실시간 언어 전환을 통일했습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.57-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
