"""Explicit placement of the dedicated ego-lite window; never switches desktops."""

import json
import time
from pathlib import Path

from .ego_watch import windows
from .schema import Halt, WindowSnapshot


def placement(handle, desktop):
    from pyvda import AppView, VirtualDesktop

    view = AppView(hwnd=handle)
    if view.is_pinned() or view.is_app_pinned() or str(view.desktop.id) != desktop:
        return "moved"
    return "viewing" if str(VirtualDesktop.current().id) == desktop else "background"


def isolated(handle, desktop):
    return placement(handle, desktop) == "background"


def place(root: Path, hwnd: int):
    from pyvda import AppView, VirtualDesktop

    s = windows()
    binding = json.loads((root / "ego-space.json").read_text("utf8"))
    if str(hwnd) in binding["preexisting"]:
        raise Halt("不能移动创建专属 Space 之前已经存在的窗口")
    if not s.get(str(hwnd), {}).get("minimized"):
        raise Halt("请最小化指定采集窗口")
    view = AppView(hwnd=hwnd)
    if view.is_pinned() or view.is_app_pinned():
        raise Halt("禁止移动跨桌面固定的窗口")
    state = root / "desktop.json"
    if state.exists():
        raise Halt("已记录专用桌面，请先检查原桌面")
    current = VirtualDesktop.current()
    if view.desktop.id != current.id:
        raise Halt("窗口已在其他桌面")
    desktop = VirtualDesktop.create()
    info = {"handle": hwnd, "desktop": str(desktop.id), "origin": str(current.id)}
    with state.open("x", encoding="utf8") as f:
        json.dump(info, f)
    view.move(desktop)
    time.sleep(0.35)
    if not isolated(hwnd, info["desktop"]) or current.id != VirtualDesktop.current().id:
        raise Halt("未确认独立桌面，已暂停")
    return info


def bind_minimized(root: Path):
    """Bind a single minimized ego window without moving or restoring it."""
    from pyvda import AppView

    visible = windows()
    if len(visible) != 1:
        raise Halt("仅支持一个已最小化的 ego 窗口")
    h, window = next(iter(visible.items()))
    if window["active"] or not window["minimized"]:
        raise Halt("请先最小化 ego 窗口")
    view = AppView(hwnd=int(h))
    if view.is_pinned() or view.is_app_pinned():
        raise Halt("禁止绑定跨桌面固定的窗口")
    info = {"handle": int(h), "desktop": str(view.desktop.id), "mode": "minimized"}
    state = root / "desktop.json"
    if state.exists():
        raise Halt("已有窗口绑定")
    with state.open("x", encoding="utf8") as f:
        json.dump(info, f)


def check_window(desktop, snapshot: WindowSnapshot | None = None) -> None:
    h = desktop["handle"]
    visible = windows()
    window = visible.get(str(h))
    if snapshot is not None:
        snapshot.update(
            window_count=len(visible),
            window_handle=h,
            window_active=window["active"] if window else None,
            window_minimized=window["minimized"] if window else None,
            desktop_status="unchecked",
        )
    if not window:
        raise Halt(
            "未检测到绑定的 ego 采集窗口，请检查窗口是否已关闭或被替换", "paused"
        )
    if window["active"]:
        raise Halt("绑定的 ego 采集窗口位于前台", "paused")
    where = placement(h, desktop["desktop"])
    if snapshot is not None:
        snapshot["desktop_status"] = where
    if where == "moved":
        raise Halt("采集窗口已移动到其他桌面或被跨桌面固定", "paused")
    if desktop.get("mode") == "minimized":
        if len(visible) != 1:
            raise Halt(
                f"检测到 {len(visible)} 个 ego 窗口，最小化模式仅允许一个", "paused"
            )
        if not window["minimized"]:
            raise Halt("绑定的 ego 采集窗口未最小化", "paused")
    elif where != "background":
        raise Halt("当前正在查看采集专用桌面，请切回工作桌面", "paused")
