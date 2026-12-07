# ReaPencil 1.1.2

DX12 RTX 뷰포트(`Use All Lights` 활성화)와 ReaPencil 라인 프리뷰를 함께 사용할 때 **깃털·머리카락·겹쳐진 의상 등 얇은 레이어 메쉬의 뒷면 라인이 앞쪽 표면을 뚫고 투영(X-ray bleed-through)되던 깊이 정밀도 문제를 해결**한 업데이트입니다.

## 주요 변경 사항

### 1. DX12 RTX 깊이 버퍼 서브픽셀 평면 복원 및 바이어스 정밀화 (`viewport_preview_toon.cpp`)
- `RtxCompositePass`의 `gl_FragDepth` 기록 시 카메라 거리의 0.3%~1.2%에 달하던 과도한 깊이 뒤밀림 바이어스를 **`0.005%~0.015%` 수준(최대 80배 축소)**으로 줄였습니다.
- 이웃 깊이 기울기(`gx, gy`, 실루엣 경계 자동 제외)를 이용한 **서브픽셀 평면 깊이 복원(`dExact`)**을 적용해, DLSS 업스케일링(67%/50% 저해상도 깊이) 환경에서도 앞쪽 라인 끊김 없이 얇게 겹친 뒤쪽 라인을 정확히 가립니다.

### 2. 정지/수렴 프레임 픽셀 중심 깊이 고정 (`rtx_pathtracer.hlsl`, `rtx_pathtracer.dxil`)
- `sampleNum == 0` 첫 샘플(비-Halton)이 `spp > 1` 정지 프레임에서도 항상 정확한 픽셀 중심 `(0.5, 0.5)`을 추적하도록 수정해 `gCompDepthOut`의 서브픽셀 지터 오차를 제거했습니다.
