"""IPC 通信单元测试（线程级，不依赖 GUI 库）。"""
import os
import socket
import tempfile
import unittest
from unittest.mock import patch

from clipv import ipc


class IpcTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "test.sock")

    def tearDown(self):
        self.tmp.cleanup()

    def test_not_running(self):
        with self.assertRaises(ipc.IpcNotRunning):
            ipc.call({"cmd": "ping"}, path=self.path, timeout=1)
        self.assertFalse(ipc.is_running(self.path))

    def test_echo_server(self):
        def handler(request):
            if request.get("cmd") == "echo":
                return {"ok": True, "data": request.get("value")}
            if request.get("cmd") == "ping":
                return {"ok": True}
            return {"ok": False, "error": "unknown"}

        server = ipc.IpcServer(self.path, handler)
        server.start()
        try:
            self.assertTrue(ipc.is_running(self.path))
            resp = ipc.call({"cmd": "echo", "value": "你好"}, path=self.path)
            self.assertEqual(resp, {"ok": True, "data": "你好"})
            resp = ipc.call({"cmd": "nope"}, path=self.path)
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error"], "unknown")
        finally:
            server.stop()
        self.assertFalse(os.path.exists(self.path))

    def test_handler_exception_isolated(self):
        def handler(_request):
            raise RuntimeError("boom")

        server = ipc.IpcServer(self.path, handler)
        server.start()
        try:
            with self.assertLogs("clipv.ipc", level="ERROR"):
                resp = ipc.call({"cmd": "x"}, path=self.path)
            self.assertFalse(resp["ok"])
            self.assertIn("boom", resp["error"])
            # 服务仍可继续处理请求
            def _ok(_request):
                return {"ok": True}
            server.handler = _ok
            self.assertTrue(ipc.call({"cmd": "y"}, path=self.path)["ok"])
        finally:
            server.stop()

    def test_non_socket_never_removed(self):
        with open(self.path, "w") as f:
            f.write("other file")
        candidate = ipc.IpcServer(self.path, lambda _: {})
        with self.assertRaises(ipc.IpcError):
            candidate.start()
        candidate.stop()
        self.assertTrue(os.path.isfile(self.path))

    def test_busy_listener_not_reclaimed(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as busy:
            busy.bind(self.path)
            busy.listen(1)
            server = ipc.IpcServer(self.path, lambda _: {})
            with self.assertRaises(ipc.IpcAlreadyRunning):
                server.start()
            server.stop()
            self.assertTrue(os.path.exists(self.path))

    def test_frame_validation_and_size_boundary(self):
        for message in (b"[]\n", b"null\n", b"\xff\n", b"{}", b'{"x":NaN}\n', b'{"data":12345}\n'):
            a, b = socket.socketpair()
            with a, b, patch.object(ipc, "_MAX_LINE", 10):
                a.sendall(message)
                a.shutdown(socket.SHUT_WR)
                with self.assertRaises(ipc.IpcError):
                    ipc._recv_line(b)
        a, b = socket.socketpair()
        with a, b, patch.object(ipc, "_MAX_LINE", 2):
            ipc._send_line(a, {})
            self.assertEqual(ipc._recv_line(b), {})
            with self.assertRaises(ipc.IpcError):
                ipc._send_line(a, {"x": 1})

    def test_bad_requests_and_oversized_replies_are_reported(self):
        def handler(request):
            if request.get("cmd") == "large":
                return {"data": "文" * 100}
            return {"ok": True}

        server = ipc.IpcServer(self.path, handler)
        server.start()
        try:
            with patch.object(ipc, "_MAX_LINE", 128):
                for raw in (b"[]\n", b"\xff\n", b'{"x":"' + b"a" * 128 + b'"}\n'):
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                        client.settimeout(1)
                        client.connect(self.path)
                        client.sendall(raw)
                        resp = ipc._recv_line(client)
                        self.assertFalse(resp["ok"])
                        self.assertTrue(resp["error"])
                resp = ipc.call({"cmd": "large"}, path=self.path)
                self.assertFalse(resp["ok"])
                self.assertIn("过大", resp["error"])
                self.assertTrue(ipc.is_running(self.path))
        finally:
            server.stop()

    def test_busy_connection_is_not_offline(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as busy:
            busy.bind(self.path)
            busy.listen(1)
            with patch.object(socket.socket, "connect", side_effect=socket.timeout):
                with self.assertRaises(ipc.IpcError) as caught:
                    ipc.call({}, path=self.path)
                self.assertNotIsInstance(caught.exception, ipc.IpcNotRunning)
                with self.assertRaises(ipc.IpcAlreadyRunning):
                    ipc.IpcServer(self.path, lambda _: {}).start()
                self.assertTrue(os.path.exists(self.path))

    def test_failed_start_cleans_up_bound_path(self):
        server = ipc.IpcServer(self.path, lambda _: {})
        with patch.object(socket.socket, "listen", side_effect=OSError("mock")):
            with self.assertRaises(OSError):
                server.start()
        self.assertFalse(os.path.lexists(self.path))

    def test_stale_socket_reclaimed(self):
        # 预置一个残留 socket 文件（无监听者）
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.path)
        s.close()  # 关闭后文件残留，模拟异常退出
        server = ipc.IpcServer(self.path, lambda r: {"ok": True})
        server.start()
        try:
            self.assertTrue(ipc.is_running(self.path))
        finally:
            server.stop()

    def test_stop_keeps_socket_replaced_by_new_instance(self):
        """竞态防护：旧实例退出时不得删除已被新实例接管的 socket 文件。"""

        old = ipc.IpcServer(self.path, lambda _r: {"ok": True})
        old.start()
        # 模拟新实例接管：删除旧文件并在同一路径重新 bind
        os.unlink(self.path)
        fresh = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        fresh.bind(self.path)
        try:
            old.stop()
            self.assertTrue(os.path.exists(self.path))  # 新实例的文件不受影响
        finally:
            fresh.close()


if __name__ == "__main__":
    unittest.main()
