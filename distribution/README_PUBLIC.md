# ReaPencil for Maya

Maya 2025 / Windows x64용 선 렌더링 플러그인입니다. 뷰포트 프리뷰와 최종 CPU 렌더, 라인셋, 독립 브러시, Merge Groups, 렌더 요소와 PNG·SVG·EPS 출력을 지원합니다.

## 1.1.16 업데이트

대형 애니메이션 장면에서 라인 프리뷰를 켤 때 발생하던 OpenBLAS 접근 위반을 수정했습니다. 텍스처를 미리 읽고 재질을 합성할 때 쓰는 메모리도 줄였습니다. RTX 프리뷰의 업스케일러에 AMD FSR과 Intel XeSS를 추가했으며, FSR은 재생 중 프레임 생성도 지원합니다. [1.1.16 변경 사항과 실측 결과](docs/release_1116.md)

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
