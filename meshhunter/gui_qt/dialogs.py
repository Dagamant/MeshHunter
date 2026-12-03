"""Confirmation dialogs."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox


def confirm_clear_device_contacts(parent):
    result = QMessageBox.question(
        parent,
        "Clear device contacts",
        "Remove ALL contacts stored on the connected device, including "
        "Chat/companion contacts, not just Repeater/Room/Sensor nodes?\n\n"
        "Removed nodes will only reappear once they're heard (or re-added) again.",
        QMessageBox.Yes | QMessageBox.No,
        QMessageBox.No,
    )
    return result == QMessageBox.Yes


def hotplug_prompt(parent, title, text, choices, on_choice):
    """Non-modal "a device was plugged in" question: one button per
    (action, label) in `choices`; on_choice(action) runs with the one
    picked ("ignore" if the box is closed some other way). Returns the box
    so the caller can close it, e.g. if the device is unplugged again
    first -- close it with done() only after dropping the callback's
    interest, since that also fires on_choice."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setIcon(QMessageBox.Question)
    box.setText(text)
    box.setWindowModality(Qt.NonModal)
    buttons = {}
    for action, label in choices:
        role = QMessageBox.RejectRole if action == "ignore" else QMessageBox.AcceptRole
        buttons[box.addButton(label, role)] = action
    first = next(iter(buttons), None)
    if first is not None:
        box.setDefaultButton(first)

    def finished(_result):
        on_choice(buttons.get(box.clickedButton(), "ignore"))
        box.deleteLater()

    box.finished.connect(finished)
    box.show()
    return box
