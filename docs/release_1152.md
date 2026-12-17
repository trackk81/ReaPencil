# ReaPencil 1.1.52

## 다중 UV `layeredTexture` 범용 GPU 합성 지원 · Circular Ramp 반경 정확도 수정

서로 다른 UV 세트(`uvChooser`로 연결된 `uv0` / `uv1`)가 여러 레이어에 걸쳐 섞여 있는 Maya `layeredTexture` 셰이더에서 잘못된 UV로 베이킹되어 검은 얼룩이 나타나던 문제를 근본 수정한 릴리스입니다.

### 핵심 수정

- **다중 UV `layeredTexture` 범용 GPU 레이어 합성 (`rtx_pathtracer.hlsl`, `toon_viewport.py`)**:
  - 기존 듀얼 UV 분리는 하단 1개 UV 그룹 위에 상단 반대 UV 레이어가 **1장**일 때만 분리되고, `UV1 베이스 + 다중 UV0 레이어` / `UV0 → UV1 → UV0 교차` / `컬러(UV1)·알파(UV0) 혼용` 그래프는 단일 UV0 텍스처로 합쳐져 UV 불일치(검은 얼룩 등)가 발생했습니다.
  - `RtxWorldProjLayer.flags`에 레이어별 명시적 컬러 UV / 알파 마스크 UV 플래그(`0x200000` / `0x800000` / `0x400000`)를 추가해, `layeredTexture`의 모든 상단 레이어를 Arnold와 동일한 순서·블렌드 모드(`Over`, `Multiply`, `HardLight/Saturate`, `Add` 등)·각자 고유 UV 세트로 GPU에서 직접 합성하도록 개선했습니다.
- **라이브 그래프 `Circular Ramp` 반경 보정**:
  - `rtx_pathtracer.hlsl` 라이브 그래프의 Circular Ramp(`type=4`) 반경 계수를 Arnold `MayaRamp` 실측값(`sqrt(2) * length(d)`)과 일치시켰습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.52-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
