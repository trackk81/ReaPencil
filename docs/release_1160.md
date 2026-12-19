# ReaPencil 1.1.60

## Brush Studio 임파스토(Impasto) 프리셋 · 좌표 기준(Freeze 불변) · 셰이더 일괄 추가 · `layeredTexture`/`remapHsv` 원본 텍스처 보존

Brush Studio에 두꺼운 젖은 아크릴/유화 질감의 **임파스토(`Impasto`)** 스타일과 Freeze Transform에 영향받지 않는 **실제 크기 좌표 기준**, 그리고 셰이더 단위로 다수 메시를 한 번에 등록하는 **`＋ 셰이더 추가`** 기능을 도입하고, 복잡한 Maya 텍스처 그래프 위에서도 원본 텍스처가 온전히 유지되도록 OSL 파이프라인을 확장한 릴리스입니다.

### 핵심 기능 및 수정

- **Brush Studio `임파스토(Impasto)` 프리셋 및 전용 컨트롤 추가 (`BrushStudio.osl`, `brush.py`, `setpanel.py`, `setgraph.py`)**:
  - 2단계 도메인 워프 기반의 소용돌이 물감 능선·골짜기·붓결 리브·미세 기포 릴리프 노멀과 젖은 광택 러프니스를 생성하는 **`임파스토 두께(Impasto)`**, **`소용돌이 흐름(Swirl)`**, **`젖은 광택(WetGloss)`** 3개 컨트롤과 **`임파스토(Impasto)`** 프리셋을 추가했습니다.
  - GPU OSL VM 레지스터 한도(`72`) 이내(`69` 레지스터 / 경고 0)로 컴파일되어 Arnold와 ReaPencil DXR 프리뷰에서 동일하게 표현되며, 기존 `과슈`/`마른 붓`/`수채 번짐` 프리셋과 이전 저장 씬도 100% 하위 호환(자동 지연 업그레이드)됩니다.
- **Brush Studio 적용 시 `layeredTexture`·`remapHsv` 원본 텍스처 보존 (`shader_graph_compiler.py`, `osl_scene_extract.py`, `toon_viewport.py`)**:
  - OSL 입력(`BS_Dabs.Pigment` 등)에 연결된 순수 2D Maya 텍스처 그래프(`layeredTexture`, `remapHsv`, `remapValue`, `ramp`, `fractal` 등)를 기존 캐시된 CPU 합성 결과 그대로 제로-스테이지 텍스처 프로브(`RtxOslProbe type=2`)로 전달해 원본 텍스처가 회색으로 날아가던 문제를 해결했습니다.
  - 3D 노드(`aiCurvature`, `projection` 등)가 혼합된 `layeredTexture`/`remapHsv` 네트워크도 VM 컴파일러에서 직접 지원(`projection(ramp)`, `aiDot`, `aiStateVector`, `vectorProduct`, `fractal` 포함)하며 순수 2D 서브 브랜치는 자동 베이크합니다.
- **Brush Studio `좌표 기준(BrushSpace)` 3모드 추가 (`BrushStudio.osl`, `setpanel.py`, `setgraph.py`)**:
  - 새 셋 기본값을 **`실제 크기 (오브젝트)`**로 설정해 **Freeze Transformations를 실행해도 패턴 크기가 변하지 않고**, 비균일 스케일에서도 붓자국이 찌그러지지 않으며 이동·회전 시 물체에 그대로 고정됩니다.
  - 필요에 따라 **`오브젝트 (스케일 포함)`**(기존 로컬 방식)과 **`월드`** 모드도 선택할 수 있습니다.
- **Brush Studio `＋ 셰이더 추가` (`＋ Add Shader`) 추가 (`setmodel.py`, `setpanel.py`)**:
  - 소속 메시 목록 하단에 **`＋ 셰이더 추가`** 버튼을 추가해 하나의 셰이더를 공유하는 대량의 오브젝트를 한 번에 셋에 등록할 수 있습니다.
  - Hypershade/Outliner에서 셰이더를 선택한 채 누르면 즉시 일괄 추가되며, 미선택 시 검색 필터·메시 개수 표시·다중 선택(뷰포트 선택 메시의 셰이더 자동 미리 선택)을 지원하는 셰이더 선택 창이 열립니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.60-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
