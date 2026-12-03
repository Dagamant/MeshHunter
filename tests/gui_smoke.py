"""Build each top-level window offscreen, let it run briefly, and close it.

Run in its own process (see test_gui_smoke.py) so the data/config paths,
which are resolved at import time, point into a throwaway directory.

    python tests/gui_smoke.py desktop|pocket|hat|hotplug

"hotplug" opens the desktop window and plays a serial device being
plugged in (the "what to do with it" prompt; picking "Use as GPS
receiver") and unplugged again.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import qasync  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from meshhunter.gui_qt.hat_pocket_window import PocketWindow  # noqa: E402
from meshhunter.gui_qt.main_window import MainWindow  # noqa: E402
from meshhunter.gui_qt.pocket_window import PocketMainWindow  # noqa: E402
from meshhunter.gui_qt.theme import STYLESHEET  # noqa: E402

WINDOWS = {"desktop": MainWindow, "pocket": PocketMainWindow, "hat": PocketWindow}


def hotplug_check(window):
    """Runs inside the event loop; returns a list of failures."""
    from PySide6.QtWidgets import QApplication as App

    failures = []
    fake = "/dev/ttyFAKE0"
    window.device_watcher.stop()
    window.device_watcher.devices = [fake]
    window.bridge.devices_changed.emit({"added": [fake], "removed": []})
    App.processEvents()
    box = window._hotplug_prompts.get(fake)
    if box is None:
        return ["no prompt for a plugged-in device"]
    labels = [b.text() for b in box.buttons()]
    if labels != ["Connect as companion", "Use as GPS receiver", "Ignore"]:
        failures.append(f"prompt buttons: {labels}")
    # Unplugged again before answering: the prompt goes away, nothing happens.
    window.bridge.devices_changed.emit({"added": [], "removed": [fake]})
    App.processEvents()
    if window._hotplug_prompts:
        failures.append("prompt still open after unplug")
    # Plugged in again; this time pick GPS.
    window.bridge.devices_changed.emit({"added": [fake], "removed": []})
    App.processEvents()
    box = window._hotplug_prompts[fake]
    next(b for b in box.buttons() if b.text() == "Use as GPS receiver").click()
    App.processEvents()
    if window.config_data.get("gps_port") != fake:
        failures.append(f"gps_port is {window.config_data.get('gps_port')!r}")
    if window.gps_worker is not None:
        window.gps_worker.stop()
        window.gps_worker = None
    return failures


def main(kind):
    errors = []
    sys.excepthook = lambda *exc: errors.append(exc)
    app = QApplication([sys.argv[0]])
    app.setStyleSheet(STYLESHEET)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    window = WINDOWS["desktop" if kind == "hotplug" else kind]()
    window.show()
    if kind == "hotplug":
        def check():
            for failure in hotplug_check(window):
                errors.append((AssertionError, AssertionError(failure), None))
        QTimer.singleShot(300, check)
    QTimer.singleShot(1500, window.close)
    QTimer.singleShot(2000, loop.stop)
    with loop:
        loop.run_forever()
    if errors:
        import traceback
        for exc in errors:
            traceback.print_exception(*exc)
        sys.exit(1)
    print(f"{kind}: ok")


if __name__ == "__main__":
    main(sys.argv[1])
