# ReaPencil 1.1.58

## Live Viewer 동영상 플레이어 방식 GPU 후처리 프레임 생성 · 대용량 씬 즉시 준비 진행창 · 프리뷰 경량화 (Fast Preview 및 프리뷰 FG 제거)

Live Viewer 재생 시 렌더 스레드를 블로킹하던 내부 SDK 프레임 생성을 **독립 프레젠트 큐 기반 GPU Optical-Flow 후처리 프레임 생성(전 GPU 지원)**으로 전면 개편하고, **대용량 씬 실행 시 즉시 진행창 표시**, **Maya 프리뷰 프레임 생성 및 구형 Fast Preview 정리**를 포함한 릴리스입니다.

### 핵심 기능 및 수정

- **Live Viewer 동영상 플레이어 방식 GPU 후처리 프레임 생성 (`live_post_fg.hlsl`, `live_post_fg.h`, `live_display.h`, `live_settings.h`, `live_viewer.cpp`)**:
  - 렌더 스레드는 내부 DLSS-FG / FSR-FG 블로킹 없이 순수 실제 프레임(포스트 프로세스·펜슬 라인·멀티 브러쉬 아웃라인·OCIO ViewLUT 포함)만 4슬롯 링 버퍼에 기록합니다.
  - 고우선순위 `presentQueue` 워커 스레드가 독립적으로 5단계 휘도·엣지·크로마(`Y, Edge, Cb, Cr`) 광학 흐름 계산 및 보간 프레임(`Off / Auto / 2x~6x`) 출력을 전담해 모든 GPU(NVIDIA RTX 20/30/40/50 · AMD · Intel)에서 부드럽게 재생됩니다.
  - 이중 중앙값(Median) + 엣지 보존 스무딩, 인접 일관성 검사, 신뢰도 우선 스플랫, Photometric 색상 일치 안전장치 및 자동 씬 컷 스냅을 적용해 하늘 줄무늬와 차체·캐릭터 뭉개짐 아티팩트를 억제했습니다.
- **대용량 씬 Live Viewer 즉시 준비 진행창 (`live_viewer.py`, `toon_viewport.py`)**:
  - Live Viewer 실행 직후(`<10ms`) 준비 진행창이 즉시 표시되어 텍스처 디코딩, 재질 동기화, 베이스 지오메트리 내보내기, 애니메이션 키 분석, 지오메트리 캐시 생성, 커브 인덱싱 단계별 진행률·경과 시간·취소 버튼을 실시간으로 보여줍니다.
- **Maya 뷰포트 프리뷰 프레임 생성 제거 (`preview_settings.py`, `toon_viewport.py`, `viewport_preview_toon.cpp`, `post_process.py`)**:
  - 뷰포트 프리뷰에서 프레임 생성 UI와 실행 경로를 완전히 제거해 Maya 뷰포트 조작 및 재생이 끊김 없이 안정적으로 동작하도록 정리했습니다.
- **구형 `ReaPencil Fast Preview` 렌더러 삭제 (`preview_renderers.py`, `viewport.py`, `install.py`)**:
  - Live Viewer로 역할이 완전히 대체된 구형 `ReaPencil Fast Preview` 렌더러와 관련 `.mll`/셰이더/스크립트를 정리했습니다(업데이트 설치 시 기존 잔여 파일도 자동 정리).

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.58-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
