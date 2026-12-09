# ReaPencil 1.1.13

ReaPencil Preview(DX12/DXR)에서 Maya `fractal` 노드를 **GPU HLSL 픽셀당 무한 해상도로 실시간 평가**하도록 개선하여, `layeredTexture` 등에서 발생하던 저해상도 블록 깨짐을 완전히 제거하고 슬라이더 편집 시 즉시 반영되도록 업데이트했습니다.

## 주요 변경 사항

### 1. GPU 실시간 무한 해상도 `MayaFractal` HLSL 평가 (`rtx_pathtracer.hlsl`, `toon_viewport.py`)
- **픽셀당 실시간 GPU 평가**: 기존 `cmds.colorAtPoint` CPU 저해상도(128×128) 베이크 대신 DX12/DXR 셰이더(`evalMayaFractal2D`)에서 UV 좌표별로 무한 해상도 2D 프랙탈 노이즈를 직접 평가합니다.
- **Arnold `MayaFractal` 호환성**: `repeatUV`, `offsetUV`, `rotateUV`, `wrapU/V`, `mirrorU/V`, `stagger`, `amplitude`, `ratio`, `threshold`, `frequencyRatio`, `levelMin/Max` 역전 구간 보정, `inflection`, `animated/time` 및 고주파 앨리어싱 감쇠를 지원합니다.
- **`layeredTexture` 및 노드 체인 완전 통합**: `RtxWorldProjLayer` 플래그(`524288u`)를 통해 `reverse`, `luminance`, `remapHsv`, `remapValue` 등 다운스트림 노드와 `layeredTexture`의 모든 블렌드 모드 위에서 실시간 합성됩니다 (GPU 구조체 크기·ABI 변경 없음).
- **실시간 슬라이더 편집 가속**: DXR 모드에서는 GPU 레이어가 포함된 `layeredTexture`의 CPU 베이크를 생략하고, 기존 업로드된 파일 마스크(`_tex_cache`)와 `remapHsv` 캐시를 재사용하여 `fractal` 속성 드래그 시 즉시 반응합니다.

### 2. C++ `layeredTexture` 리사이즈 보간 개선 & VP2 폴백 수정 (`viewport_preview_toon.cpp`, `toon_viewport.py`)
- **Bilinear 업스케일 보간**: `rp_toon_blend_layer`에서 서로 다른 해상도의 레이어를 합성할 때 Nearest-Neighbor(계단식 블록) 대신 Bilinear 보간을 적용해 VP2/CPU 경로에서도 매끄러운 마스크 합성을 제공합니다.
- **VP2 폴백 전치 수정**: 비-RTX 경로의 `cmds.colorAtPoint` 2D 샘플링 U↔V 전치(`.transpose(1, 0, 2)`)를 수정했습니다.

## 검증 요약
- HLSL DXR 1.1 셰이더(`rtx_pathtracer.dxil`, `rtx_denoise.dxil`) 및 Maya 2025 네이티브 플러그인(`plug-ins/2025/reaPencilToon.mll`) 경고·에러 0건 빌드
- 단위 테스트 23/23 통과: `tests/test_udim.py` (5/5), `tests/test_updates.py` (10/10), `tests/test_post_process.py` (8/8)
- `rp_toon_blend_layer` C++ Bilinear 보간 검증(64×64 → 512×512 연속 그라데이션 505/511) 통과
- 프로덕션 지형 씬(`layeredTexture` + `fractal1/2` + `reverse` + `luminance` + 고해상도 Displacement/Paint 맵)에서 블록 아티팩트 완전 제거 및 실시간 슬라이더 응답 확인
