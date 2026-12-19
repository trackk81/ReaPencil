import unittest
from unittest.mock import patch
from reatoon import i18n
class LanguageTests(unittest.TestCase):
    def test_both_languages_and_legacy_mixed_labels(self):
        with patch.object(i18n,'language',return_value='en'):
            self.assertEqual(i18n.tr('업데이트 확인…'),'Check for Updates…')
            self.assertEqual(i18n.tr('업데이트'),'Update')
            self.assertEqual(i18n.tr('지금 Maya 재실행'),'Restart Maya Now')
            self.assertEqual(i18n.tr('Alpha Boundary / 알파 경계선'),'Alpha Boundary')
            self.assertEqual(i18n.tr('장면 기본값'),'Scene defaults')
        with patch.object(i18n,'language',return_value='ko'):
            self.assertEqual(i18n.tr('Anti-aliasing'),'안티앨리어싱')
            self.assertEqual(i18n.tr('Open Line Window'),'라인 창 열기')
            self.assertNotIn('Edge detection',i18n.tr('Line types'))
    def test_identifiers_and_nested_labels(self):
        for lang in ('ko','en'):
            with patch.object(i18n,'language',return_value=lang):
                self.assertEqual(i18n.tr('Root_Ctrl.rotateY'),'Root_Ctrl.rotateY')
                self.assertEqual(i18n.tr(17),17)
                self.assertIsInstance(i18n.tr(('Line Types','Brush')),tuple)
    def test_live_roundtrip(self):
        for key in ('Open Line Window','Brush settings','Anti-aliasing','Scene defaults','Crease','Normal angle'):
            with patch.object(i18n,'language',return_value='ko'):ko=i18n.tr(key)
            with patch.object(i18n,'language',return_value='en'):self.assertEqual(i18n.tr(ko),key)
        with patch.object(i18n,'language',return_value='ko'):
            self.assertEqual(i18n.tr('Crease'),'크리즈')
            self.assertEqual(i18n.tr('Normal angle'),'노말 앵글')
        with patch.object(i18n,'language',return_value='en'):
            self.assertEqual(i18n.tr('법선 각도'),'Normal angle')

    def test_all_main_menu_items_roundtrip_and_dock_refresh_hooks(self):
        menu_pairs = [
            ('Open Line Window', '라인 창 열기'),
            ('Live Viewer', '라이브 뷰어'),
            ('Post-Processing…', '포스트 프로세싱…'),
            ('Brush Studio', '브러시 스튜디오'),
            ('Pencil+ Scene Import / Migration', 'Pencil+ 장면 가져오기 / 이전'),
            ('Add Selected Edges Node', '선택 에지 노드 추가'),
            ('Delete Unused ReaPencil Nodes', '사용하지 않는 ReaPencil 노드 삭제'),
            ('Add Render Settings Node', '렌더 설정 노드 추가'),
            ('Alpha Boundary', '알파 경계선'),
            ('Use ReaPencil in Render Settings', 'Maya 렌더 설정에서 ReaPencil 선택'),
            ('Inspect Pencil+ compatibility', 'Pencil+ 호환성 검사'),
            ('Import Pencil+ settings', 'Pencil+ 설정 가져오기'),
            ('Upgrade Existing ReaPencil Line Sets', '기존 ReaPencil 라인셋 업그레이드'),
            ('Assign converted Maya materials', '변환한 Maya 재질 할당'),
            ('Create toon material for selection', '선택한 오브젝트에 툰 재질 생성'),
            ('Renderer / Advanced Settings', '렌더러 / 고급 설정'),
            ('Update', '업데이트'),
            ('ReaPencil Settings…', 'ReaPencil 설정…'),
        ]
        for en, ko in menu_pairs:
            with patch.object(i18n, 'language', return_value='ko'):
                self.assertEqual(i18n.tr(en), ko)
            with patch.object(i18n, 'language', return_value='en'):
                self.assertEqual(i18n.tr(ko), en)
                self.assertEqual(i18n.tr(en), en)
        from reatoon import post_process, brush_studio
        self.assertTrue(callable(getattr(post_process, 'refresh_language', None)))
        self.assertTrue(callable(getattr(brush_studio, 'refresh_language', None)))
