# ReaPencil 0.9.9

`v0.9.8` 이후 10만 삼각형 이상 씬에서 **Isolate Select 실행 시 다른 객체가 사라지지 않던 문제**와 **정적 객체 이동 시 기존 위치에 잔상(복제본)이 남던 문제**를 수정한 핫픽스 릴리스입니다.

## 수정 사항
- **정적 BLAS 컴팩션과 DXR 1.1 NaN-리타이어먼트(`PERFORM_UPDATE`) 충돌 수정**:
  - 업데이트 가능한 정적 BLAS(`allowStaticUpdate`, 200만 삼각형 이하)에서 `ALLOW_COMPACTION`을 제거해 Isolate Select·숨김·이동 시 인플레이스 `PERFORM_UPDATE`가 정상 동작하도록 수정했습니다.
  - 200만 삼각형 초과 초대형 씬처럼 정적 BLAS 리핏이 비활성화된 상태에서 리타이어 대상(`retiredStaticVertRanges`)이 있으면 `updateDynamicAndOverlay()`가 `false`를 반환해 `uploadScene()`으로 안전하게 폴백하도록 보강했습니다.
- **정지 프레임 가시성·Isolate Select 및 그룹 이동 즉시 반영**:
  - `fastMotionVisThrottle`을 실제 카메라 인터랙션 중(`gInInteractionThisFrame`)으로 한정해 정지 화면에서 `Ctrl+H` 숨김, Display Layer 전환, Isolate Select ON/OFF가 0프레임 지연으로 즉시 반영되도록 수정했습니다.
  - Isolate Select 해제 시 정적 BLAS를 깨끗하게 복원하고, 부모 그룹/리그 컨트롤러 선택 이동 시 하위 메시 전체를 0프레임 지연으로 추적하도록 개선했습니다.
