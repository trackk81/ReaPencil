# ReaPencil for Maya

Maya 2025 / Windows x64용 선 렌더링 플러그인입니다. 뷰포트 프리뷰와 최종 CPU 렌더, 라인셋, 독립 브러시, Merge Groups, 렌더 요소와 PNG·SVG·EPS 출력을 지원합니다.

## 1.1.48 업데이트

RTX 프리뷰와 Live Viewer가 업스케일러, 해상도 모드, 디노이저와 정지 화면의 목표 샘플 수를 공유합니다. 투명 재질과 일부 셰이더 연결이 빠지던 문제를 수정하고, 지원되는 투명도 그래프의 첫 GPU 컴파일 시간을 줄였습니다.

[변경 사항과 검증 범위](docs/release_1148.md)

## 1.1.45 업데이트

업데이트 창을 다시 열면 검증을 마친 다운로드는 100%로 표시됩니다. 설치 도우미가 응답했는지 확인하고, 종료를 기다리는 프로세스의 이름과 PID를 표시합니다. 중단된 작업은 다시 시도할 수 있습니다.

[설치 대기 상태 확인 및 복구](docs/release_1145.md)

## 1.1.44 업데이트

RTX 프리뷰와 Live의 첫 화면을 더 빨리 표시하도록 재질과 조명을 함께 확인해 필요한 GPU 코드만 준비합니다. 프리뷰 해상도와 샘플 수는 기존 설정을 유지합니다. 재질 연결을 바꾸거나 조명을 추가하면 다음 렌더에서 셰이더를 다시 선택합니다.

[첫 실행과 셰이더 선택](docs/release_1144.md)

## 1.1.43 업데이트

RTX 프리뷰와 Live에서 씬에 맞는 셰이더를 선택하고 GPU 준비와 데이터 업로드를 병행합니다. 다음 실행에서는 같은 PC에서 만든 GPU 파이프라인 캐시를 재사용합니다. 새 셰이더가 처음 필요한 경우에는 준비 시간이 걸릴 수 있습니다.

[셰이더 선택과 로컬 캐시](docs/release_1143.md)

## 1.1.42 업데이트

Maya 노드를 여러 개 연결한 OSL 재질에서 기존 8개 입력 제한을 없앴습니다. RTX 프리뷰와 Live는 필요한 시점에 입력을 읽습니다. 단순한 램프의 색상이나 위치를 편집하면 해당 부분을 갱신합니다.

[OSL 입력 처리와 검증 범위](docs/release_1142.md)

## 1.1.41 업데이트

RTX 프리뷰와 Live에서 Maya 램프, 체크무늬, 색상 혼합과 곱셈 등의 계산 결과를 OSL 입력에 직접 연결할 수 있습니다. BrushStudio의 색상과 마스크를 편집하면 GPU가 새 값으로 붓결을 계산합니다.

[Maya 노드와 OSL 연결 방법 및 지원 범위](docs/release_1141.md)

## 1.1.40 업데이트

RTX 프리뷰와 Live가 씬 크기에 맞춰 GPU 재질 버퍼를 확장합니다. 램프 색상 지점의 텍스처, 알파 마스크, 범프 높이와 시선 각도에 따른 투명도를 GPU에서 직접 계산합니다.

[대형 씬의 재질 처리와 지원 범위](docs/release_1140.md)

## 1.1.39 업데이트

하나의 재질을 여러 메시가 공유해도 RTX 프리뷰와 Live가 각 메시의 로컬 좌표를 사용합니다. Brush Studio Sets의 붓결, 노멀, 빗금과 그림자 빗금을 같은 컨트롤러로 편집할 수 있습니다.

[공유 재질의 오브젝트 좌표와 적용 범위](docs/release_1139.md)

## 1.1.38 업데이트

RTX 프리뷰와 Live에서 여러 단계로 연결된 `aiMixShader` 스위치를 따라가고, OSL의 `Dx`, `Dy`, `filterwidth`를 GPU에서 계산합니다. Brush Studio Sets의 `NormalRadius`를 0으로 유지해도 붓결 노멀과 빗금을 편집할 수 있습니다.

[재질 스위치와 OSL 미분 사용법](docs/release_1138.md)

## 1.1.37 업데이트

RTX 프리뷰와 Live에서 BrushHatch 빗금을 붓결 위에 표시합니다. 선 간격과 굵기, 교차선, 잉크 색, 붓결 노멀과 방향광 회전을 편집하면 재질을 다시 계산합니다.

[BrushHatch 사용법과 지원 범위](docs/release_1137.md)

## 1.1.36 업데이트

RTX 프리뷰와 Live가 지원하는 OSL 코드와 Maya 절차형 재질을 표면에서 직접 계산합니다. 선 맵도 선이 지나는 위치만 평가합니다. 자동 베이킹은 기본으로 꺼집니다.

[실시간 재질과 라인 맵의 사용법 및 지원 범위](docs/release_1136.md)

## 1.1.35 업데이트

프리뷰와 Live 자동 모드에서 CPU 렌더와 같은 방식으로 선을 그립니다. 브러시 프리셋, 색·선폭 맵, 숨은선과 전용 브러시를 지원합니다. 뷰를 움직이거나 슬라이더를 조작하는 동안에는 빠른 프리뷰를 유지하고 편집이 끝나면 정밀한 선으로 교체합니다.

[라인 일치 모드와 검증 방법](docs/release_1135.md)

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
