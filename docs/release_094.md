# ReaPencil 0.9.4 (긴급 핫픽스)

`v0.9.3`에서 실시간 뷰포트 동기화 중 `remapHsv` 노드가 포함된 씬에서 발생하던 `ValueError: too many values to unpack (expected 3)` 오류를 수정한 핫픽스 릴리스입니다.

## 수정 사항
- **`toon_viewport.py` 함수명 충돌 수정**: 신규 `rgbToHsv`/`hsvToRgb` 노드용 헬퍼가 기존 `_apply_remap_hsv_fast`가 사용하던 `_rgb_to_hsv_np` / `_hsv_to_rgb_np`를 덮어쓰던 문제를 해결했습니다(`_maya_rgb_to_hsv_np` / `_maya_hsv_to_rgb_np`로 분리).
- 전체 `toon_viewport.py` 모듈 AST 중복 함수 검사로 추가 충돌이 없음을 확인했으며, `arnol_light_all_arnold_v02.mb` 실씬에서 실시간 RTX 동기화 및 렌더링 정상 동작을 검증했습니다.
