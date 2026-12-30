# ReaPencil for Maya

Maya 2025 / Windows x64용 선 렌더링 플러그인입니다. 뷰포트 프리뷰와 최종 CPU 렌더, 라인셋, 독립 브러시, Merge Groups, 렌더 요소와 PNG·SVG·EPS 출력을 지원합니다.

## 1.1.67 업데이트

프리뷰와 라이브 뷰어에서 메시·프록시 삭제와 실행 취소를 빠르게 처리합니다. OSL 노이즈 계산과 ASS 관목의 잎 색상, 명암, 투영 무늬를 개선했습니다. [삭제와 재질 표현 변경 사항](docs/release_1167.md)

## 1.1.66 업데이트

ReaPencil Preview를 사용하는 동안 OSL 재질이 있어도 선택한 렌더러가 유지됩니다. [프리뷰 설정과 대형 장면 편집](docs/release_1166.md)

## 1.1.65 업데이트

Maya에서 새 `aiOslShader`를 연결하거나 코드를 고치면 RTX 프리뷰가 실행 방법을 자동으로 선택합니다. GPU에서 처리하기 어려운 색상과 UV 패턴은 설치된 Arnold로 계산합니다. [1.1.65 당시의 동작](docs/release_1165.md)

## 1.1.64 업데이트

대형 배경의 RTX 프리뷰에서 정점 데이터가 2GiB를 넘으면 첫 샘플을 만들지 못하던 문제를 수정했습니다. 대규모 Arnold 스탠드인도 작은 단위로 나누어 처리합니다. [1.1.64 변경 사항](docs/release_1164.md)

## 1.1.63 업데이트

변형되는 메시에서 표면 브러시 선을 갱신하는 시간을 줄였습니다. RTX 미리보기에서 일부 천 재질이 사라지던 문제를 수정하고, 파일 텍스처의 노출과 Arnold 방향광의 각도를 반영했습니다. [1.1.63 변경 사항](docs/release_1163.md)

## 설치

최신 릴리스의 Assets에서 `ReaPencil-버전-Maya2025-Windows-x64.zip`을 내려받아 전체 압축을 풀고 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**를 사용할 수 있습니다. [최신 릴리스](https://github.com/trackk81/ReaPencil/releases/latest)

설치 후 Maya 2025를 실행합니다. 자동 로드가 꺼져 있다면 Script Editor의 Python 탭에서 실행하세요.

```python
import reapencil_start
reapencil_start.launch()
```

Plug-in Manager의 주 플러그인은 `reaPencil.py`입니다. 보안 경고가 나오면 설치 위치와 플러그인 이름을 확인한 뒤 허용하세요.

## 뷰포트와 렌더

뷰포트 **Renderer → ReaPencil Preview**를 선택하거나 **ReaPencil → 라이브 뷰어(Live Viewer)**를 실행합니다. 오른쪽 옵션 버튼에서 뷰포트 성능, `aiToon`·RTX 실시간 면 쉐이딩/그림자, 교차선(기본 OFF) 설정을 바꿉니다. 선 종류·브러시·오브젝트·재질 대상은 Line Window에서 편집하며, 정확한 최종 결과는 CPU 렌더 또는 라이브 뷰어 오프라인 출력으로 확인합니다.

GPU 라인 프리뷰에는 Viewport 2.0 OpenGL Core Profile과 OpenCL fp64 지원이 필요합니다. RTX 프리뷰는 Direct3D 12와 DXR 1.1을 사용합니다. 프리뷰 옵션의 **RTX 업스케일러**에서 NVIDIA DLSS, AMD FSR, Intel XeSS를 선택할 수 있으며 사용 가능한 기능은 GPU와 드라이버에 따라 달라집니다.

## 호환과 한계

지원되는 Pencil+ 장면 설정을 읽어 이관할 수 있으며, Pencil+가 설치되지 않은 환경의 지원되는 저장 속성도 처리합니다. 원본 전체 기능이나 모든 브러시·폐곡선·뷰포트 표현의 일치를 보장하지 않습니다. 지원되지 않는 항목은 이관 검사 결과를 확인하세요.

PSOFT 원본 플러그인·바이너리·셰이더·라이선스 코드는 배포하지 않습니다. [외부 구성요소 고지](THIRD_PARTY_NOTICES.txt)를 확인하세요.

## 소스와 빌드

릴리스 ZIP의 `SHA256SUMS.json`에서 구성 파일의 SHA-256을 확인할 수 있습니다. ZIP 자체의 SHA-256은 같은 릴리스의 `.sha256` 파일에 있습니다.

네이티브 Maya 모듈을 다시 빌드하려면 Maya 2025 SDK와 MSVC가 필요합니다. 일반 프리뷰 외곽선은 `tools/build_draw227.ps1`, `aiToon`·RTX 실시간 면 쉐이딩 및 라이브 뷰어는 `tools/build_toon.ps1`로 빌드합니다.
