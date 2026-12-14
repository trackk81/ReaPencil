# ReaPencil 라이브 뷰어

Maya 2025에서 RTX를 켜고 원근 카메라 패널을 선택한 다음 **ReaPencil → 라이브 뷰어**를 실행합니다. 현재 패널 안에 맞는 해상도와 Maya 재생 범위를 사용합니다. 영상의 비율과 투영은 렌더 설정을 따릅니다. 기존 레아 프리뷰도 계속 사용할 수 있습니다.

처음에는 Maya가 재생 구간을 평가해 임시 폴더에 카메라와 변형 메시, 인스턴스 변환을 기록합니다. 완료 후 원래 시간으로 돌아갑니다. 첫 실행은 GPU 드라이버의 셰이더 준비 시간이 추가될 수 있습니다. 뷰어를 닫으면 해당 세션의 캐시를 정리합니다.

## 하단 컨트롤

| 메뉴 | 동작 |
|---|---|
| ▶ / Ⅱ | Space로도 재생하거나 멈춥니다. 영상 또는 재생바에서 마우스 왼쪽 버튼으로 클릭하거나 좌우로 드래그하면 일시 정지하고 해당 프레임으로 이동합니다. |
| Render | `F9`로도 열거나 닫습니다. Maya Render Settings의 해상도와 프레임 범위를 기본값으로 불러오며, `Preview / High / Final / Ultra(150% SSAA)` 프리셋, SPP·Firefly Clamp·디노이저(`OIDN High` 최종 1회 실행 / `DLSS-RR` / `GPU A-Trous` / `Off`), 단일 이미지(`PNG`, `16-bit Half Linear HDR EXR`) 및 영상·시퀀스(`MP4 H.264`, `PNG Seq`, `EXR Seq`) 출력을 지원합니다. Live Viewer 화면과 PNG/MP4 출력은 현재 Maya의 Color Management(OCIO View Transform, 예: `ACES 1.0 SDR-video`·`Un-tone-mapped`·커스텀 OCIO)을 33³ HDR Shaper 3D LUT로 자동 동기화하며, EXR은 순수 리니어 HDR을 유지합니다. |
| Settings | `F2`로도 열거나 닫습니다. 업스케일러(NVIDIA DLSS / AMD FSR / Intel XeSS), 내부 해상도(`Native 100%`, `DLAA 100%`, `Quality 67%`, `Balanced 58%`, `Perf 50%`, `Ultra 33%`), 디노이저(`DLSS-RR`, `Hybrid + OIDN`, `GPU A-Trous`, `Off`), 프레임당 샘플(`1–16 SPP`), 정지 누적 목표 샘플(`1–256 SPP`), 재생 레이 품질(`Full Rays / Fast Rays`), 재생 프레임 생성(`Off / Auto / 2x–6x`, RTX 40·50 DLSS-FG 및 AMD FSR-FG 지원)을 실시간으로 변경할 수 있습니다. |
| 카메라 이름 | 캐시 생성 시 기록한 원근 카메라 중 하나를 선택합니다. C로 순환합니다. Maya 패널 카메라는 바뀌지 않습니다. |
| Render ratio | 기본값입니다. 창을 늘리면 여백을 두고 렌더 비율을 유지합니다. Free ratio를 선택하면 창 전체로 늘립니다. |
| Shading | 버튼이나 S로 쉐이딩 표시를 켜거나 끕니다. 기본값은 ON이며, OFF로 끄면 라인만 표시(라이브 뷰어·MP4는 흰 배경, PNG/EXR 렌더는 투명 배경 알파 출력)합니다. |
| Line | 버튼이나 L로 라인을 켜거나 끕니다. 기본값은 OFF이며, 켜면 쉐이딩과 함께 기본 GPU 라인이 합성됩니다. |
| Scene FPS / Uncapped | 하단에서 클릭하면 Maya의 재생 FPS 제한과 최대 속도 재생을 전환합니다. |
| Pose | 현재 포즈에 영향을 주는 키나 컨트롤러를 수정하면 해당 포즈를 먼저 보여 줍니다. Follow가 꺼져 있고 다른 구간의 키만 바꾸면 재생 위치를 유지한 채 그 구간을 갱신합니다. 기본값은 ON입니다. |
| Auto | 편집이 약 0.65초 멈추면 변경 구간을 순차 평가합니다. 기본값은 ON입니다. |
| Follow | Maya에서 시간을 변경할 때 해당 프레임을 따라갑니다. 독립 재생하려면 OFF로 두세요. |
| Sync | 현재 프레임, Maya 타임 슬라이더 선택 구간, 전체 재생 범위 갱신 또는 씬 캐시 재생성을 선택합니다. |

**D / ←**는 이전 프레임, **F / →**는 다음 프레임으로 이동하며 재생을 멈춥니다.  **Home**은 처음으로 이동, **F2**는 설정 창, **F9**는 렌더 창 열기/닫기, **Esc**는 렌더 취소 또는 종료입니다.

