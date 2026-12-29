"""x11util.fake_ctrl_v 的按键释放保障测试（纯 mock，无需真实 X 连接）。

背景：注入 Ctrl+V 若中途异常而不释放 Control_L，会留下卡住的修饰键，
导致微信等应用的后续组合键（如 Ctrl+C）失灵。
"""
import unittest
from unittest import mock

try:
    from Xlib import X, XK
except ModuleNotFoundError as exc:
    if exc.name != "Xlib":
        raise
    raise unittest.SkipTest("X11 按键测试需要 python-xlib") from exc

from clipv import x11util

CTRL_KS = XK.string_to_keysym("Control_L")
V_KS = XK.string_to_keysym("v")
CTRL_CODE = 37
V_CODE = 55


class FakeCtrlVReleaseTest(unittest.TestCase):
    """验证任何路径下 Control_L 都会被释放。"""

    def _make(self):
        obj = object.__new__(x11util.X11)
        obj.display = mock.MagicMock()
        obj.display.keysym_to_keycode.side_effect = (
            lambda ks: {CTRL_KS: CTRL_CODE, V_KS: V_CODE}.get(ks, 0))
        return obj

    def test_normal_path_releases_ctrl_in_order(self):
        obj = self._make()
        calls = []
        with mock.patch.object(
                x11util.xtest, "fake_input",
                side_effect=lambda _dpy, etype, code: calls.append((etype, code))):
            self.assertTrue(obj.fake_ctrl_v())
        self.assertEqual(calls, [
            (X.KeyPress, CTRL_CODE),
            (X.KeyPress, V_CODE),
            (X.KeyRelease, V_CODE),
            (X.KeyRelease, CTRL_CODE),
        ])

    def test_arbitrary_exception_still_releases_ctrl(self):
        """非 XError 异常会继续上抛，但 finally 必须先释放 Control_L。"""
        obj = self._make()
        calls = []

        def fake(_dpy, etype, code):
            calls.append((etype, code))
            if len(calls) == 2:  # 第二次调用：KeyPress(v) 抛出异常
                raise ValueError("boom")

        with mock.patch.object(x11util.xtest, "fake_input", side_effect=fake):
            with self.assertRaises(ValueError):
                obj.fake_ctrl_v()
        self.assertEqual(calls[-1], (X.KeyRelease, CTRL_CODE))

    def test_invalid_keycode_returns_false_without_press(self):
        obj = self._make()
        obj.display.keysym_to_keycode.side_effect = lambda _ks: 0
        calls = []
        with mock.patch.object(
                x11util.xtest, "fake_input",
                side_effect=lambda _dpy, etype, code: calls.append((etype, code))):
            self.assertFalse(obj.fake_ctrl_v())
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
