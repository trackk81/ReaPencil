# ReaPencil 1.1.50

## 안정화 베이스라인 릴리스 — 멀티스레드 DX12 컴파일·진행률 UI · 디렉셔널 라이트 프리징 수정 · Arnold 라이트 정확도 보정

이전 안정 베이스(1.1.27)를 기반으로 핵심 안정성·성능·라이팅 정확도 수정 사항만 반영한 새로운 정식 릴리스입니다.

### 핵심 개선 및 수정

- **디렉셔널 라이트 반복 회전·이동 시 뷰포트 멈춤/크래시 근본 수정**:
  - Zero-Copy GL ↔ DX12 인터롭의 단일 양방향 펜스(`interopFence`)를 **단방향 2개 펜스**(`interopFence` DX12→GL 전용, `glToDxFence` GL→DX12 전용)로 분리해 비동기 백그라운드 워커와 OpenGL 합성 패스 간 역순 시그널 및 GPU 교차 대기 데드락을 원천 차단했습니다.
  - 핑퐁 텍스처 슬롯별 GL 읽기 완료 펜스(`lastGlReadFenceVal`)를 독립 추적해 다른 슬롯 작업 대기로 인한 프리징을 제거했습니다.
  - `MayaInkPass` DX12 제출 전 `gRtxAsync.waitIdle()` 직렬화, 라이트/카메라 전용 트랜스폼 이동 시 불필요한 DXR 라인 재구축 생략, `MSceneMessage::kMayaExiting` 백그라운드 스레드 정상 종료 가드를 추가했습니다.

- **멀티스레드 DX12 셰이더(PSO) 병렬 컴파일 · 공유 캐시 · 진행률 UI**:
  - `rtx_pathtracer`, 12개 Wavefront 셰이더, `rtx_denoise` 총 14개 Compute PSO를 CPU 코어에 맞춰 최대 8개 워커 스레드로 병렬 컴파일합니다.
  - `%LOCALAPPDATA%\ReaPencil\pso_cache` 공유 디스크 캐시(`GetCachedBlob` / `CachedPSO`)를 도입해 Maya와 Live Viewer가 컴파일된 PSO를 공유하며 재실행 시 즉시 로드합니다.
  - 최초 컴파일 중 **Live Viewer 중앙 진행률 카드**와 **Maya 상단 비모달 진행 배너**로 `DX12 셰이더 컴파일 중...`, `완료/전체 (%)`, 스레드 수, 현재 셰이더명, 경과 시간을 실시간 표시하며 Maya UI가 멈추지 않도록 비차단 처리했습니다.

- **Arnold 면광원(`quad_light`) · Light Linking · MIS 정확도 수정**:
  - Live Viewer 내보내기에서도 Maya Light Linking 마스크가 정상 적용되도록 수정했습니다.
  - `quad_light`의 `spread` 감쇠 평가에서 과도한 컷오프 대신 Arnold와 동일한 연속 감쇠를 적용하고, 면광원 직접광 레이 히트 경로의 MIS 이중 가중치(`pickInv`) 및 `indirectScale` 누락을 수정해 벽면 과노출을 해소했습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.50-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
