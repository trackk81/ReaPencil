# ReaPencil 1.0.0

실시간 RTX 뷰포트에 **NVIDIA DLSS Frame Generation / Multi Frame Generation(플레이백 전용)**을 도입하고, 초대형 씬(1,700만+ 삼각형 / MASH 인스턴서) 플레이백 안정성·성능 및 Arnold 바닥 텍스처/인스턴스 일치도를 대폭 개선한 정식 릴리스입니다.

## 주요 변경 사항
- **NVIDIA DLSS Frame Generation / Multi Frame Generation (플레이백 전용)**:
  - RTX 40 시리즈(2x) 및 RTX 50 시리즈(2x~6x) GPU를 자동 감지해 `Auto`(모니터 주사율 타깃 + 히스테리시스) 및 모델별 배수 선택 UI를 제공합니다.
  - Maya `playingBack` 상태 콜백과 2ms 정밀 Qt 타이머(`PreciseTimer`) 기반 서브프레임 페이싱으로 타임라인 재생 시에만 프레임 보간이 활성화되며, 정지 시 즉시 고품질 누적 패스트레이싱으로 복귀합니다.
- **초대형 씬 플레이백 안정성 및 VRAM 최적화**:
  - `updateDynamicAndOverlay()`에서 정적 NaN-리타이어 불가 시 커맨드 리스트가 열린 채 폴백되던 D3D12 GPU 크래시(`Failed allocating shared BLAS scratch buffer`)를 근본 수정했습니다.
  - 300만 삼각형 초과 정적 BLAS를 청크 단위로 분할해 피크 스크래치·컴팩션 VRAM을 약 5배 절감하고, 12GB GPU OOM 복구 경로를 보강했습니다.
  - `isMeshAutoDeforming()`이 `inMesh` 디포머뿐 아니라 상위 트랜스폼 애니메이션/조인트 부모/가시성 애니메이션까지 초기 로드 시 감지해 재생 직후 불필요한 정적 BLAS 재빌드를 방지합니다.
  - 정적 MASH 인스턴서 자동 캐싱, 상위 오버라이드 플러그 캐싱, 오버레이 비메시 DAG 캐싱으로 `FAST_UPDATE` 및 `setup()` 오버헤드를 크게 단축했습니다.
- **MASH / `MFnInstancer` 프로토타입 행렬 및 Arnold 바닥 텍스처 일치도 수정**:
  - `MFnInstancer::allInstances()` 프로토타입 월드 행렬 오프셋 누락으로 공터 등 잘못된 위치에 유령 인스턴스(나무 등)가 렌더링되던 버그를 수정했습니다.
  - `floatToHalfBits()` FP16 반올림 캐리 비트 연산 버그(`|` → `+`)를 수정해 UV 경계 왜곡(바닥 대각선 띠)을 제거하고, `rtx_pathtracer.hlsl`에서 Arnold `standard_surface`와 동일한 언클램프 HDR 디퓨즈 알베도(최대 4.0)를 보존하도록 개선했습니다.
