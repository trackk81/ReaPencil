# ReaPencil 1.0.2

오브젝트 삭제·언두(Undo), 라이트 삭제, Hypershade 새 쉐이더 적용 시 발생하던 뷰포트 프리징을 해소하고, 불투명 메시 내부에 배치된 포인트 라이트(`pointLight`)의 빛 누수(그림자 누락)를 수정한 업데이트입니다.

## 주요 변경 사항
- **불투명 메시 안 포인트 라이트(`pointLight`) 빛 통과 수정**:
  - `pointLight`에 남아 있던 VP2 2D 섀도우맵용 `slot.castShadows = false` 하드코딩을 제거하고 2D 섀도우 슬롯 할당만 제외하도록 분리해, DXR 360° 레이트레이싱 그림자가 불투명 메시 내부의 광원을 완전히 차단하도록 수정했습니다.
- **라이트 삭제·추가·편집 프리징 해소**:
  - `updateRtxLightLinkMasks()`에 Maya `lightLinker` O(1) 사전 검사를 추가해 커스텀 라이트 링킹이 없는 씬에서 `MLightLinks` 전 메시 순회를 즉시 생략합니다.
  - Arnold/Maya 라이트 추가·삭제·속성 편집 시 전체 메시 재스캔(`_geom_dirty`) 대신 경량 `rp_toon_invalidate_lights()` 경로로 즉시 갱신합니다.
- **오브젝트 삭제 및 언두(Undo) 프리징 해소**:
  - 정적 BLAS를 200만 삼각형 청크로 분할하고 청크별 `[minVert, maxVert]` 범위를 추적해, 오브젝트 삭제/숨김 시 겹치는 1개 청크만 인플레이스 리핏(≤ 800만 삼각형) 또는 단일 청크 리빌드(> 800만 압축 씬)로 처리합니다.
  - `Undo`/`Redo` 콜백에서 블로킹 `waitIdle()`(`rp_toon_rtx_reset`) 대신 비동기 경량 무효화를 사용하도록 개선했습니다.
- **Hypershade 새 쉐이더 생성 및 오브젝트 적용 프리징 해소**:
  - 기존 쉐이더의 할당 메시가 0개가 되어도 빈 툼스톤 슬롯(`__TOMBSTONE__`)으로 버킷 인덱스를 유지해 나머지 메시의 인덱스 밀림(`patches: 178 → 1`)과 멀티쉐이더 메시 리타이어를 제거했습니다.
  - 변경 없는 프록시·SkyDome IBL·고보·이미저의 중복 재업로드를 생략하고, `_flush_sg_checks` 동기 `cmds.refresh()`를 비동기 디바운스로 전환(`175–280 ms → 0.2 ms`)했으며, 미할당 Hypershade 노드의 `listHistory` 폴백 제거 및 `_schedule_rtx_refine` 적응형 쿨다운으로 Maya UI 이벤트 기아를 방지했습니다.
