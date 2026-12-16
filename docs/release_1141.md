# ReaPencil 1.1.41 · Maya 노드를 OSL 입력에 연결하기

RTX 프리뷰와 Live에서 Maya 재질 그래프가 계산한 값을 일반 수치형 OSL과 BrushStudio가 받을 수 있습니다. Maya의 원래 노드와 연결을 유지합니다.

## 사용 예시

1. Maya의 Hypershade에서 Ramp의 Out Color를 BrushStudio Dabs의 Pigment에 연결합니다. 그 사이에 Multiply Divide 또는 Blend Colors를 넣어도 됩니다.
2. 램프에 색상 지점을 추가하거나 위치를 바꿉니다. 연결된 Place 2D Texture의 반복과 오프셋도 조절할 수 있습니다.
3. ReaPencil의 OSL 실행 경로에서 해당 셰이딩 그룹에 `Maya → OSL`과 `GPU · BrushStudio` 또는 `GPU · OSL`이 표시되는지 확인합니다.

GPU는 표면의 각 교차점에서 UV 또는 공간 좌표에 따라 지원되는 입력을 계산합니다. 제어점 편집과 재연결은 재질 데이터에 반영됩니다. 기본 직접 계산 모드에서는 UV 이미지로 굽지 않습니다. 이미지 파일은 원본 픽셀을 읽습니다.

## 지원 범위

- 재질 그래프가 지원하는 Ramp, Checker, Grid, Noise, Fractal, Remap, Multiply Divide, Reverse, Blend Colors 등의 출력과 RGB·XYZ 개별 채널을 사용할 수 있습니다. 중간 노드도 지원되는 연결이어야 합니다.
- 일반 수치형 OSL에서 같은 입력을 여러 번 참조하면 결과를 재사용합니다. 연결된 입력의 1차 `Dx`와 `Dy`가 필요할 때만 인접 위치를 계산합니다. 미분은 한 픽셀 간격의 유한 차분이므로 Arnold와 다를 수 있습니다.
- 지원되는 BrushStudio Dabs의 Pigment, Mask, ObjectMap, 색조, 강도, 거칠기 및 금속성 등의 입력에 적용됩니다. 검사 모드와 셰이더 전환은 표면 전체에 같은 값이 필요합니다.
- OSL 프로그램 하나에 Maya의 서로 다른 계산 결과를 최대 8개까지 보관합니다. 입력별로 필요한 미분 방향마다 한 칸씩 추가로 사용합니다. 일반 OSL은 최대 128개 명령과 16개 레지스터를 사용합니다. 사용하지 않는 일반 OSL 입력은 그래프 연결 단계에서 제외합니다.
- 임의의 서드파티 노드, 지원 범위 밖의 OSL 문법과 순환 연결은 처리할 수 없습니다. 지원되지 않는 연결은 Script Editor의 경고와 OSL 실행 경로에서 확인할 수 있습니다. 전체 셰이딩은 Arnold로 확인하세요.

## 검증

Maya 2025 소스 체크아웃에서 `mayapy -s -B tests/maya_osl_graph_inputs.py`를 실행하면 별도 프로세스에서 장면을 생성합니다. 램프, 개별 채널, 입력 미분, 배치, 노드 재연결과 복원에 따른 Live 전송 데이터를 확인합니다. `tests/maya_direct_graph_connections.py`와 `tests/maya_osl_gpu.py`는 기존 재질 그래프와 OSL 출력을 검사합니다.

새 입력을 읽는 셰이더와 재질 데이터를 만드는 스크립트를 함께 설치하고 Maya와 Live를 다시 시작하세요.
