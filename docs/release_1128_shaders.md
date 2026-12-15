# ReaPencil 1.1.28 재질 프리뷰

Maya 2025의 ReaPencil Preview에서 RTX를 켜면 Arnold 조명이 없는 장면에서도 Maya 재질이 표시됩니다. Live Viewer도 같은 Maya 재질 변환기를 사용합니다. RTX를 끈 상태에서는 기존 Viewport 2.0과의 역할 분담을 유지합니다.

## 편집할 때 달라지는 점

- 하나의 `network` 노드에서 여러 색상을 연결해도 각 출력의 값을 따로 읽습니다. 기본색, 강조색, 발광색이 같은 값으로 표시되던 문제를 수정했습니다.
- R·G·B 또는 X·Y·Z 중 한 채널만 연결해도 나머지 채널 값을 유지합니다. `layeredShader`의 개별 레이어를 편집할 때 이전 값이 남던 문제도 수정했습니다.
- `shadingEngine.surfaceShader`에 텍스처나 색상 유틸리티를 바로 연결하면 해당 출력의 색을 표시합니다. 별도 조명 계산이 필요 없는 색상은 발광 재질로 변환합니다.
- Maya가 계산한 텍스처의 픽셀을 한 번에 복사합니다. 여러 재질이 공유하는 수치나 색상 컨트롤은 텍스처를 생성하지 않고 읽습니다.

## 지원 범위

| 노드 | 프리뷰에 반영하는 값 | 차이가 날 수 있는 부분 |
| --- | --- | --- |
| Maya `openPBRSurface` | 기본색, 금속성, 스페큘러, 코트, 투과, 불투명도 등 | Arnold와의 광학 모델 차이 |
| `anisotropic`, `hairTubeShader`, `oceanShader` | 색상, 투명도, 하이라이트, 이방성 등 | 실제 모발 곡선과 파도 시뮬레이션 |
| `rampShader`, `layeredShader` | 색과 스페큘러의 램프, 레이어 순서 및 마스크 | 각도별 발광과 투명도는 평균값을 사용하며 복잡한 반사와 다중 반투명 합성은 근사합니다. |
| `shadingMap`, `materialFacade`, `useBackground` | 연결한 맵과 하드웨어 프록시, 배경과 그림자 | 특수 좌표 변환과 외부 셰이더의 내부 연산 |
| `aiClipGeo`, `aiTraceSet`, `aiWrite*` | 교차면에 할당한 재질이나 카메라에 보이는 색상 | 실제 형상 절단, 광선별 집합 필터링, 별도 AOV 출력은 지원하지 않습니다. |
| `aiCheckerboard`, `aiUvTransform`, `aiStateFloat` | 체크 패턴, 반복과 오프셋, 회전과 뒤집기, U·V 값 | 세부 필터 및 모든 좌표계 조합 |
| Arnold 수학 및 변환 노드 | `aiPow`, `aiLog`, `aiDot`, `aiCross`, `aiLength`, `aiNormalize`, `aiTrigo`, 색상·벡터·스칼라 변환 등 | UV로 표현할 수 없는 광선별 입력 |
| `envFog`, `lightFog`, `volumeFog`, `volumeShader`, `particleCloud` | 메시 내부의 색상, 밀도, 투과, 발광 값을 균일한 볼륨으로 근사합니다. | 유체 그리드와 입자별 시뮬레이션 |

기존 Arnold 재질의 지원 범위는 [Arnold 재질 프리뷰](arnold_preview.md)에서 확인할 수 있습니다. 전용 처리 경로가 없는 Maya 노드는 Maya의 소프트웨어 셰이딩으로 UV 색상을 샘플링합니다. Arnold 전용 그래프에서는 가능한 경우 연결된 입력이나 기본색을 사용합니다. 임의의 OSL 코드, 사용자 플러그인, 전체 Arnold 노드의 동작을 모두 재현하지는 않습니다. `.ass` 스탠드인에 포함된 재질은 별도의 프록시 변환기를 사용합니다.

## 외부 파일

- `aiMaterialXShader`는 접근 가능한 MaterialX 파일과 해당 텍스처가 필요합니다. 최상위 `standard_surface` 또는 `open_pbr_surface`의 일부 속성과 기본색에 직접 연결한 이미지를 읽습니다.
- `aiAxfShader`는 실제 AxF 파일과 MtoA의 AxF 변환 모듈이 필요합니다. 별도 프로세스로 변환하며 실제 AxF 이미지 품질은 검증하지 않았습니다.

## 검증 범위

Maya 2025와 MtoA에서 등록된 표면 셰이더 35종 중 외부 파일이 필요한 2종을 제외한 33종과 볼륨 셰이더 6종의 재질 변환을 확인했습니다. 이 검사는 Maya의 실제 노드 연결을 사용하고 GPU 전송 함수를 모의 호출합니다. 최종 이미지 일치율을 측정하는 검사는 포함하지 않습니다.

저장소 루트에서 Maya 2025의 `mayapy`로 다음 테스트를 실행할 수 있습니다.

- `tests/maya_shader_coverage.py`에서 재질 변환, 색상 컨트롤, 레이어 편집, 유틸리티 출력을 확인합니다.
- `tests/maya_arnold_materials.py`에서 MaterialX 예제와 연결 변경 60건을 전체 재계산 결과와 비교합니다.
- `tests/maya_live_graph.py`에서 재질과 조명 맵 편집, 텍스처 재사용, 마우스 이벤트를 확인합니다.
- `tests/test_arnold_math.py`에서 상수와 이미지 입력의 수학 연산을 확인합니다. NumPy가 설치된 일반 Python에서도 실행할 수 있습니다.
