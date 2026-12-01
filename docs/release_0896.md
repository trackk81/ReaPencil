# ReaPencil 0.8.96

Hypershade에서 새 쉐이더·텍스처·노드를 **생성·연결·수정·삭제할 때 발생하던 뷰포트 프리징**을 완전히 제거했습니다.

## 주요 변경 사항

### 1. 미할당 쉐이더·노드 작업 시 제로 프리징 (`toon_viewport.py`)
- 씬 메시에 실제로 할당된 ShadingEngine 집합(`_active_sgs`)을 추적하고, 노드 추가(`_node_added`)·삭제(`_node_removed`) 콜백을 분리했습니다.
- Hypershade에서 새 쉐이더(`aiStandardSurface`, `lambert`, `blinn`, `aiToon` 등), `shadingEngine`, `file`, `ramp`, `place2dTexture` 등을 생성·연결·편집·삭제하더라도 **메시에 할당되기 전까지는 뷰포트 `sync` 및 RTX BVH 리빌드를 전혀 수행하지 않습니다.** (`0.000s`)
- 해당 쉐이더가 실제 메시에 할당되거나 이미 활성화된 쉐이더 네트워크에 연결되는 순간에만 변경된 ShadingEngine 1개만 증분 갱신(`~0.07s`)합니다.

### 2. 빈 `shadingEngine` 콜백 최적화 (`viewport.py`)
- Hypershade에서 빈 `shadingEngine`이 생성되거나 미할당 상태에서 쉐이더가 연결될 때 라인 렌더러의 전체 씬 리빌드(`_scene_changed`) 및 GPU 재구축이 불필요하게 트리거되던 문제를 수정했습니다.
