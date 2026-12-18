# ReaPencil 1.1.54

## Brush Studio 실시간 라이트 회전 추적 · `aiBrushUnifiedShadow` 통합 그림자 지원

Brush Studio의 라이트 회전·이동에 따른 빗금·하이라이트 실시간 반응과, Brush Studio 1.8의 통합 그림자(`aiBrushUnifiedShadow`) 셰이더 지원을 추가한 릴리스입니다.

### 핵심 수정

- **Brush Studio 라이트 회전·이동 실시간 추적 (`toon_viewport.py`, `osl_scene_extract.py`)**:
  - `_register_sg_upstream`에 OpenMaya 2 기반 명시적 입력 플러그 BFS와 DAG 상위 `transform` 추적(`_xform_to_sgs`)을 적용하여, `network` / `objectSet` / `aiOslShader` 동적 어트리뷰트를 경유해 연결된 라이트(`Postal_Sun` 등)의 회전·이동이 빗금·하이라이트·그림자 OSL 셰이더에 실시간으로 반영되도록 수정했습니다.
  - 드래그 중 `worldMatrix` 폴링과 `fast_patch_osl_chain`의 공유 `eval_memo` 캐시를 적용해 씬 전체 OSL 패치 시간을 약 8.5배 단축(`~112ms → ~13ms`)했습니다.
- **`aiBrushUnifiedShadow` 통합 그림자 및 `skipDirectShadow` 지원 (`osl_scene_extract.py`, `toon_viewport.py`, `rtx_osl_eval.hlsl`, `rtx_pathtracer.hlsl`, `build_wavefront.py`, `osl_jit.py`)**:
  - Brush Studio의 C++ Arnold 셰이더 노드 `aiBrushUnifiedShadow`의 게이트 조건(`unified`, `pencil`, `master`, `inspect`, `keyCast`, `keyStrength`, `keyVisible`, `keyParent`)과 통합 합성식(`paint * (1 - line - fill) + fill * fillShader + line * inkShader`)을 GPU OSL 파이프라인에 정확히 반영했습니다.
  - `RtxOslBinding.flags`의 `skipDirectShadow` 비트와 패스트레이서/웨이브프론트 직광 그림자 생략 처리를 추가해, 통합 연필 그림자 뒤로 Arnold 직광 그림자가 이중으로 겹치지 않도록 수정했습니다.
  - `PencilUnified` / `PencilHatch` 토글 및 `PencilInkDensity` 슬라이더가 실시간으로 반응합니다.
- **미등록 커스텀 C++ 셰이더 래퍼 범용 폴백 (`osl_scene_extract.py`, `toon_viewport.py`)**:
  - 향후 알 수 없는 서드파티 C++ Arnold 래퍼 노드가 셰이더 그래프에 추가되더라도 재질이 흰색으로 무너지지 않도록 표준 클로저/패스스루 입력(`legacy`, `input`, `beauty`, `shader`, `base`, `paint` 등)을 자동 추적하는 폴백을 추가했습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.54-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
