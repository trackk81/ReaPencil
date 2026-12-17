# ReaPencil 1.1.27

## 라이브 뷰어 Shading / Line 2-토글 버튼 및 라인 단독 표시·렌더

### 핵심 개선
- **`Shading` / `Line` 2개 토글 버튼 추가 (`S` / `L` 단축키)**: 라이브 뷰어 하단 툴바의 단일 라인 토글을 **`Shading ON/OFF`**와 **`Line OFF/GPU/Vector/Exact`** 2개 버튼으로 분리했습니다.
  - 기본값(`Shading ON`, `Line OFF`): 쉐이딩만 표시
  - `Line ON`(`L`): 쉐이딩 + 라인 합성 표시
  - `Shading OFF`(`S`): **라인만 단독 표시** (둘 다 동시에 꺼져 빈 화면이 되지 않도록 자동 연동)
- **라인 단독 표시 최적화**: `Shading OFF` 시 라이브 뷰어 화면과 MP4 출력에서는 ACES ViewLUT·DOF·포스트프로세스를 건너뛰어 어두운 라인이 선명하게 보이는 순백색 배경으로 합성하며, DLSS Frame Generation 재생 중에도 동일하게 유지됩니다.
- **라인 단독 F9 투명 알파 출력**: `Shading OFF` 상태에서 F9 렌더로 **PNG / EXR**을 출력하면 배경이 투명한 알파 라인 패스로 저장됩니다(EXR은 표준 premultiplied Linear RGBA, PNG는 색 프린지 없는 straight 알파 sRGB). 불필요한 다중 SPP·디노이저 단계를 생략해 즉시 출력합니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.27-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
