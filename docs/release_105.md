# ReaPencil 1.0.5

**실시간 HDR 포스트 프로세싱(DaVinci Resolve 스타일 스튜디오)**, **물리 일치 듀얼 모드 카메라 심도(DOF)**, **뷰포트 깊이·높이 안개**, 그리고 **Arnold `aiStandardVolume` 실시간 RTX 볼륨 박스 & 선택 연동 UI**를 추가한 대규모 업데이트입니다.

## 주요 변경 사항
- **실시간 HDR 포스트 프로세싱 & DaVinci Resolve 스타일 스튜디오 UI**:
  - Unreal 스타일 5단계 다단 HDR **블룸·글로우(Bloom)**, **컬러 그레이딩(Lift / Gamma / Gain 컬러 휠 · 조그 휠 · Exposure / Temp / Tint / Contrast / Saturation)**, **톤매핑(Off / ACES / AgX / Filmic)**, **비네팅 · 색수차(CA) · CAS 샤픈 · 필름 그레인**을 뷰포트에서 실시간으로 적용합니다.
  - 샷 단위 씬 저장(`reaPencilPostProcess` 노드 자동 저장/복원)과 `.json` / `.ma` 프리셋 불러오기·내보내기를 지원합니다.
- **물리 일치 듀얼 모드 카메라 심도 (Camera DOF)**:
  - **RTX 엔진 ON**: DXR 1.1 물리 박막 렌즈(Thin-Lens) 레이트레이싱 DOF
  - **순수 `aiToon` / 하이브리드 / MSAA 8×**: GPU 보케 패스(`CameraDofPass`)
  - 포스트 프로세싱 창에서 현재 뷰포트 카메라의 Arnold/Maya DOF 속성(`Focus Distance`, `Aperture Size / F-Stop`, `Blades`, `Rotation`, `Curvature`, `Aspect Ratio`)을 실시간 양방향 제어하며 **선택 오브젝트 초점 맞추기(1-Click Focus)**를 지원합니다.
- **실시간 뷰포트 깊이·높이 안개 & Arnold 대기 안개(`aiAtmosphereVolume` / `aiFog`) 2-Way 연동**:
  - `PostProcessPass`에 지수 높이 안개(Exponential Height + Depth Fog)를 추가해 순수 `aiToon`(RTX OFF)과 RTX ON/하이브리드 씬 모두에서 즉시 안개를 표현할 수 있습니다.
  - Arnold `aiAtmosphereVolume`(God-Ray 볼륨 라이트) 및 `aiFog`(높이 안개)의 원클릭 생성·해제·실시간 동기화를 지원하며, `aiFog` 생성 시 Maya Y-Up 바닥 기준(`groundNormal = (0, 1, 0)`)을 자동 적용하고 기준 축 전환 옵션을 제공합니다.
- **Arnold `aiStandardVolume` 실시간 DXR 1.1 볼륨 박스 & 선택 연동 조절 패널**:
  - 폴리곤 메시 볼륨(`aiStandardVolume`)을 하드웨어 DXR 1.1 볼류메트릭 레이마칭으로 실시간 렌더링하며, 모든 라이트(Spot/Directional/Point/Area + `aiLightDecay` / `aiLightBlocker` / `aiGobo`), 기둥·오브젝트 볼류메트릭 그림자, 박스 내부 카메라 진입, 3D 프로시저럴 `aiNoise` 구름까지 Arnold 최종 렌더와 1:1 수준으로 일치시킵니다.
  - 볼륨 라이트(`aiAtmosphereVolume` God-Ray)와 바닥 볼륨 안개 박스(`aiStandardVolume`)를 동시에 함께 사용할 수 있습니다.
  - **원클릭 `+ 볼륨 안개 박스 생성`** 및 **선택 연동 자동 패널**: 뷰포트나 아웃라이너에서 볼륨 박스(또는 `aiStandardVolume` 셰이더)를 선택하면 포스트 프로세싱 창에 농도(`Density`)·산란(`Scatter`)·빛줄기 집중도(`Aniso`)·안개 색상·투명도·`aiStepSize`·자체 발광 조절 패널이 자동으로 나타나고, 다른 오브젝트를 선택하면 깔끔하게 숨겨집니다.
