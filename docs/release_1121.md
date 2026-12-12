# ReaPencil 1.1.21

Maya 2025 · Windows x64

## RTX 프리뷰 재생

- 재생 품질과 RTX 병렬 재생 옵션을 추가했습니다. 병렬 재생은 DLSS 광선 재구성을 사용하고 프레임 생성을 끈 경우에 적용되며, 화면이 한 프레임 늦게 표시됩니다.
- 씬과 남은 비디오 메모리에 따라 변형 메시 캐시 사용 여부를 자동으로 결정합니다.
- 실험용 Wavefront 재생 엔진을 추가했습니다. 그림자, 서브서피스 산란과 볼륨을 별도 작업 큐에서 처리합니다. ReSTIR 직접광(DI)과 간접광(GI)을 각각 선택하거나 함께 사용할 수 있습니다.
- 재질 정보를 반복해서 쓰는 작업을 줄였습니다. 밀도 맵과 대기 안개가 없는 씬에서는 균일 밀도용 볼륨 셰이더를 자동으로 선택합니다.
- aiStandardVolume의 밀도에 연결한 aiNoise가 RTX 프리뷰에 반영되지 않던 문제를 수정했습니다.

## 사용 안내

기본 재생 엔진은 Classic입니다. ReaPencil Preview 설정의 재생 엔진(Playback engine)에서 Wavefront를 선택하세요. 처음 재생할 때 셰이더 컴파일에 수분이 걸릴 수 있습니다. Wavefront는 추가 VRAM을 사용하며 ReSTIR 사용 시 잔상이나 밝기 차이가 생길 수 있습니다.

Maya를 종료하고 아래 Assets에서 ReaPencil-1.1.21-Maya2025-Windows-x64.zip을 내려받아 압축을 푼 뒤 INSTALL.cmd를 실행하세요.
