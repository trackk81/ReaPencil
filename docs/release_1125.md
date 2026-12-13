# ReaPencil 1.1.25

## 라이브 뷰어 프레임 생성(DLSS-G) 게임급 파이프라인 전면 개편

### 핵심 개선
- **포스트-컴포지트 DLSS-G 파이프라인**: 기존에는 볼륨 포그·GPU 펜슬 라인·DOF·블룸·그레이딩을 합성하기 전 raw 컬러에만 DLSS-G가 적용되어, 포그와 라인이 원본 저FPS에 고정된 채 움직이는 오브젝트와 분리되던 문제를 해결했습니다. 이제 모든 포스트 합성을 1회 완료한 리니어 HDR(`fgCompTex`)에 정확한 DXR 모션 벡터·깊이로 Zero-Copy DLSS-G를 실행하고, 단일 커맨드 리스트에서 ViewLUT/sRGB 변환과 서브프레임별 PCG 필름 그레인까지 일괄 마감합니다.
- **연속 서브프레임 보간 + 144 Hz 고베이스 FPS 정렬**: 프레임 생성(FG) 활성 시 변형 메시 정점·인스턴스 변환·카메라(스케일 리그 대응 FP64)를 연속 타임라인으로 보간합니다. `Scene FPS (24)` 재생 속도는 정확히 1.00× 유지하면서 실제 베이스 FPS를 모니터 주사율(`displayHz / fgMult`, 144 Hz 기준 `72×2` / `48×3` / `36×4`)까지 끌어올리고, 고부하 구간에서의 정수 프레임 점프(`+1/+2` 속도 요동)를 제거했습니다.
- **연속 재생 중 시간축 히스토리 유지**: 연속 전진 재생 중 매 프레임 `forceResetAccum`으로 DLSS-RR 4.5 / DLSS-SR / 볼륨 포그의 시간축 히스토리가 초기화되어 화면이 보글거리던 문제를 수정하고, 루프 경계·카메라 전환·시크·설정 변경 시에만 초기화하도록 개선했습니다.
- **DXGI `ALLOW_TEARING` 및 고우선순위 프레젠트 페이싱**: `DXGI_SWAP_CHAIN_FLAG_ALLOW_TEARING` / `DXGI_PRESENT_ALLOW_TEARING` 지원(미지원 환경 자동 폴백)과 `THREAD_PRIORITY_HIGHEST` 버스트 프레젠트 워커를 적용해 고주사율 모니터에서 DWM 스냅과 프레임 간격 지터를 제거했습니다.

[라이브 뷰어 사용법](https://github.com/trackk81/ReaPencil/blob/v1.1.25/docs/live-viewer.md)

## 설치

Maya와 라이브 뷰어를 종료하고 아래 Assets에서 `ReaPencil-1.1.25-Maya2025-Windows-x64.zip`을 내려받아 압축을 푼 뒤 `INSTALL.cmd`를 실행하세요. 기존 설치본에서는 **ReaPencil → 업데이트**로 바로 업데이트할 수 있습니다.
