# ReaPencil 0.8.99

ReaPencil Preview의 **Arnold 라이팅·볼륨 포그·알파 투명도 일치도를 실무 프로덕션 씬 기준으로 대폭 개선**하고, 볼륨 포그 설정 UI를 깔끔하게 간소화했습니다.

## 주요 변경 사항

### 1. Arnold 라이팅 & 필터 실무 일치도 향상 (`rtx_engine.*`, `viewport_preview_toon.cpp`, `rtx_pathtracer.hlsl`, `toon_viewport.py`)
- **Maya Light Linking 지원 (`MLightLinks` → GPU 256-bit 마스크)**: 오브젝트별 연결 라이트 마스크를 GPU에서 실시간 평가해 라이트 링크가 걸린 씬에서 불필요한 빛 번짐을 제거합니다.
- **최대 256개 라이트 및 볼륨 전용 샘플링 루프**: 대규모 멀티 라이트 씬에서도 16개 제한 없이 모든 라이트를 평가하며, 볼륨 포그 루프가 `aiVolume > 0` 라이트만 샘플링합니다.
- **Arnold `aiLightBlocker` 전체 지원**: `box` / `plane` / `sphere` / `cylinder`, 음수 `density`(반전 마스크), `widthEdge` / `heightEdge` / `ramp` / `rampAxis`를 직접광·볼륨·반사 경로 모두에 실시간 반영합니다.
- **Arnold `aiGobo` + `simplexNoise` & 에어리어 라이트 텍스처 투사**: 스팟라이트 고보 슬라이드맵(`simplexNoise` 포함) 및 `aiAreaLight.color`에 연결된 2D 셰이더 그래프(`layeredTexture`, `ramp` Box Ramp 포함)를 뷰포트에 정확히 투사합니다.
- **Arnold `quad_light.spread` 정확 공식 & `aiShadowDensity` 지원**: `kick.exe` 실측 기반 코사인 거듭제곱 분포와 그림자 밀도(`aiShadowDensity`), 그리고 초근접 대형 에어리어 라이트 노이즈를 제거하는 구면 사각형 입체각 샘플링(Ureña 2013)을 적용했습니다.

### 2. 볼륨 포그 & 투명도 수정 및 UI 간소화 (`preview_settings.py`, `toon_viewport.py`)
- **Arnold `aiAtmosphereVolume` / `aiFog` 일치도 개선**: 디렉셔널 라이트 볼륨 제외, 하늘 레이 무제한 거리 적분(광원 중간 끊김 제거), `aiSkyDomeLight.camera` 가시성, `aiIndirect = 0` 간접광 바운스 차단을 반영했습니다.
- **투명도(`file.outTransparency`) 및 `reverse` 노드 지원**: `lambert.transparency ← file.outTransparency` 연결 시 알파 컷아웃이 정확히 빠지도록 수정했습니다.
- **볼륨 포그 UI 간소화**: 불필요한 수동 오버라이드 슬라이더·샘플 수·노드 생성 버튼을 제거하고, `자동 (Arnold aiAtmosphereVolume · aiFog 연동)` / `끄기` 모드 선택만 남겼습니다.
