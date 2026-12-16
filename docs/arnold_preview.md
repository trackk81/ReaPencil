# ReaPencil RTX의 Arnold 재질 프리뷰

v1.1.19 배포 이후 추가한 개발 기능이다. 프리뷰에서 재질의 색과 주요 속성을 편집하기 위한 근사 표현이며, 최종 룩은 Arnold로 확인한다.

| 노드 | 프리뷰 범위 |
| --- | --- |
| aiOpenPBRSurface, aiStandard, aiLambert, aiSkin | 기존 표면 모델로 색상과 주요 물성, 지원하는 입력 맵을 변환한다. 피부 산란을 포함한 광학 특성은 Arnold와 차이가 있다. |
| aiCarPaint | 기본 도장과 입자 효과를 표시한다. |
| aiStandardHair, aiHair | 메시와 헤어 카드의 색상을 표현한다. 실제 모발 곡선 렌더링은 지원하지 않는다. |
| aiUtility, aiWireframe | 일부 진단 모드와 삼각형 경계를 표시한다. |
| aiTwoSided | 앞뒷면의 색과 일부 물성을 구분한다. |
| aiMatte, aiShadowMatte | 매트와 직접광 그림자를 근사한다. AOV 합성은 지원하지 않는다. |
| aiRaySwitch, aiSwitch, aiPassthrough | 카메라 입력 또는 선택한 입력을 표시한다. |
| aiLayerShader | 일반 표면의 색과 마스크, 일부 물성을 혼합한다. |
| aiOslShader, MtoA에 등록한 외부 OSL | 지원되는 내장 OSL 수식과 연결된 출력을 GPU에서 실행한다. Paint·LeafBreak·BrushStudio는 전용 경로도 지원한다. 그 외 출력은 기존 수식 계산 또는 설치된 Arnold를 이용한다. [GPU 지원 범위](release_1134.md) · [Arnold 베이크](release_1132.md) |
| aiMaterialXShader | 최상위 standard_surface와 open_pbr_surface의 일부 상수 및 직접 연결한 기본색 이미지에 한정한다. |
| aiAxfShader | 별도 프로세스에서 MtoA 변환을 시도한다. 실제 AxF 파일로 검증하기 전까지 실험용이다. |

주변 물체, 광원, 카메라에 의존하는 OSL의 최종 모습은 전체 장면을 Arnold IPR로 확인한다. 임의의 MaterialX 그래프와 aiClipGeo의 지오메트리 절단은 지원하지 않는다.

## RTX 재질 연결 편집

기존에 올린 UDIM과 지원되는 UV 그래프를 연결하면 채널별로 바뀐 명령만 다시 구성한다. Base Color, Specular Roughness, Metalness, Specular Weight, Subsurface Color, Coat Weight, Emission Color, Transmission Color, Specular Color, Coat Color, Coat Roughness, Transmission Weight, Opacity에 적용된다. 처음 읽는 파일의 디코딩과 전송 시간은 별도로 발생한다.

투과 강도와 불투명도는 그림자 광선에도 UV와 출력 채널 선택을 적용한다. 월드 좌표가 필요한 그래프는 기존 투영 처리 또는 CPU 평가를 사용한다. 불투명 여부가 바뀌면 광선이 투명한 삼각형을 검사할 수 있도록 가속 구조를 갱신한다.

노멀과 디스플레이스먼트 오토범프는 각각 저장하고 RTX 셰이더에서 합성한다. 범프 원본에서 노멀 텍스처를 생성하는 비용은 남아 있다. 실제 디스플레이스먼트는 메시를 변경하므로 형상 갱신이 필요하다. 최근 편집한 동적 메시 한 개에 대해 이전 형상을 보관하며 포즈, UV, 스무딩과 재질 조건을 확인하고 재사용한다.

## 검증 방법

Maya 2025의 mayapy로 저장소 루트에서 아래 두 파일을 실행한다.

- tests/maya_arnold_materials.py는 MtoA 노드, 재질 연결과 레이어, MaterialX 예제의 변환 값을 확인한다.
- tests/maya_live_graph.py는 그래프 편집, 텍스처 슬롯 유지, 라이트 맵 변경, 마우스 이벤트를 확인한다.

Maya RTX 화면 비교에는 구체 12개와 aiShadowMatte 바닥을 사용했다. 첫 줄은 OpenPBR, CarPaint, StandardHair, Skin 순서다. 둘째 줄은 Lambert, Standard, Hair, Utility이고 셋째 줄은 Wireframe, TwoSided, Matte, RaySwitch다. OpenPBR 색상, 도장 입자, Utility 표시 모드와 바닥 그림자 농도를 변경해 전후 화면을 확인했다.
