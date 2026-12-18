# ReaPencil 1.1.53

## Maya `surfaceShader` 3D 프로젝션 지원 · Arnold `ramp.noise` 정확도 개선

Maya `surfaceShader`에 3D 월드 공간 `projection` 노드와 노이즈가 적용된 `ramp`가 `layeredTexture`로 결합된 씬에서 Arnold RenderView와 동일하게 렌더링되도록 개선한 릴리스입니다.

### 핵심 수정

- **`surfaceShader` 3D 프로젝션 레이어 GPU 평가 (`toon_viewport.py`)**:
  - `surfaceShader.outColor`를 `_resolve_base_color_with_world_proj` 경로로 해석하여, `layeredTexture` 내부의 Maya `projection` (`place3dTexture`) 및 다중 레이어가 GPU unlit emission 경로(`rtx_proj_layers`)에서 Arnold와 동일한 순서로 합성되도록 수정했습니다.
- **Projection 내부 2D `ramp` 노이즈/웨이브 보존 (`toon_viewport.py`)**:
  - `_extract_projection_2d`가 `noise`, `uWave`, `vWave`가 설정된 `ramp`나 2D 램프 타입을 1D로 축약하지 않고 2D 텍스처로 정확히 평가하도록 수정했습니다.
- **Arnold(MtoA) `ramp.noise` / `noiseFreq` 일치화 (`toon_viewport.py`)**:
  - `_maya_ramp_noise_2d`와 `_eval_2d_maya_ramp_np`를 MtoA의 `noise(scale = 16 * noiseFreq, offset = 0.75)` + `uv_transform.offset` 규격(단극 `[0, +noise]` Perlin 노이즈 및 주기 래핑)과 일치시켜, 프로젝션 마스크 램프의 경계 위치와 노이즈 패턴이 Arnold와 일치하도록 개선했습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.53-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
