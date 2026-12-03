# ReaPencil 0.9.6

**Isolate Select(`Ctrl+1`)** 사용 시 선택하지 않은 객체가 뷰포트에 남던 문제를 모든 렌더링 패스(RTX 동적 메시·프록시·인스턴서·VP2 일반/툰 패스·오버레이)에서 일괄 수정한 릴리스입니다.

## 수정 사항
- **RTX 고속 경로 동적 메시·프록시·인스턴서 Isolate Select 필터링 수정**:
  - 리깅·디포머·애니메이션·편집/스무스 전환 메시(`gRtxBaseDynKeys`)와 프록시(`aiStandIn`/`gpuCache`/`USD`) 및 MASH 인스턴서가 Isolate Select 시 그대로 남아 있던 문제를 해결했습니다.
- **VP2 `objectSetOverride()` Isolate Select 교집합 처리**:
  - 일반 재질(`lambert`/`blinn` 등 `BaseNonToonPass`), `aiToon` 패스(`ToonSinglePass`/`ToonTransparentPass`/`ToonMultiPass`), 그림자 패스 및 `OverlayPass`(라이트·커브·조인트·로케이터)가 현재 패널의 Isolate Select 목록과 교집합되도록 수정했습니다.
- **컴포넌트 선택 Isolate 및 빈 RTX 전환 보완**:
  - 프레임당 1회 `dagPathKey` 해시셋(`gFrameIsoKeys`) 기반으로 그룹·인스턴스·페이스 컴포넌트 선택(`f[...]`)까지 정확하게 필터링하며, Isolate로 Arnold 메시가 모두 제외되면 즉시 RTX 패스를 비활성화해 빈 프레임이 덮이지 않도록 보완했습니다.
