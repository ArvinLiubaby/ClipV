"""X11 选区异步读取（python-xlib，独立连接 + 超时 + INCR 增量传输）。

用途：ClipboardMonitor 在 X11 下读取 CLIPBOARD 选区时，避免使用
Gtk.Clipboard.wait_for_*（GTK 主线程同步等待源应用响应且无超时——
源应用挂起会冻结整个守护进程）。本模块由调用方在工作线程中驱动，
使用独立的 X 连接完成 TARGETS 查询与数据读取，每次请求都带超时。
"""
from __future__ import annotations

import logging
import select
import time
from typing import Dict, List, Optional, Union

from Xlib import X, display as xdisplay
from Xlib import error as xerror

log = logging.getLogger("clipv.x11clip")

_TARGETS_TIMEOUT = 1.5      # TARGETS 查询超时（秒）
_DATA_TIMEOUT = 2.0         # 单次数据转换首包超时
_CHUNK_TIMEOUT = 2.0        # INCR 分块间隔超时
_TOTAL_TIMEOUT = 30.0       # INCR 整体上限
_MAX_BYTES = 64 * 1024 * 1024   # INCR 数据安全上限
_PROP_COUNT = 4             # 轮换属性名，避免迟到的旧 SelectionNotify 串扰


def _wid(value) -> int:
    """事件中的窗口字段可能是 Window 对象或 int，统一取 id。"""
    return getattr(value, "id", value)


class ClipboardReader:
    """在独立 X 连接上读取指定选区（默认 CLIPBOARD）。

    非线程安全：同一实例只能由一个线程（工作线程）调用。
    """

    def __init__(self, selection: str = "CLIPBOARD",
                 targets_timeout: float = _TARGETS_TIMEOUT,
                 data_timeout: float = _DATA_TIMEOUT,
                 chunk_timeout: float = _CHUNK_TIMEOUT,
                 total_timeout: float = _TOTAL_TIMEOUT,
                 max_bytes: int = _MAX_BYTES):
        self.targets_timeout = targets_timeout
        self.data_timeout = data_timeout
        self.chunk_timeout = chunk_timeout
        self.total_timeout = total_timeout
        self.max_bytes = max_bytes

        self._display = xdisplay.Display()
        screen = self._display.screen()
        self._win = screen.root.create_window(
            0, 0, 1, 1, 0, screen.root_depth, X.InputOutput,
            screen.root_visual, event_mask=X.PropertyChangeMask)
        self._selection = self._display.intern_atom(selection)
        self._targets_atom = self._display.intern_atom("TARGETS")
        self._incr_atom = self._display.intern_atom("INCR")
        self._prop_atoms = [
            self._display.intern_atom(f"CLIPV_SEL_{i}")
            for i in range(_PROP_COUNT)]
        self._prop_idx = 0
        self._atom_cache: Dict[str, int] = {}
        self._atom_names: Dict[int, str] = {}

    # ------------------------------------------------------------ 公开接口
    def targets(self) -> List[str]:
        """选区当前提供的目标类型名列表；无拥有者/超时返回 []。"""
        value = self._fetch(self._targets_atom, self.targets_timeout)
        if not isinstance(value, list):
            return []
        names = []
        for atom in value:
            name = self._atom_name(int(atom))
            if name:
                names.append(name)
        return names

    def fetch(self, target: str) -> Optional[bytes]:
        """读取指定目标的数据；无数据/超时/失败返回 None。"""
        atom = self._atom_cache.get(target)
        if atom is None:
            atom = self._display.intern_atom(target)
            self._atom_cache[target] = atom
        value = self._fetch(atom, self.data_timeout)
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        return None

    def close(self) -> None:
        try:
            self._win.destroy()
        except Exception:
            pass
        try:
            self._display.close()
        except Exception:
            pass

    # ------------------------------------------------------------ 内部实现
    def _atom_name(self, atom_id: int) -> Optional[str]:
        if atom_id in self._atom_names:
            return self._atom_names[atom_id]
        try:
            name = self._display.get_atom_name(atom_id)
        except xerror.XError:
            return None
        if isinstance(name, bytes):
            name = name.decode("utf-8", "replace")
        if name:
            self._atom_names[atom_id] = name
        return name

    def _fetch(self, target_atom: int, timeout: float
               ) -> Optional[Union[bytes, List[int]]]:
        prop = self._prop_atoms[self._prop_idx]
        self._prop_idx = (self._prop_idx + 1) % len(self._prop_atoms)
        win = self._win
        try:
            win.delete_property(prop)
            win.convert_selection(self._selection, target_atom, prop,
                                  X.CurrentTime)
            self._display.flush()
        except xerror.XError as exc:
            log.debug("发起选区转换失败：%s", exc)
            return None

        event = self._wait_selection_notify(target_atom, prop, timeout)
        if event is None or not event.property:
            return None
        try:
            reply = win.get_full_property(prop, X.AnyPropertyType)
        except xerror.XError as exc:
            log.debug("读取选区属性失败：%s", exc)
            return None
        if reply is None:
            return None

        if reply.property_type == self._incr_atom:
            try:
                win.delete_property(prop)
                self._display.flush()
            except xerror.XError:
                return None
            return self._read_incr(prop)

        value = reply.value
        try:
            win.delete_property(prop)
            self._display.flush()
        except xerror.XError:
            pass
        if reply.format == 32:
            return [int(v) for v in value]
        try:
            return bytes(value) if len(value) <= self.max_bytes else None
        except TypeError:
            return None

    def _wait_selection_notify(self, target_atom: int, prop_atom: int,
                               timeout: float):
        deadline = time.monotonic() + timeout
        while True:
            while self._display.pending_events():
                event = self._display.next_event()
                if (event.type == X.SelectionNotify
                        and _wid(event.requestor) == self._win.id
                        and event.selection == self._selection
                        and event.target == target_atom
                        # property 为空 = 拒绝/无拥有者（服务器立即回）
                        and (not event.property
                             or event.property == prop_atom)):
                    return event
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if not self._wait_readable(remaining):
                return None

    def _wait_property_new(self, prop_atom: int, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            while self._display.pending_events():
                event = self._display.next_event()
                if (event.type == X.PropertyNotify
                        and _wid(event.window) == self._win.id
                        and event.atom == prop_atom
                        and event.state == X.PropertyNewValue):
                    return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if not self._wait_readable(remaining):
                return False

    def _wait_readable(self, timeout: float) -> bool:
        try:
            ready, _, _ = select.select(
                [self._display.fileno()], [], [], timeout)
        except (OSError, ValueError):
            return False
        return bool(ready)

    def _read_incr(self, prop_atom: int) -> Optional[bytes]:
        chunks: List[bytes] = []
        total = 0
        deadline = time.monotonic() + self.total_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._wait_property_new(
                    prop_atom, min(remaining, self.chunk_timeout)):
                log.debug("INCR 分块等待超时（已收 %d 字节）", total)
                break
            try:
                reply = self._win.get_full_property(prop_atom,
                                                    X.AnyPropertyType)
            except xerror.XError:
                break
            if reply is None:
                break
            try:
                chunk = bytes(reply.value)
            except TypeError:
                break
            try:
                self._win.delete_property(prop_atom)
                self._display.flush()
            except xerror.XError:
                break
            if not chunk:
                return b"".join(chunks) if chunks else None  # 仅结束标记表示完整传输
            chunks.append(chunk)
            total += len(chunk)
            if total > self.max_bytes or time.monotonic() > deadline:
                log.warning("INCR 数据超限或超时，中止读取（已收 %d 字节）",
                            total)
                break
        return None  # 超时、断流、超限均不可把半截数据写入历史
