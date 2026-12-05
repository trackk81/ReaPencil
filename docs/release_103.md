# ReaPencil 1.0.3

`ReaPencil Preview`와 Maya 기본 `Viewport 2.0` 사이를 더욱 빠르고 직관적으로 오가며 작업할 수 있도록 **모든 라이트 사용(`Use All Lights`, 단축키 `7` / 전구 아이콘)** 연동 편의성을 개선한 업데이트입니다.

## 주요 변경 사항
- **`ReaPencil Preview` 전환 시 `Use All Lights` 자동 활성화**:
  - 뷰포트 렌더러를 `ReaPencil Preview`로 전환하면 해당 패널의 `displayLights`를 자동으로 `"all"`(모든 라이트 사용)로 활성화합니다.
  - 씬 열기(`SceneOpened`), 새 씬(`NewSceneOpened`), 패널 포커스(`ModelPanelSetFocus`) 시 새로 생성된 `modelPanel`도 자동으로 감지하며, `Viewport 2.0` 등 다른 렌더러로 나갔다가 다시 돌아올 때도 자동으로 `Use All Lights`를 켭니다.
- **`ReaPencil Preview` 상태에서 `Use All Lights` OFF → 순수 Viewport 2.0 즉시 전환**:
  - `ReaPencil Preview`를 유지한 채 `Use All Lights`를 끄면(`7` 단축키 또는 전구 아이콘 비활성화), ReaPencil DXR/aiToon 렌더링·Python 동기화(`on_setup`)·아웃라인 출력을 모두 생략하고 Maya 기본 `Viewport 2.0` 화면을 그대로 출력합니다.
  - 기존 GPU 캐시를 유지한 채 패스스루되므로, `Viewport 2.0`으로 빠르게 편집한 뒤 `Use All Lights`를 다시 켜면 변경 사항만 반영하고 즉시 ReaPencil 프리뷰 렌더링으로 복귀합니다.
