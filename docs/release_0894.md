# ReaPencil 0.8.94

Maya 2025 뷰포트 하드웨어 DXR 1.1 RTX 패스트레이싱에 **물리 기반 투과/볼륨 산란/Random-Walk SSS**, **고대비 선택 와이어프레임**, 그리고 **Maya 표준 쉐이더(`lambert` / `blinn` / `phong` / `surfaceShader`) 및 `remapValue` · `aiLightDecay` 완전 지원**을 추가했습니다.

## 주요 변경 사항

### 1. Arnold `aiStandardSurface` 투과·볼륨 산란·3D Random-Walk SSS
- 유리·꿀(Honey)·옥(Jade) 등의 **유전체 굴절(Dielectric Refraction) + 내부 전반사(TIR)**, **Beer-Lambert 볼륨 흡수·산란(Henyey-Greenstein)**, **투과 컬러 그림자**를 하드웨어 RTX에서 정확히 계산합니다.
- 피부·왁스·옥 등의 **Subsurface Scattering**을 Arnold Chiang-Kutz-Burley 2016 기반 **3D 하드웨어 단일 채널 Random-Walk SSS**로 구현하여 멀티바운스 채도·반투명감을 실시간 뷰포트에서 그대로 재현합니다.
- Arnold `defaultArnoldRenderOptions`의 `GIDiffuseDepth` / `GISpecularDepth` / `GITransmissionDepth` / `GIVolumeDepth` 설정을 자동으로 읽어 동일하게 적용합니다.

### 2. 고대비 선택 와이어프레임 오버레이 (`RtxSelectionWirePass`) & 깊이 보정
- 밝은 HDR 환경에서도 애니메이션 편집 중 선택된 오브젝트를 즉시 구분할 수 있도록 **1px 어두운 외곽 헤일로 + 네온 그린(주 선택) / 시안 화이트(보조 선택)** 쿼드 와이어프레임 패스를 추가했습니다.
- **프리뷰 성능 설정**에서 `선택 와이어 강조 (RTX)` 옵션을 켜고 끌 수 있으며, 컴포넌트 편집 모드(Vertex/Edge/Face)와 최종 배치 렌더에서는 자동으로 비활성화됩니다.
- RTX 컴포지트 깊이 바이어스를 원근 거리에 비례하는 스케일 불변 방식으로 개선하여, 벽·바닥 바로 앞의 얇은 오브젝트가 Z-컬링으로 사라지는 현상을 완전히 해결했습니다.

### 3. Maya 표준 쉐이더 + `remapValue` / `rotateFrame` / `aiLightDecay` 지원
- 씬에 Arnold 라이트(`aiAreaLight` / `aiSkyDomeLight`)나 `aiStandardSurface`가 포함된 경우, **`lambert` / `blinn` / `phong` / `phongE` / `standardSurface` / `surfaceShader`** 재질도 자동으로 RTX 패스트레이서로 통합하여 실내 면광원 GI와 그림자를 Arnold 렌더와 동일하게 표현합니다.
- **`remapValue`** 노드(스플라인 커브, `outValue`/`outColor`, `alphaIsLuminance`, `alphaGain`), **`place2dTexture.rotateFrame`**(격자·체크무늬 램프 회전), **`aiBump2d`**, **`lambert.diffuse > 1.0`**, 부드러운 반투명 커튼(`lambert.transparency`)을 지원합니다.
- Arnold **`aiLightDecay`** 라이트 필터(Near/Far 감쇠)와 1차 바운스 다중 라이트(최대 16개) 동시 NEE 평가, 유리판 뒤 굴절 선명도 보정을 추가했습니다.
