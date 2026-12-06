# ReaPencil 1.0.9

**DX12 ↔ OpenGL Zero-Copy GPU 외부 메모리 & 타임라인 펜스 직결 파이프라인**을 도입하여 Maya Viewport 2.0의 모든 네이티브 도구·기즈모·마킹 메뉴·Quad Draw 호환성을 100% 유지하면서 **RTX 뷰포트 렌더링 속도를 2배 이상 가속**한 성능 업데이트입니다.

## 주요 변경 사항
- **DX12 ↔ OpenGL Zero-Copy GPU 메모리 직결 (`GL_EXT_memory_object_win32` + `GL_EXT_semaphore_win32`)**:
  - 기존 DX12 → CPU Readback(PCIe 다운로드) → `glTexSubImage2D`(PCIe 재업로드) 왕복과 프레임 종료 시점 CPU `waitGpu()` 대기를 완전히 제거했습니다.
  - Color(`RGBA16F`), Depth(`R32F`), Volumetric Fog(`RGBA16F`)용 `D3D12_HEAP_FLAG_SHARED` + `ALLOW_SIMULTANEOUS_ACCESS` **2-슬롯 공유 텍스처 캐시**를 적용해 동적 해상도(50% ↔ 100%) 전환 시 재할당·재임포트 없이 즉시 전환됩니다.
  - 공유 `ID3D12Fence` 타임라인 펜스로 DX12와 OpenGL이 GPU 측에서 비동기 파이프라이닝되며, `RtxVolFogPass` 활성 시 볼륨 포그 합성 직후(미실행 시 `cleanup()` 안전망) 완료 시그널을 반환합니다.
  - 미지원 드라이버·OIDN CPU 폴백·DLSS Frame Generation 경로에서는 기존 CPU 업로드 경로로 자동 폴백되며, `REAPENCIL_RTX_ZERO_COPY=0` 환경 변수로 언제든 비활성화/비교 테스트가 가능합니다.
- **실측 성능 개선 (Maya 2025, RTX 4070, 1660×981 뷰포트)**:
  - **DLSS-RR 정지 누적**: 12.04 ms (83 FPS) → **5.25 ms (190 FPS)** — **2.29배 가속** (`rtxGl` 1.01 ms → 0.08 ms)
  - **DLSS-RR 카메라 오빗**: 12.03 ms (83 FPS) → **5.19 ms (193 FPS)** — **2.32배 가속**
  - **비-DLSS A-Trous 풀해상도**: 14.39 ms (70 FPS) → **6.76 ms (148 FPS)** — **2.13배 가속**
  - **볼륨 포그 + 포스트 프로세싱 블룸**: 14.49 ms (69 FPS) → **6.73 ms (149 FPS)** — **2.15배 가속**
