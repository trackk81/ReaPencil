"""User-facing English / Korean UI catalog."""
STRINGS = {'Open Line Window': '라인 창 열기',
 'OSL Materials': 'OSL 재질',
 'Run compatible OSL on GPU': '지원되는 OSL을 GPU에서 실행',
 'OSL execution paths': 'OSL 실행 방식 확인',
 'No active OSL materials. Start the preview first.': '활성 OSL 재질이 없습니다. 프리뷰를 먼저 실행하세요.',
 'Expression / Arnold': '수식 계산 / Arnold',
 'GPU paths are shown per shading group. Other ports can also use expressions or Arnold.': '셰이딩 그룹별 GPU 실행 방식입니다. 같은 그룹의 다른 출력은 수식 계산이나 Arnold를 함께 사용할 수 있습니다.',
 'Automatic Arnold OSL baking': '미지원 OSL의 Arnold 베이킹 허용',
 'Allow legacy texture baking for unsupported Maya nodes': '미지원 Maya 노드의 텍스처 베이킹 허용',
 'Direct GPU mode · unavailable outputs use material inputs': 'GPU 직접 계산 · 미지원 출력은 재질 입력값 사용',
 'OSL outputs not handled on GPU use material inputs in direct mode.': '직접 계산 모드에서 GPU가 처리하지 못하는 OSL 출력은 재질 입력값을 사용합니다.',
 'OSL texture size': 'OSL 텍스처 크기',
 'Rebuild OSL textures': 'OSL 텍스처 다시 계산',
 'Full scene in Arnold IPR': '전체 장면 보기 (Arnold IPR)',
 'Post-Processing…': '포스트 프로세싱…',
 'Show in Hypershade': '하이퍼셰이드로 보기',
 'Connect a map before showing it in Hypershade.': '하이퍼셰이드로 보려면 먼저 맵을 연결하세요.',
 'Could not open Hypershade.': '하이퍼셰이드를 열 수 없습니다.',
 'Pencil+ Scene Import / Migration': 'Pencil+ 장면 가져오기 / 이전',
 'Add Selected Edges Node': '선택 에지 노드 추가',
 'Delete Unused ReaPencil Nodes': '사용하지 않는 ReaPencil 노드 삭제',
 'Add Render Settings Node': '렌더 설정 노드 추가',
 'Enable Smooth Mesh and open scene render settings': '스무스 메시를 활성화하고 장면 렌더 설정 열기',
 'Alpha Boundary': '알파 경계선',
 'Use ReaPencil in Render Settings': 'Maya 렌더 설정에서 ReaPencil 선택',
 'Inspect Pencil+ compatibility': 'Pencil+ 호환성 검사',
 'Import Pencil+ settings': 'Pencil+ 설정 가져오기',
 'Upgrade Existing ReaPencil Line Sets': '기존 ReaPencil 라인셋 업그레이드',
 'Assign converted Maya materials': '변환한 Maya 재질 할당',
 'Create toon material for selection': '선택한 오브젝트에 툰 재질 생성',
 'Renderer / Advanced Settings': '렌더러 / 고급 설정',
 'Check for Updates…': '업데이트 확인…',
 'Install Update…': '업데이트 설치…',
 'Update': '업데이트',
 'Restart Maya Now': '지금 Maya 재실행',
 'ReaPencil Settings…': 'ReaPencil 설정…',
 'Language': '언어',
 'Close': '닫기',
 'ReaPencil Settings': 'ReaPencil 설정',
 'ReaPencil Line': 'ReaPencil 라인',
 'Add Line': '라인 추가',
 'Delete': '삭제',
 'Refresh': '새로 고침',
 'Render Priority': '렌더 우선순위',
 'Merge Groups': '병합 그룹',
 'Render Elements': '렌더 요소',
 'Line Set': '라인셋',
 'Line Set Name': '라인셋 이름',
 'Line Sets': '라인셋',
 'Objects': '오브젝트',
 'Materials': '재질',
 'Active': '활성화',
 'On': '사용',
 'Others': '기타',
 'Line Size': '선 크기',
 'Absolute': '절대값',
 'Relative': '상대값',
 'Name': '이름',
 'Rename': '이름 변경',
 'Rename Line Set': '라인셋 이름 변경',
 'Cancel': '취소',
 'Add selected': '선택 항목 추가',
 'Remove selected': '선택 항목 제거',
 'Add a Line Set to edit its targets and brush.': '대상과 브러시를 편집하려면 라인셋을 추가하세요.',
 'Brush': '브러시',
 'Line Types': '선 종류',
 'Outline': '외곽선',
 'Open edges': '열린 경계',
 'Object intersections': '오브젝트 교차선',
 'Self intersections': '자기 교차선',
 'Hard edges': '하드 에지',
 'Material boundaries': '재질 경계',
 'Stored selected edges': '저장된 선택 에지',
 'Crease': '크리즈',
 'Normal angle': '노말 앵글',
 'All polygon edges': '모든 폴리곤 에지',
 'Use merge groups': '병합 그룹 사용',
 'Crease angle': '면 꺾임 각도',
 'Color': '색상',
 'Size (pixels)': '크기 (픽셀)',
 'Current Maya selection only': '현재 Maya 선택만 표시',
 'Filter object names': '오브젝트 이름으로 검색',
 'Add Group': '그룹 추가',
 'Delete Group': '그룹 삭제',
 'Add Merge Groups': '병합 그룹 추가',
 'Add…': '추가…',
 'Remove': '제거',
 'Global merge groups': '전체 병합 그룹',
 'Objects in selected group': '선택한 그룹의 오브젝트',
 'Delete selected element': '선택한 요소 삭제',
 'Add EPS': 'EPS 추가',
 'Add PLD': 'PLD 추가',
 'Line Set IDs': '라인셋 ID',
 'Separate Folders': '폴더 분리',
 'Set to all nodes': '모든 노드에 적용',
 'Smooth Mesh': '스무스 메시',
 'Additional scene render settings': '추가 장면 렌더 설정',
 'Global render outputs — select to edit in Attribute Editor': '전체 렌더 출력 — 선택하여 속성 편집기에서 편집',
 'Remove unregisters the group and preserves its objects.': '그룹 등록만 해제하며 오브젝트는 유지합니다.',
 'These values are saved in the scene and used by ReaPencil rendering.': '이 값은 장면에 저장되며 ReaPencil 렌더링에 '
                                                                         '사용됩니다.',
 'Enable live viewport lines': '뷰포트 라인 켜기',
 'Disable live viewport lines': '뷰포트 라인 끄기',
 'Output to Render Elements Only': '렌더 요소에만 출력',
 'Over Sampling (scene)': '오버샘플링 (장면)',
 'Offscreen distance (unsupported)': '화면 밖 거리 (미지원)',
 'Apply / Update Selected': '선택 항목 적용 / 갱신',
 'Remove from Selected': '선택 항목에서 제거',
 'Browse': '찾기',
 'Image (optional)': '이미지 (선택)',
 'Image channel': '이미지 채널',
 'Boundary resolution': '경계 해상도',
 'Invert': '반전',
 'Simplify (pixels)': '단순화 (픽셀)',
 'Threshold': '임계값',
 'ReaPencil — Alpha Boundary': 'ReaPencil — 알파 경계선',
 'Select objects or materials. Original meshes stay unchanged.': '오브젝트 또는 재질을 선택하세요. 원본 메시는 유지됩니다.',
 'Cutout boundaries are used by live lines and CPU rendering.': '뷰포트 라인과 CPU 렌더에 알파 경계선을 적용합니다.',
 'Blank image: detect opacity textures from assigned materials.': '이미지를 비우면 할당한 재질의 불투명도 텍스처를 찾습니다.',
 'Scene defaults': '장면 기본값',
 'Editing: ': '편집 대상: ',
 'Select a real line set first.': '먼저 실제 라인셋을 선택하세요.',
 'ReaPencil — Fast Preview': 'ReaPencil — 고속 프리뷰',
 'GPU preview applied to all visible surfaces.': '화면에 보이는 모든 표면에 적용하는 GPU 프리뷰입니다.',
 'Use precise preview and CPU rendering for exact intersections and line sets.': '정확한 교차선·라인셋 표현은 정밀 '
                                                                                 '뷰포트와 CPU 렌더를 사용하세요.',
 'Line width': '선 굵기',
 'Crease threshold': '면 꺾임 기준',
 'Line color': '선 색상',
 'ReaPencil Updates': 'ReaPencil 업데이트',
 'Check for Updates': '업데이트 확인',
 'Download and Schedule Installation': '다운로드 및 설치 예약',
 'Cancel Scheduled Installation': '설치 예약 취소',
 'Click Check for Updates.': '업데이트 확인을 누르세요.',
 'Click Update to check and install the latest version.': '업데이트를 누르면 최신 버전을 확인하고 자동으로 다운로드합니다.',
 'New versions download automatically and restart Maya once ready.': '새 버전이 확인되면 자동으로 다운로드한 뒤 Maya를 재실행하여 설치합니다.',
 'Downloading {version}… {percent}% ({downloaded:.1f} / {total:.1f} MB)': '새 버전 {version} 다운로드 중… {percent}% ({downloaded:.1f} / {total:.1f} MB)',
 'Extracting update package… {percent}%': '업데이트 패키지 압축 해제 중… {percent}%',
 'Verifying update package…': '업데이트 패키지 무결성 검증 중…',
 'Download complete. Restarting Maya in {seconds}s to install {version}…': '다운로드 완료. {seconds}초 후 Maya를 재실행하여 {version} 버전을 설치합니다…',
 'Update {version} is ready. Choose whether to save your scene; Maya will restart automatically.': '새 버전 {version} 설치 준비 완료. 저장 여부를 선택하면 자동 설치 후 Maya가 재실행됩니다.',
 'Waiting for Maya to close. After closing all Maya windows, ReaPencil will install and restart Maya.': '설치 대기 중: 모든 Maya 창을 닫으면 자동 설치 후 Maya가 다시 실행됩니다.',
 'Save your work and close all Maya windows.': '작업을 저장하고 모든 Maya 창을 닫으세요.',
 'Download verified · %p%': '다운로드 검증 완료 · %p%',
 'Starting installer. Keep Maya open until it is ready.': '설치 도우미를 시작하고 있습니다. 준비가 끝날 때까지 Maya를 열어 두세요.',
 'An older update cannot be confirmed. Cancel it before retrying.': '이전 설치 예약을 확인할 수 없습니다. 취소를 누른 뒤 업데이트를 다시 시도하세요.',
 'The installer stopped or its files are missing. Click Update to retry.': '설치 도우미가 종료됐거나 파일이 누락됐습니다. 업데이트를 눌러 다시 시도하세요.',
 'Waiting for these processes to exit: ': '종료 대기 중인 프로세스 · ',
 'Update logs: ': '업데이트 기록 · ',
 'If the installer does not start, click Cancel and retry.': '도우미가 시작되지 않으면 취소를 누른 뒤 다시 시도하세요.',
 'Installing update…': '업데이트 설치 중…',
 'Update installed. Current version: {version}': '업데이트 설치 완료. 현재 실행 버전: {version}',
 'Update cancelled.': '업데이트가 취소되었습니다.',
 'Cancelling update…': '업데이트 취소 중…',
 'Installation failed: ': '설치 실패: ',
 'Checking the latest release on GitHub…': 'GitHub에서 최신 정식 버전을 확인하고 있습니다…',
 'Downloading and verifying SHA-256…': '배포 파일 다운로드 및 SHA-256 검증 중…',
 'Installation scheduled. Save your work and close all Maya windows.': '설치 예약 완료. 작업을 저장하고 모든 Maya 창을 '
                                                                       '닫으세요.',
 'Requesting installation cancellation…': '설치 예약 취소 요청 중…',
 'Installation is already scheduled.': '이미 설치가 예약되어 있습니다.',
 'Current version ': '현재 버전 ',
 'Update failed: ': '업데이트 실패: ',
 'New version ': '새 버전 ',
 'You are up to date. (': '최신 버전입니다. (',
 'Save your work and close all Maya after scheduling installation. Restart Maya after installation completes.': '설치 '
                                                                                                                '예약 '
                                                                                                                '후 '
                                                                                                                '작업을 '
                                                                                                                '저장하고 '
                                                                                                                '모든 '
                                                                                                                'Maya를 '
                                                                                                                '직접 '
                                                                                                                '종료하세요.\n'
                                                                                                                '설치 '
                                                                                                                '완료 '
                                                                                                                '후 '
                                                                                                                'Maya를 '
                                                                                                                '다시 '
                                                                                                                '실행하면 '
                                                                                                                '적용됩니다.',
 'Scene render defaults': '장면 렌더 기본 설정',
 'Over Sampling (1–4)': '오버샘플링 (1–4)',
 'Random seed': '난수 시드',
 'Legacy objectSet line sets': '이전 버전 objectSet 라인셋 · Legacy',
 'Line set list': '라인셋 목록',
 'Create line set from selected objects / edges': '선택한 오브젝트 / 에지로 새 라인셋',
 'Refresh list': '목록 새로 고침',
 'Objects / edges in selected line set': '선택 라인셋의 오브젝트 / 에지',
 'Add current selection': '현재 선택 추가',
 'Exclude listed items': '목록 항목 제외',
 'Select in scene': '장면에서 선택',
 'Line types': '선 종류 · Edge detection',
 'Brush settings': '브러시 설정 · Brush Settings',
 'Visible line color': '가시선 색',
 'Line width (pixels)': '선 두께 (픽셀)',
 'Show hidden lines': '은선 표시',
 'Hidden line color': '은선 색',
 'Minimum crease angle (degrees)': '법선 각도 최소값 (도)',
 'Distance-based width reduction': '거리별 두께 감소',
 'Width variation (0–1)': '두께 변화 (0–1)',
 'Taper (0–1)': '에지 끝 가늘게 (0–1)',
 'Dash length (pixels)': '점선 길이 (픽셀)',
 'Visible': '가시선 · Visible',
 'Hidden': '은선 · Hidden',
 'Brush detail': '브러시 상세 · Detail',
 'Apply to current target / Save in scene': '현재 편집 대상에 적용 · 장면에 저장',
 'Material': '재질 · Material',
 'Create / assign toon material to selection': '선택에 툰 재질 생성 / 할당',
 'Import existing Pencil+ scene': 'Pencil+ 기존 장면 가져오기',
 'Analyze supported conversion': '변환 가능 항목 분석',
 'Import settings / Preserve original nodes': '설정 가져오기 · 원본 노드 보존',
 'Explicitly assign Maya ramp materials': 'Maya 램프 재질로 명시적으로 할당 전환',
 'Render / Output': '렌더 / 출력 · Render',
 'Camera': '카메라',
 'Output width': '출력 너비',
 'Output height': '출력 높이',
 'Depth bias': '깊이 오차 보정',
 'Output path prefix': '출력 경로 접두사',
 'Render current frame using Maya render settings': 'Maya 렌더 설정으로 현재 프레임 렌더',
 'Render to output path / Replace existing files': '위 출력 경로에 렌더 · 같은 이름 파일 교체',
 'Export preset': '프리셋 내보내기',
 'Import preset': '프리셋 가져오기',
 'Select as Maya renderer': 'Maya 렌더러로 선택',
 'Open Line Window / Attribute Editor': 'Line Window / Attribute Editor 열기',
 'ReaPencil — Renderer / Advanced Settings': 'ReaPencil — 렌더러 / 고급 설정',
 'CPU render settings / Legacy objectSet editor': 'ReaPencil  |  CPU 렌더 설정 · 이전 objectSet 작업 편집',
 'Mesh Smooth Preview / render subdivision settings are used.': '메시의 Smooth Mesh Preview / 렌더 분할 설정을 '
                                                                '사용합니다.',
 'Keep mesh selection. Use Objects + to add it directly.': '메시 선택을 유지합니다. Objects +로 바로 추가할 수 있습니다.',
 'Hidden Lines': '은선',
 'Visible Lines': '가시선',
 'Brush Details': '브러시 상세',
 'objects': '오브젝트',
 'Click to edit without changing Maya selection. Double-click or F2 to rename.': 'Maya 선택을 유지하며 편집합니다. '
                                                                                 '두 번 클릭하거나 F2로 이름을 '
                                                                                 '바꾸세요.',
 'Hidden lines use the same edge types and width.\nVP2 uses a dashed x-ray preview.': '은선은 같은 선 종류와 굵기를 '
                                                                                      '사용합니다.\n'
                                                                                      '뷰포트에서는 점선 투시로 '
                                                                                      '표시합니다.',
 'Taper and variation are supported by offline rendering.\nVP2 shows constant width per edge.': '끝 가늘게와 '
                                                                                                '굵기 변화는 '
                                                                                                '최종 '
                                                                                                '렌더에서 '
                                                                                                '지원합니다.\n'
                                                                                                '뷰포트에서는 '
                                                                                                '에지마다 '
                                                                                                '일정한 '
                                                                                                '굵기로 '
                                                                                                '표시합니다.',
 'Line-only output / Transparent background / No surface colors': '라인 전용 출력 · 투명 배경 · 오브젝트 면 색상 제외',
 'Edit per-line settings and object / material targets in the Attribute Editor.': '새 Line별 설정과 Objects '
                                                                                  '/ Materials 대상은 '
                                                                                  'Attribute Editor에서 '
                                                                                  '편집합니다.',
 'These are simplified ReaPencil stroke controls.\nBrush images, texture maps, blending and original reduction curves are unsupported.': '위 '
                                                                                                                                         '항목은 '
                                                                                                                                         'ReaPencil의 '
                                                                                                                                         '간소화된 '
                                                                                                                                         '스트로크 '
                                                                                                                                         '기능입니다.\n'
                                                                                                                                         '브러시 '
                                                                                                                                         '이미지·텍스처 '
                                                                                                                                         '맵·혼합 '
                                                                                                                                         '모드·원본 '
                                                                                                                                         '감소 '
                                                                                                                                         '곡선은 '
                                                                                                                                         '지원하지 '
                                                                                                                                         '않습니다.',
 'Hidden lines share visible edge types and widths.\nSeparate Pencil+ hidden brushes and per-type brushes are unsupported.': '은선의 '
                                                                                                                             '선 '
                                                                                                                             '종류와 '
                                                                                                                             '두께는 '
                                                                                                                             '가시선 '
                                                                                                                             '설정을 '
                                                                                                                             '공유합니다.\n'
                                                                                                                             'Pencil+의 '
                                                                                                                             '독립 '
                                                                                                                             '은선 '
                                                                                                                             '브러시·종류별 '
                                                                                                                             '브러시는 '
                                                                                                                             '아직 '
                                                                                                                             '지원하지 '
                                                                                                                             '않습니다.',
 'This list edits legacy objectSet line sets only. New Line nodes use Attribute Editor line-set order and object / material targets.\nThe last name-sorted legacy set has priority.': '이 '
                                                                                                                                                                                      '목록은 '
                                                                                                                                                                                      '0.5 '
                                                                                                                                                                                      '이전 '
                                                                                                                                                                                      'objectSet '
                                                                                                                                                                                      '방식만 '
                                                                                                                                                                                      '편집합니다. '
                                                                                                                                                                                      '새 '
                                                                                                                                                                                      'Line '
                                                                                                                                                                                      '노드가 '
                                                                                                                                                                                      '있으면 '
                                                                                                                                                                                      'AE의 '
                                                                                                                                                                                      'LineSet '
                                                                                                                                                                                      '순서와 '
                                                                                                                                                                                      'Objects '
                                                                                                                                                                                      '/ '
                                                                                                                                                                                      'Materials '
                                                                                                                                                                                      '대상이 '
                                                                                                                                                                                      '적용됩니다.\n'
                                                                                                                                                                                      '이전 '
                                                                                                                                                                                      '방식에서는 '
                                                                                                                                                                                      '이름순 '
                                                                                                                                                                                      '마지막 '
                                                                                                                                                                                      '셋이 '
                                                                                                                                                                                      '우선합니다.',
 'Edit material colors and thresholds in the Attribute Editor. Textures and shadows are unsupported.': '재질 '
                                                                                                       '색·임계값은 '
                                                                                                       'Attribute '
                                                                                                       'Editor에서 '
                                                                                                       '편집합니다. '
                                                                                                       '텍스처와 '
                                                                                                       '그림자는 '
                                                                                                       '미지원입니다.',
 'Ready. Edit the selected line set and apply changes.': '준비됨 · 선택한 라인셋의 값을 편집한 뒤 적용하세요.',
 'Current-frame snapshot. Unsupported items are listed in the report. PLD is unsupported.': '현재 프레임 '
                                                                                            '스냅샷입니다. '
                                                                                            '미지원 항목은 '
                                                                                            '보고서에 '
                                                                                            '표시됩니다. '
                                                                                            'PLD는 '
                                                                                            '미지원입니다.',
 'Original Pencil+ nodes are preserved. See unsupported items below.': '원본 Pencil+ 노드는 유지됩니다. 아래 미지원 '
                                                                       '항목을 확인하세요.',
 'Pencil+ import report': 'Pencil+ 가져오기 보고서',
 'Pencil+ → ReaPencil Import Results': 'Pencil+ → ReaPencil 가져오기 결과',
 'Original Pencil+ nodes and shader connections are preserved.': '원본 Pencil+ 노드와 기존 셰이더 연결은 유지됩니다.',
 'Edit imported line': '이전된 Line 편집',
 'Details / Unsupported items': '상세 결과 / 미지원 항목',
 'Unsupported / Review required: %d (see details)': '미지원·확인 필요 항목: %d개 (상세 결과에서 확인)',
 'Recovered %d saved nodes without Pencil+.\nUnsaved defaults use Pencil+ 4.2.3 values.': 'Pencil+ 없이 '
                                                                                          '저장 데이터에서 %d개 '
                                                                                          '노드를 읽었습니다.\n'
                                                                                          '저장되지 않은 기본값은 '
                                                                                          'Pencil+ '
                                                                                          '4.2.3 기준으로 '
                                                                                          '복원합니다.',
 'PLD and motion-vector output are not supported.\nLine color/depth and EPS outputs use the saved element filters.': 'PLD와 '
                                                                                                                     '모션 '
                                                                                                                     '벡터 '
                                                                                                                     '출력은 '
                                                                                                                     '지원하지 '
                                                                                                                     '않습니다.\n'
                                                                                                                     '라인 '
                                                                                                                     '색상·깊이와 '
                                                                                                                     'EPS '
                                                                                                                     '출력에는 '
                                                                                                                     '저장한 '
                                                                                                                     '요소 '
                                                                                                                     '필터가 '
                                                                                                                     '적용됩니다.',
 'PLD is preserved for inspection; proprietary PLD output is unsupported.': 'PLD는 검사용으로 보존하며 전용 형식 출력은 '
                                                                            '지원하지 않습니다.',
 'Proprietary PLD output is not supported.': '전용 PLD 형식 출력은 지원하지 않습니다.',
 'Applied to %d mesh(es). Enable Open Edges in the Line Set.': '메시 %d개에 적용했습니다. 라인셋에서 열린 경계를 켜세요.',
 'Output kind: ': '출력 종류: ',
 'Add ': '추가: ',
 'Add selected ': '선택 항목 추가: ',
 'Browse ': '찾아보기: ',
 ' (right-click to browse)': ' (오른쪽 클릭으로 찾아보기)',
 'Anti-aliasing': '안티앨리어싱',
 'Off': '끄기',
 'Add': '추가',
 'Draw hidden lines': '은선 표시',
 'Hidden color': '은선 색상',
 'Line Set ID (1–8)': '라인셋 ID (1–8)',
 'Random Seed': '난수 시드',
 'Z Max': '최대 깊이',
 'Z Min': '최소 깊이',
 'Visible lines': '가시선',
 'Hidden lines': '은선',
 'Separate folders': '폴더 분리',
 'Background color': '배경색',
 'Custom folder': '사용자 지정 폴더',
 'Max Velocity (unsupported)': '최대 속도 (미지원)',
 'File name': '파일 이름',
 'Background enabled': '배경 사용',
 'Distance reduction': '거리별 감소',
 'Background': '배경',
 'Wireframe': '와이어프레임',
 'Width': '너비',
 'Intersection Tolerance': '교차 허용 오차',
 'Dash length': '점선 길이',
 'Over Sampling': '오버샘플링',
 'Intersections': '교차선',
 'Depth Bias': '깊이 오차 보정',
 'Taper': '끝 가늘게',
 'Height': '높이',
 'Selected edges': '선택 에지',
 'Width variation': '굵기 변화',
 'Absolute (pixels)': '절대값 (픽셀)',
 'Relative (unsupported)': '상대값 (미지원)'}

STRINGS["GPU preview limited to line-set objects and materials."]="라인셋에 등록한 오브젝트와 재질에만 선을 표시합니다."

STRINGS["Use precise preview and CPU rendering for exact intersections and individual brushes."]="정확한 교차선·개별 브러시 표현은 정밀 뷰포트와 CPU 렌더를 사용하세요."

STRINGS.update({"Authored crease edges":"크리즈 지정 에지","Screen contour sensitivity":"화면 윤곽 감도"})
STRINGS["Dash gap (-1 = length)"]="대시 간격 (-1 = 대시 길이)"
STRINGS["Relative size (640 px width)"]="상대 크기 (가로 640px 기준)"
STRINGS["Connect collinear dashes (CPU)"]="일직선 대시 연결 (CPU)"
STRINGS["Opacity (CPU; one visible brush)"]="불투명도 (CPU, 가시 브러시 1개)"
STRINGS["Width multiplier (CPU)"]="선폭 배율 (CPU)"

STRINGS.update({
    'Width profile (CPU)':'선폭 곡선 (CPU)', 'Alpha profile (CPU)':'알파 곡선 (CPU)',
    'Stroke direction (degrees)':'획 방향 (도)',
    'Stored handles; empty curve = constant 1. CPU raster only.':'저장된 핸들로 계산합니다. 빈 곡선은 상수 1이며 CPU 래스터에 적용됩니다.',
    'Type':'종류','Left X':'왼쪽 X','Left Y':'왼쪽 Y','Position':'위치','Value':'값','Right X':'오른쪽 X','Right Y':'오른쪽 Y',
    'Linear':'선형','Spline':'스플라인','Bezier':'베지어','Break':'분리',
    'Add point':'제어점 추가','Remove selected':'선택 삭제','Reset to constant':'상수로 초기화'
})

STRINGS.update({'Stroke split angle (degrees)':'획 분할 각도 (도)','Loop direction (0=CW, 1=CCW)':'폐곡선 방향 (0=시계, 1=반시계)','Match Pencil+ profile widths (CPU)':'Pencil+ 곡선 선폭 보정 (CPU)'})


STRINGS['Materials with no assigned faces: ']='어느 면에도 적용되지 않은 등록 재질: '

STRINGS.update({'Normal angle minimum':'법선 각도 최소값 (도)','Normal angle maximum':'법선 각도 최대값 (도)'})

STRINGS.update({'Independent hidden settings (CPU)':'숨은 선 독립 설정 (CPU)','Hidden filters and brush (CPU)':'숨은 선 필터 및 브러시 (CPU)','Per-type brushes (CPU)':'선 종류별 전용 브러시 (CPU)','Independent filters and per-type brushes apply to CPU rendering. Viewport previews remain approximate.':'독립 필터와 종류별 브러시는 CPU 렌더에 적용됩니다. 뷰포트 프리뷰는 근사 표시입니다.'})

STRINGS.update({'Brush opacity (CPU)':'브러시 불투명도 (CPU)','Blend mode (CPU)':'브러시 합성 모드 (CPU)','Normal':'일반','Additive':'더하기','Subtractive':'빼기','Multiply':'곱하기','Screen':'스크린','Overlay':'오버레이','Hard Light':'하드 라이트','Soft Light':'소프트 라이트','Darken':'어둡게','Lighten':'밝게','Difference':'차이','Exclusion':'제외','Hue':'색조','Saturation':'채도','Color':'색상','Luminosity':'명도'})

STRINGS['Mixed curve/opacity/blend effects are embedded CPU images at full resolution, not editable vector strokes.']='곡선·불투명도·합성 효과는 출력 해상도의 CPU 이미지로 포함됩니다. 편집 가능한 벡터 선은 아닙니다.'

STRINGS.update({'Depth reduction (CPU)': '거리별 감소 (CPU)', 'Hidden depth reduction (CPU)': '숨은 선 거리별 감소 (CPU)', 'Width reduction': '선폭 감소', 'Alpha reduction': '알파 감소', 'Camera depth; two-endpoint Linear reduction. Final CPU render only.': '카메라 깊이 기준 두 끝점의 선형 감소입니다. 최종 CPU 렌더에 적용됩니다.', 'Start distance': '시작 거리', 'End distance': '종료 거리', 'Start factor': '시작 배율', 'End factor': '종료 배율', 'Line Set no longer exists.': '라인셋이 삭제되었습니다.', 'Enable independent hidden settings first.': '먼저 숨은 선 독립 설정을 켜주세요.'})

STRINGS.update({'Apply':'적용','Invalid alpha depth reduction range':'시작 거리는 종료 거리보다 작아야 합니다. 거리는 1~1,000,000, 배율은 0~1 범위입니다.'})

STRINGS.update({'Reference origins are current-frame snapshots; reimport after changes.':'참조 원점은 현재 프레임의 저장값입니다. 참조가 바뀌면 다시 가져오세요.','Reference snapshot (world): ':'참조 원점 저장값 (월드): '})

STRINGS.update({'Connected reference origins update for every CPU render.':'연결된 참조 원점은 CPU 렌더마다 자동 갱신됩니다.','Live reference: ':'연결된 참조: ','Freeze current reference':'현재 참조 원점 고정'})

STRINGS['No reference origin to freeze']='고정할 참조 원점이 없습니다.'

STRINGS.update({'Camera depth': '카메라 깊이', 'Bind selected transform': '선택한 참조 연결', 'Use camera depth': '카메라 깊이 사용', 'Pending live reference: ': '연결 대기: ', 'Select one reference transform.': '참조할 트랜스폼 하나를 선택하세요.', 'Selected reference no longer exists.': '선택했던 참조 오브젝트가 삭제되었습니다.', 'Instanced reference transforms are ambiguous': '인스턴스 트랜스폼은 참조 경로가 모호합니다.', 'Reference must be a transform': '참조는 트랜스폼이어야 합니다.'})

STRINGS.update({'Camera depth: width reduction in normal preview and CPU render. Alpha reduction in CPU render only.': '카메라 깊이 기준입니다. 선폭 감소는 일반 프리뷰와 CPU 렌더에, 알파 감소는 CPU 렌더에 적용됩니다.'})

STRINGS.update({'Measure selected objects': '선택 오브젝트 깊이 측정', 'Fill this range from the selected mesh vertices using the active viewport camera. Distances are in cm. Click Apply to save.': '현재 뷰포트 카메라 기준으로 선택한 메시의 시작·종료 거리를 채웁니다. 단위는 cm이며 적용을 눌러 저장합니다.', 'Select mesh objects to measure.': '깊이를 측정할 메시 오브젝트를 선택하세요.', 'No camera is available for depth measurement.': '깊이를 측정할 카메라가 없습니다.', 'Select a valid camera for depth measurement.': '유효한 카메라를 지정하세요.', 'Camera transform has no valid viewing direction.': '카메라의 보기 방향을 계산할 수 없습니다.', 'Selected mesh contains invalid coordinates.': '선택 메시의 좌표가 올바르지 않습니다.', 'Selected mesh objects are behind the camera or its near clip plane.': '선택 메시가 카메라 뒤쪽 또는 근거리 클리핑 평면 뒤에 있습니다.', 'Measured depth exceeds the supported 1000000 cm range.': '측정 깊이가 지원 범위인 1,000,000cm를 초과합니다.', 'Measured camera: ': '측정 카메라: ', 'A small range was added because the selection has no depth span.': '선택 메시의 깊이 차이가 없어 최소 범위를 추가했습니다.'})

STRINGS.update({'Fill width range from selection':'선택 오브젝트로 선폭 거리 채우기'})

STRINGS.update({'Width profile':'선폭 곡선','Alpha profile':'알파 곡선'})

STRINGS.update({'Legacy depth width reduction (CPU)':'이전 방식 선폭 감소 (CPU)','Camera depth reduction':'카메라 깊이별 감소','Taper and variation apply to CPU rendering.\nStroke width and alpha profiles apply to normal preview and CPU rendering.':'끝 가늘게·굵기 변화는 CPU 렌더에 적용됩니다.\n선폭·알파 곡선은 일반 프리뷰와 CPU 렌더에 적용됩니다.'})


# Compact per-feature brush navigation and inline map controls.
STRINGS.update({'Edge': '선 종류', 'Specific Brush Settings': '전용 브러시 설정', 'Brush Settings': '브러시 설정', 'Use common brush': '공통 브러시 사용', 'Open the specific brush stored in this Line Set': '이 라인셋에 저장된 전용 브러시 설정 열기', 'Enable Specific Brush Settings first.': '먼저 전용 브러시 설정을 켜주세요.', 'Use color map': '색 맵 사용', 'Use width map': '선폭 맵 사용', 'Color map': '색 맵', 'Width map': '선폭 맵', 'Map opacity': '맵 불투명도', 'Map amount': '맵 적용량', 'Open map; right-click for connection options': '맵 열기 · 마우스 오른쪽 버튼: 맵 연결 메뉴', 'Load image': '이미지 불러오기', 'Connect selected texture': '선택한 텍스처 연결', 'Open map': '맵 열기', 'Disconnect map': '맵 연결 해제', 'UV set': 'UV 세트', 'UV set (blank = current)': 'UV 세트 (비움 = 현재)', 'Select one texture node': '텍스처 노드를 하나 선택하세요.', 'Maps: CPU render · 2D UV 0–1': '맵 적용: CPU 렌더 · 2D UV 0–1'})


STRINGS.update({'Drop the texture node or its outColor output.': '텍스처 노드 또는 outColor 출력을 드롭하세요.', 'Drop one Maya 2D texture node.': 'Maya 2D 텍스처 노드를 하나 드롭하세요.', 'Brush maps support UV-based Maya 2D textures; 3D and projection maps are not supported.': '브러시 맵은 UV 기반 Maya 2D 텍스처를 지원합니다. 3D·투영 맵은 아직 지원하지 않습니다.', 'Brush editor was closed; the new texture was not connected.': '브러시 편집창이 닫혀 새 텍스처를 연결하지 않았습니다.', 'Middle-drag a Maya texture here': 'Maya 텍스처를 가운데 버튼으로 드롭', 'Middle-drag from Hypershade. Empty button: create a Maya map. Right-click: connection options.': '하이퍼셰이드에서 가운데 버튼으로 드롭하세요. 빈 버튼: Maya 맵 만들기 · 오른쪽 클릭: 연결 메뉴', 'Create Maya map': 'Maya 맵 만들기'})

STRINGS['Maps: Normal Preview / CPU · 2D UV 0–1'] = '맵 적용: 일반 프리뷰 / CPU · 2D UV 0–1'

STRINGS.update({
    'Reload map': '맵 다시 불러오기',
    'If the edited image still looks unchanged, right-click the brush map and choose Reload map.': '수정한 이미지가 그대로 보인다면 브러시 맵을 우클릭하고 맵 다시 불러오기를 선택하세요.',
    'Current UV set': '현재 UV 세트',
    'UDIM brush maps are not supported.': '브러시 맵은 UDIM을 지원하지 않습니다.',
    'Line / Brush presets': '선 형태 / 브러시 프리셋',
    'Enable independent hidden settings first.': '먼저 숨은선 개별 설정을 켜세요.',
    '2D UV maps (0–1) · Right-click the map to reload an edited image.': '2D UV 맵 (0~1) · 수정한 이미지는 맵을 우클릭해 다시 불러오세요.',
    'Use CPU line matching in Preview and Live Viewer to check hidden and specific brushes.': '프리뷰와 Live 자동 모드에서 CPU 렌더와 같은 선을 사용해 숨은선과 전용 브러시를 확인하세요.',
    'Use CPU line matching to preview taper, variation and brush profiles.': 'CPU 렌더와 같은 선을 사용해 테이퍼, 선폭 변화와 브러시 곡선을 확인하세요.',
})
