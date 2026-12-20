# ReaPencil 1.1.62

## 대규모 볼륨 씬(Volumetric Fog) Arnold 밝기 일치 · Random-Walk SSS 정확도 개선

대규모 볼륨 메쉬(`aiStandardVolume`)와 `aiImagerExposure`, 얇은 Random-Walk SSS 표면이 함께 쓰이는 Arnold 씬에서 뷰포트 프리뷰의 밝기·대비·투과 표현을 Arnold 렌더러와 일치하도록 개선한 릴리스입니다.

### 핵심 기능 및 수정

- **볼륨 메쉬 그림자 감쇠 및 장거리 볼륨 통합 정확도 개선 (`rtx_pathtracer.hlsl`, `wavefront.hlsli`)**:
  - `castsShadows`가 켜진 볼륨 메쉬 내부에서 시작하는 그림자 레이도 진입 시점부터 Beer-Lambert 감쇠가 정확히 적용되도록 개선하고, 기존 `500 cm` 그림자 볼륨 상한과 `50,000 cm` 볼륨 세그먼트 상한을 해제해 대형 씬(`200,000 cm` 이상)에서도 Arnold와 동일한 볼륨 투과율을 유지합니다.
  - `castsShadows = False`(Arnold `visibility 253`) 볼륨 메쉬에는 `probeVolMeshCastsShadow` 체크를 통해 불필요한 그림자 감쇠가 걸리지 않도록 분리했습니다.
  - SSS 출구점 직접광(`evalSssExitDirect`)과 볼륨 직접광(`evalMeshVolumeDirectLights`)의 Quad Area 라이트 `aiSpread` 감쇠식을 주 패스트레이서와 동일한 정규화 `cos^spreadP` 모델로 통일했습니다.
- **뷰포트 볼륨 패스 Arnold Imager 노출 동기화 및 배경 처리 (`viewport_preview_toon.cpp`)**:
  - `RtxVolFogPass` 셰이더에 `aiImagerExposure` 노출 배율을 반영해 지오메트리 패스와 볼륨 포그 패스 간의 노출 불일치를 해소했습니다.
  - `aiSkyDomeLight`의 `camera = 0` 설정과 볼륨이 함께 활성화된 씬에서 Maya 회색 뷰포트 배경이 볼륨 뒤에 비쳐 전체가 떠 보이던 현상을 제거했습니다.
- **Random-Walk SSS 경계 추적 및 샘플링 개선 (`rtx_pathtracer.hlsl`)**:
  - `traceSssBoundary`가 볼륨 메쉬(`flags & 128u`)를 무시하고 출발 오브젝트(`srcObjId`) 표면만 추적하도록 개선해, 볼륨 박스 내부에서도 SSS 랜덤 워크가 깨지지 않습니다.
  - RGB 채널별 평균 자유 행로 차이가 큰 재질에서 `sqrt(MFP)` 가중 채널 중요도 샘플링과 노멀맵 기울어짐 시 진입 반구(`-geomN`) 보정을 적용해 노이즈와 자가 이탈을 줄였습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.62-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
