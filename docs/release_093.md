# ReaPencil 0.9.3

Maya·Arnold의 거의 모든 셰이딩 노드를 **3단계 유니버설 엔진(고속 네이티브 평가 + 범용 `MRenderUtil` 자동 베이커 + 하드웨어 DXR 1.1 실시간 셰이더)**으로 지원하고, **100% GPU 리얼타임 디테일 브러시·라인 패턴**, **비눗방울/다이아몬드/얇은 유리 물리광학**, **컴포넌트 편집 모드 와이어프레임**, **데칼 알파 컷아웃**, **`layeredTexture`·`samplerInfo` 정밀도**를 대폭 강화한 릴리스입니다.

## 주요 개선 사항

### 1. 3단계 유니버설 Maya·Arnold 셰이딩 노드 지원 (`toon_viewport.py`, `rtx_pathtracer.hlsl`)
- **Tier 1 (고속 NumPy 네이티브 2D/수학/컬러/레이어 평가기)**: `aiImage`, `blendColors`, `multiplyDivide`, `plusMinusAverage`, `gammaCorrect`, `condition`, `aiCompare`, `rgbToHsv`, `hsvToRgb`, `aiLayerRgba`, `aiLayerFloat`, `aiComposite`, `aiMixRgba`, `aiAdd`/`aiSubtract`/`aiMultiply`/`aiDivide`/`aiPow`/`aiMin`/`aiMax`, `aiAbs`/`aiNegate`/`aiComplement`/`aiExp`/`aiLog`, `aiColorToFloat`/`aiRgbaToFloat`, `aiFloatToRgba`, `aiShuffle`, `aiSwitch`, `aiUserDataColor`/`aiUserDataFloat`, `aiFlat`, `aiMixShader`를 직접 고속 평가합니다.
- **Tier 2 (범용 자동 폴백 베이커 — `MRenderUtil.sampleShadingNetwork`)**: 명시적 평가기가 없는 모든 Maya 내장 2D/3D 프로시저럴(`checker`, `grid`, `bulge`, `marble`, `wood`, `stucco`, `granite`, `leather`, `rock`, `solidFractal`, `volumeNoise`, `brownian`, `crater`, `cloud`, `mountain`, `water` 등) 및 `lookdevKit` 노드(`colorComposite`, `colorMath`, `colorCorrect`, `floatMath` 등)를 자동으로 2D 베이킹하며, 어떤 상위 노드 속성을 수정하더라도 실시간 캐시 무효화 및 뷰포트 즉시 갱신이 동작합니다.
- **Tier 3 (하드웨어 DXR 1.1 실시간 동적 노드)**:
  - **`aiAmbientOcclusion`**: 4-ray 하드웨어 RT `RayQuery` 반구/콘 앰비언트 오클루전(`farClip`, `spread`, `falloff`, `invertNormals`, `white`/`black` 및 하위 `remap*` 체인 지원)
  - **`aiCurvature`**: 4-probe 하드웨어 RT `RayQuery` 볼록/오목 곡률 감지(`convex`, `concave`, `both`, `radius`, `bias`, `multiply`, `threshold`)
  - **`aiTriplanar`**: UV 심(seam) 없는 3축 월드 공간 박스 프로젝션(`scale`, `offset`, `rotate`, `blend`)
  - **3D `aiNoise` / `aiCellNoise`**: 월드 공간 3D FBM / 3D Worley 셀 노이즈(`octaves`, `lacunarity`, `distortion`, `amplitude`, `color1`/`color2`/`palette`)
  - **`samplerInfo.facingRatio` / `aiFacingRatio` / `samplerInfo.flippedNormal`**: 실시간 픽셀별 시선 각도(`facingRatio`) 및 양면 앞/뒷면 전환(`flippedNormal`, `aiMixShader`·`condition`·`blendColors` 연동)

### 2. 100% GPU 리얼타임 디테일 브러시 및 라인 패턴 (`viewport_retained227.cpp`, `retained_brush206*.ogsfx`, `retained_viewport.py`)
- `line_pattern 0..6` 및 `brush_preset 0..4`를 CPU 재계산·화면 클리핑 없이 GPU 버텍스/프래그먼트 셰이더(`rt_style_pattern`)로 직접 렌더링합니다.
- 카메라 회전·이동 중 화면 밖으로 나갔다 들어오는 디테일 브러시 선이 끊기거나 사라지지 않고 0ms 지연으로 실시간 유지됩니다.

### 3. 물리광학 셰이더 정밀도 강화 (`rtx_pathtracer.hlsl`)
- **비눗방울(Thin-Film Iridescence)**: 10-band CIE Airy 박막 간섭 및 `coat` Fresnel 간섭 보정 적용.
- **다이아몬드(Chromatic Dispersion)**: 정확한 Fraunhofer Abbe 색분산 + QMC 스펙트럴 샘플링으로 선명한 프리즘 파이어 재현.
- **얇은 유리(Thin-Walled Glass)**: `thinWalled=True` 시 체적 감쇠 생략, 프로스트 GGX 투과 및 DLSS-RR 스펙큘러 알베도/가이드 안정화.

### 4. 실시간 셰이더 그래프 갱신 및 버그 수정 (`viewport_preview_toon.cpp`, `toon_viewport.py`, `rtx_pathtracer.hlsl`)
- **`remapHsv` / `remapColor` / `remapValue` / `setRange` / `clamp` / `aiRampRgb` 실시간 반영 수정**: 그림자 `remapHsv` 조작 시 흰색으로 굳고 반응이 멈추던 문제(`gUploadedMatRev` 텍스처 업로드 누락 + 상위 체인 감시 등록)를 해결했습니다.
- **데칼 알파 컷아웃 수정**: `remapHsv.colorR/G/B` 및 `aiStandardSurface.opacityR/G/B` 채널별 연결을 정확히 추출해 VP2·RTX 모두에서 데칼 알파가 깨끗하게 빠집니다.
- **컴포넌트 편집 모드 / Multi-Cut 와이어프레임 표시 수정**: `MGlobal::getHiliteList()` 및 모델링/컷 툴 컨텍스트 감지를 추가해, 버텍스/엣지/페이스를 하나도 선택하지 않은 편집 모드나 Multi-Cut 작업 중에도 와이어프레임과 컷 프리뷰가 정상 표시됩니다.
- **`layeredTexture` `bm=10(hard_light)` Arnold 일치**: C++·Python·HLSL 전반에서 `bm=10` 분기 기준을 `base <= 0.5`로 통일해 Arnold RenderView와 동일한 명암·얼룩 합성을 구현했습니다.
