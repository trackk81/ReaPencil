# ReaPencil 1.1.37 · BrushHatch

Maya 2025, Windows x64의 RTX 프리뷰와 Live에서 Brush Studio 붓결과 BrushHatch 빗금을 함께 표시합니다. BrushHatch가 연결된 일반 aiStandardSurface도 지원합니다. Maya와 Live를 다시 시작한 뒤 기존 씬을 열면 연결을 그대로 사용합니다. BrushHatch 도구와 예제 씬은 별도로 준비하세요.

## 표시와 편집

1. RTX 프리뷰와 **OSL 재질 → 지원되는 OSL을 GPU에서 실행**을 켭니다. **OSL 실행 방식 확인**에서 해당 셰이딩 그룹에 **GPU · BrushHatch**가 표시되는지 확인합니다. 붓결이 연결된 재질은 **GPU · BrushStudio**도 함께 표시됩니다.
2. Brush Studio의 Inspect를 **Beauty**로 둡니다. BrushHatch에서 **Beauty**를 선택하면 붓결 위에 빗금이 보입니다. **Ink on paper**는 흰 종이 위에 선만 표시하고 **Light response**는 노멀과 라이트 방향의 관계를 표시합니다.
3. HatchAmount를 0으로 두면 빗금과 외곽선이 사라집니다. 내부 선만 남기려면 RimWidth를 0으로 설정합니다. CrossAmount로 교차선의 농도를 바꾸고 FollowNormal로 붓결 노멀의 영향을 조절합니다. 방향광을 회전하면 선이 나타나는 부분이 이동합니다.
4. HatchSpace에서 Object, Camera axes, UV를 선택할 수 있습니다. 선 간격은 연결된 BrushSize 또는 BrushUnit의 영향을 받습니다. UV 모드에는 메시 UV가 필요합니다.

## 계산 방식과 범위

- BrushHatch 1.1 및 확인된 1.2 OSL 소스와 표준 연결 구조를 인식합니다. 씬 이름, 오브젝트 이름, 컨트롤러 이름에 의존하지 않습니다. 원본 aiStandardSurface 위에 Coverage를 사용해 발광 잉크를 합성합니다. 화면의 한 픽셀이 차지하는 면적을 추산해 선폭을 필터링합니다. 사전 베이킹은 필요 없습니다.
- 1.2에서는 Ground XZ와 방향성 가림 입력을 지원합니다. 그림자 마스크와 근접도는 GPU에서 광선을 추적해 근사합니다. 투명체, 반그림자, 광선 편향, 노멀과 노이즈 제거 방식에 따라 Arnold CPU와 세부 표현이 다를 수 있습니다.
- 이 빗금은 OSL 표면 재질에 포함됩니다. ReaPencil의 독립적인 Pencil 라인 레이어와 판정 기준이 다릅니다. 일반 Maya 기본 뷰포트, 임의로 바꾼 OSL 코드나 혼합 그래프, 서로 다른 오브젝트 변환을 하나의 셰이딩 그룹에서 공유하는 구성에는 제약이 있습니다.
- 원본 셰이더의 출력 이름만 같은 경우에는 이 경로를 적용하지 않습니다. [일반 OSL과 Maya 재질 지원 범위](release_1136.md)도 확인하세요.

## 회귀 검사

기본값으로 저장한 Brush Studio 1.1의 Hatch_IPR.ma가 있으면 저장소에서 다음 명령으로 Maya의 재질 갱신과 라이트 재연결을 확인할 수 있습니다. 테스트는 분리된 Maya 프로필에서 실행하며 씬을 저장하지 않습니다.

```powershell
mayapy -s -B tests/maya_brush_hatch.py "경로\Hatch_IPR.ma"
```
