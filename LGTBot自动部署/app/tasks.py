"""后台任务: 起、停, 以及「文件动到一半不许被打断」。

框架给指令处理器 300 秒硬超时, 审核、编译都可能更久, 所以都放后台跑。
"""

from __future__ import annotations

import asyncio
import sys
import time

_running: set = set()

# 有上传正在处理 (同时只收一个, 见 flow.handle)。请求重启前要等它做完 —— LGTBot 重启会换掉整个进程
uploading = False


def spawn(coro):
    task = asyncio.create_task(coro)
    _running.add(task)
    task.add_done_callback(_running.discard)
    return task


async def stop():
    """插件卸载时取消全部后台任务, 等它们收完尾再走 —— 不等的话, 重载出来的新实例会和它们同时动同一批文件。"""
    global uploading
    running = set(_running)
    for t in running:
        t.cancel()
    if running:
        await asyncio.wait(running, timeout=20)
    uploading = False


async def finish(work):
    """等 ``work`` 做完再回来; 期间被取消也先等它做完, 再把取消抛出去。

    给「挪文件」「发结论」这类拦腰截断会出岔子的用。线程里的活写成 finish(asyncio.to_thread(...))。
    """
    fut = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        await fut
        raise


_BOOT_ATTR = '_lgtdeploy_booted_at'


def booted_at() -> float:
    """这个进程第一次加载本插件的时刻。

    挂在 sys 上: 插件热重载会换掉本模块, sys 不会; LGTBot 重启是 os.execv 换掉整个进程
    (本插件与它同进程), 记号自然消失、重新记一次 —— 两者正好这样分开。"""
    if not getattr(sys, _BOOT_ATTR, 0):
        setattr(sys, _BOOT_ATTR, time.time())
    return getattr(sys, _BOOT_ATTR)


booted_at()                     # 加载插件时就记下, 别等到第一次用
