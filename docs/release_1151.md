# ReaPencil 1.1.51

## 범용 Arnold OSL GPU 지원 · 네이티브 OSL→HLSL JIT 가속 · 컨트롤러 실시간 동기화 · 툰 라이팅 정합성 보정

기존 `aiToon` / `aiStandardSurface` / Maya 셰이더 파이프라인에 영향을 주지 않는 완전 분리형 패스로 **범용 Arnold OSL(`aiOslShader`) GPU 실행**과 **실시간 네이티브 JIT 가속**을 도입하고, 툰 셰이더 라이팅 정합성을 보정한 정식 릴리스입니다.

### 핵심 신기능 및 개선

- **범용 Arnold OSL(`aiOslShader`) GPU 지원**:
  - `aiOslShader` 소스 코드를 파싱·컴파일하는 범용 OSL VM([osl_vm.py](scripts/reatoon/osl_vm.py))과 Maya 셰이더 그래프 추출기([osl_scene_extract.py](scripts/reatoon/osl_scene_extract.py))를 추가했습니다.
  - `aiMixShader` / `aiSwitch` / `aiWrite*` 다단 오버레이 체인, 스테이지 간 버스 연결(예: `BrushNormal → PaintedNormal`), `aiAmbientOcclusion` / `aiCurvature` DXR 레이트레이싱 프로브, 오브젝트 공간 변환(`transform("object", P)` / `N`)을 DX12 GPU에서 직접 평가합니다.
  - OSL을 사용하지 않는 기존 씬에서는 OSL 패스 디스패치와 JIT 컴파일을 완전히 건너뛰어 기존 렌더링 결과와 성능에 `0.00 ms` 영향만 줍니다.

- **네이티브 OSL→HLSL GPU JIT 컴파일러 & 영구 디스크 캐시**:
  - 씬에 사용된 OSL 프로그램을 스칼라화된 네이티브 HLSL 함수로 변환하고 백그라운드에서 `dxc.exe`로 컴파일해 `rp_toon_set_osl_jit_dxil`로 무중단 핫스왑합니다([osl_jit.py](scripts/reatoon/osl_jit.py)).
  - 컴파일된 DXIL은 `%LOCALAPPDATA%\ReaPencil\osl_jit_cache`에 SHA-256 키로 영구 캐시되어 다음 Maya 실행 시 재컴파일 없이 즉시 적용됩니다.
  - 실측 기준(`PencilShadow_Postbox.ma`, RTX 4070 `1596×850`): 바이트코드 VM `5.4 FPS (185.9 ms)` → **네이티브 JIT `66–115 FPS (8.7–15.1 ms)`**로 **약 15–20배 향상**되었습니다.

- **OSL 컨트롤러 실시간 슬라이더 반영 및 토글 복원 수정**:
  - `network` / `objectSet` / `transform` 셰이더 컨트롤러 노드 변경 시 OpenMaya `MPlug` 기반 고속 인플레이스 패치(`fast_patch_osl_chain`)와 전용 OSL GPU 업로드 경로를 적용해 슬라이더 1회 동기화 시간을 **`573.8 ms → 24.3 ms`**(약 23.6배)로 단축했습니다.
  - 별도 컨트롤러 Qt 창에 포커스가 있는 상태에서도 연속 드래그 중 실시간 뷰포트 갱신(~48 FPS)과 드래그 종료 후 자동 수렴이 자연스럽게 동작하며, `BrushEnabled` / `PencilEnabled` 등의 OFF→ON 토글 시 OSL 효과가 정상 복원됩니다.

- **툰 라이팅 정합성 보정**:
  - `aiToon` 씬의 간접광·라이팅 반응이 Arnold 렌더와 더 정확히 일치하도록 보정하고 회귀 테스트(`test_toon_lighting_parity.py`)를 추가했습니다.

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.51-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
