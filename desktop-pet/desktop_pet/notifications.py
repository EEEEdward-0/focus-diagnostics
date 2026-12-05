"""Read new Windows toast notifications without reading their message text."""

import asyncio
from queue import Empty, Full, Queue
from threading import Event, Thread


def begin_notification_access():
    """Call from the window thread while it is processing UI messages."""
    from winrt.windows.ui.notifications.management import (
        UserNotificationListener,
        UserNotificationListenerAccessStatus,
    )

    listener = UserNotificationListener.current
    access = listener.get_access_status()
    if access == UserNotificationListenerAccessStatus.UNSPECIFIED:
        return False, listener.request_access_async()
    return access == UserNotificationListenerAccessStatus.ALLOWED, None


class NotificationWatcher:
    def __init__(self):
        self.stop = Event()
        self.pending = Queue(maxsize=4)
        self.status = "正在连接"
        self.worker = Thread(target=self.run, daemon=True)
        self.worker.start()

    def run(self):
        try:
            asyncio.run(self.watch())
        except (ImportError, OSError, RuntimeError, TimeoutError):
            self.status = "无法读取 Windows 通知"

    async def watch(self):
        import winrt.windows.applicationmodel  # noqa: F401 - registers the AppInfo projection
        from winrt.windows.ui.notifications import NotificationKinds
        from winrt.windows.ui.notifications.management import (
            UserNotificationListener,
            UserNotificationListenerAccessStatus,
        )

        listener = UserNotificationListener.current
        access = listener.get_access_status()
        if access != UserNotificationListenerAccessStatus.ALLOWED:
            self.status = "Windows 通知权限未开启"
            return

        async def read():
            return await asyncio.wait_for(listener.get_notifications_async(NotificationKinds.TOAST), 4)

        seen = dict.fromkeys(item.id for item in await read())
        self.status = "正在监听"
        while not self.stop.is_set():
            await asyncio.sleep(0.65)
            if self.stop.is_set():
                break
            try:
                rows = await read()
            except (OSError, TimeoutError):
                self.status = "暂时无法读取 Windows 通知"
                await asyncio.sleep(1.5)
                continue
            self.status = "正在监听"
            new = {item.id: item for item in rows if item.id not in seen}
            # 最近已处理的通知跨轮询保留，避免列表短暂漏项后重新弹出。
            seen.update(dict.fromkeys(new))
            while len(seen) > 1024:
                del seen[next(iter(seen))]
            if not new:
                continue
            if len(new) == 1:
                try:
                    source = next(iter(new.values())).app_info.display_info.display_name
                except (AttributeError, OSError):
                    source = ""
                title = source or "Windows 通知"
            else:
                title = f"{len(new)} 条新通知"
            try:
                self.pending.put_nowait(title)
            except Full:
                pass

    def next(self):
        try:
            return self.pending.get_nowait()
        except Empty:
            return None

    def close(self):
        self.stop.set()
