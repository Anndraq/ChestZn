"""Клавиатурные сканеры Windows с независимым буфером на каждое устройство."""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from hashlib import sha256
import logging
import sys
from time import monotonic

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication

log = logging.getLogger("Dotmark.HID")
WM_INPUT = 0x00FF
WM_INPUT_DEVICE_CHANGE = 0x00FE
RID_INPUT = 0x10000003
RIDI_DEVICENAME = 0x20000007
RIDEV_REMOVE = 0x01
RIDEV_NOLEGACY = 0x30
RIDEV_DEVNOTIFY = 0x2000
RI_KEY_BREAK = 0x01
RI_KEY_E0 = 0x02
RIM_TYPEKEYBOARD = 1
UINT_ERROR = 0xFFFFFFFF
FRAME_TIMEOUT = 0.30
MAX_FRAME = 2048

# Сканеры в режиме «US keyboard» посылают физические коды клавиш.
_US_KEYS = {}
for start, plain, shifted in (
    (2, "1234567890-=", "!@#$%^&*()_+"),
    (16, "qwertyuiop[]", "QWERTYUIOP{}"),
    (30, "asdfghjkl;'\x60", 'ASDFGHJKL:"~'),
    (43, "\\zxcvbnm,./", "|ZXCVBNM<>?"),
):
    _US_KEYS.update({start + i: pair for i, pair in enumerate(zip(plain, shifted))})
_KEYPAD = dict(zip((82, 79, 80, 81, 75, 76, 77, 71, 72, 73, 83), "0123456789."))


class InputDevice(ctypes.Structure):
    _fields_ = [
        ("usage_page", wintypes.USHORT), ("usage", wintypes.USHORT),
        ("flags", wintypes.DWORD), ("target", wintypes.HWND),
    ]


class InputDeviceListEntry(ctypes.Structure):
    _fields_ = [("device", wintypes.HANDLE), ("kind", wintypes.DWORD)]


class InputHeader(ctypes.Structure):
    _fields_ = [
        ("kind", wintypes.DWORD), ("size", wintypes.DWORD),
        ("device", wintypes.HANDLE), ("wparam", wintypes.WPARAM),
    ]


class KeyboardInput(ctypes.Structure):
    _fields_ = [
        ("make_code", wintypes.USHORT), ("flags", wintypes.USHORT), ("reserved", wintypes.USHORT),
        ("virtual_key", wintypes.USHORT), ("message", wintypes.UINT), ("extra", wintypes.ULONG),
    ]


class RawKeyboard(ctypes.Structure):
    _fields_ = [("header", InputHeader), ("keyboard", KeyboardInput)]


def device_key(path):
    return "HID:" + sha256(path.upper().encode("utf-8")).hexdigest()[:24].upper() if path else ""


class WindowsRawInput:
    def __init__(self):
        platform_api = ctypes.WinDLL("user32", use_last_error=True)
        self._register = platform_api.RegisterRawInputDevices
        self._register.argtypes = (ctypes.POINTER(InputDevice), wintypes.UINT, wintypes.UINT)
        self._register.restype = wintypes.BOOL
        self._read = platform_api.GetRawInputData
        self._read.argtypes = (wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                               ctypes.POINTER(wintypes.UINT), wintypes.UINT)
        self._read.restype = wintypes.UINT
        self._list = platform_api.GetRawInputDeviceList
        self._list.argtypes = (ctypes.POINTER(InputDeviceListEntry), ctypes.POINTER(wintypes.UINT), wintypes.UINT)
        self._list.restype = wintypes.UINT
        self._device_info = platform_api.GetRawInputDeviceInfoW
        self._device_info.argtypes = (wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                      ctypes.POINTER(wintypes.UINT))
        self._device_info.restype = wintypes.UINT
        self._post = platform_api.PostMessageW
        self._post.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        self._post.restype = wintypes.BOOL

    def register(self, enabled):
        flags = RIDEV_NOLEGACY | RIDEV_DEVNOTIFY if enabled else RIDEV_REMOVE
        device = InputDevice(1, 6, flags, None)
        if not self._register(ctypes.byref(device), 1, ctypes.sizeof(device)):
            raise ctypes.WinError(ctypes.get_last_error())

    def read(self, handle):
        data = ctypes.create_string_buffer(64)
        length = wintypes.UINT(len(data))
        read = self._read(handle, RID_INPUT, data, ctypes.byref(length), ctypes.sizeof(InputHeader))
        if read == UINT_ERROR or read < ctypes.sizeof(RawKeyboard):
            return None
        packet = RawKeyboard.from_buffer_copy(data)
        return packet if packet.header.kind == RIM_TYPEKEYBOARD else None

    def keyboard_paths(self):
        entry_size = ctypes.sizeof(InputDeviceListEntry)
        count = wintypes.UINT()
        # Устройства могут подключиться между запросом размера и чтением списка.
        for _ in range(2):
            if self._list(None, ctypes.byref(count), entry_size) == UINT_ERROR or not count.value:
                return []
            entries = (InputDeviceListEntry * count.value)()
            length = self._list(entries, ctypes.byref(count), entry_size)
            if length != UINT_ERROR:
                return [self.path(entry.device) for entry in entries[:length] if entry.kind == RIM_TYPEKEYBOARD]
        return []

    def path(self, handle):
        size = wintypes.UINT()
        if self._device_info(handle, RIDI_DEVICENAME, None, ctypes.byref(size)) == UINT_ERROR or not size.value:
            return ""
        buffer = ctypes.create_unicode_buffer(size.value)
        if self._device_info(handle, RIDI_DEVICENAME, buffer, ctypes.byref(size)) == UINT_ERROR:
            return ""
        return buffer.value

    def forward_key(self, hwnd, key):
        release = bool(key.flags & RI_KEY_BREAK)
        value = 1 | ((key.make_code & 0xFF) << 16)
        if key.flags & RI_KEY_E0:
            value |= 1 << 24
        if key.message in (0x104, 0x105):
            value |= 1 << 29
        if release:
            value |= (1 << 30) | (1 << 31)
        self._post(hwnd, key.message, key.virtual_key, value)


@dataclass
class Frame:
    characters: list = field(default_factory=list)
    shift: set = field(default_factory=set)
    control: set = field(default_factory=set)
    started: float = 0.0
    last: float = 0.0
    overflow: bool = False

    def take(self):
        code = "" if self.overflow else "".join(self.characters)
        duration = self.last - self.started
        self.characters.clear()
        self.overflow = False
        return code, duration

    def key(self, key, now):
        physical = (key.make_code, bool(key.flags & RI_KEY_E0))
        scan, extended = physical
        release = bool(key.flags & RI_KEY_BREAK)
        modifiers = self.shift if scan in (42, 54) else self.control if scan == 29 else None
        if modifiers is not None:
            (modifiers.discard if release else modifiers.add)(physical)
            return None
        if release:
            return None
        if key.virtual_key in (9, 13):
            return self.take()
        if scan == 57:
            character = " "
        elif not extended and scan in _KEYPAD:
            character = _KEYPAD[scan]
        elif not extended and scan in _US_KEYS:
            character = _US_KEYS[scan][bool(self.shift)]
        else:
            return None
        if self.control:
            if "@" <= character.upper() <= "_":
                character = chr(ord(character.upper()) & 31)
            else:
                return None
        if not self.characters and not self.overflow:
            self.started = now
        self.last = now
        if len(self.characters) >= MAX_FRAME:
            self.overflow = True
        if not self.overflow:
            self.characters.append(character)
        return None


@dataclass
class PendingKeys:
    messages: list = field(default_factory=list)
    count: int = 0
    last: float = 0.0
    last_character: float = 0.0


class _NativeFilter(QAbstractNativeEventFilter):
    def __init__(self, controller):
        super().__init__()
        self.controller = controller

    def nativeEventFilter(self, event_type, message):
        if event_type not in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            return False, 0
        msg = wintypes.MSG.from_address(int(message))
        try:
            self.controller.message(msg)
        except Exception:
            log.exception("Ошибка обработки сообщения сканера")
        # Qt передаёт WM_INPUT обработчику Windows для освобождения буфера.
        return False, 0


class HidScanners(QObject):
    scan_ready = Signal(str, str, int)
    identified = Signal(str, int)

    def __init__(self, operator):
        super().__init__(operator)
        self.operator = operator
        self.app = QApplication.instance()
        self.api = WindowsRawInput() if sys.platform == "win32" else None
        self.enrolled = self._load_enrolled()
        self.enabled = False
        self.failed = False
        self.generation = 0
        self.identification = None
        self.frames = {}
        self.paths = {}
        self.unknown_keys = {}
        self.native_filter = _NativeFilter(self)
        self.timer = QTimer(self)
        self.timer.setInterval(75)
        self.timer.timeout.connect(self._tick)
        self.scan_ready.connect(self._deliver, Qt.QueuedConnection)
        self.identified.connect(self._identified, Qt.QueuedConnection)
        if self.api:
            self.app.installNativeEventFilter(self.native_filter)
            self.app.focusChanged.connect(self._sync)
            self.app.applicationStateChanged.connect(self._sync)
            self.app.aboutToQuit.connect(self.shutdown)
            self.timer.start()

    @staticmethod
    def _load_enrolled():
        from workstation_engine import load_device_config
        try:
            return dict(load_device_config().get("hid_scanners") or {})
        except (ValueError, OSError):
            log.exception("Не удалось прочитать список USB-HID сканеров")
            return {}

    def _operator_context(self):
        return (self.operator.isVisible() and self.app.activeWindow() == self.operator.window()
                and self.app.activeModalWidget() is None)

    def _wanted(self):
        if self.app.applicationState() != Qt.ApplicationActive:
            return False
        if self.identification:
            dialog, _ = self.identification
            return dialog.isVisible() and self.app.activeWindow() == dialog
        return bool(self.enrolled) and self._operator_context()

    def _sync(self, *_):
        if not self.api or self.failed:
            return
        wanted = self._wanted()
        if wanted == self.enabled:
            return
        try:
            self.api.register(wanted)
        except OSError:
            log.exception("Не удалось переключить Windows Raw Input")
            if wanted:
                self.failed = True
                if not self.identification:
                    self.operator._show_status("error", "Windows Raw Input недоступен",
                                               sub="Проверьте привязки USB-HID. Ручной ввод доступен по кнопке.")
            return
        self.enabled = wanted
        self._discard_frames()

    def _discard_frames(self):
        self.generation += 1
        self.frames.clear()
        self.paths.clear()
        self.unknown_keys.clear()

    def begin_identification(self, dialog, callback):
        if not self.api:
            return False
        self.failed = False
        self.identification = (dialog, callback)
        self._discard_frames()
        self._sync()
        if self.failed:
            self.identification = None
            return False
        return True

    def end_identification(self):
        self.identification = None
        self._discard_frames()
        self._sync()

    def shutdown(self):
        if self.api and self.enabled:
            try:
                self.api.register(False)
            except OSError:
                log.exception("Не удалось отключить Windows Raw Input")
            self.enabled = False

    def _tick(self):
        self._sync()
        if not self.enabled:
            return
        now = monotonic()
        for handle, pending in list(self.unknown_keys.items()):
            delay = FRAME_TIMEOUT if pending.count >= 6 else 0.085
            if now - pending.last >= delay:
                if pending.count >= 6:
                    self._reject_unknown(handle)
                else:
                    self._forward_pending(handle)
        for key, frame in list(self.frames.items()):
            if frame.characters and now - frame.last >= FRAME_TIMEOUT:
                self._complete(key, frame.take())

    def _complete(self, key, result):
        if not result:
            return
        code, duration = result
        if len(code) < 6:
            return
        if self.identification:
            if duration <= 1.0:
                self.identified.emit(key, self.generation)
        elif key in self.enrolled:
            self.scan_ready.emit(key, code, self.generation)

    @Slot(str, str, int)
    def _deliver(self, key, code, generation):
        if generation == self.generation and not self.identification and self._operator_context():
            self.operator._submit_hid_barcode(code, key)

    @Slot(str, int)
    def _identified(self, key, generation):
        if generation != self.generation or self.identification is None:
            return
        _, callback = self.identification
        from workstation_engine import save_hid_scanner
        try:
            self.enrolled[key] = save_hid_scanner(key)
            if self.operator.engine is not None:
                self.operator.engine.register_hid_scanner(key, self.enrolled[key])
        except (OSError, ValueError) as exc:
            callback("", str(exc))
            return
        callback(key, "")

    def forget(self, key):
        from workstation_engine import forget_hid_scanner

        forget_hid_scanner(key)
        self.enrolled.pop(key, None)
        self.frames.pop(key, None)
        if self.operator.engine:
            pair = self.operator.engine.get_scanner_pair(key)
            if pair:
                self.operator.engine.pairs.pop(pair.pair_id, None)
        self._sync()

    def _forward_pending(self, handle):
        pending = self.unknown_keys.pop(handle, None)
        if pending:
            for hwnd, key in pending.messages:
                self.api.forward_key(hwnd, key)

    def _reject_unknown(self, handle):
        self.unknown_keys.pop(handle, None)
        self.operator._show_status("error", "USB-HID сканер не зарегистрирован",
                                   sub="Опознайте его в окне привязки принтера.")

    def _ordinary_key(self, hwnd, handle, key, now):
        character = (0x30 <= key.virtual_key <= 0x5A or 0x60 <= key.virtual_key <= 0x69
                     or 0xBA <= key.virtual_key <= 0xE2)
        down = not key.flags & RI_KEY_BREAK
        pending = self.unknown_keys.get(handle)
        if pending and now - pending.last >= FRAME_TIMEOUT:
            if pending.count >= 6:
                self._reject_unknown(handle)
                if key.virtual_key in (9, 13):
                    return
            else:
                self._forward_pending(handle)
            pending = None
        if pending is None and not (character and down):
            self.api.forward_key(hwnd, key)
            return
        if pending is None:
            pending = self.unknown_keys[handle] = PendingKeys()
        pending.last = now
        if character and down:
            pending.count = pending.count + 1 if now - pending.last_character <= 0.065 else 1
            pending.last_character = now
        if down and key.virtual_key in (9, 13):
            if pending.count >= 6 and now - pending.last_character < FRAME_TIMEOUT:
                self._reject_unknown(handle)
                return
            pending.messages.append((hwnd, key))
            self._forward_pending(handle)
        elif len(pending.messages) < MAX_FRAME * 3:
            pending.messages.append((hwnd, key))

    def message(self, message):
        if not self.enabled:
            return
        if message.message == WM_INPUT_DEVICE_CHANGE:
            handle = int(message.lParam)
            key = self.paths.pop(handle, "")
            self.frames.pop(key, None)
            self.unknown_keys.pop(handle, None)
            return
        if message.message != WM_INPUT or message.wParam != 0:
            return
        packet = self.api.read(message.lParam)
        if not packet:
            return
        key = packet.keyboard
        handle = packet.header.device
        if handle and handle not in self.paths:
            self.paths[handle] = device_key(self.api.path(handle))
        source = self.paths.get(handle, "")
        now = monotonic()
        if self.identification and self._wanted():
            if key.virtual_key == 27 and not key.flags & RI_KEY_BREAK:
                self.identification[0].reject()
            elif source:
                self._complete(source, self.frames.setdefault(source, Frame()).key(key, now))
        elif source in self.enrolled:
            if self._operator_context():
                self._complete(source, self.frames.setdefault(source, Frame()).key(key, now))
        else:
            self._ordinary_key(message.hwnd, handle, key, now)
