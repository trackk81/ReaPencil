# ReaPencil 0.9.2

ReaPencil Preview의 **월드 공간 3D `projection`·바닥 스펙큘러 코트(`coat`)·투명 비닐(`transmission`)·철근/벽면 `layeredTexture`·`aiSkyDomeLight` 그림자 설정을 Arnold RenderView와 일치**시키고, **뷰포트에서 `aiSkyDomeLight` HDRI/EXR 맵 변경 시 즉시 실시간 반영**되도록 개선한 패치 릴리스입니다.

## 주요 수정 사항

### 1. 통합 GPU 월드 공간 3D 평면 `projection` 시스템 (`rtx_engine.h`, `rtx_engine.cpp`, `viewport_preview_toon.cpp`, `rtx_pathtracer.hlsl`, `toon_viewport.py`)
- **최대 512개 월드 공간 3D 프로젝션 레이어 버퍼(`gProjLayers`, `t11`) 추가**: `aiStandardSurface.baseColor`, `coat`, `transmission` 및 `layeredTexture` 내부에 연결된 Maya 3D `projection`(`place3dTexture`)을 UV 베이킹 왜곡 없이 픽셀/레이 히트 시점의 월드 좌표(`worldPos`)에서 직접 샘플링합니다.
- **`layeredTexture` Arnold `mtoa` 블렌드 모드 일치**: Maya `layeredTexture`의 `bm=10(Saturate)` → `hard_light`, `bm=11(Desaturate)` → `exclusion` 매핑을 Python·C++·HLSL 전반에 걸쳐 Arnold `layer_rgba`와 일치시키고, `cloth`/`noise` 프로시저럴 텍스처도 Maya 네이티브 `cmds.colorAtPoint`로 베이킹해 철근·벽면 얼룩과 투톤 표현을 정확히 재현합니다.

### 2. 바닥 젖은 스펙큘러(`coat`) 및 `place2dTexture.rotateUV` 부호 수정 (`viewport_preview_toon.cpp`, `toon_viewport.py`, `rtx_pathtracer.hlsl`)
- **`coat` 마스크 텍스처 및 3D 프로젝션 지원**: `aiStandardSurface.coat`에 연결된 2D 텍스처(`coatTexIdx`) 및 3D `projection`을 GPU에서 직접 평가해 바닥 물웅덩이·젖은 자국의 스펙큘러 클리어코트 반사를 정확히 재현합니다.
- **`place2dTexture.rotateUV` 회전 부호 수정**: C++(`rp_toon_resample_place2d`) 및 Python(`_apply_place2d_sample`) 모두 `-rot` → `+rot`로 수정해, 90° 회전된 마스크 텍스처가 Arnold와 180° 반대로 뒤집히던 문제를 해결했습니다.

### 3. 투명 비닐(`transmission`) 투과·그림자·DLSS-RR 선명도 및 SkyDome 비차폐 지원 (`rtx_engine.h`, `rtx_engine.cpp`, `rtx_pathtracer.hlsl`, `toon_viewport.py`)
- **`transmission` 프로젝션·그림자 투과율 평가**: `projection → reverse → luminance → transmission` 형태의 투과 맵을 `transProjLayer`로 지원하고, 그림자 레이(`traceShadowTransmittanceRGB`)에서도 투과 텍스처·프로젝션을 반영해 비닐 아래 박스·바닥이 검게 죽지 않고 자연스럽게 빛이 통과합니다.
- **DLSS-RR 투명 비닐 가이드 패스스루 확장**: `specularIOR > 1.0`이더라도 저거칠기 투명 투과(`transAlpha < 0.04`, `transmission > 0.35`) 표면에서는 내부 물체 표면으로 알베도·노멀·거칠기 가이드를 전달해 비닐 안쪽 박스 스티커와 디테일이 뭉개지지 않고 선명하게 표현됩니다.
- **`aiSkyDomeLight` `aiCastShadows=False` RTX 반영**: 실내 씬에서 `aiSkyDomeLight`의 그림자 캐스팅이 꺼져 있을 때(`aiCastShadows=False`) RTX SkyDome NEE가 실내 벽·천장에 가려지지 않고 Arnold와 동일하게 비차폐 환경광을 공급하도록 개선했습니다.

### 4. `aiSkyDomeLight` HDRI/EXR 맵 실시간 즉시 반영 (`toon_viewport.py`)
- **`aiSkyDomeLight` 상위 텍스처 노드 실시간 감시(`_light_tex_nodes`)**: `aiSkyDomeLight.color`에 `file` 또는 `aiImage` 노드를 연결하거나 Attribute Editor에서 `fileTextureName`/`filename`/`colorSpace`를 변경·교체·삭제하면 다른 조작을 하지 않아도 즉시 감지합니다.
- **초고속 SkyDome 전용 갱신 경로(~1ms / `.hdr` C++ 로더 ~15ms)**: 씬 지오메트리·BLAS를 다시 빌드하지 않고 SkyDome IBL과 RTX 환경맵만 즉시 갱신한 뒤 디바운스된 VP2 리프레시(`_schedule_sky_refresh`)를 트리거해, RTX가 이미 수렴된 상태나 RTX 꺼짐 상태에서도 뷰포트에 바로 반영됩니다.
