# ReaPencil 1.1.35 — CPU 라인 일치 모드

## 사용법

**프리뷰 성능 설정 → 프리뷰와 Live 자동 모드에서 CPU 렌더와 같은 선 사용**이 기본으로 켜집니다. Maya 2025의 OpenGL Core 프리뷰에서 라인을 켜고, Live에서는 자동 모드를 사용하세요. 이 설정은 사용자 환경에 저장됩니다.

- 카메라, 필름 게이트, 프레임, 메시 표시 범위, 해상도와 슈퍼샘플링이 같을 때 선을 비교하세요. 패널과 렌더 출력의 픽셀 크기가 다르면 같은 굵기라도 화면에서 차지하는 비율이 달라집니다.
- 활성 패널에서 이동이나 편집을 멈추면 CPU 방식으로 그린 선이 준비되는 대로 교체됩니다. 그 전에 발생한 수정은 이전 요청의 결과를 무효화합니다. 빠르게 움직이거나 Maya에서 재생하는 동안과 비활성 패널은 빠른 선을 사용합니다. Live는 선을 프레임별로 준비하며, 준비 시간은 장면에 따라 다릅니다.
- 프리셋, 사용자 PNG, 선 종류별 전용 브러시, 숨은선, 교차선, 스무스 메시, 프로필, 테이퍼, 선폭 변화와 거리 감소를 최종 렌더의 설정으로 계산합니다. 전용 브러시를 바꿀 때 공통 브러시와 다른 선 종류의 값을 보존합니다.
- 색과 선폭에 각각 Maya 2D 텍스처와 UV 세트를 지정할 수 있습니다. 같은 파일을 덮어쓴 경우 Maya가 이전 픽셀을 유지하면 맵을 우클릭해 **맵 다시 불러오기**를 선택하세요. 잠겼거나 참조된 파일 노드, 외부에서 구동하는 파일 경로는 원본에서 갱신하세요. UDIM과 3D 투영은 브러시 맵에서 지원하지 않습니다.
- Live에서 F9 출력 해상도가 다르면 해당 크기의 라인을 요청합니다. Maya와 Live 연결을 유지하세요. 선 전용 PNG는 합성을 위해 투명 배경을 유지합니다.

## 검증 범위

CPU 메인 출력의 흰 배경 RGB와 커버리지 알파가 기준입니다. 같은 픽셀 위치에서 한쪽이라도 선이 있는 영역을 사용합니다. 두 이미지가 모두 비면 실패합니다. 알파의 교집합과 합집합 비율, 각 픽셀 최대 RGB 오차를 합산한 색상 일치율, RGBA 네 채널이 전부 같은 픽셀 비율 중 **가장 낮은 값**이 각 사례의 점수입니다. 한 픽셀 이동도 허용하지 않습니다.

Maya 2025, Windows x64, RTX 4070에서 256×160 기본 검사 216건, 1920×1080 대표 검사 23건, 681×389 키 애니메이션 12프레임을 점검했습니다. 기본 검사에는 선 모양 8종 × 브러시 5종 × 맵 구성 4종과 라인셋 편집 21건이 포함됩니다. 배경과 재질 후처리, 재생 속도, 전체 Maya UI나 모든 사용자 씬에 대한 보장 범위는 별도입니다.

## 다시 검사하기

저장소 루트에서 Maya 2025의 `mayapy`로 실행합니다. 출력 경로는 매번 빈 새 경로를 지정하세요. GPU 검사는 OpenGL 오프스크린 프레임버퍼와 DirectX 12 뷰어의 실제 RGB 및 선 텍스처를 읽습니다.

```powershell
mayapy -s -B tests/maya_line_parity.py validation/matrix
mayapy -s -B tests/maya_line_parity.py validation/hd --quick --width 1920 --height 1080
mayapy -s -B tests/maya_line_parity.py validation/keyed --animated --width 681 --height 389
mayapy -s -B tests/maya_line_map_edits.py
python -B -m unittest discover -s tests -p "test_*.py"
```

OpenGL 검사는 `REAPENCIL_TEST_GL`을 정의해 별도로 빌드한 테스트용 MLL이 필요합니다. Live 검사는 ReaPencil Live에서 생성한 단일 프레임 캐시 사본을 사용합니다. 아래 경로를 로컬 환경에 맞게 지정하세요.

```powershell
mayapy -s -B tests/maya_preview_gl.py validation/matrix --library validation/test-build/reaPencilToon.mll
python -B tests/native_live_line_parity.py validation/matrix --cache validation/live-cache --captures validation/matrix/live_gpu
```

각 결과는 `matrix.json`, `preview_gl/gl.json`, `live_gpu.json`에 기록됩니다. 일반 배포용 MLL에는 테스트 진입점이 포함되지 않습니다.
