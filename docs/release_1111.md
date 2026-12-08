# ReaPencil 1.1.11

Arnold `aiImage` 노드가 포함된 씬에서 타임라인 프레임을 이동하거나 셰이더 동기화가 실행될 때마다 `ValueError: too many values to unpack (expected 7)` 예외가 반복 발생하던 버그를 수정한 핫픽스 업데이트입니다.

## 주요 변경 사항

### 1. Arnold `aiImage` 노드 `place2d` 튜플 언패킹 오류 수정 (`toon_viewport.py`)
- **원인**:
  - `_evaluate_color_source()`의 `aiImage` 처리 분기가 `_apply_place2d_sample()`로 레거시 15원소 `p2d` 튜플을 전달하고 있었습니다.
  - `_apply_place2d_sample()`은 8원소(`len(params) == 8`)가 아니면 모두 7원소 튜플로 언패킹하는 `else:` 분기로 빠져, 15원소 튜플 전달 시 `ValueError: too many values to unpack (expected 7)` 예외를 발생시켰습니다.
  - 이로 인해 `aiImage`를 사용하는 씬에서 프레임을 스크러빙할 때마다 동기화가 중단되고 Script Editor에 에러가 반복 출력되었습니다.
- **해결**:
  - `aiImage` 분기에서 `_apply_place2d_sample()` 규격에 맞는 8원소 튜플 `(ss, ts, so, to, 0.0, 0.0, True, True)`를 전달하도록 수정했습니다.
  - `_apply_place2d_sample()` 역시 `len(params) >= 8`일 때 앞 8개 원소(`params[:8]`)를 안전하게 언패킹하도록 방어 처리했습니다.

## 검증 요약
- `toon_viewport.py` 구문 컴파일(`py_compile`), 7·8·15원소 `p2d` 튜플 `_apply_place2d_sample()` 검증 및 Maya 2025 실제 `aiImage` 노드의 `_evaluate_color_source()` 평가 통과
- `tests/test_updates.py` (10/10), `tests/test_post_process.py` (8/8) 통과
