# ReaPencil 1.1.30의 OSL 프리뷰

## 재질과 입력

- Maya의 Arnold 재질에 연결된 `aiOslShader`에서 출력 이름별로 색상과 스칼라를 구분합니다. 직접 입력한 수치, 연결한 이미지와 컨트롤러를 읽습니다.
- 기본 사칙연산, 조건식, 색상 혼합, `clamp`, `smoothstep`, 삼각함수 등으로 이루어진 순차 수식은 색상이나 UV 텍스처로 변환합니다. UV 수식의 기본 해상도는 128×128입니다. 이미지 입력이 있으면 한 변이 최대 1024픽셀인 공통 격자를 사용합니다.
- RTX 프리뷰와 라이브 뷰어에서는 지원하는 Paint와 LeafBreak의 OSL 코드를 인식해 GPU에서 계산합니다. 안료, 표면 질감, 거리와 시선에 따른 변화, 접촉부 음영, 나뭇잎 마스크를 반영합니다. 파일명이나 장면 경로에 의존하지 않습니다.
- 파일 텍스처에서 `colorGain`과 `colorOffset`을 선형 색상에 한 번 적용합니다. `aiRange`의 부드러운 전환 설정을 반영합니다.

## 지원 한계

범용 OSL 컴파일러는 포함하지 않습니다. 외부 OSO, 클로저, 반복문, 임의 함수 등은 지원하지 않습니다. 전용 GPU 구현은 확인한 셰이더 코드와 일치해야 하며 파라미터 조정은 가능합니다. 코드를 변경해 인식되지 않으면 일반 수식 처리를 시도합니다. 수식도 지원하지 않는 경우에는 연결된 안료나 기본색, 마스크를 우선 사용합니다. 읽을 수 있는 입력이 없으면 색상은 중간 회색, 마스크는 불투명으로 처리합니다.

노이즈, 투명 경계, 간접광과 그림자는 Arnold와 차이가 있을 수 있습니다. 최종 결과는 Arnold로 확인하세요.

## 설치와 확인

Maya 2025 / Windows x64용입니다. 기존 사용자는 작업을 저장하고 **ReaPencil → 업데이트**를 선택하세요. 수동 설치 시 릴리스에 첨부된 **ReaPencil-1.1.30-Maya2025-Windows-x64.zip**을 모두 풀고 Maya와 라이브 뷰어를 종료한 뒤 `INSTALL.cmd`를 실행하세요. 다시 Maya를 열어 ReaPencil Preview에서 RTX를 선택하세요. GPU 드라이버가 셰이더를 처음 준비할 때는 몇 분이 걸릴 수 있습니다.

개발용 테스트는 소스 폴더에서 실행합니다. 마지막 테스트는 별도의 검증용 장면이 있을 때만 실행합니다. 해당 장면과 텍스처는 배포본에 포함되지 않습니다.

```text
python -B -m unittest discover -s tests -p test_osl_expression.py
mayapy -s -B tests/maya_osl_materials.py
mayapy -s -B tests/maya_osl_scene.py path/to/scene.mb
```
