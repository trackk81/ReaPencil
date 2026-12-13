# ReaPencil 1.1.24

## 라이브 뷰어 Settings · 오프라인 Render · OCIO 동기화 · FG 페이싱 개선

### 새 기능
- **라이브 뷰어 Settings 창 (`F2`)**: 업스케일러(NVIDIA DLSS / AMD FSR / Intel XeSS), 내부 해상도(`Native 100%`, `DLAA 100%`, `Quality 67%`, `Balanced 58%`, `Perf 50%`, `Ultra 33%`), 디노이저(`DLSS-RR`, `Hybrid + OIDN`, `GPU A-Trous`, `Off`), 프레임당 샘플(`1–16 SPP`), 정지 누적 목표 샘플(`1–256 SPP`), 재생 레이 품질(`Full / Fast Rays`), 재생 프레임 생성(`Off / Auto / 2x–6x`, RTX 40·50 DLSS-FG 및 AMD FSR-FG)을 실시간으로 조절할 수 있습니다.
- **라이브 뷰어 Render 창 (`F9`)**: Maya Render Settings의 해상도와 프레임 범위를 기본값으로 가져오며, `Preview / High / Final / Ultra (150% SSAA)` 프리셋, Firefly Clamp, `OIDN High`(최종 청크 1회 실행), `PNG (sRGB)`·`16-bit Half Linear HDR EXR`·`MP4 (H.264)` 단일 프레임 및 시퀀스/영상 출력을 지원합니다.
- **라이브 뷰어 전용 아이콘**: 작업 표시줄과 창 제목 표시줄에 ReaPencil 전용 아이콘을 적용했습니다.

### 화질 및 재생 개선
- **Maya Color Management (OCIO) 3D LUT 자동 동기화**: 포스트 프로세싱 OFF 상태에서 Arnold RenderView와 밝기·대비가 달라지던 문제를 해결했습니다. 현재 Maya의 Color Management/View Transform(`ACES 1.0 SDR-video`, `Un-tone-mapped`, 커스텀 OCIO 등)을 33³ HDR Shaper 3D LUT로 자동 동기화해 라이브 뷰어 화면과 PNG/MP4 출력에 적용하며, EXR은 순수 리니어 HDR을 유지합니다.
- **필름 그레인 사선 스트라이핑 근본 수정**: 고해상도·150% SSAA 렌더에서 나타나던 사선 무늬의 원인인 FP32 `sin()` 해시를 32비트 정수 PCG 해시로 교체하고(라이브 뷰어 + 뷰포트 프리뷰), 150% SSAA 그레인 셀 크기를 보정했습니다.
- **재생 속도 및 프레임 생성(FG) 페이싱 개선**: 높은 SPP에서 `emaRealMs` 과소 추정으로 매 원본 프레임마다 발생하던 120~285 ms 멈춤과 Windows 15.6 ms 타이머 뭉침을 해결했습니다. 고해상도 타이머·트리플 버퍼링·위상 정렬·GPU 대기 선행 보정을 적용하고, `Scene FPS` 및 `Uncapped + FG`에서 실시간 타임라인 속도가 유지되도록 수정했습니다.

[라이브 뷰어 사용법](https://github.com/trackk81/ReaPencil/blob/v1.1.24/docs/live-viewer.md)

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.24-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
