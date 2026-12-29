"""In-memory device doubles. These tests never open a connection or call a credential API."""

from pathlib import Path

from farm.devices import source
from farm.engine import Farm
from farm.lan import build_start
from test_library import LibraryTests as _LibraryTests


def package(root, numbers=(15,), name="首件"):
    fake = _LibraryTests()
    fake.root = Path(root)
    return fake.package(numbers, source_name=name)


class Clock:
    def __init__(self):
        self.now = 1800000000

    def __call__(self):
        return self.now

    def wait(self, seconds):
        self.now += seconds
        return False


class Device:
    def __init__(self, n, clock):
        self.serial = f"039{n:012d}"
        self.key = source(self.serial)
        self.clock = clock
        self.commands = []
        self.uploads = []
        self.requests = []
        self.answer = "accepted"
        self.fail = None
        self.on_upload = None
        self.before_publish = None
        self.report = {
            "gcode_state": "IDLE",
            "nozzle_diameter": "0.4",
            "bed_temper": 23,
            "nozzle_temper": 24,
            "bed_target_temper": 0,
            "print_error": 0,
            "sdcard": True,
            "ams": {
                "tray_exist_bits": "5",
                "ams": [
                    {
                        "id": "0",
                        "tray": [
                            {"id": "0", "tray_type": "PLA", "tray_color": "010203FF"},
                            {"id": "1"},
                            {"id": "2", "tray_type": "PETG", "tray_color": "AABBCCFF"},
                            {"id": "3"},
                        ],
                    }
                ],
            },
        }
        self.info = {
            "source": self.key,
            "alias": f"设备 {n}",
            "host": f"192.168.12.{n}",
            "stage": "ready",
            "report": {},
            "path": Path(f"device-{n}"),
            "updated": 0,
        }

    def status(self):
        if self.fail == "status":
            raise TimeoutError
        return self.report.copy()

    def upload(self, path, remote, progress):
        if self.fail == "upload":
            raise OSError
        progress(1, 2)
        self.uploads.append((path, remote))
        if self.on_upload:
            self.on_upload()
        progress(2, 2)
        return remote

    def start(self, remote, plate, flags):
        if self.before_publish:
            self.before_publish()
        with self.publish_guard():
            self.requests.append((self.clock(), build_start(remote, plate, flags)["print"]))
        if self.fail == "send":
            raise TimeoutError()
        return {"status": self.answer, "message": self.answer}

    def control(self, action, params):
        if self.before_publish:
            self.before_publish()
        with self.publish_guard():
            self.commands.append((action, params))
        return {"status": "accepted", "message": "收到"}


class Lab:
    api = 1

    def __init__(self, root, count=2):
        self.root = Path(root)
        self.data_dir = self.root / "本机数据"
        self.clock = Clock()
        self.nodes = [Device(i + 1, self.clock) for i in range(count)]
        self.mapping = {d.key: d for d in self.nodes}
        self.keys = list(self.mapping)
        self.calls = 0
        self.forecasts = []
        self.restart()

    def restart(self):
        self.farm = Farm(self, gateway=self, clock=self.clock, wait=self.clock.wait)

    def connect(self, d):
        self.calls += 1
        return self.mapping[d["id"]]

    def profiles(self):
        return [n.info for n in self.nodes]

    def ready(self):
        self.farm.authorize(self.keys, True)
        for k in self.keys:
            self.farm.clear(k, confirmed=True)

    def import_plate(self):
        return self.farm.library.import_file(package(self.root))[0]

    def selection(self):
        return None

    def show_prediction(self, path, plate=None):
        self.forecasts.append((path, plate))

    def analyze(self, path, profile=None):
        return {
            "plates": {
                15: {"status": "insufficient_data", "same_toolpath_runs": 2, "same_toolpath_failures": 1}
            },
            "stats": {"runs": 3},
        }

    def preview(self, path):
        return None
