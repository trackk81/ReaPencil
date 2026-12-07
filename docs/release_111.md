# ReaPencil 1.1.1

DX12 RTX 뷰포트에 **Arnold Mesh Light (`aiMeshLight` 및 레거시 `mesh_light`) 완전 지원**을 추가하고, **다중 메쉬 라이트 씬에서의 중요도 샘플링(Top-4 + RIS)과 Arnold GI/MIS 정합성**을 대폭 개선한 업데이트입니다.

## 주요 변경 사항

### 1. Arnold Mesh Light 완전 지원 (`aiMeshLight` & 레거시 `mesh_light`)
- **면적 가중 삼각형 CDF 중요도 샘플링 (`rtx_pathtracer.hlsl`, `viewport_preview_toon.cpp`)**:
  - `aiMeshLight` 및 `mesh.aiTranslator == "mesh_light"`의 월드 공간 삼각형을 면적 CDF 테이블(`gMeshLightTris`)로 GPU에 업로드하여 정확한 물리 기반 직접광·그림자·볼륨 산란을 계산합니다.
  - `intensity`, `aiExposure`, `color` / `color` 텍스처(UV 매핑), `aiUseColorTemperature` / `aiColorTemperature`, `aiNormalize`, `aiDiffuse` / `aiSpecular` / `aiVolume` / `aiIndirect`, `aiCastShadows` / `aiShadowDensity`, `aiLightDecay` / `aiLightBlocker` / Light Linking을 모두 지원합니다.
- **발광 표면 렌더링 및 실시간 속성 반영 (`lightVisible`, `showOriginalMesh`)**:
  - `lightVisible=True` 시 카메라 광선에 메쉬 라이트 발광 표면을 직접 표시하며, `lightVisible=False`에서도 거울/광택 반사 및 근접 GI 바운스(`bounce >= 1`)에서 정확한 MIS로 자연스러운 반사와 직사광을 재현합니다.
  - `lightVisible`, `showOriginalMesh`, 트랜스폼 변경 시 120프레임 스로틀을 우회하여 **0.06ms `FAST_UPDATE` TLAS 갱신**으로 즉시 반영합니다.
- **숨겨진 원본 메쉬 중복 등록 차단**:
  - `showOriginalMesh=False`인 `aiMeshLight`의 원본 메쉬가 연결된 `visibility` 때문에 불투명 그림자 차단 메쉬로 중복 등록되던 문제를 수정해, 램프 케이지 내부 반사판과 그림자 레이가 차단되지 않고 Arnold와 일치하도록 개선했습니다.

### 2. 다중 라이트 중요도 샘플링 및 GI/MIS 정확도 개선
- **Top-4 확정 평가 + 2-Reservoir 가중 RIS (`rtx_pathtracer.hlsl`)**:
  - 복도 조명 등 라이트가 많은 씬(예: 43개 `aiMeshLight`)에서 균등 랜덤 샘플링 대신, 표면 거리·강도·각도 가중치가 가장 높은 **상위 4개 라이트를 확정 평가(`scale=1.0`)**하고 나머지는 **2개의 독립 가중 RIS 저수지**로 비편향 평가하여 노이즈와 밝기 저하를 크게 개선했습니다.
- **단면 메쉬 라이트 뒷면 투과 및 마지막 바운스 MIS 수정**:
  - Arnold `mesh_light` 물리 규격에 맞춰 2차 이상 GI/반사 레이가 메쉬 라이트 뒷면(`!frontFace`)을 투명 통과하도록 수정해, 메쉬 라이트 내부에 배치된 전구/지오메트리의 1-bounce GI가 정상적으로 발광합니다.
  - 최대 확산/스페큘러 바운스(`GIDiffuseDepth` / `GISpecularDepth`)에 도달한 마지막 바운스 NEE에서는 불필요한 MIS 감쇠를 제거해 에너지 손실을 없앴습니다.
- **메쉬 라이트 어트리뷰트 감시 및 UI 동기화 (`toon_viewport.py`)**:
  - `aiMeshLight` 및 `aiTranslator="mesh_light"` 노드의 속성·텍스처 변경을 자동 감지해 뷰포트를 즉시 갱신합니다.
