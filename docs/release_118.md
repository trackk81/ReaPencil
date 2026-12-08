# ReaPencil 1.1.8

전용 브러시 설정(Specific Brush Settings), 브러시 맵 재연결·보존, 그리고 오브젝트 삭제/숨김 이후 오브젝트 교차선 갱신 안정성을 수정한 버그 픽스 업데이트입니다.

## 주요 변경 사항

### 1. 뷰포트 일반 프리뷰에서 전용 브러시 설정이 브러시 맵 없이도 정상 적용되도록 수정 (`preview_maps.py`, `retained_viewport.py`)
- **원인**: `preview_maps.configured()`가 `brush_maps`가 연결된 경우에만 `True`를 반환하고, `expand_passes()`와 `retained_viewport`의 교차선(`cross_uv`)·선 종류(`route_edges`) 분기가 이에 의존하고 있어, 브러시 맵 없이 `전용 브러시 설정(feature_brushes)`만 켠 상태에서는 색상·선폭·선폭 배율·불투명도·대시·프로파일 등 모든 전용 브러시 값이 뷰포트에서 무시되었습니다.
- **해결**: 브러시 맵 여부(`_maps_configured`)와 전용 브러시 스타일 라우팅 여부(`_route_styles` / `preview_maps.needs_routing()`)를 분리해, 브러시 맵 유무와 관계없이 모든 선 종류의 전용 브러시 설정이 일반 프리뷰에 즉시 반영되도록 수정했습니다. 전용 브러시의 대시 길이 설정도 레거시 뷰포트 폴백 없이 유지됩니다.

### 2. 브러시 맵 삭제·연결 해제 시 전용 브러시 체크 잠금(데드락) 및 `Delete Unused Nodes` 보호 수정 (`brush_ui.py`, `line_graph.py`)
- **원인**:
  - Maya의 **Delete Unused Nodes** (`MLdeleteUnused`) / **Optimize Scene Size**가 `.message`로만 연결된 ReaPencil 브러시 맵 텍스처(`ramp`·`file` 등)를 미사용 노드로 간주해 삭제했습니다.
  - 브러시 맵이 삭제되거나 연결이 끊긴 상태에서 `전용 브러시 설정`을 껐다 다시 켜려 하면 `Brush map texture was deleted or is not connected` 경고가 뜨며 체크박스가 강제로 다시 꺼져 편집창(`▸`)을 열 수 없는 영구 잠금 상태가 발생했습니다.
- **해결**:
  - `line_graph.register()`에 Maya의 `preventMaterialDeletionFromCleanUpSceneCommand` 콜백을 등록해 `Delete Unused Nodes` 실행 시 ReaPencil에 연결된 브러시 맵 텍스처가 삭제되지 않도록 보호했습니다.
  - `set_specific(..., enabled=True)` 및 `map_fields.toggle()`에서 끊어진 맵 슬롯을 경고 후 깔끔히 초기화하여 체크가 정상 활성화되고 바로 새 맵을 연결할 수 있도록 수정했습니다.
  - `reaBrushMap_*` 속성을 처음 생성할 때 기존 JSON UUID 연결이 끊어지지 않도록 자동 마이그레이션하며, 외부에서 끊어진(`unconnected:`) 맵 슬롯이 Line Set의 다른 설정 편집까지 막지 않도록 보강했습니다.

### 3. 메시 삭제·숨김(증분 tombstone) 이후 오브젝트 교차선 활성화 시 `Invalid GPU face style assignment` 에러 해결 (`gpu_viewport.py`, `gpu_geometry.py`, `gpu_paged.py`, `renderer.py`)
- **원인**: 증분 삭제/숨김 처리 시 `gpu_viewport`가 `m['faces'] = ()`로 비우면서 `triangle_faces`와 `line_passes`를 정리하지 않아, 이후 오브젝트 교차선 ON 또는 전용 브러시 설정 갱신 시 `GPUScene.face_count`와 `face_style_ids` 길이가 불일치해 `ValueError: Invalid GPU face style assignment`가 반복 발생했습니다.
- **해결**:
  - tombstone 처리 시 `triangle_faces`·`line_passes`·`selected_edges`를 일관되게 정리했습니다.
  - `GPUScene.configure_face_styles()`가 페이지 생성 시점(삭제 전/후)과 무관하게 tombstone 메시의 페이스 스타일 길이를 `_mesh_face_offsets`에 맞춰 `-1`로 정규화하도록 수정했습니다.
  - `PagedGPUScene`에서 tombstone 메시가 교차선 페이지 활성화·페이지 간 교차(`_between`)·최종 교차 결과에 포함되지 않도록 차단해 삭제된 메시의 유령 교차선과 빈 페이지 크래시를 방지했습니다.

## 검증 요약 (Maya 2025 `mayapy` + OpenCL GPU)
- `MLdeleteUnused` 실행 시 전용 브러시 ON/OFF 모두 연결된 브러시 맵 텍스처 보존 확인
- 텍스처 삭제/연결 해제 후 전용 브러시 OFF → ON 재활성화 및 맵 재연결 정상 동작 확인
- 브러시 맵 없는 전용 브러시(오브젝트 교차선·외곽선·하드 에지)의 색상·선폭·배율·대시·불투명도 뷰포트 라우팅 정상 확인
- 메시 증분 삭제 전/후 및 전체 페이지 삭제 상태에서 교차선 ON 시 에러 0건·유령 교차선 0건 확인
