# ReaPencil 0.8.93

Maya 2025 뷰포트 하드웨어 DXR 1.1 RTX 패스트레이싱 파이프라인에 **NVIDIA DLSS 4.5+ Ray Reconstruction**, **Super Resolution**, **실시간 프록시(aiStandIn / gpuCache / USD)** 및 **MASH Instancer**를 통합했습니다.

## 주요 변경 사항

### 1. NVIDIA DLSS 4.5+ Ray Reconstruction (RR2 · 기본 활성)
- 공식 `nvngx_dlssd.dll` (v310.9.16, 2세대 Transformer RR2 Preset F)을 내장하여 **AI 디노이즈 + 업스케일을 GPU 단일 패스로 통합 처리**합니다.
- 카메라 회전·리깅 이동 중(1 spp)에도 노이즈가 거의 없는 깨끗한 프리뷰를 유지하며, 정지 수렴 시에도 OIDN CPU↔GPU 왕복을 없애 더 빠르게 수렴합니다.
- RTX 4070 / `1166×826` 실측 (`arnol_light_all_arnold_v02.mb`):
  - **1 spp 이동**: 기존 GPU À-Trous + DLSS SR 대비 **PSNR +11.4 dB 향상** (`13.6 dB → 24.9 dB`) 및 프레임 시간 단축 (`340 ms → 298 ms`)
  - **64 spp 정지 (DLAA 100%)**: Native OIDN 대비 **70 ms 단축** (`538 ms → 467 ms`, `34.3 dB`)
- **프리뷰 성능 설정 (`RTX 디노이저 모드`)**에서 `NVIDIA DLSS Ray Reconstruction` / `하이브리드 (GPU + Intel OIDN)` / `GPU 고속만 사용` / `끄기` 중 자유롭게 전환할 수 있으며, 미지원 환경에서는 자동으로 하이브리드(OIDN/GPU À-Trous)로 안전 폴백합니다.

### 2. NVIDIA DLSS 4.5+ Super Resolution (2세대 Transformer Preset K / L / M)
- 공식 `nvngx_dlss.dll` (v310.9.16)을 내장하고 **6가지 모드**를 제공합니다:
  - `끄기 (네이티브 100%)`
  - `DLAA (100% · Preset K)`
  - `품질 / Quality (67% → 100% · Preset K)`
  - `균형·표준 / Balanced (58% → 100% · Preset K)`
  - `성능 / Performance (50% → 100% · Preset M, 권장)`
  - `울트라 성능 / Ultra Perf (33% → 100% · Preset L)`
- DLSS가 켜져 있을 때는 기존 50% 동적 해상도 저하가 자동으로 비활성화되며, DLSS 끄기 상태에서만 동적 해상도 50% 옵션이 동작합니다.

### 3. 실시간 프록시 & MASH Instancer 하드웨어 인스턴싱 (DXR 1.1 TLAS)
- `aiStandIn (.ass / .abc / .usd)`, `gpuCache (.abc)`, `mayaUsdProxyShape (.usd)` 프록시를 뷰포트 RTX에서 실시간으로 렌더링합니다.
- **MASH Instancer** (`MFnInstancer`)의 수십~수백 개 인스턴스를 공유 프로토타입 BLAS + 하드웨어 TLAS 인스턴싱으로 처리하여 메모리 증가 없이 빠르게 갱신합니다.
- 프록시 이동/회전/스케일, MASH 애니메이션, **Display Layer 숨기기**, **Isolate Select**, 프록시 재질 오버라이드를 실시간 반영합니다.

### 4. 리깅 디폼 고속 갱신 및 패키징 보강
- 스킨/블렌드셰입 변형 메시를 정적/동적 그룹으로 분리해 **DXR 1.1 BLAS In-Place Refit**으로 빠르게 갱신합니다.
- 배포 ZIP에 DXR 1.1 셰이더(`.dxil` / `.hlsl`)와 `nvngx_dlss.dll` / `nvngx_dlssd.dll`을 포함하여 별도 수동 설정 없이 바로 동작합니다.
