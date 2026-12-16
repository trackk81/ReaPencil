# ReaPencil for Maya

Maya 2025 / Windows x64용 선 렌더링 플러그인입니다. 뷰포트 프리뷰와 최종 CPU 렌더, 라인셋, 독립 브러시, Merge Groups, 렌더 요소와 PNG·SVG·EPS 출력을 지원합니다.

## 1.1.34 업데이트

RTX 프리뷰가 여러 OSL 셰이더를 연결한 수식과 표면 출력을 GPU에서 직접 계산합니다. BrushStudio의 지원되는 컨트롤은 텍스처를 다시 굽지 않고 갱신합니다. **ReaPencil → OSL 재질 → OSL 실행 방식 확인**에서 현재 재질별 실행 방식을 확인할 수 있습니다.

[GPU 지원 범위와 Arnold 전환 조건](docs/release_1134.md)

## 1.1.33 업데이트

OSL 재질의 컨트롤 슬라이더를 움직이면 작은 프리뷰가 먼저 갱신됩니다. 손을 놓으면 중간 해상도를 거쳐 설정한 해상도로 복원됩니다. Maya에서 컨트롤러를 선택하지 않아도 연결된 속성의 변화를 감지합니다.

[슬라이더 반응과 최종 해상도](docs/release_1133.md)

## 1.1.32 업데이트

OSL로 만든 붓자국이 물체에 맞춰 표시되고 노멀에 따라 하이라이트도 달라집니다. 같은 셰이더의 여러 출력을 함께 계산하며, 컨트롤을 편집한 뒤 이전 재질이 남던 문제를 수정했습니다.

[노멀 연결과 지원 범위](docs/release_1132.md)

## 1.1.31 업데이트

ReaPencil Preview와 라이브 뷰어에서 새 OSL 셰이더를 Arnold로 계산해 텍스처로 표시합니다. 사용자 함수·반복문·노이즈, 연결된 OSL 노드, 외부 셰이더를 지원합니다. **ReaPencil → OSL 재질**에서 해상도와 자동 계산을 설정하고 전체 장면을 Arnold IPR로 확인할 수 있습니다.

[사용법과 지원 범위](docs/release_1131.md)

## 1.1.30 업데이트

Arnold OSL 재질의 색상·마스크와 UV 수식을 프리뷰에서 표시합니다. RTX에서는 지원하는 Paint와 LeafBreak 셰이더의 질감, 원근에 따른 색 변화, 나뭇잎의 투명도까지 계산합니다.

[OSL 지원 범위와 설치 방법](docs/release_1130.md)

## 1.1.29 업데이트

ReaPencil Preview에서 디렉셔널 라이트를 반복해서 회전하거나 이동한 뒤 화면이 멈추던 문제를 수정했습니다. 프리뷰와 라이브 뷰어에서 셰이더 준비에 시간이 걸리면 진행률과 경과 시간을 표시합니다.

[1.1.29 변경 사항과 설치 방법](docs/release_1129.md)

## 1.1.28 업데이트

대형 장면의 카메라 뷰에서 ReaPencil Preview와 Live Viewer가 렌더링을 시작하지 못하던 문제를 수정했습니다. Arnold 스탠드인 처리와 카메라·재질 편집을 개선하고 Maya 및 Arnold 셰이더 지원을 확대했습니다.

[변경 사항](docs/release_1128.md) · [카메라와 라이브 뷰어](docs/release_1128_camera.md) · [셰이더 지원 범위](docs/release_1128_shaders.md)

## 설치

최신 릴리스의 Assets에서 `ReaPencil-버전-Maya2025-Windows-x64.zip`을 내려받아 전체 압축을 풀고 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**를 사용할 수 있습니다. [최신 릴리스](https://github.com/trackk81/ReaPencil/releases/latest)

설치 후 Maya를 다시 실행합니다. 필요한 경우 Script Editor의 Python 탭에서 실행하세요.

```python
import reapencil_start
reapencil_start.launch()
```

Plug-in Manager의 주 플러그인은 `reaPencil.py`입니다. 보안 경고가 나오면 설치 위치와 플러그인 이름을 확인한 뒤 허용하세요.

## 뷰포트와 렌더

뷰포트 **Renderer → ReaPencil Preview** 또는 **ReaPencil Fast Preview**를 선택합니다. 오른쪽 옵션 버튼에서 뷰포트 성능, `aiToon` 면 쉐이딩/그림자, 교차선(기본 OFF) 설정을 바꿉니다. 선 종류·브러시·오브젝트·재질 대상은 Line Window에서 편집합니다. 고속 프리뷰는 라인셋에 등록된 오브젝트나 재질에 적용되며, 정확한 최종 결과는 CPU 렌더로 확인합니다.

GPU 라인 프리뷰에는 Viewport 2.0 OpenGL Core Profile과 OpenCL fp64 지원이 필요합니다. RTX 프리뷰는 Direct3D 12와 DXR 1.1을 사용합니다. 프리뷰 옵션의 **RTX 업스케일러**에서 NVIDIA DLSS, AMD FSR, Intel XeSS를 선택할 수 있으며 사용 가능한 기능은 GPU와 드라이버에 따라 달라집니다.

## 호환과 한계

지원되는 Pencil+ 장면 설정을 읽어 이관할 수 있으며, Pencil+가 설치되지 않은 환경의 지원되는 저장 속성도 처리합니다. 원본 전체 기능이나 모든 브러시·폐곡선·뷰포트 표현의 일치를 보장하지 않습니다. 지원되지 않는 항목은 이관 검사 결과를 확인하세요.

PSOFT 원본 플러그인·바이너리·셰이더·라이선스 코드는 배포하지 않습니다. [외부 구성요소 고지](THIRD_PARTY_NOTICES.txt)를 확인하세요.

## 소스와 빌드

릴리스 ZIP의 `SHA256SUMS.json`에서 구성 파일의 SHA-256을 확인할 수 있습니다. ZIP 자체의 SHA-256은 같은 릴리스의 `.sha256` 파일에 있습니다.

네이티브 Maya 모듈을 다시 빌드하려면 Maya 2025 SDK와 MSVC가 필요합니다. 일반 프리뷰 외곽선은 `tools/build_draw227.ps1`, `aiToon` 실시간 면 쉐이딩은 `tools/build_toon.ps1`, CPU 알파 커널은 `tools/build_alpha219.ps1`, CPU 선 커널은 `tools/build_segments222.ps1`, 맵 브러시는 `tools/build_brush223.ps1`로 빌드합니다. 고속 프리뷰는 기존 `tools/build_fast159.ps1`을 사용합니다.
