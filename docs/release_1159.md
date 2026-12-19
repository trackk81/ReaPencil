# ReaPencil 1.1.59

## Arnold 프록시 셰이더·오목 N-gon 정확도 개선 · 라인 전용 드로우 패스 분리(`Show > Locators OFF` 지원) · Q 모드 로케이터 숨김

Arnold `.ass` 프록시(`aiStandIn`) 렌더링의 옥상·창문·오목 다각형 정확도를 Arnold RenderView 수준으로 맞추고, 뷰포트 `Show > Locators`를 꺼도 ReaPencil 라인이 사라지지 않도록 전용 드로우 패스로 분리한 릴리스입니다.

### 핵심 기능 및 수정

- **Arnold 프록시(`.ass` / `aiStandIn`) 셰이더 및 지오메트리 정확도 개선 (`rtx_proxy_loader.py`)**:
  - `ambient_occlusion` 노드가 미처리되어 `complement → layer_rgba(multiply)` 체인에서 옥상 전체가 완전 검정으로 나오던 문제를 수정했습니다(`curvature`, `facing_ratio`, `noise`, `color_jitter`, `divide`/`min`/`max`/`pow`/`clamp`/`float_to_rgb`/`rgba_to_float` 등 범용 Arnold 노드 평가도 함께 보강).
  - `emission` 등 float 슬롯에 연결된 2D UV 마스크(`rgb_to_float` 등)를 추적해 `emission_color`와 합성 베이크하도록 개선해 프록시 발광 창문이 정확히 표현됩니다.
  - `specular_IOR < 1.0` 재질이 `1.01`로 잘려 창문 하늘 반사가 사라지던 문제를 Fresnel 역수 매핑(`1 / IOR`)으로 수정했습니다.
  - 오목 N-gon 및 구멍이 있는 옥상·벽체 폴리곤의 단순 팬 삼각화 대각선 아티팩트를 2D 이어-클리핑(ear-clipping) 삼각화로 해결했습니다(볼록 N-gon은 기존 고속 경로 유지).
- **ReaPencil 라인 전용 드로우 패스 분리 (`viewport_retained227.cpp`, `viewport_preview_toon.cpp`)**:
  - `PencilLinesPass`와 `AlphaDepthPass`를 Maya `Show` 필터에 영향받지 않는 독립 `MUserRenderOperation`(`rt_draw_retained_pass`)으로 분리했습니다.
  - 이제 뷰포트에서 **Show > Locators**를 꺼도 RTX / 비-RTX / 라이트 OFF / 와이어프레임 / 이펙트 전·후 모든 모드에서 ReaPencil 라인이 그대로 유지됩니다.
- **Q 모드(Select Tool) 뷰포트 로케이터 자동 숨김 (`viewport_preview_toon.cpp`)**:
  - `RtxFastOverlayPass`에서 Q(선택) 모드일 때 씬 로케이터를 자동으로 숨겨 프리뷰 화면을 깔끔하게 유지하고, W/E/R 툴 전환 시 로케이터와 기즈모가 정상 표시되도록 개선했습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.59-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
