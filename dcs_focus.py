#!/usr/bin/env python3
"""DCS Focus - bring DCS World to the foreground when a joystick button is pressed.

Windows only. Pure Python standard library: ctypes for the Win32/DirectInput
calls, tkinter for the optional GUI. No third-party packages required.

Usage
-----
    pythonw dcs_focus.py            # GUI
    python  dcs_focus.py --list     # list controllers and open windows
    python  dcs_focus.py --watch    # print joystick buttons while you press them
    pythonw dcs_focus.py --headless # monitor with the saved settings, no window
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import logging.handlers
import os
import queue
import shlex
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from typing import NamedTuple

APP_NAME = "DCS Focus"
APP_VERSION = "1.3.0"
if getattr(sys, "frozen", False):
    # PyInstaller one-file build: __file__ lives in a temp extraction folder.
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_NAME = "settings.json"
LOG_NAME = "dcs_focus.log"

DEFAULT_SETTINGS = {
    "device_guid": "",
    "device_name": "",
    "button": 1,
    "process_match": "DCS.exe",
    "title_match": "",
    "skip_when_focused": True,
    "focus_on_button": True,
    "focus_on_any_button": False,
    "focus_on_axis": False,
    "start_programs": [],
    "program_delay_ms": 2000,
    "skip_running_programs": True,
    "window_x": None,
    "window_y": None,
    "poll_ms": 15,
    "autostart_monitor": True,
}

log = logging.getLogger("dcs_focus")


# ---------------------------------------------------------------------------
# Win32 plumbing
# ---------------------------------------------------------------------------

if os.name != "nt":
    raise SystemExit("DCS Focus only runs on Windows.")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32")
dinput = ctypes.WinDLL("dinput8")
dwmapi = ctypes.WinDLL("dwmapi")

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
GA_ROOT = 2
SW_SHOW = 5
SW_RESTORE = 9
VK_MENU = 0x12
KEYEVENTF_KEYUP = 0x0002
DWMWA_CLOAKED = 14

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.SetActiveWindow.argtypes = [wintypes.HWND]
user32.SetFocus.argtypes = [wintypes.HWND]
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL

if hasattr(user32, "SwitchToThisWindow"):
    user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.SwitchToThisWindow.restype = None

kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

dwmapi.DwmGetWindowAttribute.argtypes = [
    wintypes.HWND,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


# ---------------------------------------------------------------------------
# DirectInput (the same API DCS uses to read your controllers)
# ---------------------------------------------------------------------------

DIDFT_BUTTON = 0x0000000C
DIDFT_AXIS = 0x00000003
DIDFT_ANYINSTANCE = 0x00FFFF00
DIDFT_OPTIONAL = 0x80000000
DIDF_ABSAXIS = 0x00000001
DISCL_NONEXCLUSIVE = 0x00000002
DISCL_BACKGROUND = 0x00000008
DI8DEVCLASS_GAMECTRL = 4
DIEDFL_ATTACHEDONLY = 0x00000001
BUTTON_SLOTS = 128
BUTTON_MASK = (1 << BUTTON_SLOTS) - 1
AXIS_SLOTS = 8
AXIS_OFFSET = BUTTON_SLOTS
DATA_SIZE = AXIS_OFFSET + AXIS_SLOTS * 4
SETTLE_SECONDS = 1.5
DIPROP_RANGE = 4
DIPH_BYOFFSET = 1
AXIS_TRIGGER_FRACTION = 0.08
AXIS_COOLDOWN_SECONDS = 1.2

# IDirectInput8W vtable offsets
DI8_CREATEDEVICE = 3
DI8_ENUMDEVICES = 4
DI8_RELEASE = 2
# IDirectInputDevice8W vtable offsets
DEV_GETCAPABILITIES = 3
DEV_GETPROPERTY = 5
DEV_ACQUIRE = 7
DEV_GETDEVICESTATE = 9
DEV_SETDATAFORMAT = 11
DEV_SETCOOPERATIVELEVEL = 13
DEV_POLL = 25
DEV_RELEASE = 2


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __str__(self) -> str:
        tail = "".join(f"{byte:02X}" for byte in self.Data4)
        return f"{{{self.Data1:08X}-{self.Data2:04X}-{self.Data3:04X}-{tail[:4]}-{tail[4:]}}}"


def _guid_from_text(text: str) -> GUID:
    body = text.strip("{}")
    part1, part2, part3, part4, part5 = body.split("-")
    return GUID(
        int(part1, 16),
        int(part2, 16),
        int(part3, 16),
        (ctypes.c_ubyte * 8)(*bytes.fromhex(part4 + part5)),
    )


IID_DIRECTINPUT8W = GUID(
    0xBF798031, 0x483A, 0x4DA2, (ctypes.c_ubyte * 8)(0xAA, 0x99, 0x5D, 0x64, 0xED, 0x36, 0x97, 0x00)
)
GUID_BUTTON = GUID(
    0xA36D02F0, 0xC9F3, 0x11CF, (ctypes.c_ubyte * 8)(0xBF, 0xC7, 0x44, 0x45, 0x53, 0x54, 0x00, 0x00)
)
GUID_SLIDER = GUID(
    0xA36D02E6, 0xC9F3, 0x11CF, (ctypes.c_ubyte * 8)(0xBF, 0xC7, 0x44, 0x45, 0x53, 0x54, 0x00, 0x00)
)
# X, Y, Z, Rx, Ry, Rz (GUIDs A36D02E0..A36D02E5), then two sliders.
GUID_AXES = [
    GUID(0xA36D02E0 + index, 0xC9F3, 0x11CF,
         (ctypes.c_ubyte * 8)(0xBF, 0xC7, 0x44, 0x45, 0x53, 0x54, 0x00, 0x00))
    for index in range(6)
] + [GUID_SLIDER, GUID_SLIDER]


class DIDEVICEINSTANCEW(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("guidInstance", GUID),
        ("guidProduct", GUID),
        ("dwDevType", wintypes.DWORD),
        ("tszInstanceName", wintypes.WCHAR * 260),
        ("tszProductName", wintypes.WCHAR * 260),
        ("guidFFDriver", GUID),
        ("wUsagePage", wintypes.WORD),
        ("wUsage", wintypes.WORD),
    ]


class DIDEVCAPS(ctypes.Structure):
    _fields_ = [
        (name, wintypes.DWORD)
        for name in (
            "dwSize",
            "dwFlags",
            "dwDevType",
            "dwAxes",
            "dwButtons",
            "dwPOVs",
            "dwFFSamplePeriod",
            "dwFFMinTimeResolution",
            "dwFirmwareRevision",
            "dwHardwareRevision",
            "dwFFDriverVersion",
        )
    ]


class DIOBJECTDATAFORMAT(ctypes.Structure):
    _fields_ = [
        ("pguid", ctypes.POINTER(GUID)),
        ("dwOfs", wintypes.DWORD),
        ("dwType", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
    ]


class DIDATAFORMAT(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("dwObjSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("dwDataSize", wintypes.DWORD),
        ("dwNumObjs", wintypes.DWORD),
        ("rgodf", ctypes.POINTER(DIOBJECTDATAFORMAT)),
    ]


class DIPROPHEADER(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("dwHeaderSize", wintypes.DWORD),
        ("dwObj", wintypes.DWORD),
        ("dwHow", wintypes.DWORD),
    ]


class DIPROPRANGE(ctypes.Structure):
    _fields_ = [("diph", DIPROPHEADER), ("lMin", wintypes.LONG), ("lMax", wintypes.LONG)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


dinput.DirectInput8Create.argtypes = [
    wintypes.HINSTANCE,
    wintypes.DWORD,
    ctypes.POINTER(GUID),
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.c_void_p,
]
dinput.DirectInput8Create.restype = ctypes.c_long

DIENUMCALLBACK = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.POINTER(DIDEVICEINSTANCEW), ctypes.c_void_p)
WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)

_com_lock = threading.Lock()
_com_initialised: dict[int, bool] = {}

_hidden_class_atom = 0
_hidden_wndproc = None
_hidden_lock = threading.Lock()
HIDDEN_CLASS_NAME = "DCSFocusHiddenWindow"


def _ensure_com() -> None:
    """CoInitializeEx once per thread (DirectInput is COM based)."""
    thread = threading.get_ident()
    with _com_lock:
        if _com_initialised.get(thread):
            return
    try:
        ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    except OSError:
        pass
    with _com_lock:
        _com_initialised[thread] = True


def _com(pointer: ctypes.c_void_p, index: int, restype, *argtypes):
    """Return a bound callable for a COM vtable slot."""
    vtable = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return lambda *args: prototype(vtable[index])(pointer, *args)


def _make_data_format() -> tuple[DIDATAFORMAT, ctypes.Array]:
    """A data format with 128 optional button slots plus 8 optional axes.

    Full 128 button slots matter: the Warthog stick rejects shorter formats
    because of the extra HID collections in its descriptor.
    """
    object_count = BUTTON_SLOTS + AXIS_SLOTS
    objects = (DIOBJECTDATAFORMAT * object_count)()
    for index in range(BUTTON_SLOTS):
        objects[index].pguid = ctypes.pointer(GUID_BUTTON)
        objects[index].dwOfs = index
        objects[index].dwType = DIDFT_BUTTON | DIDFT_ANYINSTANCE | DIDFT_OPTIONAL
        objects[index].dwFlags = 0
    for index in range(AXIS_SLOTS):
        slot = BUTTON_SLOTS + index
        objects[slot].pguid = ctypes.pointer(GUID_AXES[index])
        objects[slot].dwOfs = AXIS_OFFSET + index * 4
        objects[slot].dwType = DIDFT_AXIS | DIDFT_ANYINSTANCE | DIDFT_OPTIONAL
        objects[slot].dwFlags = 0
    data_format = DIDATAFORMAT()
    data_format.dwSize = ctypes.sizeof(DIDATAFORMAT)
    data_format.dwObjSize = ctypes.sizeof(DIOBJECTDATAFORMAT)
    data_format.dwFlags = DIDF_ABSAXIS
    data_format.dwDataSize = DATA_SIZE
    data_format.dwNumObjs = object_count
    data_format.rgodf = objects
    return data_format, objects


def _create_hidden_window() -> int:
    """A hidden top-level window, required by SetCooperativeLevel."""
    global _hidden_class_atom, _hidden_wndproc
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.RegisterClassW.argtypes = [ctypes.c_void_p]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND

    with _hidden_lock:
        if not _hidden_class_atom:
            _hidden_wndproc = WNDPROC(
                lambda hwnd, message, wparam, lparam: user32.DefWindowProcW(hwnd, message, wparam, lparam)
            )
            window_class = WNDCLASSW()
            window_class.lpfnWndProc = ctypes.cast(_hidden_wndproc, ctypes.c_void_p)
            window_class.hInstance = kernel32.GetModuleHandleW(None)
            window_class.lpszClassName = HIDDEN_CLASS_NAME
            atom = user32.RegisterClassW(ctypes.byref(window_class))
            if not atom and ctypes.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise OSError(ctypes.get_last_error(), "RegisterClassW failed")
            _hidden_class_atom = atom or 1

    hwnd = user32.CreateWindowExW(
        0,
        HIDDEN_CLASS_NAME,
        "DCS Focus input",
        0,
        0,
        0,
        0,
        0,
        None,
        None,
        kernel32.GetModuleHandleW(None),
        None,
    )
    if not hwnd:
        raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")
    return hwnd


class Controller(NamedTuple):
    guid: str
    name: str
    buttons: int
    axes: int
    povs: int


class Reading(NamedTuple):
    buttons: int
    axes: tuple[int, ...]


class ControllerSet:
    """Owns the DirectInput interface, a hidden window and open devices."""

    def __init__(self) -> None:
        self._di: ctypes.c_void_p | None = None
        self._hwnd: int | None = None
        self._format: DIDATAFORMAT | None = None
        self._format_objects = None
        self._devices: dict[str, ctypes.c_void_p] = {}
        self._info: dict[str, Controller] = {}
        self._axis_steps: dict[str, tuple[int | None, ...]] = {}
        self._last_acquire: dict[str, float] = {}

    # -- lifecycle --------------------------------------------------------
    def open(self) -> bool:
        if self._di is not None and self._hwnd:
            return True
        try:
            _ensure_com()
            interface = ctypes.c_void_p()
            hr = dinput.DirectInput8Create(
                kernel32.GetModuleHandleW(None),
                0x0800,
                ctypes.byref(IID_DIRECTINPUT8W),
                ctypes.byref(interface),
                None,
            )
            if hr < 0:
                log.error("DirectInput8Create failed: 0x%08X", hr & 0xFFFFFFFF)
                return False
            self._format, self._format_objects = _make_data_format()
            self._hwnd = _create_hidden_window()
            self._di = interface
            return True
        except Exception:
            log.exception("could not initialise DirectInput")
            self._di = None
            return False

    def close(self) -> None:
        for guid in list(self._devices):
            self.release(guid)
        if self._di is not None:
            _com(self._di, DI8_RELEASE, wintypes.ULONG)()
            self._di = None
        if self._hwnd:
            user32.DestroyWindow(self._hwnd)
            self._hwnd = None

    # -- enumeration ------------------------------------------------------
    def enumerate(self) -> list[Controller]:
        if self._di is None:
            return []
        found: list[Controller] = []

        @DIENUMCALLBACK
        def callback(info_pointer, _context):
            try:
                info = info_pointer.contents
                caps = DIDEVCAPS()
                caps.dwSize = ctypes.sizeof(caps)
                self._read_caps(info.guidInstance, caps)
                found.append(
                    Controller(
                        guid=str(info.guidInstance),
                        name=(info.tszProductName or info.tszInstanceName or "Controller").strip(),
                        buttons=int(caps.dwButtons),
                        axes=int(caps.dwAxes),
                        povs=int(caps.dwPOVs),
                    )
                )
            except Exception:
                log.debug("skipped a controller during enumeration", exc_info=True)
            return True

        hr = _com(self._di, DI8_ENUMDEVICES, ctypes.c_long, wintypes.DWORD, DIENUMCALLBACK,
                  ctypes.c_void_p, wintypes.DWORD)(
            DI8DEVCLASS_GAMECTRL, callback, None, DIEDFL_ATTACHEDONLY
        )
        if hr < 0:
            log.error("EnumDevices failed: 0x%08X", hr & 0xFFFFFFFF)
        return found

    def _read_caps(self, guid: GUID, caps: DIDEVCAPS) -> None:
        device = ctypes.c_void_p()
        hr = _com(self._di, DI8_CREATEDEVICE, ctypes.c_long, ctypes.POINTER(GUID),
                  ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)(
            ctypes.byref(guid), ctypes.byref(device), None
        )
        if hr < 0:
            return
        try:
            _com(device, DEV_GETCAPABILITIES, ctypes.c_long, ctypes.POINTER(DIDEVCAPS))(ctypes.byref(caps))
        finally:
            _com(device, DEV_RELEASE, wintypes.ULONG)()

    # -- devices ----------------------------------------------------------
    def _open_device(self, guid_text: str) -> ctypes.c_void_p | None:
        if self._di is None or not self._hwnd:
            return None
        device = ctypes.c_void_p()
        guid = _guid_from_text(guid_text)
        hr = _com(self._di, DI8_CREATEDEVICE, ctypes.c_long, ctypes.POINTER(GUID),
                  ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)(
            ctypes.byref(guid), ctypes.byref(device), None
        )
        if hr < 0:
            log.debug("CreateDevice failed for %s: 0x%08X", guid_text, hr & 0xFFFFFFFF)
            return None
        hr = _com(device, DEV_SETDATAFORMAT, ctypes.c_long, ctypes.c_void_p)(ctypes.byref(self._format))
        if hr < 0:
            log.warning("SetDataFormat failed for %s: 0x%08X", guid_text, hr & 0xFFFFFFFF)
            _com(device, DEV_RELEASE, wintypes.ULONG)()
            return None
        hr = _com(device, DEV_SETCOOPERATIVELEVEL, ctypes.c_long, wintypes.HWND, wintypes.DWORD)(
            self._hwnd, DISCL_BACKGROUND | DISCL_NONEXCLUSIVE
        )
        if hr < 0:
            log.warning("SetCooperativeLevel failed for %s: 0x%08X", guid_text, hr & 0xFFFFFFFF)
            _com(device, DEV_RELEASE, wintypes.ULONG)()
            return None
        _com(device, DEV_ACQUIRE, ctypes.c_long)()
        self._axis_steps[guid_text] = self._query_axis_steps(device)
        return device

    def _query_axis_steps(self, device: ctypes.c_void_p) -> tuple[int | None, ...]:
        """Movement that counts as "input" per axis: 8% of that axis' range."""
        steps: list[int | None] = []
        for index in range(AXIS_SLOTS):
            prop = DIPROPRANGE()
            prop.diph.dwSize = ctypes.sizeof(DIPROPRANGE)
            prop.diph.dwHeaderSize = ctypes.sizeof(DIPROPHEADER)
            prop.diph.dwObj = AXIS_OFFSET + index * 4
            prop.diph.dwHow = DIPH_BYOFFSET
            hr = _com(device, DEV_GETPROPERTY, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(
                ctypes.c_void_p(DIPROP_RANGE), ctypes.byref(prop)
            )
            if hr == 0 and prop.lMax > prop.lMin:
                steps.append(max(1, int((prop.lMax - prop.lMin) * AXIS_TRIGGER_FRACTION)))
            else:
                steps.append(None)
        return tuple(steps)

    def attach(self, guid: str) -> bool:
        if not self.open():
            return False
        if guid in self._devices:
            return True
        info = next((item for item in self.enumerate() if item.guid == guid), None)
        if info is None:
            return False
        device = self._open_device(guid)
        if device is None:
            return False
        self._devices[guid] = device
        self._info[guid] = info
        return True

    def attach_all(self) -> None:
        if not self.open():
            return
        for info in self.enumerate():
            if info.guid not in self._devices:
                device = self._open_device(info.guid)
                if device is not None:
                    self._devices[info.guid] = device
                    self._info[info.guid] = info

    def release(self, guid: str) -> None:
        device = self._devices.pop(guid, None)
        self._info.pop(guid, None)
        self._last_acquire.pop(guid, None)
        self._axis_steps.pop(guid, None)
        if device is not None:
            _com(device, DEV_RELEASE, wintypes.ULONG)()

    def name(self, guid: str) -> str:
        info = self._info.get(guid)
        return info.name if info else "controller"

    def attached(self, guid: str) -> bool:
        return guid in self._devices

    def axis_steps(self, guid: str) -> tuple[int | None, ...]:
        return self._axis_steps.get(guid, (None,) * AXIS_SLOTS)

    # -- reading ----------------------------------------------------------
    def poll(self, guid: str) -> Reading | None:
        device = self._devices.get(guid)
        if device is None:
            return None
        _com(device, DEV_POLL, ctypes.c_long)()
        buffer = (ctypes.c_ubyte * DATA_SIZE)()
        hr = _com(device, DEV_GETDEVICESTATE, ctypes.c_long, wintypes.DWORD, ctypes.c_void_p)(
            DATA_SIZE, ctypes.byref(buffer)
        )
        if hr < 0:
            log.debug("GetDeviceState failed for %s: 0x%08X", guid, hr & 0xFFFFFFFF)
            now = time.monotonic()
            if now - self._last_acquire.get(guid, 0.0) > 0.5:
                self._last_acquire[guid] = now
                _com(device, DEV_ACQUIRE, ctypes.c_long)()
            return None
        mask = 0
        for index in range(BUTTON_SLOTS):
            if buffer[index]:
                mask |= 1 << index
        axes = struct.unpack_from("<8l", bytes(buffer), AXIS_OFFSET)
        return Reading(mask, axes)

    def poll_all(self) -> dict[str, Reading | None]:
        return {guid: self.poll(guid) for guid in list(self._devices)}


def list_controllers() -> list[Controller]:
    controllers = ControllerSet()
    if not controllers.open():
        return []
    try:
        return controllers.enumerate()
    finally:
        controllers.close()


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


class WindowInfo(NamedTuple):
    hwnd: int
    title: str
    exe: str
    area: int
    minimized: bool

    def label(self) -> str:
        return f"{self.title}   [{self.exe}]"


def _is_cloaked(hwnd: int) -> bool:
    value = wintypes.DWORD(0)
    try:
        if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)) == 0:
            return bool(value.value)
    except OSError:
        pass
    return False


def _process_name(pid: int) -> str:
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buffer))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return os.path.basename(buffer.value)
    finally:
        kernel32.CloseHandle(handle)
    return ""


def list_windows(include_cloaked: bool = False) -> list[WindowInfo]:
    """Top-level, visible, titled windows (own process and python shells excluded)."""
    own_pid = os.getpid()
    found: list[WindowInfo] = []

    @WNDENUMPROC
    def _callback(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
                return True
            if user32.GetAncestor(hwnd, GA_ROOT) != hwnd:
                return True
            if not include_cloaked and _is_cloaked(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == own_pid:
                return True
            exe = _process_name(pid.value)
            if exe.lower() in ("python.exe", "pythonw.exe"):
                return True
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            width = max(0, rect.right - rect.left)
            height = max(0, rect.bottom - rect.top)
            found.append(
                WindowInfo(
                    hwnd=hwnd,
                    title=buffer.value,
                    exe=exe,
                    area=width * height if width > 120 and height > 60 else 0,
                    minimized=bool(user32.IsIconic(hwnd)),
                )
            )
        except Exception:  # never let a weird window break enumeration
            log.debug("window enumeration skipped an entry", exc_info=True)
        return True

    user32.EnumWindows(_callback, 0)
    return found


def find_window(process_match: str = "", title_match: str = "") -> WindowInfo | None:
    """Best window matching the process/title filters, preferring a real, restored window."""
    proc = (process_match or "").strip().lower()
    title = (title_match or "").strip().lower()
    candidates = [
        win
        for win in list_windows(include_cloaked=True)
        if (not proc or proc in win.exe.lower()) and (not title or title in win.title.lower())
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda win: (not win.minimized, win.area), reverse=True)
    return candidates[0]


def _focus_attached(hwnd: int) -> bool:
    """Classic AttachThreadInput trick for when plain SetForegroundWindow is refused."""
    current = kernel32.GetCurrentThreadId()
    foreground = user32.GetForegroundWindow()
    foreground_tid = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
    target_tid = user32.GetWindowThreadProcessId(hwnd, None)
    attached: list[int] = []
    try:
        for tid in (foreground_tid, target_tid):
            if tid and tid != current and user32.AttachThreadInput(current, tid, True):
                attached.append(tid)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetActiveWindow(hwnd)
        user32.SetFocus(hwnd)
    finally:
        for tid in attached:
            user32.AttachThreadInput(current, tid, False)
    return user32.GetForegroundWindow() == hwnd


def _focus_alt_tap(hwnd: int) -> bool:
    """A lone ALT press makes Windows treat us as the input owner."""
    user32.keybd_event(VK_MENU, 0, 0, 0)
    try:
        user32.SetForegroundWindow(hwnd)
    finally:
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    return user32.GetForegroundWindow() == hwnd


def focus_window(hwnd: int) -> bool:
    """Bring a window to the foreground, trying progressively stronger tricks."""
    root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
    if not user32.IsWindow(root):
        return False
    if user32.GetForegroundWindow() == root:
        return True
    if user32.IsIconic(root):
        user32.ShowWindow(root, SW_RESTORE)
    else:
        user32.ShowWindow(root, SW_SHOW)

    if user32.SetForegroundWindow(root) and user32.GetForegroundWindow() == root:
        return True
    for attempt in (_focus_attached, _focus_alt_tap):
        try:
            if attempt(root):
                log.info("focused hwnd=%s via %s", root, attempt.__name__)
                return True
        except OSError:
            log.debug("%s failed", attempt.__name__, exc_info=True)
    switch = getattr(user32, "SwitchToThisWindow", None)
    if switch is not None:
        switch(root, True)
    # Windows can complete the switch a few milliseconds later; don't report a
    # failure while it is still happening.
    deadline = time.monotonic() + 0.15
    while time.monotonic() < deadline:
        if user32.GetForegroundWindow() == root:
            return True
        time.sleep(0.01)
    return False


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
)
user32.EnumDisplayMonitors.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    MONITORENUMPROC,
    wintypes.LPARAM,
]
user32.EnumDisplayMonitors.restype = wintypes.BOOL
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL


def monitor_work_areas() -> list[tuple[int, int, int, int]]:
    """(left, top, right, bottom) of each monitor's work area, in screen pixels."""
    areas: list[tuple[int, int, int, int]] = []

    @MONITORENUMPROC
    def callback(hmonitor, _hdc, _rect, _data):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            work = info.rcWork
            areas.append((work.left, work.top, work.right, work.bottom))
        return True

    user32.EnumDisplayMonitors(None, None, callback, 0)
    return areas


def is_position_on_screen(x: int, y: int) -> bool:
    """True when the window's title-bar area lands inside a monitor's work area."""
    return any(
        left <= x + 60 < right and top <= y + 15 < bottom
        for left, top, right, bottom in monitor_work_areas()
    )


# ---------------------------------------------------------------------------
# Companion programs (started when DCS Focus opens)
# ---------------------------------------------------------------------------

TH32CS_SNAPPROCESS = 0x00000002


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wintypes.BOOL
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL

WM_CLOSE = 0x0010
PROCESS_TERMINATE = 0x0001
SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
SW_SHOWNORMAL = 1


class ProcessInfo(NamedTuple):
    name: str
    pid: int
    parent: int


def list_processes() -> list[ProcessInfo]:
    """Every running process with its executable name and parent id."""
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return []
    found: list[ProcessInfo] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            found.append(
                ProcessInfo(
                    (entry.szExeFile or "").lower(),
                    int(entry.th32ProcessID),
                    int(entry.th32ParentProcessID),
                )
            )
            more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return found


def running_process_names() -> set[str]:
    """Lower-case executable names of all running processes."""
    return {entry.name for entry in list_processes()}


def process_tree(pids: set[int]) -> set[int]:
    """The given pids plus every descendant process."""
    children: dict[int, list[int]] = {}
    for entry in list_processes():
        children.setdefault(entry.parent, []).append(entry.pid)
    tree = {pid for pid in pids if pid and pid != os.getpid()}
    stack = list(tree)
    while stack:
        parent = stack.pop()
        for child in children.get(parent, ()):
            if child not in tree:
                tree.add(child)
                stack.append(child)
    return tree


def ask_windows_to_close(pids: set[int]) -> int:
    """Post WM_CLOSE to the visible top-level windows of those processes."""
    posted = 0

    @WNDENUMPROC
    def callback(hwnd, _lparam):
        nonlocal posted
        try:
            owner = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value in pids and user32.IsWindowVisible(hwnd):
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                posted += 1
        except Exception:
            pass
        return True

    user32.EnumWindows(callback, 0)
    return posted


def terminate_process(pid: int) -> bool:
    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)


def _close_pids(pids: set[int], grace_seconds: float) -> None:
    """Ask the processes (and their children) to close, then terminate them."""
    targets = process_tree(pids)
    if not targets:
        return
    ask_windows_to_close(targets)

    deadline = time.monotonic() + max(0.0, grace_seconds)
    while time.monotonic() < deadline:
        alive = {entry.pid for entry in list_processes()} & targets
        if not alive:
            return
        time.sleep(0.1)

    # children may have appeared while the parents were shutting down
    for entry in list_processes():
        if entry.pid in process_tree(targets):
            if terminate_process(entry.pid):
                log.info("terminated %s (pid %s)", entry.name, entry.pid)


def close_listed_programs(entries: list, grace_seconds: float = 2.0) -> list[str]:
    """Close (then forcibly terminate) the running programs from the list.

    Returns the labels of the programs that were asked to close.
    """
    labels: dict[str, str] = {}
    for entry in entries:
        path = str(entry.get("path", ""))
        if not path:
            continue
        label = entry.get("name") or os.path.basename(path)
        for executable in entry_executables(entry):
            labels.setdefault(executable, label)
    if not labels:
        return []

    own_pid = os.getpid()
    targets = [
        entry for entry in list_processes() if entry.name in labels and entry.pid != own_pid
    ]
    if not targets:
        return []

    for entry in targets:
        log.info("closing %s (pid %s)", labels[entry.name], entry.pid)
    _close_pids({entry.pid for entry in targets}, grace_seconds)
    return sorted({labels[entry.name] for entry in targets})


LAUNCHED_NAME = "launched.json"


class LaunchedPrograms:
    """Programs this app started, remembered so they can be closed later."""

    def __init__(self, path: str | None = None):
        self._path = path or os.path.join(APP_DIR, LAUNCHED_NAME)
        self._lock = threading.Lock()
        self._items = self._load()
        self.prune()

    def _load(self) -> list[dict]:
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, list):
                return [dict(item) for item in data if isinstance(item, dict) and item.get("pid")]
        except (OSError, ValueError):
            pass
        return []

    def save(self) -> None:
        with self._lock:
            payload = [dict(item) for item in self._items]
        try:
            temp = self._path + ".tmp"
            with open(temp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
            os.replace(temp, self._path)
        except OSError:
            log.debug("could not write %s", self._path, exc_info=True)

    def add(self, label: str, pid: int, executable: str) -> None:
        with self._lock:
            self._items.append({"label": label, "pid": int(pid), "exe": executable.lower()})
        self.save()

    def current(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._items]

    def alive(self) -> list[dict]:
        running = {entry.pid: entry.name for entry in list_processes()}
        return [
            item
            for item in self.current()
            if running.get(int(item.get("pid", 0))) == str(item.get("exe", "")).lower()
        ]

    def clear(self) -> None:
        with self._lock:
            self._items = []
        self.save()

    def prune(self) -> None:
        running = {entry.pid: entry.name for entry in list_processes()}
        with self._lock:
            self._items = [
                item
                for item in self._items
                if running.get(int(item.get("pid", 0))) == str(item.get("exe", "")).lower()
            ]
        self.save()


def close_managed_programs(launched: "LaunchedPrograms", grace_seconds: float = 1.5) -> list[str]:
    """Close the programs this app launched, including their child processes."""
    items = launched.alive()
    if not items:
        launched.prune()
        return []
    pids = {int(item["pid"]) for item in items}
    _close_pids(pids, grace_seconds)
    launched.prune()
    return sorted({str(item.get("label") or item.get("exe") or "program") for item in items})


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


shell32 = ctypes.WinDLL("shell32", use_last_error=True)
shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
shell32.ShellExecuteExW.restype = wintypes.BOOL
kernel32.GetProcessId.argtypes = [wintypes.HANDLE]
kernel32.GetProcessId.restype = wintypes.DWORD

msi = ctypes.WinDLL("msi")
msi.MsiGetShortcutTargetW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPWSTR,
    wintypes.LPWSTR,
    wintypes.LPWSTR,
]
msi.MsiGetShortcutTargetW.restype = wintypes.UINT
msi.MsiGetComponentPathW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
msi.MsiGetComponentPathW.restype = ctypes.c_int

CLSID_SHELLLINK = _guid_from_text("{00021401-0000-0000-C000-000000000046}")
IID_ISHELLLINKW = _guid_from_text("{000214F9-0000-0000-C000-000000000046}")
IID_IPERSISTFILE = _guid_from_text("{0000010B-0000-0000-C000-000000000046}")

ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID),
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(GUID),
    ctypes.POINTER(ctypes.c_void_p),
]
ole32.CoCreateInstance.restype = ctypes.c_long


def _shell_link_target(path: str) -> str | None:
    """Target recorded inside a .lnk (an installer stub for advertised shortcuts)."""
    _ensure_com()
    link = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(
        ctypes.byref(CLSID_SHELLLINK), None, 1, ctypes.byref(IID_ISHELLLINKW), ctypes.byref(link)
    )
    if hr < 0 or not link:
        return None
    persist = ctypes.c_void_p()
    try:
        hr = _com(link, 0, ctypes.c_long, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))(
            ctypes.byref(IID_IPERSISTFILE), ctypes.byref(persist)
        )
        if hr < 0 or not persist:
            return None
        try:
            hr = _com(persist, 5, ctypes.c_long, wintypes.LPCWSTR, wintypes.DWORD)(path, 0)
            if hr < 0:
                return None
            buffer = ctypes.create_unicode_buffer(260)
            hr = _com(
                link, 3, ctypes.c_long, wintypes.LPWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
            )(buffer, 260, None, 0)
            if hr == 0 and buffer.value:
                return buffer.value
            return None
        finally:
            _com(persist, 2, wintypes.ULONG)()
    finally:
        _com(link, 2, wintypes.ULONG)()


def _msi_shortcut_target(path: str) -> str | None:
    """Real executable behind an MSI "advertised" shortcut, if it is one."""
    product = ctypes.create_unicode_buffer(64)
    feature = ctypes.create_unicode_buffer(64)
    component = ctypes.create_unicode_buffer(64)
    try:
        if msi.MsiGetShortcutTargetW(path, product, feature, component) != 0:
            return None
        if not product.value or not component.value:
            return None
        size = wintypes.DWORD(260)
        buffer = ctypes.create_unicode_buffer(260)
        state = msi.MsiGetComponentPathW(
            product.value, component.value, buffer, ctypes.byref(size)
        )
    except OSError:
        return None
    if state in (3, 4) and buffer.value:  # INSTALLSTATE_LOCAL / INSTALLSTATE_SOURCE
        return buffer.value
    return None


def shortcut_target(path: str) -> str | None:
    """Resolve a .lnk shortcut to the executable it points at."""
    if not path.lower().endswith(".lnk"):
        return None
    return _msi_shortcut_target(path) or _shell_link_target(path)


def entry_executables(entry: dict) -> set[str]:
    """Lower-case executable names an entry can be running as (shortcuts resolved)."""
    path = str(entry.get("path", "")).strip()
    if not path:
        return set()
    names = {os.path.basename(path).lower()}
    target = shortcut_target(path)
    if target:
        names.add(os.path.basename(target).lower())
    return {name for name in names if name}


def split_arguments(text: str) -> list[str]:
    if not (text or "").strip():
        return []
    try:
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = text.split()
    return [part[1:-1] if len(part) >= 2 and part[0] == part[-1] == '"' else part for part in parts]


def _shell_execute(path: str) -> int | None:
    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    info.lpVerb = "open"
    info.lpFile = path
    info.nShow = SW_SHOWNORMAL
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        raise OSError(ctypes.get_last_error(), f"ShellExecuteEx failed for {path}")
    if not info.hProcess:
        return None
    try:
        return int(kernel32.GetProcessId(info.hProcess))
    finally:
        kernel32.CloseHandle(info.hProcess)


def launch_program(entry: dict) -> int | None:
    """Start one program from the list; returns its pid when one is known."""
    path = str(entry.get("path", "")).strip()
    if not path:
        raise ValueError("no path set")
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    arguments = split_arguments(str(entry.get("args", "")))
    suffix = os.path.splitext(path)[1].lower()
    working_dir = os.path.dirname(path) or None
    if suffix in (".lnk", ".url"):
        return _shell_execute(path)  # shortcuts have to go through the shell
    if suffix in (".bat", ".cmd"):
        return subprocess.Popen(["cmd", "/c", path, *arguments], cwd=working_dir, close_fds=True).pid
    return subprocess.Popen([path, *arguments], cwd=working_dir, close_fds=True).pid


class ProgramLauncher(threading.Thread):
    """Starts the configured programs in order, waiting between each one."""

    def __init__(
        self,
        entries: list,
        delay_ms: int,
        skip_running: bool,
        events=None,
        launched: "LaunchedPrograms | None" = None,
    ):
        super().__init__(name="program-launcher", daemon=True)
        self._entries = [dict(entry) for entry in entries if entry.get("path")]
        self._delay = max(0, int(delay_ms)) / 1000.0
        self._skip_running = skip_running
        self._events = events
        self._launched = launched

    def _status(self, message: str) -> None:
        log.info(message)
        if self._events is not None:
            self._events.put(("status", message))

    def run(self) -> None:
        if not self._entries:
            return
        log.info("launching %d program(s), %d ms apart", len(self._entries), int(self._delay * 1000))
        for entry in self._entries:
            time.sleep(self._delay)
            path = str(entry.get("path", ""))
            label = str(entry.get("name") or os.path.basename(path) or "program")
            candidates = entry_executables(entry)
            if self._skip_running and candidates & running_process_names():
                self._status(f"{label} is already running — skipped.")
                continue
            try:
                pid = launch_program(entry)
                if pid and self._launched is not None:
                    self._launched.add(label, pid, self._process_name(pid) or os.path.basename(path))
                self._status(f"Started {label}.")
            except Exception as error:
                log.warning("could not start %s: %s", label, error)
                if self._events is not None:
                    self._events.put(("status", f"Could not start {label}: {error}"))

    @staticmethod
    def _process_name(pid: int, timeout: float = 1.0) -> str | None:
        """The executable name a pid is running as (shortcuts start another exe)."""
        deadline = time.monotonic() + timeout
        while True:
            for entry in list_processes():
                if entry.pid == pid:
                    return entry.name
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _config_candidates() -> list[str]:
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    return [
        os.path.join(APP_DIR, CONFIG_NAME),
        os.path.join(appdata, "DCSFocus", CONFIG_NAME),
    ]


def config_path() -> str:
    for path in _config_candidates():
        if os.path.exists(path):
            return path
    return _config_candidates()[0]


def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    path = config_path()
    if not os.path.exists(path):
        return settings
    try:
        with open(path, "r", encoding="utf-8") as handle:
            stored = json.load(handle)
        if isinstance(stored, dict):
            settings.update({key: stored[key] for key in DEFAULT_SETTINGS if key in stored})
    except (OSError, ValueError):
        log.exception("could not read %s, using defaults", path)
    return settings


def save_settings(settings: dict) -> bool:
    """Write settings next to the script, falling back to %APPDATA%."""
    payload = json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
    for path in _config_candidates():
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            temp = path + ".tmp"
            with open(temp, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(temp, path)
            return True
        except OSError:
            log.debug("could not write %s", path, exc_info=True)
    log.error("could not save settings anywhere")
    return False


def describe_triggers(settings: dict) -> str:
    parts = []
    if settings.get("focus_on_any_button"):
        parts.append("any button")
    elif settings.get("focus_on_button", True):
        parts.append(f"button {settings.get('button', 1)}")
    if settings.get("focus_on_axis"):
        parts.append("any axis movement")
    return " or ".join(parts) if parts else "no trigger"


def validate_settings(settings: dict) -> str | None:
    if not str(settings.get("device_guid", "")).strip():
        return "Choose your controller in the Controller box (or press Learn to pick it automatically)."
    if (
        not settings.get("focus_on_button", True)
        and not settings.get("focus_on_any_button", False)
        and not settings.get("focus_on_axis", False)
    ):
        return "Enable at least one trigger: a joystick button, any button, or axis movement."
    try:
        button = int(settings.get("button", 0))
    except (TypeError, ValueError):
        return "The button number must be a whole number between 1 and 128."
    if not 1 <= button <= 128:
        return "The button number must be between 1 and 128."
    if not str(settings.get("process_match", "")).strip() and not str(
        settings.get("title_match", "")
    ).strip():
        return "Set the target first: pick the DCS window, or type its process name."
    return None


# ---------------------------------------------------------------------------
# Watcher thread
# ---------------------------------------------------------------------------


class Watcher(threading.Thread):
    """Polls the chosen controller and focuses DCS on the button's rising edge."""

    def __init__(self, settings: dict):
        super().__init__(name="dcs-focus-watcher", daemon=True)
        self._lock = threading.Lock()
        self._settings = dict(settings)
        self._mode = "idle"  # idle | monitor | learn
        self._stop_event = threading.Event()
        self._previous: dict[str, Reading] = {}
        self._pending: dict[str, int] = {}
        self._settle_until: dict[str, float] = {}
        self._axis_reference: dict[str, tuple[int, ...]] = {}
        self._axis_ready_at = 0.0
        self._failures: dict[str, int] = {}
        self._next_attach = 0.0
        self._last_status = ""
        self.events: queue.Queue = queue.Queue()

    # -- state ------------------------------------------------------------
    def _state(self) -> tuple[str, dict]:
        with self._lock:
            return self._mode, dict(self._settings)

    @property
    def mode(self) -> str:
        return self._state()[0]

    def set_settings(self, settings: dict) -> None:
        with self._lock:
            self._settings = dict(settings)
            self._previous = {}
            self._pending = {}
            self._axis_reference = {}
            self._failures = {}

    def set_mode(self, mode: str) -> None:
        with self._lock:
            self._mode = mode
            self._previous = {}
            self._pending = {}
            self._axis_reference = {}

    def stop(self) -> None:
        self._stop_event.set()

    # -- loop -------------------------------------------------------------
    def run(self) -> None:
        _ensure_com()
        controllers = ControllerSet()
        try:
            while not self._stop_event.wait(self._interval()):
                try:
                    mode, settings = self._state()
                    self._iterate(controllers, mode, settings)
                except Exception:
                    log.exception("watcher tick failed")
                    self._stop_event.wait(0.5)
        finally:
            controllers.close()

    def _interval(self) -> float:
        _, settings = self._state()
        try:
            milliseconds = int(settings.get("poll_ms", 15))
        except (TypeError, ValueError):
            milliseconds = 15
        return max(5, min(200, milliseconds)) / 1000.0

    def _iterate(self, controllers: ControllerSet, mode: str, settings: dict) -> None:
        if mode == "idle":
            self._previous.clear()
            return
        guid = str(settings.get("device_guid") or "")
        if mode == "monitor" and not guid:
            self._status("Choose your controller, then press Start monitoring.")
            return

        watch_all = mode == "monitor" and bool(
            settings.get("focus_on_axis") or settings.get("focus_on_any_button")
        )
        now = time.monotonic()
        if now >= self._next_attach:
            if mode == "learn" or watch_all:
                controllers.attach_all()
            else:
                controllers.attach(guid)
            self._next_attach = now + 3.0

        readings = (
            controllers.poll_all()
            if mode == "learn" or watch_all
            else {guid: controllers.poll(guid)}
        )
        self._process_masks(controllers, mode, settings, readings)

    def _process_masks(self, controllers: ControllerSet, mode: str, settings: dict, readings: dict) -> None:
        guid = str(settings.get("device_guid") or "")
        edges: dict[str, int] = {}
        now = time.monotonic()
        for device_guid, reading in readings.items():
            if reading is None:
                self._previous.pop(device_guid, None)
                self._pending.pop(device_guid, None)
                self._axis_reference.pop(device_guid, None)
                failures = self._failures.get(device_guid, 0) + 1
                self._failures[device_guid] = failures
                if failures > 40:  # ~0.6 s of silence: drop it, attach again later
                    controllers.release(device_guid)
                    self._failures[device_guid] = 0
                continue
            self._failures[device_guid] = 0
            previous = self._previous.get(device_guid)
            self._previous[device_guid] = reading
            if previous is None:
                # Freshly attached: let the device settle before honouring presses.
                self._settle_until[device_guid] = now + SETTLE_SECONDS
                self._pending[device_guid] = 0
                self._axis_reference[device_guid] = reading.axes
                continue
            fresh = reading.buttons & (~previous.buttons & BUTTON_MASK)
            # A press only counts once it survives a second poll (~15 ms), which
            # filters the phantom edges some drivers emit right after acquisition.
            confirmed = self._pending.get(device_guid, 0) & reading.buttons
            self._pending[device_guid] = fresh
            if now < self._settle_until.get(device_guid, 0.0):
                continue
            if confirmed:
                edges[device_guid] = confirmed

        if mode == "monitor" and not controllers.attached(guid):
            self._status("Controller not detected — waiting for it to appear.")
            return
        if not edges and not any(reading is not None for reading in readings.values()):
            self._status("Controller is disconnected or in use — retrying.")
            return

        if mode == "learn":
            for device_guid, fresh in edges.items():
                number = (fresh & -fresh).bit_length()
                self.events.put(
                    ("learned", {"guid": device_guid, "button": number, "name": controllers.name(device_guid)})
                )
                return
            return

        triggered = False
        if settings.get("focus_on_button", True):
            try:
                button = int(settings.get("button", 1))
            except (TypeError, ValueError):
                button = 1
            if edges.get(guid, 0) & (1 << (button - 1)):
                self._focus(settings, reason="button")
                triggered = True
        if settings.get("focus_on_any_button") and edges and not triggered:
            self._focus(settings, reason="any button")
            triggered = True
        if settings.get("focus_on_axis") and not triggered:
            self._check_axes(controllers, readings, now, settings)

    def _check_axes(self, controllers: ControllerSet, readings: dict, now: float, settings: dict) -> None:
        """Focus DCS when any axis moved beyond its deadzone (rate limited)."""
        moved = False
        for device_guid, reading in readings.items():
            if reading is None:
                continue
            reference = self._axis_reference.get(device_guid)
            if reference is None or len(reference) != len(reading.axes):
                self._axis_reference[device_guid] = reading.axes
                continue
            steps = controllers.axis_steps(device_guid)
            if any(
                step and abs(value - base) >= step
                for value, base, step in zip(reading.axes, reference, steps)
            ):
                moved = True
                self._axis_reference[device_guid] = reading.axes
        if not moved or now < self._axis_ready_at:
            return
        self._axis_ready_at = now + AXIS_COOLDOWN_SECONDS
        self._focus(settings, reason="axis", quiet=True)

    def _status(self, message: str, repeatable: bool = False) -> None:
        log.debug("status: %s", message)
        if repeatable or message != self._last_status:
            self._last_status = message
            self.events.put(("status", message))

    def _focus(self, settings: dict, reason: str = "button", quiet: bool = False) -> None:
        target = find_window(settings.get("process_match", ""), settings.get("title_match", ""))
        if target is None:
            if not quiet:
                self._status("DCS window not found — is DCS running?", repeatable=True)
            return
        foreground = user32.GetForegroundWindow()
        if settings.get("skip_when_focused", True) and foreground == target.hwnd:
            log.debug("%s ignored: DCS already in the foreground", reason)
            if not quiet:
                self._status("DCS is already in the foreground.", repeatable=True)
            return
        foreground_title = ""
        if foreground:
            buffer = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(foreground, buffer, 256)
            foreground_title = buffer.value
        log.info(
            "%s: target hwnd=%s %r, foreground hwnd=%s %r",
            {"axis": "axis movement", "any button": "any button press"}.get(reason, "button press"),
            target.hwnd,
            target.title,
            foreground,
            foreground_title,
        )
        started = time.perf_counter()
        focused = focus_window(target.hwnd)
        elapsed = (time.perf_counter() - started) * 1000.0
        if focused:
            message = f"Focused {target.title} ({target.exe}) in {elapsed:.0f} ms."
            log.info(message)
        else:
            message = (
                "Windows refused to bring DCS forward. If DCS runs as administrator, "
                "run DCS Focus as administrator too."
            )
            log.warning(message)
        self.events.put(("focus", message))


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------


def enable_dpi_awareness() -> None:
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(1)
    except (OSError, AttributeError):
        pass


class FocusApp:
    def __init__(self, settings: dict, watcher: Watcher, launched: "LaunchedPrograms | None" = None):
        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.filedialog = filedialog
        self.simpledialog = simpledialog
        self.watcher = watcher
        self.launched = launched
        self.settings = dict(settings)
        self._controllers: dict[str, Controller] = {}
        self._windows: dict[str, WindowInfo] = {}
        self._resume_after_learn = False
        self.programs = [
            dict(entry) for entry in settings.get("start_programs", []) if entry.get("path")
        ]

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.resizable(False, False)
        self.device_var = tk.StringVar()
        self.button_var = tk.StringVar(value=str(settings.get("button", 1)))
        self.process_var = tk.StringVar(value=settings.get("process_match", ""))
        self.title_var = tk.StringVar(value=settings.get("title_match", ""))
        self.skip_var = tk.BooleanVar(value=bool(settings.get("skip_when_focused", True)))
        self.button_focus_var = tk.BooleanVar(value=bool(settings.get("focus_on_button", True)))
        self.any_button_var = tk.BooleanVar(value=bool(settings.get("focus_on_any_button", False)))
        self.axis_var = tk.BooleanVar(value=bool(settings.get("focus_on_axis", False)))
        self.autostart_var = tk.BooleanVar(value=bool(settings.get("autostart_monitor", True)))
        self.delay_var = tk.StringVar(value=str(settings.get("program_delay_ms", 2000)))
        self.skip_running_var = tk.BooleanVar(
            value=bool(settings.get("skip_running_programs", True))
        )
        self.status_var = tk.StringVar(value="Idle.")

        self._build()
        self._restore_window_position()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<Escape>", lambda _event: self.cancel_learn())
        self.refresh_devices(preselect=settings.get("device_guid", ""))
        self.refresh_windows()
        self._refresh_program_list()
        self._set_status("Idle. Press Start monitoring to begin.")
        self.root.after(120, self._pump)
        self._maybe_autostart()

    # -- layout -----------------------------------------------------------
    def _build(self) -> None:
        tk, ttk = self.tk, self.ttk

        header = ttk.Frame(self.root, padding=(14, 12, 14, 2))
        ttk.Label(header, text=APP_NAME, font=("Segoe UI", 15, "bold")).pack(anchor="w")
        ttk.Label(
            header,
            text="Press a joystick button to bring DCS World back to the foreground.",
            foreground="#555555",
        ).pack(anchor="w")
        header.pack(fill="x")

        controller = ttk.LabelFrame(self.root, text="Controller", padding=10)
        controller.pack(fill="x", padx=14, pady=(10, 0))

        device_row = ttk.Frame(controller)
        device_row.pack(fill="x")
        ttk.Label(device_row, text="Device:", width=10).pack(side="left")
        self.device_box = ttk.Combobox(device_row, state="readonly", width=44, textvariable=self.device_var)
        self.device_box.pack(side="left", fill="x", expand=True)
        self.device_box.bind("<<ComboboxSelected>>", self._on_device_change)
        ttk.Button(device_row, text="Refresh", command=self.refresh_devices).pack(side="left", padx=(8, 0))

        button_row = ttk.Frame(controller)
        button_row.pack(fill="x", pady=(8, 0))
        ttk.Label(button_row, text="Button:", width=10).pack(side="left")
        self.button_box = ttk.Spinbox(
            button_row, from_=1, to=128, width=6, textvariable=self.button_var
        )
        self.button_box.pack(side="left")
        self.learn_button = ttk.Button(button_row, text="Learn…", command=self.start_learn)
        self.learn_button.pack(side="left", padx=(10, 0))
        ttk.Label(
            button_row,
            text="Press Learn, then press the button — it also picks the device.",
            foreground="#666666",
        ).pack(side="left", padx=(10, 0))

        target = ttk.LabelFrame(self.root, text="Target window", padding=10)
        target.pack(fill="x", padx=14, pady=(10, 0))

        window_row = ttk.Frame(target)
        window_row.pack(fill="x")
        ttk.Label(window_row, text="Window:", width=10).pack(side="left")
        self.window_box = ttk.Combobox(window_row, state="readonly", width=44)
        self.window_box.pack(side="left", fill="x", expand=True)
        self.window_box.bind("<<ComboboxSelected>>", self._on_window_pick)
        ttk.Button(window_row, text="Refresh", command=self.refresh_windows).pack(side="left", padx=(8, 0))

        match_row = ttk.Frame(target)
        match_row.pack(fill="x", pady=(8, 0))
        ttk.Label(match_row, text="Process:", width=10).pack(side="left")
        ttk.Entry(match_row, textvariable=self.process_var, width=20).pack(side="left")
        ttk.Label(match_row, text="Title contains:").pack(side="left", padx=(14, 4))
        ttk.Entry(match_row, textvariable=self.title_var, width=18).pack(side="left")

        programs = ttk.LabelFrame(self.root, text="Programs to start when DCS Focus opens", padding=10)
        programs.pack(fill="x", padx=14, pady=(10, 0))

        self.programs_box = tk.Listbox(
            programs, height=4, activestyle="none", exportselection=False, font=("Segoe UI", 9)
        )
        self.programs_box.pack(fill="x", side="top")

        program_buttons = ttk.Frame(programs)
        program_buttons.pack(fill="x", pady=(6, 0))
        ttk.Button(program_buttons, text="Add…", command=self.add_program, width=8).pack(side="left")
        ttk.Button(program_buttons, text="Edit…", command=self.edit_program, width=8).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(program_buttons, text="Remove", command=self.remove_program, width=9).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(program_buttons, text="Up", command=lambda: self.move_program(-1), width=5).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(program_buttons, text="Down", command=lambda: self.move_program(1), width=6).pack(
            side="left", padx=(6, 0)
        )

        delay_row = ttk.Frame(programs)
        delay_row.pack(fill="x", pady=(6, 0))
        ttk.Label(delay_row, text="Delay:").pack(side="left")
        ttk.Spinbox(
            delay_row,
            from_=0,
            to=60000,
            increment=100,
            width=7,
            textvariable=self.delay_var,
        ).pack(side="left", padx=(6, 4))
        ttk.Label(delay_row, text="ms before each program").pack(side="left")
        ttk.Checkbutton(
            delay_row,
            text="Skip programs that are already running",
            variable=self.skip_running_var,
        ).pack(side="left", padx=(18, 0))

        options = ttk.Frame(self.root, padding=(14, 10, 14, 0))
        options.pack(fill="x")
        ttk.Checkbutton(
            options, text="Do nothing if DCS is already in the foreground", variable=self.skip_var
        ).pack(anchor="w")
        ttk.Checkbutton(
            options,
            text="Focus when a joystick button is pressed",
            variable=self.button_focus_var,
        ).pack(anchor="w")
        ttk.Checkbutton(
            options,
            text="Also focus on any joystick button",
            variable=self.any_button_var,
        ).pack(anchor="w")
        ttk.Checkbutton(
            options,
            text="Also focus when a stick/throttle axis moves",
            variable=self.axis_var,
        ).pack(anchor="w")
        ttk.Checkbutton(
            options, text="Start monitoring when the app opens", variable=self.autostart_var
        ).pack(anchor="w")

        actions = ttk.Frame(self.root, padding=(14, 10, 14, 0))
        actions.pack(fill="x")
        self.toggle_button = ttk.Button(
            actions, text="Start monitoring", command=self.toggle_monitoring, width=18
        )
        self.toggle_button.pack(side="left")
        ttk.Button(actions, text="Test focus", command=self.test_focus).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Save", command=self._on_save_clicked).pack(side="left", padx=(8, 0))

        footer = ttk.Frame(self.root, padding=(14, 6, 14, 10))
        footer.pack(fill="x")
        status = ttk.Label(
            footer,
            textvariable=self.status_var,
            wraplength=390,
            justify="left",
            foreground="#222222",
        )
        status.pack(side="left", fill="x", expand=True)
        self.close_all_button = ttk.Button(
            footer,
            text="✕  Close all & exit",
            command=self.close_all_and_exit,
            width=18,
        )
        self.close_all_button.pack(side="right", padx=(10, 0))

        ttk.Label(
            self.root,
            text=f"v{APP_VERSION}",
            foreground="#8a8a8a",
            padding=(14, 0, 14, 8),
        ).pack(anchor="e")

    def _restore_window_position(self) -> None:
        """Put the window back where it was, unless that spot no longer exists."""
        x = self.settings.get("window_x")
        y = self.settings.get("window_y")
        if not isinstance(x, int) or not isinstance(y, int):
            return
        if not is_position_on_screen(x, y):
            log.debug("saved window position %s,%s is off-screen; using the default", x, y)
            return
        self.root.geometry(f"+{x}+{y}")

    # -- lookups ----------------------------------------------------------
    def _selected_device(self) -> Controller | None:
        return self._controllers.get(self.device_var.get())

    def _device_label(self, guid: str) -> str:
        for label, device in self._controllers.items():
            if device.guid == guid:
                return label
        return "controller"

    # -- population -------------------------------------------------------
    def refresh_devices(self, preselect: str | None = None) -> None:
        infos = list_controllers()
        labels: dict[str, Controller] = {}
        duplicates: dict[str, int] = {}
        for info in infos:
            duplicates[info.name] = duplicates.get(info.name, 0) + 1
            suffix = "" if duplicates[info.name] == 1 else f" #{duplicates[info.name]}"
            buttons = f"{info.buttons} buttons" if info.buttons else "buttons unknown"
            labels[f"{info.name}{suffix} ({buttons})"] = info

        wanted = preselect if preselect is not None else self.settings.get("device_guid", "")
        if wanted and all(info.guid != wanted for info in infos):
            saved_name = self.settings.get("device_name") or "Saved controller"
            labels[f"{saved_name} (not connected)"] = Controller(str(wanted), saved_name, 0, 0, 0)

        self._controllers = labels
        self.device_box["values"] = list(labels)
        label = next((text for text, info in labels.items() if info.guid == wanted), "")
        if not label and labels:
            label = next(iter(labels))
        self.device_var.set(label)
        self._sync_button_range()
        if not infos:
            self._set_status("No controllers found. Plug one in, then press Refresh.")

    def _sync_button_range(self) -> None:
        device = self._selected_device()
        limit = 128 if device is None or device.buttons <= 0 else min(128, device.buttons)
        self.button_box.configure(to=limit)
        try:
            value = int(self.button_var.get())
        except ValueError:
            value = 1
        self.button_var.set(str(max(1, min(limit, value))))

    def refresh_windows(self) -> None:
        windows = list_windows()
        windows.sort(key=lambda win: (win.minimized, -win.area))
        self._windows = {win.label(): win for win in windows}
        self.window_box["values"] = list(self._windows)
        for label, win in self._windows.items():
            if win.exe.lower() == self.process_var.get().strip().lower() and not self.window_box.get():
                self.window_box.set(label)
                break

    # -- events -----------------------------------------------------------
    def _on_device_change(self, _event=None) -> None:
        self._sync_button_range()
        if self.watcher.mode == "monitor":
            self.watcher.set_settings(self._collect_settings())
            self._set_status("Controller changed — now watching the new device.")
        else:
            self._set_status("Controller changed. Press Start monitoring to apply.")

    def _on_window_pick(self, _event=None) -> None:
        window = self._windows.get(self.window_box.get())
        if window is None:
            return
        self.process_var.set(window.exe)
        self.title_var.set("")
        self._set_status(f"Will match {window.exe} (the largest window of that process).")

    def _on_save_clicked(self) -> None:
        if self._save():
            self._set_status("Settings saved.")

    # -- companion programs -----------------------------------------------
    def _refresh_program_list(self) -> None:
        self.programs_box.delete(0, self.tk.END)
        for entry in self.programs:
            path = entry.get("path", "")
            name = entry.get("name") or os.path.basename(path)
            text = f"{name}    {path}"
            if entry.get("args"):
                text += f"  {entry['args']}"
            self.programs_box.insert(self.tk.END, text)

    def _selected_program(self) -> int | None:
        selection = self.programs_box.curselection()
        return selection[0] if selection else None

    def add_program(self) -> None:
        path = self.filedialog.askopenfilename(
            parent=self.root,
            title="Choose a program to start",
            filetypes=[("Programs", "*.exe *.bat *.cmd *.lnk"), ("All files", "*.*")],
        )
        if not path:
            return
        path = os.path.normpath(path)
        arguments = self.simpledialog.askstring(
            "Arguments",
            f"Arguments for {os.path.basename(path)} (optional):",
            parent=self.root,
        )
        if arguments is None:
            return
        self.programs.append(
            {"name": os.path.basename(path), "path": path, "args": arguments.strip()}
        )
        self._refresh_program_list()
        self.programs_box.selection_clear(0, self.tk.END)
        self.programs_box.selection_set(self.tk.END)
        self._save()

    def edit_program(self) -> None:
        index = self._selected_program()
        if index is None:
            return
        entry = self.programs[index]
        arguments = self.simpledialog.askstring(
            "Arguments",
            f"Arguments for {entry.get('name') or os.path.basename(entry['path'])}:",
            parent=self.root,
            initialvalue=entry.get("args", ""),
        )
        if arguments is None:
            return
        entry["args"] = arguments.strip()
        self._refresh_program_list()
        self.programs_box.selection_set(index)
        self._save()

    def remove_program(self) -> None:
        index = self._selected_program()
        if index is None:
            return
        del self.programs[index]
        self._refresh_program_list()
        self._save()

    def move_program(self, offset: int) -> None:
        index = self._selected_program()
        if index is None:
            return
        target = index + offset
        if not 0 <= target < len(self.programs):
            return
        self.programs[index], self.programs[target] = self.programs[target], self.programs[index]
        self._refresh_program_list()
        self.programs_box.selection_set(target)
        self._save()

    def _program_delay(self) -> int:
        try:
            value = int(self.delay_var.get())
        except ValueError:
            value = int(self.settings.get("program_delay_ms", 2000))
        return max(0, min(60000, value))

    def _pump(self) -> None:
        try:
            while True:
                kind, payload = self.watcher.events.get_nowait()
                if kind == "learned":
                    self._on_learned(payload)
                else:
                    self._set_status(str(payload))
        except queue.Empty:
            pass
        self.root.after(120, self._pump)

    def _set_status(self, message: str) -> None:
        self.status_var.set(message)

    # -- actions ----------------------------------------------------------
    def _collect_settings(self) -> dict:
        device = self._selected_device()
        try:
            button = int(self.button_var.get())
        except ValueError:
            button = int(self.settings.get("button", 1))
        window_x = self.settings.get("window_x")
        window_y = self.settings.get("window_y")
        try:
            if self.root.winfo_viewable() and self.root.state() != "iconic":
                window_x = int(self.root.winfo_x())
                window_y = int(self.root.winfo_y())
        except Exception:
            pass
        return {
            "device_guid": device.guid if device else str(self.settings.get("device_guid", "")),
            "device_name": device.name if device else str(self.settings.get("device_name", "")),
            "button": button,
            "process_match": self.process_var.get().strip(),
            "title_match": self.title_var.get().strip(),
            "skip_when_focused": bool(self.skip_var.get()),
            "focus_on_button": bool(self.button_focus_var.get()),
            "focus_on_any_button": bool(self.any_button_var.get()),
            "focus_on_axis": bool(self.axis_var.get()),
            "start_programs": [dict(entry) for entry in self.programs],
            "program_delay_ms": self._program_delay(),
            "skip_running_programs": bool(self.skip_running_var.get()),
            "window_x": window_x,
            "window_y": window_y,
            "poll_ms": 15,
            "autostart_monitor": bool(self.autostart_var.get()),
        }

    def _save(self) -> bool:
        self.settings = self._collect_settings()
        return save_settings(self.settings)

    def toggle_monitoring(self) -> None:
        if self.watcher.mode == "monitor":
            self.watcher.set_mode("idle")
            self.toggle_button.configure(text="Start monitoring")
            self._set_status("Monitoring stopped.")
            return
        settings = self._collect_settings()
        problem = validate_settings(settings)
        if problem:
            self.messagebox.showwarning(APP_NAME, problem, parent=self.root)
            return
        self.watcher.set_settings(settings)
        self.watcher.set_mode("monitor")
        self._save()
        self.toggle_button.configure(text="Stop monitoring")
        self._set_status(
            f"Watching {self._device_label(settings['device_guid'])} "
            f"{describe_triggers(settings)}. Target: "
            f"{settings['process_match'] or settings['title_match']}."
        )

    def start_learn(self) -> None:
        self._resume_after_learn = self.watcher.mode == "monitor"
        self.watcher.set_mode("learn")
        self.learn_button.configure(state="disabled", text="Listening…")
        self._set_status("Press the joystick button you want to use. (Esc to cancel)")

    def cancel_learn(self) -> None:
        if self.watcher.mode != "learn":
            return
        self.learn_button.configure(state="normal", text="Learn…")
        self.watcher.set_mode("monitor" if self._resume_after_learn else "idle")
        self._set_status("Learn cancelled.")

    def _on_learned(self, payload: dict) -> None:
        guid = str(payload.get("guid", ""))
        number = int(payload.get("button", 1))
        name = str(payload.get("name", "controller"))
        self.learn_button.configure(state="normal", text="Learn…")
        self.settings["device_guid"] = guid
        self.settings["device_name"] = name
        self.refresh_devices(preselect=guid)
        self.button_var.set(str(number))
        self._save()
        self.watcher.set_mode("monitor" if self._resume_after_learn else "idle")
        if self.watcher.mode == "monitor":
            self.watcher.set_settings(self._collect_settings())
        self._set_status(f"Learned button {number} on {name}.")

    def test_focus(self) -> None:
        window = find_window(self.process_var.get().strip(), self.title_var.get().strip())
        if window is None:
            self._set_status("No matching window found. Start DCS, then press Refresh.")
            return
        focused = focus_window(window.hwnd)
        if focused:
            self._set_status(f"Focused {window.title}.")
        else:
            self._set_status(
                "Windows refused to bring the window forward. If DCS runs as "
                "administrator, run DCS Focus as administrator too."
            )

    def _maybe_autostart(self) -> None:
        if not self.autostart_var.get():
            return
        settings = self._collect_settings()
        if validate_settings(settings):
            return
        self.watcher.set_settings(settings)
        self.watcher.set_mode("monitor")
        self.toggle_button.configure(text="Stop monitoring")
        self._set_status(
            f"Monitoring {self._device_label(settings['device_guid'])} "
            f"{describe_triggers(settings)}. Target: "
            f"{settings['process_match'] or settings['title_match']}."
        )

    # -- shutdown ---------------------------------------------------------
    def close_all_and_exit(self) -> None:
        """Close the listed programs, then quit DCS Focus."""
        running_names = running_process_names()
        running = [
            entry for entry in self.programs if entry_executables(entry) & running_names
        ]
        managed = self.launched.alive() if self.launched is not None else []
        names: list[str] = [
            str(entry.get("name") or os.path.basename(str(entry.get("path", ""))))
            for entry in running
        ]
        for item in managed:
            label = str(item.get("label") or item.get("exe") or "program")
            if label not in names:
                names.append(label)
        if names:
            listing = "\n".join(f"• {name}" for name in names)
            if not self.messagebox.askyesno(
                APP_NAME,
                f"Close these programs and exit DCS Focus?\n\n{listing}",
                parent=self.root,
            ):
                return
            self._set_status("Closing listed programs…")
            self.root.update_idletasks()
            closed = close_listed_programs(self.programs)
            if closed:
                log.info("closed on exit: %s", ", ".join(closed))
        self.on_close()

    def on_close(self) -> None:
        self._save()
        if self.launched is not None:
            closed = close_managed_programs(self.launched)
            if closed:
                log.info("closed launched programs: %s", ", ".join(closed))
        self.watcher.set_mode("idle")
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def setup_logging() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except (AttributeError, ValueError):
            pass
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s")
    handlers: list[logging.Handler] = []
    try:
        handlers.append(
            logging.handlers.RotatingFileHandler(
                os.path.join(APP_DIR, LOG_NAME), maxBytes=256_000, backupCount=1, encoding="utf-8"
            )
        )
    except OSError:
        pass
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    for handler in handlers:
        handler.setFormatter(formatter)
        log.addHandler(handler)
    log.setLevel(logging.INFO)


def print_controllers() -> None:
    controllers = list_controllers()
    if not controllers:
        print("No controllers found.")
        return
    print("Controllers:")
    for controller in controllers:
        print(
            f"  {controller.name}  ({controller.buttons} buttons, "
            f"{controller.axes} axes, {controller.povs} POVs)"
        )
        print(f"    guid {controller.guid}")


def print_windows() -> None:
    windows = [win for win in list_windows() if win.area > 0]
    windows.sort(key=lambda win: -win.area)
    if not windows:
        print("No visible windows found.")
        return
    print("Open windows (largest first):")
    for win in windows:
        print(f"  hwnd={win.hwnd:<10} {win.exe:<28} {win.title}")


def watch_controllers() -> int:
    controllers = ControllerSet()
    if not controllers.open():
        print("DirectInput is unavailable on this system.")
        return 1
    try:
        infos = controllers.enumerate()
        if not infos:
            print("No controllers found.")
            return 1
        print("Controllers:")
        for info in infos:
            print(f"  {info.name}  ({info.buttons} buttons)")
        controllers.attach_all()
        print("Press buttons now (Ctrl+C to quit).", flush=True)
        time.sleep(SETTLE_SECONDS)
        previous: dict[str, int] = {}
        pending: dict[str, int] = {}
        while True:
            for guid, reading in controllers.poll_all().items():
                if reading is None:
                    continue
                if guid not in previous:
                    previous[guid] = reading.buttons
                    continue
                fresh = reading.buttons & (~previous[guid] & BUTTON_MASK)
                confirmed = pending.get(guid, 0) & reading.buttons
                pending[guid] = fresh
                previous[guid] = reading.buttons
                while confirmed:
                    bit = confirmed & -confirmed
                    print(
                        f"{time.strftime('%H:%M:%S')}  {controllers.name(guid)}  "
                        f"button {bit.bit_length()}",
                        flush=True,
                    )
                    confirmed ^= bit
            time.sleep(0.01)
    except KeyboardInterrupt:
        return 0
    finally:
        controllers.close()


def run_headless(watcher: Watcher, settings: dict) -> int:
    problem = validate_settings(settings)
    if problem:
        log.error("cannot start: %s", problem)
        return 2
    watcher.set_mode("monitor")
    log.info(
        "headless monitoring: %s %s -> %s",
        settings.get("device_name") or settings.get("device_guid"),
        describe_triggers(settings),
        settings.get("process_match") or settings.get("title_match"),
    )
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        watcher.set_mode("idle")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Focus DCS World with a joystick button.")
    parser.add_argument("--list", action="store_true", help="list controllers and open windows")
    parser.add_argument("--watch", action="store_true", help="print joystick buttons while pressed")
    parser.add_argument("--headless", action="store_true", help="monitor with saved settings, no GUI")
    parser.add_argument("--device", help="controller GUID override")
    parser.add_argument("--button", type=int, help="button number override")
    parser.add_argument("--process", help="process name to match, e.g. DCS.exe")
    parser.add_argument("--title", help="window title substring to match")
    parser.add_argument("--verbose", action="store_true", help="also log debug details")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging()
    if args.verbose:
        log.setLevel(logging.DEBUG)
    settings = load_settings()
    if args.device is not None:
        settings["device_guid"] = args.device
    if args.button is not None:
        settings["button"] = args.button
    if args.process is not None:
        settings["process_match"] = args.process
    if args.title is not None:
        settings["title_match"] = args.title

    if args.list:
        print_controllers()
        print()
        print_windows()
        return 0
    if args.watch:
        return watch_controllers()

    watcher = Watcher(settings)
    watcher.start()

    launched = LaunchedPrograms()
    programs = settings.get("start_programs") or []
    if programs:
        ProgramLauncher(
            programs,
            settings.get("program_delay_ms", 2000),
            bool(settings.get("skip_running_programs", True)),
            watcher.events,
            launched,
        ).start()

    if args.headless:
        return run_headless(watcher, settings)

    enable_dpi_awareness()
    app = FocusApp(settings, watcher, launched)
    app.run()
    watcher.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
