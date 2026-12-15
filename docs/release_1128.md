## 대형 장면의 카메라 뷰와 실시간 편집 개선

- **ReaPencil Preview와 Live Viewer**에서 정점 버퍼가 2GiB를 넘는 장면의 RTX 렌더링이 시작되지 않던 문제를 수정했습니다.
- **카메라와 타임라인**에서 연속으로 바꾼 카메라 각도와 렌즈 설정이 반영되도록 했습니다. Follow를 켜면 재생 중에도 Maya의 프레임 변경을 전달합니다.
- **Arnold 스탠드인**의 메시 변환을 C++로 처리합니다. 라이브 뷰어에서 큰 정적 메시의 메모리 중복 사용을 줄이고, 시간에 따라 변하지 않는 장면의 프레임 데이터를 재사용합니다.
- **재질과 선 편집**에서 재질만 바뀌면 기존 메시를 재사용하고 프록시의 투명도 정보를 유지합니다. 하드 에지와 후처리 설정 변경도 개선했습니다.
- **Maya와 Arnold 셰이더**에서 OpenPBR, 레이어, 개별 색상 채널, 수학 노드와 스탠드인의 발광 및 투명도 연결을 개선했습니다. 일부 복합 재질은 근사하며 임의의 OSL 실행과 별도 AOV 출력은 지원하지 않습니다.

[카메라 사용법과 메모리 조건](https://github.com/trackk81/ReaPencil/blob/v1.1.28/docs/release_1128_camera.md) · [셰이더 지원 범위](https://github.com/trackk81/ReaPencil/blob/v1.1.28/docs/release_1128_shaders.md)

## 설치

Windows x64용 Maya 2025에서 기존 사용자는 **ReaPencil → 업데이트**를 선택하세요. 새로 설치할 때는 아래 Assets에서 `ReaPencil-1.1.28-Maya2025-Windows-x64.zip`을 내려받아 압축을 모두 풀고 Maya와 라이브 뷰어를 종료한 뒤 `INSTALL.cmd`를 실행하세요.
