# ReaPencil 1.1.12

ReaPencil Preview(DX12/DXR)에 **리얼타임 UDIM 멀티 타일 텍스처 지원**, **32비트 Float EXR/HDR 로더**, 그리고 프로덕션 Arnold 씬 호환성 개선(`subsurfaceRadius` 노드 연결 평가, `aiClamp`, 와이어프레임 `aiStandardVolume` 볼륨 메시 및 대형 씬 볼륨 거리 확장)을 추가한 기능 업데이트입니다.

## 주요 변경 사항

### 1. 리얼타임 DX12/DXR UDIM 멀티 타일 텍스처 지원 (`rtx_engine.h/cpp`, `rtx_pathtracer.hlsl`, `viewport_preview_toon.cpp`, `toon_viewport.py`)
- **가상 UDIM 텍스처 ID 아키텍처**:
  - 기존 머티리얼 GPU 구조체(`RtxMaterial`, `RtxToonData`, `RtxWorldProjLayer`) 변경 없이, Bindless 텍스처 슬롯(`0..2047`) 위에 가상 UDIM 세트 ID(`2048..2559`, 최대 512세트 / 8,192 타일 엔트리)를 매핑합니다.
  - 루트 시그니처에 `t15`(`gUdimSets`), `t16`(`gUdimTileMap`) 룩업 테이블과 타일 경계 번짐(bleeding) 방지용 `s1`(`gLinearClamp`) 정적 샘플러를 추가했으며, UV 정수 타일 경계 보간 오차(`±1e-4`)를 자동 보정합니다.
  - `sampleMatTex()` 단일 경로로 분기되어 BaseColor, Roughness/Specular/Metalness/Transmission(PBR Maps), Normal/Bump, Opacity, Emission, SSS, Coat, aiToon 등 **모든 텍스처 채널에서 UDIM을 실시간 지원**합니다.
- **Maya `file` & Arnold `aiImage` 타일 자동 탐색 및 타일별 셰이더 그래프 평가**:
  - Maya `file` 노드(`uvTilingMode == 3` 콘크리트 타일 경로 포함)와 Arnold `aiImage` 노드(`<UDIM>`, `%(UDIM)d`, `####`)의 모든 UDIM 타일을 자동 스캔하고 병렬 프리디코드합니다.
  - 타일별 캐시 격리를 통해 `aiColorCorrect`, `aiRange`, `aiClamp`, `aiLayerRgba`, `aiRampRgb`, `bump2d`/`aiBump2d`, `aiNormalMap` 등 임의의 셰이더 네트워크를 타일별로 평가·업로드합니다.
  - 범프-노멀 변환(`_height_to_normal_rgba`)에 엣지 클램프 중앙 차분을 적용해 UDIM 타일 경계 심(seam)을 제거했으며, VP2 OpenGL 폴백 시에도 가상 ID가 안전하게 폴백 타일로 해석됩니다.

### 2. 32비트 Float EXR/HDR 텍스처 디코더 (`toon_viewport.py`)
- `.exr`/`.hdr`/`.tx` 텍스처 로드 시 `MImage.readFromFile(..., MImage.kFloat)`로 32비트 부동소수점 픽셀을 읽어 암부 8비트 밴딩을 방지합니다.
- 픽셀당 바이트 수(`img.depth() // 4`) 기반 채널 수(1/2/3/4ch) 안전 판별, NumPy 정수 배율 박스 필터 다운샘플링, `NaN`/`Inf` 정제, 그리고 Linear Rec.709 -> ACEScg 컬러스페이스 변환을 지원합니다.

### 3. Arnold 셰이더 및 대형 볼륨 씬 호환성 개선
- **연결된 `subsurfaceRadius` 평가 (`toon_viewport.py`)**: `aiStandardSurface.subsurfaceRadius`에 셰이더/UDIM 그래프가 연결된 경우 기본값 `(0, 0, 0)` 대신 실제 평가된 평균 RGB를 전달해 Random-Walk SSS가 정확히 동작하도록 개선했습니다.
- **Arnold `aiClamp` 노드 지원 (`toon_viewport.py`)**: 스칼라(`mode=0`) 및 컬러(`mode=1`) 클램프 평가를 추가했습니다.
- **와이어프레임 `aiStandardVolume` 메시 및 대형 씬 볼륨 렌더링 개선 (`viewport_preview_toon.cpp`, `rtx_pathtracer.hlsl`)**:
  - 뷰포트에서 `overrideShading=False` 또는 Template 표시로 설정된 `aiStandardVolume` 볼륨 박스가 DXR에서 제외되지 않도록 수정했습니다.
  - `integrateMeshVolumeSegment()`의 세그먼트 거리 상한을 `1000 cm`에서 `50000 cm`로 확장해 대형 동굴·실외 볼륨 안개가 정상적으로 적분되도록 개선했습니다.

## 검증 요약
- HLSL DXR 1.1 셰이더(`rtx_pathtracer.dxil`, `rtx_denoise.dxil`) 및 Maya 2025 네이티브 플러그인(`plug-ins/2025/reaPencilToon.mll`) 경고·에러 0건 빌드
- 단위 테스트 23/23 통과: `tests/test_udim.py` (5/5), `tests/test_updates.py` (10/10), `tests/test_post_process.py` (8/8)
- Maya 2025 실제 ReaPencil 프리뷰(DX12/DXR Zero-Copy) 검증 완료:
  - 4타일 UDIM(`1001~1012`) Maya `file`(`uvTilingMode=3`) + Arnold `aiImage`(`<UDIM>`) 동시 검증(288 spp, 에러 0)
  - 7타일 EXR UDIM 드래곤 + `aiStandardVolume` 동굴 볼륨 프로덕션 씬 검증(88 spp, 싱크 0.34s, 타임라인 스크럽 에러 0)
