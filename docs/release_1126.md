# ReaPencil 1.1.26

## 다중 레이어 `aiLayerRgba` 툰 쉐이더 · `aiCellNoise` · 2번 UV셋 · Maya 2D Ramp 보완

### 핵심 개선
- **다중 레이어 `aiLayerRgba` GPU 툰 스택 및 마스크 연산자 지원**: `aiMatte → aiLayerRgba` 툰 네트워크에서 `enable2..8`의 다중 디퓨즈/쉐도우/림/하이라이트 레이어(`midtone` + `shadow` + `rimlight` + `hight_light` 등)를 Arnold 합성 순서 그대로 GPU에서 평가합니다. `mix` 마스크에 연결된 `aiAdd`, `aiMultiply`, `aiSubtract`, `aiMax`, `aiMin`, `multiplyDivide`, `plusMinusAverage` 조합(조명/프레넬 마스크 + 2D UV/프로시저럴 마스크)을 지원합니다.
- **`aiToon.specularColor` 및 실시간 픽셀 단위 `aiCellNoise` 평가**: 스페큘러 하이라이트 `aiToon`의 `specularColor`에 연결된 `aiCellNoise` → `remapHsv`/`remapValue`/`reverse` 네트워크를 512×1 1D LUT와 픽셀 단위 GPU `evalArnoldCellNoise3D`(`pattern` 0..6, `octaves`, `lacunarity`, `density`, UV 공간 `coord_space=3`)로 해상도 저하 없이 평가합니다.
- **툰 쉐이더 2번 UV셋(`uvChooser`) 지원**: `toonMode == 1` 레이어 컬러·마스크에서 `uvChooser`로 연결된 보조 UV셋(`uv1`)을 자동 판별해 샘플링합니다.
- **Maya 2D `ramp` 정확도 및 동기화 최적화**: Circular Ramp(`type=4`) 반경을 Maya 실제 수식(`sqrt(2)`)으로 보정하고 `uWave`/`vWave`/`noise`/`noiseFreq`를 순수 NumPy로 평가해 `cmds.colorAtPoint` DG 병목 없이 빠르게 동기화합니다. `layeredTexture`에서 불투명 최상단 레이어 아래에 완전히 가려진 하위 레이어 평가도 생략합니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.26-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
