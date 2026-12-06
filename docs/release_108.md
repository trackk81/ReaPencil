# ReaPencil 1.0.8

**Hypershade 도킹/언도킹 시 메인 뷰포트 잠식 및 `Object 'modelPanel4' not found` 에러 근본 수정**, **`Mesh > Separate` 실행 중 프리징·병목 방지 강화**를 포함한 안정화 업데이트입니다.

## 주요 변경 사항
- **Hypershade 도킹/언도킹 시 메인 뷰포트 잠식 & `hyperShadePanel.mel line 9277` 에러 근본 수정**:
  - `ModelPanelSetFocus`, `modelEditorChanged`, `PostToolChanged`, `SceneOpened`/`NewSceneOpened`, 렌더 오버라이드 변경 콜백 등 모든 C++ Maya UI 이벤트 콜백에서 동기 `MGlobal::executeCommand` / `executePythonCommand` 호출을 완전히 제거하고 순수 C++ `M3dView` API 조회 + 단일 병합 idle 플러시(`rp_toon_flush_panel_events`)로 전환했습니다.
  - Hypershade 머티리얼 뷰어 생성 중(`modelEditor -parent $modelEditorForm`) 활성 MEL 반환값 버퍼가 `modelPanel4` / `modelPanel3`로 덮어씌워져 메인 뷰포트가 셰이더볼 뷰어로 바뀌거나 닫힐 때 삭제되던 현상을 원천 차단했습니다.
  - 포스트 프로세싱 패널의 탭 전환(`showEvent`/`hideEvent`) 중 불필요한 중복 `cmds.refresh(force=True)` 호출을 제거하고, 접기/닫기 시에만 단일 병합 타이머로 리페인트합니다.
- **`Mesh > Separate` 및 대량 메시 분리 안정화**:
  - `SeparatePolygon` 등 Maya 모델링 명령 실행 중(`waitCursor` 활성 상태) RTX 점진적 리파인 타이머 · 뷰포트 리프레시 · DLSS 프레임 생성 펌프가 `cmds.refresh(force=True)`로 재진입하지 않도록 가드를 추가하고, 메시 추가 시 리파인 쿨다운을 350ms로 확장했습니다.
  - 분리 직후 수백~수천 개 쉘이 동시 선택될 때 발생하는 병목을 제거했습니다: `find_selected_volume_box()`의 `aiStandardVolume` O(1) 조기 종료 및 64개 상한, `uvChooser` 미사용 씬의 `cmds.uvLink()` 생략, `RtxSelectionWirePass`의 O(1) Isolate 조회 및 512개 메시 상한을 적용했습니다.
