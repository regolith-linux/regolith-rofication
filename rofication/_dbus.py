import signal
import sys
import time
from typing import Tuple, Sequence, Mapping

from dbus import service, SessionBus
from dbus.exceptions import DBusException
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
from gi.repository.GLib import MainLoop

from ._metadata import ROFICATION_VERSION, ROFICATION_NAME, ROFICATION_URL
from ._notification import CloseReason, Notification, Urgency
from ._queue import NotificationQueue
from datetime import datetime

NOTIFICATIONS_DBUS_INTERFACE = 'org.freedesktop.Notifications'
NOTIFICATIONS_DBUS_OBJECT_PATH = '/org/freedesktop/Notifications'


def urgency_from_hint(value) -> Urgency:
    """The urgency of a Notify() urgency hint. The specification defines 0, 1 and 2; any other
    value, or one that isn't a number, is taken as normal, so the notification isn't lost."""
    try:
        return Urgency(int(value))
    except (TypeError, ValueError):
        return Urgency.NORMAL


class RoficationDbusObject(service.Object):
    def __init__(self, queue: NotificationQueue) -> None:
        super().__init__(
            object_path=NOTIFICATIONS_DBUS_OBJECT_PATH,
            bus_name=service.BusName(
                name=NOTIFICATIONS_DBUS_INTERFACE,
                bus=SessionBus(mainloop=DBusGMainLoop())
            )
        )
        self._queue: NotificationQueue = queue

        def notification_action(notification, action_key):
            if action_key in notification.actions[0::2]:
                self.ActionInvoked(notification.id, action_key)

        self._queue.notification_action += notification_action

        def notification_closed(notification, reason):
            self.NotificationClosed(notification.id, reason)

        self._queue.notification_closed += notification_closed

    @service.signal(NOTIFICATIONS_DBUS_INTERFACE, signature='us')
    def ActionInvoked(self, id_in, action_key_in):
        pass

    @service.method(NOTIFICATIONS_DBUS_INTERFACE, in_signature='u', out_signature='')
    def CloseNotification(self, id: int) -> None:
        with self._queue.lock:
            self._queue.remove(id, CloseReason.CLOSED)

    @service.method(NOTIFICATIONS_DBUS_INTERFACE, in_signature='', out_signature='as')
    def GetCapabilities(self) -> Sequence[str]:
        # the queue keeps every notification until the user dismisses it or the sender closes it
        return 'actions', 'body', 'persistence'

    @service.method(NOTIFICATIONS_DBUS_INTERFACE, in_signature='', out_signature='ssss')
    def GetServerInformation(self) -> Tuple[str, str, str, str]:
        return ROFICATION_NAME, ROFICATION_URL, ROFICATION_VERSION, '1.2'

    @service.signal(NOTIFICATIONS_DBUS_INTERFACE, signature='uu')
    def NotificationClosed(self, id_in, reason_in):
        pass

    @service.method(NOTIFICATIONS_DBUS_INTERFACE, in_signature='susssasa{sv}i', out_signature='u')
    def Notify(self, app_name: str, replaces_id: int, app_icon: str, summary: str,
               body: str, actions: Sequence[str], hints: Mapping[str, any], expire_timeout: int) -> int:
        notification = Notification()
        notification.id = replaces_id
        notification.application = app_name
        notification.icon = app_icon
        notification.summary = summary
        notification.body = body
        notification.hints = hints
        notification.timestamp = datetime.now().timestamp()
        notification.actions = tuple(actions)
        if int(expire_timeout) > 0:
            notification.deadline = time.time() + expire_timeout / 1000.0
        if 'urgency' in hints:
            notification.urgency = urgency_from_hint(hints['urgency'])
        with self._queue.lock:
            try:
                self._queue.put(notification)
            except OSError as error:
                # without a recorded next ID, the ID could be handed out again after a crash
                print(f'rofication: rejected a notification: cannot record the next notification ID: '
                      f'{error.strerror}', file=sys.stderr, flush=True)
                raise DBusException(f'cannot record the next notification ID: {error.strerror}',
                                    name='org.freedesktop.DBus.Error.Failed')
        return notification.id


class RoficationDbusService:
    def __init__(self, queue: NotificationQueue) -> None:
        # preserve D-Bus object reference
        self._object = RoficationDbusObject(queue)
        # create GLib mainloop, this is needed to make D-Bus work and takes care of catching signals.
        self._loop = MainLoop()
        # Stop the loop on the signals a session or the user sends to end the daemon, so the caller
        # gets to save the queue. Without this, SIGTERM kills the process before the queue is saved
        # and SIGINT is ignored while the loop runs.
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, self._quit_on_signal, signum)

    def _quit_on_signal(self, signum: int) -> bool:
        print(f'Received signal {signum}, stopping')
        self._loop.quit()
        # Keep handling the signal: removing the source would restore its default action, and a
        # second signal (a daemon replacing this one, and the session ending) would then kill the
        # daemon while it saves the queue or hands it over.
        return GLib.SOURCE_CONTINUE

    def run(self) -> None:
        self._loop.run()
