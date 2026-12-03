# ReaPencil 0.9.7

실시간 RTX 뷰포트에서 **Arnold Proxy(`aiStandIn`/`.ass`)**, **MASH(`MASH_Repro`·`Instancer`)** 렌더링을 지원하고, 카메라 원거리 객체가 검게 잘리던 깊이 컷오프 문제를 해결한 릴리스입니다.

## 수정 및 추가 사항
- **카메라 원거리 객체 검정 컷오프 및 원거리 깊이 정렬 수정**:
  - DLSS / DLSS-RR 전용 `[0, 1]` NDC Depth(`gNdcDepthOut`)와 OpenGL 컴포짓 전용 센티넬 Depth(`gCompDepthOut`: 실제 지오메트리 `[0..1]`, 가시 SkyDome `2.0`, Miss/비-RTX `3.0`)를 완전히 분리했습니다.
  - Maya 기본 카메라(`nearClipPlane = 0.1`, `farClipPlane = 10000`)에서 DLSS/DLSS-RR/OIDN 사용 시 약 `3,333 cm` 이후 및 초원거리 객체가 Miss로 오인되어 검게 출력되던 문제와 `909 cm` 이후 혼합 씬 깊이 역전을 해결했습니다.
- **Arnold Proxy(`aiStandIn` / `.ass`) 실시간 RTX 뷰포트 렌더링 수정**:
  - `rtx_proxy_loader.py`의 `RtxMaterialC` 구조체 크기(ABI) 불일치(224B → 256B)를 수정해 프록시 텍스처·재질 업로드가 중단되던 문제를 해결했습니다.
  - `.ass` 내부 Arnold 셰이더 그래프 평가기(`layer_rgba`, `uv_transform`, `image`, `color_correct`, `ramp_rgb`, `ramp_float`, `multiply`/`add`/`subtract`, `compare`, `switch_rgba`, `mix_rgba` 등)를 추가해 프록시 외형을 Arnold 렌더러와 일치시켰습니다.
- **MASH 실시간 RTX 뷰포트 렌더링 및 라이브 편집 지원**:
  - `MASH_Repro` 및 `MASH Instancer` 노드 감시와 자동 디포머 추적을 추가해 포인트 수·분포·트랜스폼 편집이 실시간 RTX 뷰포트에 즉시 반영되도록 했습니다.
