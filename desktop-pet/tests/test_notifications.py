import asyncio
from types import SimpleNamespace

import pytest

from desktop_pet import notifications


def test_missing_snapshot_does_not_repeat_a_delivered_notification(monkeypatch):
    api = pytest.importorskip("winrt.windows.ui.notifications.management")
    first = SimpleNamespace(id=1)
    music = SimpleNamespace(
        id=2,
        app_info=SimpleNamespace(display_info=SimpleNamespace(display_name="Apple Music")),
    )
    watcher = notifications.NotificationWatcher.__new__(notifications.NotificationWatcher)
    watcher.stop = notifications.Event()
    watcher.pending = notifications.Queue(maxsize=4)
    snapshots = iter(([first], [first, music, music], [first], [first, music]))

    async def read(_):
        rows = next(snapshots)
        if rows == [first, music]:
            watcher.stop.set()
        return rows

    async def sleep(_):
        pass

    listener = SimpleNamespace(
        get_access_status=lambda: api.UserNotificationListenerAccessStatus.ALLOWED,
        get_notifications_async=read,
    )
    monkeypatch.setattr(api, "UserNotificationListener", SimpleNamespace(current=listener))
    monkeypatch.setattr(notifications.asyncio, "sleep", sleep)
    asyncio.run(watcher.watch())

    assert watcher.next() == "Apple Music"
    assert watcher.next() is None
