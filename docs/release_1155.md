# ReaPencil 1.1.55

## 통합 Arnold/Maya 셰이더 그래프 GPU 평가기 · OSL 공간 변환·투명도 컷아웃·후처리 채널 지원

Arnold의 `aiOslShader`, `aiStandardSurface`, `aiTriplanar`, `aiRange`, `file`, `aiImage`, `multiplyDivide` 등 다양한 포트 연결과 셰이더 그래프를 하나의 통합 GPU 평가 파이프라인으로 처리하도록 대폭 확장한 릴리스입니다.

### 핵심 수정

- **통합 Maya/Arnold 셰이더 그래프 바이트코드 컴파일러 (`shader_graph_compiler.py`, `osl_scene_extract.py`)**:
  - `file` / `aiImage`, `aiRange`, `aiTriplanar`, `aiColorCorrect`, `aiMixRgba`, `aiNoise`, `aiFacingRatio`, `multiplyDivide`, `remapValue` 등 임의의 셰이딩 타임 노드를 `oslc.exe` 호출 없이 즉시 GPU VM 바이트코드 또는 고속 텍스처/트라이플래너 프로브(`RtxOslProbe type=2/3`)로 컴파일합니다.
  - `aiStandardSurface`의 `baseColor` / `emissionColor` / `specularRoughness` / `metalness`에 OSL 하류 그래프(예: `multiplyDivide` 틴트)가 연결된 경우 `UnifiedPostChannelGraph` 버스 연동 스테이지로 자동 평가합니다.
  - `aiRange`, `aiColorCorrect`, `remapValue` 등 셰이딩 타임 노드 및 그 하류 노드가 정적 기본값으로 잘못 폴딩되는 문제를 차단했습니다.
- **OSL `point("camera", ...)` 공간 변환 및 Maya 2D 텍스처 샘플링 (`osl_vm.py`, `osl_jit.py`, `rtx_osl_eval.hlsl`)**:
  - 5-인자 공간 생성자(`point("camera", x, y, z)`, `vector("space", ...)`, `normal("space", ...)`)를 `OP_TRANSFORM_P/V/N`으로 정확히 컴파일하여 카메라 거리 기반 OSL 셰이더가 정확히 동작합니다.
  - `rtx_osl_eval.hlsl`에서 `emissionWeight`를 OSL 발광 출력에 반영하고, `evalTexture2DProbe` / `evalTriplanarProbe`를 추가했습니다.
- **통합 GPU 투명도 컷아웃 (`rtx_engine.cpp`, `rtx_pathtracer.hlsl`, `rtx_osl_eval.hlsl`, `toon_viewport.py`)**:
  - `aiStandardSurface.opacity`에 연결된 OSL(`Aozora_LeafBreak` 등) 및 `file -> aiRange` 프로브(`UnifiedProbeOpacity`)를 패스트레이서 레이 쿼리 단계에서 직접 평가하여, 나뭇잎·덤불 등의 알파 컷아웃과 그림자가 Arnold와 일치하도록 구현했습니다.
  - 그림자 레이에는 경량 고속 프로브 평가(`evalOslOpacityProbeFast`)를 적용해 셰이더 컴파일 시간과 렌더링 성능을 유지했습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.55-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
