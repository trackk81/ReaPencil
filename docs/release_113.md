# ReaPencil 1.1.3

대규모 씬(1,000개 이상 메쉬)에서 ReaPencil 뷰를 켠 상태로 **하이퍼쉐이더(Hypershade) 쉐이더/쉐이딩그룹 클릭·연결·Solo·네트워크 복사/삭제** 및 **뷰포트 메쉬 복사(`Ctrl+D`)·삭제(`Delete`)·되돌리기(`Ctrl+Z`)** 시 발생하던 4.6~9.2초 프리징을 해결한 업데이트입니다.

## 주요 변경 사항

### 1. 하이퍼쉐이더 쉐이더·쉐이딩그룹 클릭/연결/Solo 프리징 해결 (`viewport.py`, `viewport_alpha.py`, `toon_viewport.py`)
- **내부 스와치 평가 플러그 필터링**: 하이퍼쉐이더에서 쉐이더 그룹이나 머티리얼을 클릭할 때 Maya가 평가하는 `raySampler`, `pointCamera`, `normalCamera`, `rayDirection` 등 내부 렌더러/스와치 플러그가 서피스 쉐이더 알파 의존성 콜백을 오발동해 전체 메쉬를 재빌드하던 문제를 해결했습니다. (`split_dependencies`로 서피스 쉐이더와 실제 `opacity`/`transparency` 업스트림을 분리)
- **ShadingEngine 불필요 리빌드 제거**: `aiSurfaceShader`, `volumeShader`, `displacementShader`, `soloMaterial` 등 폴리곤 지오메트리·페이스 할당과 무관한 `shadingEngine` 연결/편집 시 전체 라인 씬 재빌드를 스킵하고, `frozenset()` 스냅샷 불일치로 신규/복제 쉐이딩그룹 복사·삭제 시 발생하던 전체 재빌드를 수정했습니다.
- **하이퍼쉐이더 포커스 중 RTX 리파인 자동 양보**: 하이퍼쉐이더·노드 에디터·렌더뷰·UV/그래프 에디터에 포커스가 있을 때는 편집 확인용 초기 4샘플 이후 백그라운드 256샘플 누적(`cmds.refresh`)을 일시 정지해 UI/Material Viewer 스터터를 없애고, 하이퍼쉐이더 내부 `DragRelease` 및 내부 ShaderBall/Swatch 라이트 생성·삭제가 RTX를 리셋하지 않도록 차단했습니다.

### 2. 오브젝트 생성·복사·삭제·Undo·쉐이더 할당 증분 라인 엔진 (`viewport.py`, `gpu_viewport.py`, `gpu_paged.py`, `retained_viewport.py`, `maya_scene.py`, `view_scope.py`, `line_graph.py`)
- **툼스톤 즉시 삭제**: 최상위 오브젝트(`polyCube`/`polySphere` 등 컨스트럭션 히스토리 포함)와 일반 메쉬 삭제 시 기존 GPU 메쉬 ID를 유지한 채 툼스톤 처리하고 `view_scope`로 GPU에서 즉시 숨겨 전체 메쉬 재추출과 VBO 재업로드를 생략합니다(교차선 `PagedGPUScene` 캐시도 삭제된 메쉬 ID만 증분 필터링).
- **증분 메쉬 추가·재추출 및 블록 재사용**: 오브젝트 생성·복사·Undo 및 소수 메쉬(1~32개)의 쉐이더 할당·토폴로지/스무스/UV 편집 시 해당 메쉬만 `mesh_filter` 직접 조회로 추출해 새 블록/페이지로 덧붙이고, 나머지 기존 메쉬의 GPU 라인 버퍼는 `rt_reuse`로 100% 재사용합니다. 브러시 맵이 설정된 라인 패스(`_maps_configured`)도 증분 확장을 지원합니다.
- **증분 와처 부착**: 신규 추가된 메쉬·트랜스폼에만 콜백을 증분 등록해 씬 전체 콜백 재구축 비용(`~200ms`)을 제거했습니다.

## 성능 개선 요약 (Maya 2025, 1,167 메쉬 / 101만 Smooth 트라이앵글 씬)
- **하이퍼쉐이더 쉐이딩그룹/머티리얼 클릭**: `4,548~4,924 ms` → **`61~356 ms`** (최대 **74×**)
- **하이퍼쉐이더 `aiSurfaceShader` 연결+복원**: `9,235.8 ms` → **`213.5 ms`** (**43.3×**)
- **하이퍼쉐이더 `Solo`**: `4,993.7 ms` → **`106.2 ms`** (**47.0×**)
- **하이퍼쉐이더 쉐이딩그룹 네트워크 복사/삭제**: `4,687~4,881 ms` → **`41~119 ms`** (최대 **117×**)
- **3D 메쉬 복사(`Ctrl+D`)·삭제(`Delete`)·되돌리기(`Ctrl+Z`)**: `4,802~5,171 ms` → **`123~377 ms`** (최대 **39×**)
- **신규 오브젝트(`Cube`/`Sphere`) 삭제·Undo·쉐이더 할당**: `4,811~5,416 ms` → **`120~492 ms`** (최대 **41×**)
