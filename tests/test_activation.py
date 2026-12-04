"""The session bus starts rofication-daemon when a notification is sent and no daemon runs (D-Bus
activation), so notifications work again after the daemon crashed."""
import configparser
import json
import os
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import dbus

import rofication
from rofication._dbus import NOTIFICATIONS_DBUS_INTERFACE, NOTIFICATIONS_DBUS_OBJECT_PATH

TOP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVICE_FILE = os.path.join(TOP, 'org.regolith.rofication.service')
STUB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'daemon_stub.py')
PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(rofication.__file__)))
TIMEOUT = 10

BUS_CONFIG = '''<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>{address}</listen>
  <servicedir>{services}</servicedir>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
'''


def read_service_file(path):
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read(path)
    return parser['D-BUS Service']


class ServiceFileTest(unittest.TestCase):
    def test_activates_the_installed_daemon_for_the_notifications_name(self):
        entry = read_service_file(SERVICE_FILE)
        self.assertEqual(dict(entry), {'Name': NOTIFICATIONS_DBUS_INTERFACE,
                                       'Exec': '/usr/bin/rofication-daemon'})

    def test_is_installed_where_the_session_bus_looks(self):
        with open(os.path.join(TOP, 'debian', 'install')) as fp:
            lines = [line.split() for line in fp]
        self.assertIn([os.path.basename(SERVICE_FILE), '/usr/share/dbus-1/services/'], lines)


def request(path, line):
    with socket.socket(socket.AF_UNIX) as sck:
        sck.settimeout(TIMEOUT)
        sck.connect(path)
        sck.sendall(line.encode() + b'\n')
        sck.shutdown(socket.SHUT_WR)
        reply = b''
        while chunk := sck.recv(4096):
            reply += chunk
    return reply.decode()


@unittest.skipUnless(shutil.which('dbus-daemon'), 'dbus-daemon is not installed')
class ActivationTest(unittest.TestCase):
    """A private session bus whose only activatable service is the daemon, through a copy of the
    service file that runs the daemon from the source tree."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        top = self._dir.name
        home, runtime, services = (os.path.join(top, name) for name in ('home', 'run', 'services'))
        os.mkdir(home)
        os.mkdir(runtime, 0o700)
        os.mkdir(services)
        self.socket = os.path.join(runtime, 'rofi_notification_daemon')

        with open(SERVICE_FILE) as fp:
            text = fp.read()
        with open(os.path.join(services, os.path.basename(SERVICE_FILE)), 'w') as fp:
            fp.write(text.replace('Exec=/usr/bin/rofication-daemon', f'Exec={sys.executable} {STUB}'))
        address = f'unix:path={os.path.join(top, "bus")}'
        config = os.path.join(top, 'bus.conf')
        with open(config, 'w') as fp:
            fp.write(BUS_CONFIG.format(address=address, services=services))

        # what the bus passes on to the daemons it starts
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': home, 'XDG_RUNTIME_DIR': runtime,
               'PYTHONPATH': PACKAGE_DIR, 'STUB_LEGACY': os.path.join(top, 'legacy'), 'STUB_DBUS': '1',
               'DBUS_SESSION_BUS_ADDRESS': address}
        self.bus_daemon = subprocess.Popen(
            ['dbus-daemon', '--nofork', '--config-file', config, '--print-address'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))
        self.addCleanup(self._stop_bus)
        self.bus_daemon.stdout.readline()
        self.bus = dbus.bus.BusConnection(address)
        self.dbus = dbus.Interface(self.bus.get_object('org.freedesktop.DBus', '/org/freedesktop/DBus'),
                                   'org.freedesktop.DBus')
        self._daemons = set()

    def _stop_bus(self):
        for pid in self._daemons:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.bus.close()
        self.bus_daemon.terminate()
        self.bus_daemon.wait(TIMEOUT)
        self.bus_daemon.stdout.close()

    def notify(self, summary):
        notifications = dbus.Interface(
            self.bus.get_object(NOTIFICATIONS_DBUS_INTERFACE, NOTIFICATIONS_DBUS_OBJECT_PATH, introspect=False),
            NOTIFICATIONS_DBUS_INTERFACE)
        nid = int(notifications.Notify('test', dbus.UInt32(0), '', summary, '', dbus.Array([], signature='s'),
                                       dbus.Dictionary({}, signature='sv'), dbus.Int32(-1), timeout=TIMEOUT))
        pid = int(self.dbus.GetConnectionUnixProcessID(NOTIFICATIONS_DBUS_INTERFACE))
        self._daemons.add(pid)
        return nid, pid

    def summaries(self):
        deadline = time.monotonic() + TIMEOUT
        while True:
            try:
                return [n['summary'] for n in json.loads(request(self.socket, 'list'))]
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.02)

    def test_started_by_a_notification_and_again_after_a_crash(self):
        self.assertFalse(self.dbus.NameHasOwner(NOTIFICATIONS_DBUS_INTERFACE))

        first, pid = self.notify('one')
        self.assertIn('one', self.summaries())

        os.kill(pid, signal.SIGSEGV)
        deadline = time.monotonic() + TIMEOUT
        while self.dbus.NameHasOwner(NOTIFICATIONS_DBUS_INTERFACE):
            self.assertLess(time.monotonic(), deadline, 'the crashed daemon still owns the name')
            time.sleep(0.02)

        second, new_pid = self.notify('two')
        self.assertNotEqual(new_pid, pid)
        self.assertGreater(second, first)
        self.assertIn('two', self.summaries())


if __name__ == '__main__':
    unittest.main()
