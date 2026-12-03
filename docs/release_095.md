# ReaPencil 0.9.5

실시간 RTX 뷰포트의 **스무스 메시 프리뷰(`3`번 키) 실시간 반영**, **Arnold 라이팅·쉐이더 정합성 개선**, 그리고 **카메라 회전 가속(Fast Orbit / Hybrid 120fps) 안정화**를 포함한 릴리스입니다.

## 주요 변경 사항

### 1. 스무스 메시 프리뷰 (`3`번 키) 실시간 RTX 반영 및 옵션 추가
- Maya 뷰포트의 스무스 메시 프리뷰(`displaySmoothMesh != 0`, `2`/`3`번 키)와 `smoothLevel`(`PageUp`/`PageDown`), 엣지 크리즈, 스무스 노멀, UV0/UV1, 멀티 쉐이더 페이스 분리, 디포머/리깅 동적 메시를 실시간 RTX 뷰포트에 그대로 반영합니다.
- 스무스가 적용되지 않은 메시(`displaySmoothMesh == 0`, `1`번 모드)는 기존 고속 케이지 경로를 그대로 유지하며 추가 부하가 없고 스무스되지 않습니다. Arnold `aiSubdivType`은 변경하지 않습니다.
- **ReaPencil 프리뷰 성능 설정** 창에 **`스무스 메시 프리뷰 (3번 키) 실시간 RTX 반영`** 체크박스(`reaPencilPreviewRtxSmoothMesh`, 기본 ON)를 추가해 언제든 ON/OFF 전환할 수 있습니다.

### 2. Arnold 라이팅·Imager·Curvature RTX 정합성 개선
- **`aiAreaLight` Quad 소프트 엣지 및 라운드니스 지원**: `aiRoundness`, `aiSoftEdge`, `aiNormalize` 에너지 보존을 실시간 DXR 패스트레이서에 반영해 바닥 등에 나타나던 직사각형 경계선을 제거했습니다.
- **`aiLightBlocker` / `aiLightDecay` 정확도 수정**: 평면 엄격 교차, 외곽 소프트 엣지(`widthEdge`/`heightEdge`), 부호 있는 `ramp` 및 역전된 `aiLightDecay` 범위 처리 오차를 수정했습니다.
- **노멀 방향 마스크 및 Arnold Imager 반영**: 실시간 GPU 노멀 방향 마스크(`aiDot(N, dir)`)와 씬별 Arnold Imager(`aiImagerColorCurves` 등) 리니어 블랙 레벨/톤 커브를 자동 반영합니다.
- **`aiCurvature` 실시간 DXR 평가 개선**: 보간 스무스 노멀 기반 평가, Arnold 검증 `bias` 스케일링, 360° 대칭 프로브 적용으로 회전/하이브리드 시 지브라 아티팩트와 엣지 색감 오차를 해결했습니다.

### 3. 카메라 회전 가속 (Fast Orbit / Hybrid 120fps) 안정화
- 카메라 회전 정지 직후 화면이 순간 정상 표시됐다가 다시 어두워지거나 하이브리드 모드 결과가 어긋나던 문제를 해결했습니다(`maxDiffDepth` 일관성 유지, 120ms 카메라 이동 가드, 인터랙션 타이머 보정).
