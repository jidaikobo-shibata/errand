"""Check the Dock badge smoke check and its process exit status without AppKit."""
from pathlib import Path
import runpy
import sys
from types import ModuleType
import unittest
from unittest.mock import Mock, call, patch

from errand.macos_dock import MacDockBadge


class MacDockSmokeTest(unittest.TestCase):
    def test_native_label_is_checked_and_cleared(self):
        for labels, error in (
            ([b'2', b''], None),
            ([b'1'], '設定'),
            ([b'2', b'2'], '解除'),
        ):
            with self.subTest(labels=labels):
                badge = MacDockBadge.__new__(MacDockBadge)
                badge.tile = badge.badge_selector = badge.utf8_selector = object()
                badge.set_count = Mock()
                badge.read_object = Mock(side_effect=labels)
                badge.read_string = lambda label, _selector: label
                if error:
                    with self.assertRaisesRegex(RuntimeError, error):
                        badge.verify()
                else:
                    badge.verify()
                self.assertEqual(badge.set_count.call_args_list, [call(2), call(0)])

    def test_entry_point_propagates_failed_smoke_exit_status(self):
        ui = ModuleType('errand.ui')
        ui.main = Mock(return_value=1)
        entry_point = Path(__file__).resolve().parents[1] / 'app.py'
        with patch.dict(sys.modules, {'errand.ui': ui}), self.assertRaises(SystemExit) as exit:
            runpy.run_path(str(entry_point), run_name='__main__')
        self.assertEqual(exit.exception.code, 1)
