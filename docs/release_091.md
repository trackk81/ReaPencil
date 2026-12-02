# ReaPencil 0.9.1

ReaPencil Preview의 **천장 전등·단면 유리(`specularIOR=1.0`) 투과/발광 표현을 Arnold RenderView와 일치**시키고, **뷰포트 `imagePlane`이 사라지던 문제를 해결**한 패치 릴리스입니다.

## 주요 수정 사항

### 1. 단면 유리(`specularIOR=1.0`) 및 천장 전등 렌더링 정확도 개선 (`viewport_preview_toon.cpp`, `rtx_engine.cpp`, `toon_viewport.py`, `rtx_pathtracer.hlsl`)
- **`specularIOR == 1.0` 보존**: `aiStandardSurface.specularIOR`가 `1.0`일 때 `1.5`로 강제 덮어쓰여 내부 매질(`inMedium`) 판정에 빠지던 버그를 수정했습니다. `IOR <= 1.001` 유리는 직진 투과(`L = -V`)하며 유리 안쪽 셰이딩과 내부 전구 표현이 정상적으로 유지됩니다.
- **DXR 3비트 가시성 마스크 도입**: `castsShadows=False`(`PrimaryOnly`) 메쉬가 2차 GI·반사·투과 레이에서 누락되지 않도록 `Both(0x07)` / `ShadowOnly(0x06)` / `PrimaryOnly(0x05)` 3비트 마스크로 확장하고, `bounce > 0` 레이가 `0x04` 마스크를 사용하도록 맞춰 Arnold `visibility` 동작과 일치시켰습니다.
- **`transmission` 연결 텍스처 패킹 및 Maya `fractal` 네이티브 베이킹**: `aiStandardSurface.transmission`에 연결된 텍스처·레이어 셰이더(`layeredTexture`, `luminance`, `ramp`, `fractal`)를 PBR 맵 `.a` 채널로 패킹해 전달하고, `fractal` 노드는 Maya 네이티브 `cmds.colorAtPoint`로 베이킹해 Arnold `MayaFractal`과 동일한 투과 분포를 재현합니다.
- **국소 감쇠 포인트라이트 결정론적 평가 및 순수 투과 경로 보호**: `aiLightDecay` 거리 제한 범위 내의 전등 포인트라이트는 멀티 라이트 씬에서도 샘플링에서 누락되지 않고 항상 평가하며, 투명 유리를 직진 투과한 경로(`pureTransPath`)는 간접광 클램프에 의해 어두워지지 않도록 개선했습니다.
- **DLSS-RR 투명 유리 G-버퍼 패스스루**: `IOR <= 1.001` 유리를 통과할 때 앞면 깊이(`firstNdcDepth`)는 유지하면서 노멀·알베도 가이드는 내부 전구 표면으로 전달해, 전구·소켓 실루엣이 뭉개지지 않고 선명하게 표현됩니다.

### 2. 뷰포트 `imagePlane` 표시 복원 (`viewport_preview_toon.cpp`)
- **전용 `ImagePlanePass` 추가**: `MItDependencyNodes(MFn::kImagePlane)`으로 카메라 부착 `imagePlane`과 자유 `imagePlane`을 모두 감지하고, 존재할 때만 전용 VP2 패스(`kRenderShadedItems`, `kExcludeAll & ~(kExcludeImagePlane | kExcludeCameras)`, `kClearNone`)를 RTX 깊이 버퍼 위에 합성합니다.
- 3D 오브젝트와의 앞뒤 깊이 가림이 정확하게 유지되며, `imagePlane`이 없는 씬에서는 추가 오버헤드가 전혀 발생하지 않습니다.
