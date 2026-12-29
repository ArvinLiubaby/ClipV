"""进程间通信：Unix Domain Socket + 行式 JSON。

- 客户端（CLI）零依赖、轻量，不导入 GUI 库；
- 服务端（daemon）在线程中收发，由调用方桥接到主线程执行（见 daemon.py）。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import stat
import threading
import time
from typing import Any, Callable, Dict, Optional

log = logging.getLogger("clipv.ipc")

_MAX_LINE = 16 * 1024 * 1024  # 请求、响应共用的 UTF-8 字节上限（不含换行）


class IpcError(Exception):
    pass


class IpcNotRunning(IpcError):
    pass


class IpcAlreadyRunning(IpcError):
    pass


def _send_line(sock: socket.socket, payload: Dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        raise IpcError("IPC 消息必须是 JSON 对象")
    try:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise IpcError("无法编码 IPC 消息") from exc
    if len(data) > _MAX_LINE:
        raise IpcError(f"消息过大，上限为 {_MAX_LINE} 字节")
    sock.sendall(data + b"\n")


def _reject_constant(value: str) -> None:
    raise ValueError(f"无效的 JSON 数值：{value}")


def _recv_line(sock: socket.socket, deadline: Optional[float] = None) -> Dict[str, Any]:
    buf = bytearray()
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IpcError("接收消息超时")
            sock.settimeout(remaining)
        chunk = sock.recv(65536)
        if not chunk:
            raise IpcError("连接关闭，未收到完整消息")
        line, end, _ = chunk.partition(b"\n")
        if len(buf) + len(line) > _MAX_LINE:
            raise IpcError(f"消息过大，上限为 {_MAX_LINE} 字节")
        buf.extend(line)
        if end:
            break
    try:
        payload = json.loads(buf.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise IpcError("非法 IPC 消息：需要 UTF-8 编码的 JSON") from exc
    if not isinstance(payload, dict):
        raise IpcError("IPC 消息必须是 JSON 对象")
    return payload


# ---------------------------------------------------------------- 客户端

def call(request: Dict[str, Any], path: Optional[str] = None,
         timeout: float = 5.0) -> Dict[str, Any]:
    """向守护进程发送一条请求并等待响应。"""
    from .config import socket_path  # 延迟导入，避免循环依赖
    path = path or socket_path()
    deadline = time.monotonic() + timeout
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            try:
                info = os.lstat(path)
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise IpcError("IPC 路径不是当前用户的套接字")
                sock.connect(path)
            except (FileNotFoundError, ConnectionRefusedError) as exc:
                raise IpcNotRunning("守护进程未运行") from exc
            # 已连接后即使通信失败，也不能判为离线并重复执行请求。
            _send_line(sock, request)
            return _recv_line(sock, deadline)
    except socket.timeout as exc:
        raise IpcError("IPC 连接或等待响应超时") from exc
    except OSError as exc:
        raise IpcError(f"无法与守护进程通信：{exc}") from exc


def is_running(path: Optional[str] = None) -> bool:
    try:
        resp = call({"cmd": "ping"}, path=path, timeout=1.5)
        return bool(resp.get("ok"))
    except IpcError:
        return False


# ---------------------------------------------------------------- 服务端

class IpcServer:
    """每连接一请求一响应。handler(request) -> response，在服务线程中执行。"""

    def __init__(self, path: str, handler: Callable[[Dict[str, Any]], Dict[str, Any]]):
        self.path = path
        self.handler = handler
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._bound_ino: Optional[int] = None  # 自己 bind 的 socket 文件 inode

    def start(self) -> None:
        if os.path.lexists(self.path):
            old = os.lstat(self.path)
            if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.getuid():
                raise IpcAlreadyRunning("IPC 路径已被其他文件占用")
            # 只判断 connect，不依赖忙碌的 GTK 线程是否及时响应 ping。
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.5)
                try:
                    probe.connect(self.path)
                except FileNotFoundError:
                    pass
                except ConnectionRefusedError:
                    current = os.lstat(self.path)
                    if not stat.S_ISSOCK(current.st_mode) or not os.path.samestat(old, current):
                        raise IpcAlreadyRunning("IPC 路径已被替换")
                    os.unlink(self.path)
                except OSError as exc:
                    raise IpcAlreadyRunning("无法确认已有实例的状态") from exc
                else:
                    raise IpcAlreadyRunning("已有 ClipV 守护进程在运行")
        self._stop.clear()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._sock.bind(self.path)
            bound = os.lstat(self.path)
            if not stat.S_ISSOCK(bound.st_mode) or bound.st_uid != os.getuid():
                raise IpcAlreadyRunning("IPC 路径已被替换")
            self._bound_ino = bound.st_ino
            os.chmod(self.path, 0o600, follow_symlinks=False)
            self._sock.listen(16)
            self._sock.settimeout(0.5)
        except (IpcError, OSError):
            self.stop()
            raise
        self._thread = threading.Thread(
            target=self._serve, name="clipv-ipc", daemon=True)
        self._thread.start()
        log.info("IPC 服务已启动：%s", self.path)

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            with conn:
                try:
                    request = _recv_line(conn, time.monotonic() + 10)
                    _send_line(conn, self._dispatch(request))
                except IpcError as exc:
                    _send_line(conn, {"ok": False, "error": str(exc)})
        except (IpcError, OSError) as exc:
            log.debug("IPC 连接异常：%s", exc)

    def _dispatch(self, request: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self.handler(request)
        except Exception as exc:  # 单个请求失败不影响服务
            log.exception("IPC 请求处理失败: %s", request.get("cmd"))
            return {"ok": False, "error": str(exc)}

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)  # 唤醒 accept
            except OSError:
                pass
            self._sock.close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        # 只清理自己绑定的 socket；后续重复 stop 不再拥有该路径。
        owned, self._bound_ino = self._bound_ino, None
        if owned is None:
            return
        try:
            current = os.lstat(self.path)
            if stat.S_ISSOCK(current.st_mode) and current.st_ino == owned:
                os.unlink(self.path)
        except OSError:
            pass
