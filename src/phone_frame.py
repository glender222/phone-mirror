#!/usr/bin/env python3
"""Phone Mirror — cliente ligero estilo Handset basado en frames PNG + scrcpy oficial.

- Reutiliza el generador de marcos de Handset (`make_frames.py`, Apache-2.0) con perfiles
  declarativos en `devices.json` (+ `~/.config/phone-mirror/devices.json` para escalar a
  nuevos modelos sin tocar código).
- Cero binarios de terceros, cero red, cero telemetría: corre scrcpy oficial (OpenGL + VA-API),
  adb del SDK y ffmpeg local.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import datetime
import io
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import cairo
import gi
from PIL import Image

gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GdkPixbuf, GdkX11, GLib, Gtk  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
import make_frames as mf  # noqa: E402

APP_VERSION = "1.1.0"
CONFIG_DIR = Path(os.path.expanduser("~/.config/phone-mirror"))
SETTINGS_PATH = CONFIG_DIR / "settings.json"
PICTURES_DIR = Path(os.path.expanduser("~/Pictures/phone-mirror"))
VIDEOS_DIR = Path(os.path.expanduser("~/Videos/phone-mirror"))


# ---------------------------------------------------------------------------
# Configuración persistente (versionada)
# ---------------------------------------------------------------------------


def load_settings() -> dict[str, object]:
    defaults: dict[str, object] = {
        "schema_version": 1,
        "frame": "auto",
        "show_toolbar": True,
        "always_on_top": True,
        "x": None,
        "y": None,
    }
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            defaults.update(data)
    except Exception:
        pass
    return defaults


def save_settings(data: dict[str, object]) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, SETTINGS_PATH)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Helpers X11 / XShape
# ---------------------------------------------------------------------------

SHAPE_BOUNDING = 0
SHAPE_SET = 0
UNSORTED = 0
XA_ATOM = 4
CLIENT_MESSAGE = 33
SUBSTRUCTURE_REDIRECT_MASK = 1 << 20
SUBSTRUCTURE_NOTIFY_MASK = 1 << 19
NET_WM_STATE_REMOVE = 0
NET_WM_STATE_ADD = 1
ICONIC_STATE = 3


class XRectangle(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_short),
        ("y", ctypes.c_short),
        ("width", ctypes.c_ushort),
        ("height", ctypes.c_ushort),
    ]


class XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", ctypes.c_long * 5),
        ("_pad", ctypes.c_long * 12),
    ]


class XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class X11Bridge:
    def __init__(self) -> None:
        x11_path = ctypes.util.find_library("X11")
        xext_path = ctypes.util.find_library("Xext")
        if not x11_path or not xext_path:
            raise RuntimeError("No se encontraron libX11 / libXext en el sistema.")

        self.x11 = ctypes.CDLL(x11_path)
        self.xext = ctypes.CDLL(xext_path)

        self.x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.x11.XOpenDisplay.restype = ctypes.c_void_p
        self.x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self.x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self.x11.XDefaultRootWindow.restype = ctypes.c_ulong
        self.x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
        self.x11.XDefaultScreen.restype = ctypes.c_int
        self.x11.XIconifyWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int]
        self.x11.XIconifyWindow.restype = ctypes.c_int
        self.x11.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        self.x11.XSendEvent.restype = ctypes.c_int
        self.x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        self.x11.XInternAtom.restype = ctypes.c_ulong
        self.x11.XQueryTree.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
            ctypes.POINTER(ctypes.c_uint),
        ]
        self.x11.XQueryTree.restype = ctypes.c_int
        self.x11.XFree.argtypes = [ctypes.c_void_p]
        self.x11.XFetchName.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_char_p),
        ]
        self.x11.XFetchName.restype = ctypes.c_int
        self.x11.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self.x11.XGetWindowProperty.restype = ctypes.c_int
        self.x11.XGetWindowAttributes.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(XWindowAttributes),
        ]
        self.x11.XGetWindowAttributes.restype = ctypes.c_int
        self.x11.XTranslateCoordinates.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
        ]
        self.x11.XTranslateCoordinates.restype = ctypes.c_int
        self.x11.XMoveWindow.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
        ]
        self.x11.XSetTransientForHint.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        self.x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.x11.XFlush.argtypes = [ctypes.c_void_p]
        self.x11.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.xext.XShapeCombineRectangles.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(XRectangle),
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]

        self._error_handler_type = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p
        )
        self._error_handler = self._error_handler_type(lambda dpy, err: 0)
        self.x11.XSetErrorHandler.argtypes = [self._error_handler_type]
        self.x11.XSetErrorHandler(self._error_handler)

        self.dpy = self.x11.XOpenDisplay(None)
        if not self.dpy:
            raise RuntimeError("No se pudo abrir la sesión X11 (DISPLAY no válido).")
        self.root = self.x11.XDefaultRootWindow(self.dpy)
        self.screen = self.x11.XDefaultScreen(self.dpy)
        self.net_wm_name = self.x11.XInternAtom(self.dpy, b"_NET_WM_NAME", 0)
        self.utf8_string = self.x11.XInternAtom(self.dpy, b"UTF8_STRING", 0)
        self.wm_class = self.x11.XInternAtom(self.dpy, b"WM_CLASS", 0)
        self.string_atom = self.x11.XInternAtom(self.dpy, b"STRING", 0)
        self.net_wm_state = self.x11.XInternAtom(self.dpy, b"_NET_WM_STATE", 0)
        self.net_wm_state_above = self.x11.XInternAtom(self.dpy, b"_NET_WM_STATE_ABOVE", 0)
        self.net_wm_state_hidden = self.x11.XInternAtom(self.dpy, b"_NET_WM_STATE_HIDDEN", 0)
        self.wm_state = self.x11.XInternAtom(self.dpy, b"WM_STATE", 0)

    def close(self) -> None:
        if self.dpy:
            self.x11.XCloseDisplay(self.dpy)
            self.dpy = None

    def _prop_str(self, xid: int, atom: int, prop_type: int) -> str:
        at = ctypes.c_ulong()
        af = ctypes.c_int()
        ni = ctypes.c_ulong()
        ba = ctypes.c_ulong()
        prop = ctypes.c_void_p()
        rc = self.x11.XGetWindowProperty(
            self.dpy, xid, atom, 0, 512, 0, prop_type,
            ctypes.byref(at), ctypes.byref(af), ctypes.byref(ni), ctypes.byref(ba), ctypes.byref(prop),
        )
        if rc == 0 and prop.value:
            try:
                return ctypes.string_at(prop.value, ni.value).decode("utf-8", errors="replace")
            finally:
                self.x11.XFree(prop)
        return ""

    def _window_title(self, xid: int) -> str:
        t = self._prop_str(xid, self.net_wm_name, self.utf8_string)
        if t:
            return t
        name = ctypes.c_char_p()
        if self.x11.XFetchName(self.dpy, xid, ctypes.byref(name)) and name.value:
            try:
                return name.value.decode("utf-8", errors="replace")
            finally:
                self.x11.XFree(ctypes.cast(name, ctypes.c_void_p))
        return ""

    def find_window_by_title(self, title: str, wm_class: str | None = None) -> int | None:
        stack = [self.root]
        while stack:
            win = stack.pop()
            if self._window_title(win) == title:
                if wm_class is None or wm_class in self._prop_str(win, self.wm_class, self.string_atom):
                    return win
            rr = ctypes.c_ulong()
            pr = ctypes.c_ulong()
            children = ctypes.POINTER(ctypes.c_ulong)()
            nc = ctypes.c_uint()
            if self.x11.XQueryTree(
                self.dpy, win, ctypes.byref(rr), ctypes.byref(pr), ctypes.byref(children), ctypes.byref(nc)
            ):
                for i in range(nc.value):
                    stack.append(int(children[i]))
                if children:
                    self.x11.XFree(children)
        return None

    def is_window_hidden(self, xid: int) -> bool:
        at = ctypes.c_ulong()
        af = ctypes.c_int()
        ni = ctypes.c_ulong()
        ba = ctypes.c_ulong()
        prop = ctypes.c_void_p()
        rc = self.x11.XGetWindowProperty(
            self.dpy, xid, self.net_wm_state, 0, 64, 0, XA_ATOM,
            ctypes.byref(at), ctypes.byref(af), ctypes.byref(ni), ctypes.byref(ba), ctypes.byref(prop),
        )
        if rc == 0 and prop.value:
            try:
                if af.value == 32 and ni.value > 0:
                    atoms = (ctypes.c_ulong * ni.value).from_address(prop.value)
                    if self.net_wm_state_hidden in atoms:
                        return True
            finally:
                self.x11.XFree(prop)

        prop = ctypes.c_void_p()
        rc = self.x11.XGetWindowProperty(
            self.dpy, xid, self.wm_state, 0, 2, 0, self.wm_state,
            ctypes.byref(at), ctypes.byref(af), ctypes.byref(ni), ctypes.byref(ba), ctypes.byref(prop),
        )
        if rc == 0 and prop.value:
            try:
                if af.value == 32 and ni.value >= 1:
                    if ctypes.c_uint32.from_address(prop.value).value == ICONIC_STATE:
                        return True
            finally:
                self.x11.XFree(prop)
        return False

    def get_window_geometry_root(self, xid: int) -> tuple[int, int, int, int, bool] | None:
        attrs = XWindowAttributes()
        if not self.x11.XGetWindowAttributes(self.dpy, xid, ctypes.byref(attrs)):
            return None
        rx, ry = ctypes.c_int(), ctypes.c_int()
        child = ctypes.c_ulong()
        if not self.x11.XTranslateCoordinates(
            self.dpy, xid, self.root, 0, 0, ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(child)
        ):
            return None
        visible = (attrs.map_state == 2) and (not self.is_window_hidden(xid))
        return int(rx.value), int(ry.value), int(attrs.width), int(attrs.height), visible

    def iconify_window(self, xid: int) -> None:
        self.x11.XIconifyWindow(self.dpy, xid, self.screen)
        self.x11.XSync(self.dpy, 0)

    def set_always_on_top(self, xid: int, enabled: bool) -> None:
        ev = XClientMessageEvent()
        ev.type = CLIENT_MESSAGE
        ev.send_event = 1
        ev.display = self.dpy
        ev.window = xid
        ev.message_type = self.net_wm_state
        ev.format = 32
        ev.data[0] = NET_WM_STATE_ADD if enabled else NET_WM_STATE_REMOVE
        ev.data[1] = self.net_wm_state_above
        ev.data[2] = 0
        ev.data[3] = 1
        ev.data[4] = 0
        mask = SUBSTRUCTURE_REDIRECT_MASK | SUBSTRUCTURE_NOTIFY_MASK
        self.x11.XSendEvent(self.dpy, self.root, 0, mask, ctypes.byref(ev))
        self.x11.XSync(self.dpy, 0)

    def move_window(self, xid: int, x: int, y: int) -> None:
        self.x11.XMoveWindow(self.dpy, xid, int(x), int(y))
        self.x11.XFlush(self.dpy)

    def set_transient_for(self, overlay_xid: int, target_xid: int) -> None:
        self.x11.XSetTransientForHint(self.dpy, overlay_xid, target_xid)
        self.x11.XSync(self.dpy, 0)

    def raise_window(self, xid: int) -> None:
        self.x11.XRaiseWindow(self.dpy, xid)
        self.x11.XFlush(self.dpy)

    def clip_rounded_corners(self, xid: int, w: int, h: int, radius: int) -> None:
        r = max(0, min(radius, w // 2, h // 2))
        rects: list[XRectangle] = []
        if r == 0:
            rects.append(XRectangle(0, 0, w, h))
        else:
            for y in range(r):
                dy = (r - 0.5) - y
                inset = int(math.floor(r - math.sqrt(max(0.0, r * r - dy * dy))))
                rects.append(XRectangle(inset, y, max(1, w - 2 * inset), 1))
            if h > 2 * r:
                rects.append(XRectangle(0, r, w, h - 2 * r))
            for i in range(r):
                y = h - r + i
                dy = i + 0.5
                inset = int(math.floor(r - math.sqrt(max(0.0, r * r - dy * dy))))
                rects.append(XRectangle(inset, y, max(1, w - 2 * inset), 1))
        arr = (XRectangle * len(rects))(*rects)
        self.xext.XShapeCombineRectangles(
            self.dpy, xid, SHAPE_BOUNDING, 0, 0, arr, len(rects), SHAPE_SET, UNSORTED
        )
        self.x11.XSync(self.dpy, 0)


# ---------------------------------------------------------------------------
# Cliente ADB y detección de hardware
# ---------------------------------------------------------------------------


@dataclass
class PhoneSpecs:
    model: str = "LLY-LX3"
    width: int = 1080
    height: int = 2412
    corner_radius: int = 146
    cutout_rect: tuple[int, int, int, int] | None = (446, 0, 634, 105)


def resolve_bin(preferred: str | None, fallbacks: list[str], name: str) -> str:
    if preferred and os.path.isfile(preferred) and os.access(preferred, os.X_OK):
        return preferred
    for path in fallbacks:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    found = shutil.which(name)
    if found:
        return found
    raise RuntimeError(f"No se encontró el ejecutable '{name}'.")


class AdbClient:
    def __init__(self, adb_bin: str, serial: str | None) -> None:
        self.adb_bin = adb_bin
        self.serial = serial

    def _base(self) -> list[str]:
        return [self.adb_bin] + (["-s", self.serial] if self.serial else [])

    def run_async(self, args: list[str]) -> None:
        def _worker() -> None:
            try:
                subprocess.run(
                    self._base() + args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=6,
                )
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def detect_specs(self) -> PhoneSpecs:
        specs = PhoneSpecs()
        try:
            model = subprocess.check_output(
                self._base() + ["shell", "getprop", "ro.product.model"],
                text=True,
                timeout=4,
                stderr=subprocess.DEVNULL,
            ).strip()
            if model:
                specs.model = model
        except Exception:
            pass

        try:
            dump = subprocess.check_output(
                self._base() + ["shell", "dumpsys", "display"],
                text=True,
                timeout=5,
                stderr=subprocess.DEVNULL,
            )
            for line in dump.splitlines():
                if "DisplayDeviceInfo{" in line and "type INTERNAL" in line:
                    m_size = re.search(r",\s*(\d+)\s*x\s*(\d+),\s*modeId", line)
                    if m_size:
                        specs.width = int(m_size.group(1))
                        specs.height = int(m_size.group(2))
                    m_cut = re.search(
                        r"boundingRect=\{Bounds=\[Rect\(0,\s*0\s*-\s*0,\s*0\),\s*"
                        r"Rect\((\d+),\s*(\d+)\s*-\s*(\d+),\s*(\d+)\)",
                        line,
                    )
                    if m_cut:
                        specs.cutout_rect = (
                            int(m_cut.group(1)),
                            int(m_cut.group(2)),
                            int(m_cut.group(3)),
                            int(m_cut.group(4)),
                        )
                    else:
                        specs.cutout_rect = None
                    m_rad = re.search(r"RoundedCorner\{position=TopLeft,\s*radius=(\d+)", line)
                    if m_rad:
                        specs.corner_radius = int(m_rad.group(1))
                    break
        except Exception:
            pass
        return specs

    def keyevent(self, code: str) -> None:
        self.run_async(["shell", "input", "keyevent", code])

    def expand_notifications(self) -> None:
        self.run_async(["shell", "cmd", "statusbar", "expand-notifications"])

    def toggle_rotation(self) -> None:
        def _worker() -> None:
            try:
                cur = subprocess.check_output(
                    self._base() + ["shell", "settings", "get", "system", "user_rotation"],
                    text=True,
                    timeout=4,
                    stderr=subprocess.DEVNULL,
                ).strip()
                nxt = "0" if cur in ("1", "3") else "1"
                subprocess.run(
                    self._base() + ["shell", "settings", "put", "system", "accelerometer_rotation", "0"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4,
                )
                subprocess.run(
                    self._base() + ["shell", "settings", "put", "system", "user_rotation", nxt],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4,
                )
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def list_user_apps(self) -> list[str]:
        try:
            out = subprocess.check_output(
                self._base() + ["shell", "pm", "list", "packages", "-3"],
                text=True,
                timeout=6,
                stderr=subprocess.DEVNULL,
            )
            return sorted(
                line.removeprefix("package:").strip()
                for line in out.splitlines()
                if line.startswith("package:")
            )
        except Exception:
            return []

    def launch_app(self, pkg: str) -> None:
        self.run_async(["shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"])

    def screencap_png(self) -> bytes:
        return subprocess.check_output(self._base() + ["exec-out", "screencap", "-p"], timeout=10)


# ---------------------------------------------------------------------------
# Carga y composición de marcos PNG de Handset
# ---------------------------------------------------------------------------


@dataclass
class LoadedBezel:
    frame_id: str
    label: str
    png_path: Path | None
    pil_portrait: Image.Image | None
    hole: tuple[int, int, int, int]  # (x, y, w, h) en px de pil_portrait
    corner_radius: int
    img_w: int
    img_h: int


def resolve_bezel(frame_key: str, specs: PhoneSpecs, devices: list[mf.Device]) -> LoadedBezel:
    if frame_key == "none":
        return LoadedBezel("none", "Sin marco", None, None, (0, 0, specs.width, specs.height), 14, specs.width, specs.height)

    entries = mf.all_frame_entries(devices)
    chosen = None
    if frame_key == "auto":
        matched = mf.match_device_for_model(specs.model, devices)
        if matched is not None:
            first_colour = next(iter(matched.colours))
            fid = first_colour if matched.id == "classic" else f"{matched.id}-{first_colour}"
            chosen = (fid, matched, first_colour, matched.colours[first_colour])
        else:
            dyn = mf.make_dynamic_device(
                specs.model, specs.width, specs.height, specs.corner_radius, specs.cutout_rect
            )
            chosen = (f"{dyn.id}-obsidian", dyn, "obsidian", dyn.colours["obsidian"])
    else:
        for e in entries:
            if e[0] == frame_key:
                chosen = e
                break
        if chosen is None:
            # Si el ID guardado ya no existe, volver a auto
            return resolve_bezel("auto", specs, devices)

    fid, dev, col_name, cols = chosen
    png_path, hole, rad = mf.ensure_frame_cached(fid, dev, cols)
    pil_img = Image.open(png_path).convert("RGBA")
    return LoadedBezel(
        frame_id=fid,
        label=f"{dev.label} · {col_name}",
        png_path=png_path,
        pil_portrait=pil_img,
        hole=hole,
        corner_radius=rad,
        img_w=pil_img.width,
        img_h=pil_img.height,
    )


def pil_to_cairo_surface(pil_rgba: Image.Image) -> cairo.ImageSurface:
    """Convierte una imagen PIL RGBA a Cairo ImageSurface (ARGB32 premultiplied)."""
    buf = io.BytesIO()
    pil_rgba.save(buf, format="PNG")
    buf.seek(0)
    return cairo.ImageSurface.create_from_png(buf)


def rounded_rect_path(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def rounded_scanline_rects(x0: int, y0: int, w: int, h: int, r: int) -> list[cairo.RectangleInt]:
    r = max(0, min(r, w // 2, h // 2))
    rects: list[cairo.RectangleInt] = []
    if r == 0:
        return [cairo.RectangleInt(x0, y0, w, h)]
    for y in range(r):
        dy = (r - 0.5) - y
        inset = int(math.floor(r - math.sqrt(max(0.0, r * r - dy * dy))))
        rects.append(cairo.RectangleInt(x0 + inset, y0 + y, max(1, w - 2 * inset), 1))
    if h > 2 * r:
        rects.append(cairo.RectangleInt(x0, y0 + r, w, h - 2 * r))
    for i in range(r):
        y = h - r + i
        dy = i + 0.5
        inset = int(math.floor(r - math.sqrt(max(0.0, r * r - dy * dy))))
        rects.append(cairo.RectangleInt(x0 + inset, y0 + y, max(1, w - 2 * inset), 1))
    return rects


def render_framed_screenshot(png_bytes: bytes, bezel: LoadedBezel, save_path: Path) -> None:
    shot = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    save_path.parent.mkdir(parents=True, exist_ok=True)
    if bezel.pil_portrait is None:
        shot.save(save_path)
        return

    frame_img = bezel.pil_portrait
    hx, hy, hw, hh = bezel.hole
    if shot.width > shot.height:
        # Rotar el marco 90° en sentido horario si la captura es horizontal
        frame_img = frame_img.rotate(-90, expand=True)
        hx, hy, hw, hh = bezel.img_h - (hy + hh), hx, hh, hw

    fitted = shot.resize((hw, hh), Image.LANCZOS)
    canvas = Image.new("RGBA", frame_img.size, (0, 0, 0, 0))
    canvas.paste(fitted, (hx, hy))
    out = Image.alpha_composite(canvas, frame_img)
    out.save(save_path, optimize=True)


# ---------------------------------------------------------------------------
# Toast breve flotante
# ---------------------------------------------------------------------------


class ToastWindow(Gtk.Window):
    def __init__(self, text: str, open_path: str | None = None) -> None:
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.text = text
        self.open_path = open_path
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_app_paintable(True)
        self.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
        self.set_keep_above(True)
        visual = self.get_screen().get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        self.w = max(180, min(390, 28 + len(text) * 7))
        self.h = 34
        self.set_default_size(self.w, self.h)
        self.set_size_request(self.w, self.h)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_click)

    def _on_draw(self, _w: Gtk.Widget, cr: cairo.Context) -> bool:
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        rounded_rect_path(cr, 1, 1, self.w - 2, self.h - 2, (self.h - 2) / 2.0)
        cr.set_source_rgba(0.14, 0.15, 0.18, 0.94)
        cr.fill_preserve()
        cr.set_line_width(1.0)
        cr.set_source_rgba(1, 1, 1, 0.18)
        cr.stroke()
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(12.0)
        ext = cr.text_extents(self.text)
        cr.set_source_rgba(0.95, 0.96, 0.98, 0.98)
        cr.move_to((self.w - ext.width) / 2.0 - ext.x_bearing, (self.h - ext.height) / 2.0 - ext.y_bearing)
        cr.show_text(self.text)
        return False

    def _on_click(self, _w: Gtk.Widget, _ev: Gdk.EventButton) -> bool:
        if self.open_path and shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", self.open_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.destroy()
        return True

    def show_centered_at(self, cx: int, cy: int, duration_ms: int = 2600) -> None:
        self.move(cx - self.w // 2, cy - self.h // 2)
        self.show_all()
        GLib.timeout_add(duration_ms, lambda: (self.destroy(), False)[1])


# ---------------------------------------------------------------------------
# Barra lateral flotante (mismo orden e iconos que Handset)
# ---------------------------------------------------------------------------

TOOLBAR_BUTTONS = [
    ("back", "Atrás"),
    ("home", "Inicio"),
    ("recents", "Recientes"),
    ("power", "Encender / Apagar pantalla"),
    ("vol_up", "Subir volumen"),
    ("vol_down", "Bajar volumen"),
    ("notif", "Notificaciones"),
    ("screenshot", "Captura con marco"),
    ("record", "Grabar video MP4"),
    ("rotate", "Rotar pantalla"),
    ("frame", "Cambiar modelo / marco"),
    ("more", "Más opciones"),
    ("minimize", "Minimizar"),
    ("close", "Cerrar"),
]


class ToolbarWindow(Gtk.Window):
    BTN_SIZE = 34
    PAD_X = 5
    PAD_Y = 7
    GAP = 2

    def __init__(self, owner: PhoneMirrorWindow) -> None:
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.owner = owner
        self.hover_idx = -1
        self.recording = False
        self.w = self.BTN_SIZE + 2 * self.PAD_X
        self.h = 2 * self.PAD_Y + len(TOOLBAR_BUTTONS) * self.BTN_SIZE + (len(TOOLBAR_BUTTONS) - 1) * self.GAP

        self.set_title("Phone Mirror Toolbar")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_app_paintable(True)
        self.set_has_tooltip(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_keep_above(owner.always_on_top)
        self.set_default_size(self.w, self.h)
        self.set_size_request(self.w, self.h)
        visual = self.get_screen().get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)

        self.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        self.connect("draw", self._on_draw)
        self.connect("motion-notify-event", self._on_motion)
        self.connect("leave-notify-event", self._on_leave)
        self.connect("button-press-event", self._on_button_press)
        self.connect("query-tooltip", self._on_query_tooltip)

    def _hit_index(self, x: float, y: float) -> int:
        if x < self.PAD_X or x > self.w - self.PAD_X or y < self.PAD_Y:
            return -1
        step = self.BTN_SIZE + self.GAP
        idx = int((y - self.PAD_Y) // step)
        within = (y - self.PAD_Y) - idx * step
        return idx if (0 <= idx < len(TOOLBAR_BUTTONS) and within <= self.BTN_SIZE) else -1

    def _on_motion(self, _w: Gtk.Widget, ev: Gdk.EventMotion) -> bool:
        idx = self._hit_index(ev.x, ev.y)
        if idx != self.hover_idx:
            self.hover_idx = idx
            self.queue_draw()
        return False

    def _on_leave(self, _w: Gtk.Widget, _ev: Gdk.EventCrossing) -> bool:
        if self.hover_idx != -1:
            self.hover_idx = -1
            self.queue_draw()
        return False

    def _on_query_tooltip(self, _w: Gtk.Widget, x: int, y: int, _kb: bool, tooltip: Gtk.Tooltip) -> bool:
        idx = self._hit_index(x, y)
        if idx < 0:
            return False
        key, label = TOOLBAR_BUTTONS[idx]
        tooltip.set_text("Detener grabación" if (key == "record" and self.recording) else label)
        return True

    def _on_button_press(self, _w: Gtk.Widget, ev: Gdk.EventButton) -> bool:
        if ev.button != 1:
            return False
        idx = self._hit_index(ev.x, ev.y)
        if idx >= 0:
            self.owner.handle_toolbar_action(TOOLBAR_BUTTONS[idx][0], ev)
            return True
        return False

    def _on_draw(self, _w: Gtk.Widget, cr: cairo.Context) -> bool:
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        rounded_rect_path(cr, 0.5, 0.5, self.w - 1.0, self.h - 1.0, (self.w - 1.0) / 2.0)
        cr.set_source_rgba(0.18, 0.19, 0.22, 0.93)
        cr.fill_preserve()
        cr.set_line_width(1.0)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.14)
        cr.stroke()

        for i, (key, _lbl) in enumerate(TOOLBAR_BUTTONS):
            cx = self.w / 2.0
            cy = self.PAD_Y + i * (self.BTN_SIZE + self.GAP) + self.BTN_SIZE / 2.0
            if i == self.hover_idx:
                cr.arc(cx, cy, self.BTN_SIZE / 2.0 - 1.5, 0, 2 * math.pi)
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.13)
                cr.fill()
            self._draw_icon(cr, key, cx, cy)
        return False

    def _draw_icon(self, cr: cairo.Context, key: str, cx: float, cy: float) -> None:
        cr.save()
        cr.set_source_rgba(0.93, 0.94, 0.96, 0.95)
        cr.set_line_width(1.6)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)

        if key == "back":
            cr.move_to(cx + 4.0, cy - 5.0)
            cr.line_to(cx - 4.5, cy)
            cr.line_to(cx + 4.0, cy + 5.0)
            cr.close_path()
            cr.fill()
        elif key == "home":
            cr.arc(cx, cy, 4.4, 0, 2 * math.pi)
            cr.fill()
        elif key == "recents":
            rounded_rect_path(cr, cx - 4.2, cy - 4.2, 8.4, 8.4, 1.6)
            cr.fill()
        elif key == "power":
            cr.arc(cx, cy + 0.5, 5.4, -math.pi * 0.28, math.pi * 1.28)
            cr.stroke()
            cr.move_to(cx, cy - 6.6)
            cr.line_to(cx, cy - 0.8)
            cr.stroke()
        elif key in ("vol_up", "vol_down"):
            cr.move_to(cx - 6.5, cy - 2.3)
            cr.line_to(cx - 4.0, cy - 2.3)
            cr.line_to(cx - 0.5, cy - 5.3)
            cr.line_to(cx - 0.5, cy + 5.3)
            cr.line_to(cx - 4.0, cy + 2.3)
            cr.line_to(cx - 6.5, cy + 2.3)
            cr.close_path()
            cr.fill()
            cr.move_to(cx + 2.4, cy)
            cr.line_to(cx + 7.2, cy)
            if key == "vol_up":
                cr.move_to(cx + 4.8, cy - 2.4)
                cr.line_to(cx + 4.8, cy + 2.4)
            cr.stroke()
        elif key == "notif":
            cr.arc(cx, cy - 1.5, 4.3, math.pi, 0.0)
            cr.line_to(cx + 5.2, cy + 3.4)
            cr.line_to(cx - 5.2, cy + 3.4)
            cr.close_path()
            cr.fill()
            cr.arc(cx, cy + 4.4, 1.5, 0, math.pi)
            cr.fill()
        elif key == "screenshot":
            rounded_rect_path(cr, cx - 6.8, cy - 4.2, 13.6, 9.2, 1.8)
            cr.fill()
            cr.rectangle(cx - 2.6, cy - 6.0, 5.2, 2.2)
            cr.fill()
            cr.set_operator(cairo.OPERATOR_CLEAR)
            cr.arc(cx, cy + 0.5, 2.6, 0, 2 * math.pi)
            cr.fill()
            cr.set_operator(cairo.OPERATOR_OVER)
            cr.arc(cx, cy + 0.5, 1.4, 0, 2 * math.pi)
            cr.fill()
        elif key == "record":
            cr.arc(cx, cy, 7.6, 0, 2 * math.pi)
            cr.set_source_rgba(0.95, 0.96, 0.98, 0.95)
            cr.set_line_width(1.3)
            cr.stroke()
            cr.set_source_rgba(0.93, 0.19, 0.19, 1.0)
            if self.recording:
                rounded_rect_path(cr, cx - 3.6, cy - 3.6, 7.2, 7.2, 1.4)
            else:
                cr.arc(cx, cy, 5.2, 0, 2 * math.pi)
            cr.fill()
        elif key == "rotate":
            cr.arc(cx, cy, 5.4, -math.pi * 0.15, math.pi * 1.45)
            cr.stroke()
            ax = cx + 5.4 * math.cos(-math.pi * 0.15)
            ay = cy + 5.4 * math.sin(-math.pi * 0.15)
            cr.move_to(ax - 3.6, ay - 0.8)
            cr.line_to(ax, ay + 0.4)
            cr.line_to(ax - 0.4, ay - 3.8)
            cr.stroke()
        elif key == "frame":
            rounded_rect_path(cr, cx - 4.4, cy - 6.8, 8.8, 13.6, 2.0)
            cr.stroke()
            cr.arc(cx, cy - 4.8, 0.9, 0, 2 * math.pi)
            cr.fill()
        elif key == "more":
            for dx in (-4.8, 0.0, 4.8):
                cr.arc(cx + dx, cy, 1.4, 0, 2 * math.pi)
                cr.fill()
        elif key == "minimize":
            cr.move_to(cx - 5.0, cy)
            cr.line_to(cx + 5.0, cy)
            cr.stroke()
        elif key == "close":
            cr.move_to(cx - 4.2, cy - 4.2)
            cr.line_to(cx + 4.2, cy + 4.2)
            cr.move_to(cx + 4.2, cy - 4.2)
            cr.line_to(cx - 4.2, cy + 4.2)
            cr.stroke()
        cr.restore()


# ---------------------------------------------------------------------------
# Ventana principal de marco PNG (Handset) + scrcpy oficial
# ---------------------------------------------------------------------------


class PhoneMirrorWindow(Gtk.Window):
    TOOLBAR_GAP = 10

    def __init__(
        self,
        args: argparse.Namespace,
        specs: PhoneSpecs,
        scrcpy_bin: str,
        adb_client: AdbClient,
        x11: X11Bridge,
        settings: dict[str, object],
        devices: list[mf.Device],
    ) -> None:
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.args = args
        self.specs = specs
        self.scrcpy_bin = scrcpy_bin
        self.adb = adb_client
        self.x11 = x11
        self.settings = settings
        self.devices = devices

        self.frame_key = args.frame if args.frame else str(settings.get("frame", "auto"))
        self.bezel = resolve_bezel(self.frame_key, specs, devices)
        self.show_toolbar = (
            args.toolbar if args.toolbar is not None else bool(settings.get("show_toolbar", True))
        )
        self.always_on_top = (
            args.always_on_top
            if args.always_on_top is not None
            else bool(settings.get("always_on_top", True))
        )

        self.unique_title = f"phone-mirror-{os.getpid()}"
        self.scrcpy_proc: subprocess.Popen[bytes] | None = None
        self.scrcpy_xid: int | None = None
        self.record_proc: subprocess.Popen[bytes] | None = None
        self.record_path: str | None = None
        self.last_capture_path: str | None = None
        self.user_apps: list[str] = []
        self.last_geom: tuple[int, int, int, int] | None = None
        self.poll_attempts = 0
        self._closing = False
        self._dragging = False
        self._drag_start_ptr = (0.0, 0.0)
        self._drag_start_scrcpy = (0, 0)
        self._log_file = None

        self._scaled_surface: cairo.ImageSurface | None = None
        self._hole_scaled = (0, 0, 0, 0)
        self._total_w = 0
        self._total_h = 0
        self._screen_r_px = 32
        self._landscape = False

        # Tamaño inicial (429x960 = 2.0x supersampling exacto de 858x1920)
        if args.screen_height:
            self.screen_h = int(args.screen_height)
            self.screen_w = int(round(self.screen_h * specs.width / specs.height))
        else:
            self.screen_w = int(args.screen_width)
            self.screen_h = int(round(self.screen_w * specs.height / specs.width))
        self.screen_w += self.screen_w % 2
        self.screen_h += self.screen_h % 2

        self._rebuild_scaled_frame(self.screen_w, self.screen_h)

        # Posición inicial
        display = Gdk.Display.get_default()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        self.workarea = monitor.get_workarea() if monitor else Gdk.Rectangle()
        toolbar_reserve = 56 if self.show_toolbar else 0
        saved_x = settings.get("x")
        saved_y = settings.get("y")
        if args.x is not None:
            self.init_screen_x = int(args.x)
        elif isinstance(saved_x, int):
            self.init_screen_x = max(
                self.workarea.x + 12,
                min(saved_x, self.workarea.x + self.workarea.width - self.screen_w - 12),
            )
        else:
            self.init_screen_x = self.workarea.x + self.workarea.width - self.screen_w - toolbar_reserve - 44
        if args.y is not None:
            self.init_screen_y = int(args.y)
        elif isinstance(saved_y, int):
            self.init_screen_y = max(
                self.workarea.y + 12,
                min(saved_y, self.workarea.y + self.workarea.height - self.screen_h - 12),
            )
        else:
            self.init_screen_y = self.workarea.y + max(16, (self.workarea.height - self.screen_h) // 2)

        self.set_title(f"{specs.model} — Phone Mirror")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_app_paintable(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_keep_above(self.always_on_top)
        self.set_default_size(self._total_w, self._total_h)
        self.set_size_request(self._total_w, self._total_h)
        visual = self.get_screen().get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)

        self.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_button_press)
        self.connect("button-release-event", self._on_button_release)
        self.connect("motion-notify-event", self._on_motion)
        self.connect("destroy", self._on_destroy)

        self.toolbar = ToolbarWindow(self)
        threading.Thread(target=self._fetch_apps_bg, daemon=True).start()

    def _fetch_apps_bg(self) -> None:
        self.user_apps = self.adb.list_user_apps()

    def _rebuild_scaled_frame(self, sw: int, sh: int) -> None:
        self.screen_w = sw
        self.screen_h = sh
        self._landscape = sw > sh

        if self.bezel.pil_portrait is None:
            self._scaled_surface = None
            self._hole_scaled = (0, 0, sw, sh)
            self._total_w = sw
            self._total_h = sh
            self._screen_r_px = 14
            return

        src_img = self.bezel.pil_portrait
        hx, hy, hw, hh = self.bezel.hole
        if self._landscape:
            src_img = src_img.rotate(-90, expand=True)
            hx, hy, hw, hh = self.bezel.img_h - (hy + hh), hx, hh, hw

        sx = sw / float(hw)
        sy = sh / float(hh)
        tw = max(sw, int(round(src_img.width * sx)))
        th = max(sh, int(round(src_img.height * sy)))
        scaled = src_img.resize((tw, th), Image.LANCZOS)
        self._scaled_surface = pil_to_cairo_surface(scaled)
        self._hole_scaled = (int(round(hx * sx)), int(round(hy * sy)), sw, sh)
        self._total_w = tw
        self._total_h = th
        self._screen_r_px = max(8, int(round(self.bezel.corner_radius * min(sx, sy))))

    def _apply_input_shape(self) -> None:
        """Solo el bisel opaco recibe clics; el hueco transparente de la pantalla es 100% click-through."""
        gdk_win = self.get_window()
        if gdk_win is None:
            return
        if self.bezel.pil_portrait is None:
            gdk_win.input_shape_combine_region(cairo.Region(), 0, 0)
            return
        hx, hy, hw, hh = self._hole_scaled
        # Aproximación limpia del borde visible (excluyendo el margen de sombra exterior)
        margin_px = int(round(70 * (hw / float(self.bezel.hole[2]))))
        ox = max(0, margin_px - 6)
        oy = max(0, margin_px - 6)
        ow = min(self._total_w - ox, self._total_w - 2 * ox)
        oh = min(self._total_h - oy, self._total_h - 2 * oy)
        outer = cairo.Region(rounded_scanline_rects(ox, oy, ow, oh, self._screen_r_px + 12))
        inner = cairo.Region(rounded_scanline_rects(hx, hy, hw, hh, self._screen_r_px))
        outer.subtract(inner)
        gdk_win.input_shape_combine_region(outer, 0, 0)

    def _sync_positions(self, rx: int, ry: int) -> None:
        hx, hy, hw, hh = self._hole_scaled
        fx = rx - hx
        fy = ry - hy
        self.move(fx, fy)

        if self.show_toolbar and self.toolbar.get_visible():
            right_x = fx + self._total_w + self.TOOLBAR_GAP
            if right_x + self.toolbar.w > self.workarea.x + self.workarea.width - 4:
                tx = fx - self.TOOLBAR_GAP - self.toolbar.w
            else:
                tx = right_x
            ty = ry + (hh - self.toolbar.h) // 2
            ty = max(self.workarea.y + 6, min(ty, self.workarea.y + self.workarea.height - self.toolbar.h - 6))
            self.toolbar.move(tx, ty)

    def _apply_frame_key(self, key: str, toast: bool = True) -> None:
        self.frame_key = key
        self.settings["frame"] = key
        save_settings(self.settings)
        self.bezel = resolve_bezel(key, self.specs, self.devices)

        if self.scrcpy_xid is None or self.last_geom is None:
            return
        rx, ry, rw, rh = self.last_geom
        self._rebuild_scaled_frame(rw, rh)
        self.set_size_request(self._total_w, self._total_h)
        self.resize(self._total_w, self._total_h)
        inset = 2 if self.bezel.pil_portrait is not None else 0
        self.x11.clip_rounded_corners(self.scrcpy_xid, rw, rh, max(1, self._screen_r_px - inset))
        self._apply_input_shape()
        self._sync_positions(rx, ry)
        self.queue_draw()
        if toast:
            self._show_toast(f"Marco: {self.bezel.label}")

    def _frame_cycle_keys(self) -> list[str]:
        return ["auto"] + [fid for fid, _d, _c, _cols in mf.all_frame_entries(self.devices)] + ["none"]

    def _cycle_frame(self) -> None:
        keys = self._frame_cycle_keys()
        cur = self.frame_key if self.frame_key in keys else "auto"
        nxt = keys[(keys.index(cur) + 1) % len(keys)]
        self._apply_frame_key(nxt)

    def _toggle_toolbar(self) -> None:
        self.show_toolbar = not self.show_toolbar
        self.settings["show_toolbar"] = self.show_toolbar
        save_settings(self.settings)
        if self.show_toolbar:
            self.toolbar.show_all()
            if self.scrcpy_xid is not None:
                gdk_tb = self.toolbar.get_window()
                if isinstance(gdk_tb, GdkX11.X11Window):
                    tb_xid = int(gdk_tb.get_xid())
                    self.x11.set_transient_for(tb_xid, self.scrcpy_xid)
                    self.x11.raise_window(tb_xid)
            if self.last_geom is not None:
                self._sync_positions(self.last_geom[0], self.last_geom[1])
        else:
            self.toolbar.hide()

    def _minimize(self) -> None:
        if self.scrcpy_xid is None:
            return
        self.hide()
        self.toolbar.hide()
        self.x11.iconify_window(self.scrcpy_xid)

    def _toggle_always_on_top(self, enabled: bool) -> None:
        if enabled == self.always_on_top:
            return
        self.always_on_top = enabled
        self.settings["always_on_top"] = enabled
        save_settings(self.settings)
        self.set_keep_above(enabled)
        self.toolbar.set_keep_above(enabled)
        if self.scrcpy_xid is not None:
            self.x11.set_always_on_top(self.scrcpy_xid, enabled)
            gdk_win = self.get_window()
            if isinstance(gdk_win, GdkX11.X11Window):
                self.x11.raise_window(int(gdk_win.get_xid()))
            if self.show_toolbar:
                gdk_tb = self.toolbar.get_window()
                if isinstance(gdk_tb, GdkX11.X11Window):
                    self.x11.raise_window(int(gdk_tb.get_xid()))
        self._show_toast("Siempre encima: activado" if enabled else "Siempre encima: desactivado")

    def _restore_overlays(self, rx: int, ry: int) -> None:
        self.show()
        self.deiconify()
        self.set_keep_above(self.always_on_top)
        gdk_win = self.get_window()
        if self.scrcpy_xid is not None and isinstance(gdk_win, GdkX11.X11Window):
            ov_xid = int(gdk_win.get_xid())
            self.x11.set_transient_for(ov_xid, self.scrcpy_xid)
            self.x11.raise_window(ov_xid)
        self._apply_input_shape()
        if self.show_toolbar:
            self.toolbar.show_all()
            self.toolbar.deiconify()
            self.toolbar.set_keep_above(self.always_on_top)
            gdk_tb = self.toolbar.get_window()
            if self.scrcpy_xid is not None and isinstance(gdk_tb, GdkX11.X11Window):
                tb_xid = int(gdk_tb.get_xid())
                self.x11.set_transient_for(tb_xid, self.scrcpy_xid)
                self.x11.raise_window(tb_xid)
        self._sync_positions(rx, ry)

    def _show_toast(self, text: str, open_path: str | None = None, duration_ms: int = 2400) -> None:
        toast = ToastWindow(text, open_path=open_path)
        if self.last_geom is not None:
            rx, ry, rw, rh = self.last_geom
            cx, cy = rx + rw // 2, ry + rh - 38
        else:
            cx = self.workarea.x + self.workarea.width // 2
            cy = self.workarea.y + self.workarea.height - 80
        toast.show_centered_at(cx, cy, duration_ms=duration_ms)

    def _take_screenshot(self) -> None:
        ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        save_path = PICTURES_DIR / f"phone_{ts}.png"
        bezel = self.bezel

        def _worker() -> None:
            try:
                png = self.adb.screencap_png()
                render_framed_screenshot(png, bezel, save_path)
                GLib.idle_add(self._on_screenshot_done, save_path, None)
            except Exception as exc:
                GLib.idle_add(self._on_screenshot_done, None, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_screenshot_done(self, save_path: Path | None, err: str | None) -> bool:
        if err or save_path is None:
            self._show_toast("Error al capturar pantalla")
            return False
        self.last_capture_path = str(save_path)
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file(str(save_path))
            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_image(pb)
            cb.store()
        except Exception:
            pass
        self._show_toast("Captura guardada (clic para abrir)", open_path=str(save_path), duration_ms=3400)
        return False

    def _toggle_recording(self) -> None:
        if self.record_proc is not None and self.record_proc.poll() is None:
            self.record_proc.send_signal(signal.SIGINT)
            proc = self.record_proc
            path = self.record_path
            self.record_proc = None
            self.toolbar.recording = False
            self.toolbar.queue_draw()

            def _wait() -> None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                GLib.idle_add(self._on_recording_saved, path)

            threading.Thread(target=_wait, daemon=True).start()
            return

        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin or self.last_geom is None:
            self._show_toast("ffmpeg no disponible")
            return

        VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        out_path = str(VIDEOS_DIR / f"phone_{ts}.mp4")

        rx, ry, rw, rh = self.last_geom
        hx, hy, _hw, _hh = self._hole_scaled
        x0 = max(0, rx - hx)
        y0 = max(0, ry - hy)
        cw = self._total_w - (self._total_w % 2)
        ch = self._total_h - (self._total_h % 2)
        display_env = os.environ.get("DISPLAY", ":0")

        cmd = [
            ffmpeg_bin, "-y", "-f", "x11grab", "-framerate", "30",
            "-video_size", f"{cw}x{ch}", "-i", f"{display_env}+{x0},{y0}",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", out_path,
        ]
        try:
            self.record_proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            self.record_path = out_path
            self.toolbar.recording = True
            self.toolbar.queue_draw()
            self._show_toast("Grabando… pulsa ■ para detener")
        except Exception:
            self.record_proc = None
            self._show_toast("No se pudo iniciar grabación")

    def _on_recording_saved(self, path: str | None) -> bool:
        if path and os.path.isfile(path):
            self.last_capture_path = path
            self._show_toast("Video guardado (clic para abrir)", open_path=path, duration_ms=3400)
        return False

    def handle_toolbar_action(self, key: str, event: Gdk.EventButton) -> None:
        if key == "back":
            self.adb.keyevent("KEYCODE_BACK")
        elif key == "home":
            self.adb.keyevent("KEYCODE_HOME")
        elif key == "recents":
            self.adb.keyevent("KEYCODE_APP_SWITCH")
        elif key == "power":
            self.adb.keyevent("KEYCODE_POWER")
        elif key == "vol_up":
            self.adb.keyevent("KEYCODE_VOLUME_UP")
        elif key == "vol_down":
            self.adb.keyevent("KEYCODE_VOLUME_DOWN")
        elif key == "notif":
            self.adb.expand_notifications()
        elif key == "screenshot":
            self._take_screenshot()
        elif key == "record":
            self._toggle_recording()
        elif key == "rotate":
            self.adb.toggle_rotation()
        elif key == "frame":
            self._cycle_frame()
        elif key == "more":
            self._show_context_menu(event)
        elif key == "minimize":
            self._minimize()
        elif key == "close":
            self.close()

    def _show_context_menu(self, event: Gdk.EventButton) -> None:
        menu = Gtk.Menu()

        # Submenú de modelos / marcos agrupados por dispositivo
        frame_root = Gtk.MenuItem(label="Modelo / Marco")
        frame_sub = Gtk.Menu()

        auto_item = Gtk.CheckMenuItem(label=f"Auto ({self.specs.model})")
        auto_item.set_draw_as_radio(True)
        auto_item.set_active(self.frame_key == "auto")
        auto_item.connect("toggled", self._on_menu_frame, "auto")
        frame_sub.append(auto_item)
        frame_sub.append(Gtk.SeparatorMenuItem())

        for dev in self.devices:
            dev_root = Gtk.MenuItem(label=dev.label)
            dev_sub = Gtk.Menu()
            for colour in dev.colours:
                fid = colour if dev.id == "classic" else f"{dev.id}-{colour}"
                it = Gtk.CheckMenuItem(label=colour.capitalize())
                it.set_draw_as_radio(True)
                it.set_active(self.frame_key == fid)
                it.connect("toggled", self._on_menu_frame, fid)
                dev_sub.append(it)
            dev_root.set_submenu(dev_sub)
            frame_sub.append(dev_root)

        frame_sub.append(Gtk.SeparatorMenuItem())
        none_item = Gtk.CheckMenuItem(label="Sin marco (solo pantalla)")
        none_item.set_draw_as_radio(True)
        none_item.set_active(self.frame_key == "none")
        none_item.connect("toggled", self._on_menu_frame, "none")
        frame_sub.append(none_item)

        frame_root.set_submenu(frame_sub)
        menu.append(frame_root)

        if self.user_apps:
            apps_root = Gtk.MenuItem(label="Abrir app")
            apps_sub = Gtk.Menu()
            for pkg in self.user_apps[:30]:
                label = pkg.split(".")[-1].replace("_", " ").title()
                it = Gtk.MenuItem(label=f"{label}  ({pkg})")
                it.connect("activate", lambda _w, p=pkg: self.adb.launch_app(p))
                apps_sub.append(it)
            apps_root.set_submenu(apps_sub)
            menu.append(apps_root)

        tb_item = Gtk.CheckMenuItem(label="Mostrar barra lateral")
        tb_item.set_active(self.show_toolbar)
        tb_item.connect("toggled", lambda _w: self._toggle_toolbar())
        menu.append(tb_item)

        top_item = Gtk.CheckMenuItem(label="Siempre encima")
        top_item.set_active(self.always_on_top)
        top_item.connect("toggled", lambda item: self._toggle_always_on_top(item.get_active()))
        menu.append(top_item)

        menu.append(Gtk.SeparatorMenuItem())

        ss_item = Gtk.MenuItem(label="Captura con marco")
        ss_item.connect("activate", lambda _w: self._take_screenshot())
        menu.append(ss_item)

        rec_item = Gtk.MenuItem(label="Detener grabación" if self.toolbar.recording else "Grabar video MP4")
        rec_item.connect("activate", lambda _w: self._toggle_recording())
        menu.append(rec_item)

        if self.last_capture_path and os.path.exists(self.last_capture_path):
            open_last = Gtk.MenuItem(label="Abrir última captura")
            open_last.connect(
                "activate",
                lambda _w: subprocess.Popen(["xdg-open", self.last_capture_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
            )
            menu.append(open_last)

        folder_item = Gtk.MenuItem(label="Abrir carpeta de capturas")
        folder_item.connect("activate", self._open_captures_folder)
        menu.append(folder_item)

        menu.append(Gtk.SeparatorMenuItem())
        about = Gtk.MenuItem(label=f"Acerca de · v{APP_VERSION} ({self.specs.model})")
        about.connect(
            "activate",
            lambda _w: self._show_toast("Basado en Handset frames (Apache-2.0) + scrcpy oficial"),
        )
        menu.append(about)

        min_item = Gtk.MenuItem(label="Minimizar")
        min_item.connect("activate", lambda _w: self._minimize())
        menu.append(min_item)

        close_item = Gtk.MenuItem(label="Cerrar espejo")
        close_item.connect("activate", lambda _w: self.close())
        menu.append(close_item)

        menu.show_all()
        menu.popup_at_pointer(event)

    def _on_menu_frame(self, item: Gtk.CheckMenuItem, key: str) -> None:
        if item.get_active() and key != self.frame_key:
            self._apply_frame_key(key)

    def _open_captures_folder(self, _w: Gtk.MenuItem) -> None:
        PICTURES_DIR.mkdir(parents=True, exist_ok=True)
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(PICTURES_DIR)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _on_motion(self, _w: Gtk.Widget, ev: Gdk.EventMotion) -> bool:
        if self._dragging and self.scrcpy_xid is not None:
            dx = int(round(ev.x_root - self._drag_start_ptr[0]))
            dy = int(round(ev.y_root - self._drag_start_ptr[1]))
            nx = self._drag_start_scrcpy[0] + dx
            ny = self._drag_start_scrcpy[1] + dy
            self.x11.move_window(self.scrcpy_xid, nx, ny)
            self._sync_positions(nx, ny)
            return True
        return False

    def _on_button_press(self, _w: Gtk.Widget, ev: Gdk.EventButton) -> bool:
        if ev.button == 1 and self.scrcpy_xid is not None:
            geom = self.x11.get_window_geometry_root(self.scrcpy_xid)
            if geom is not None:
                self._dragging = True
                self._drag_start_ptr = (ev.x_root, ev.y_root)
                self._drag_start_scrcpy = (geom[0], geom[1])
                return True
        elif ev.button == 3:
            self._show_context_menu(ev)
            return True
        return False

    def _on_button_release(self, _w: Gtk.Widget, ev: Gdk.EventButton) -> bool:
        if ev.button == 1 and self._dragging:
            self._dragging = False
            if self.scrcpy_xid is not None:
                geom = self.x11.get_window_geometry_root(self.scrcpy_xid)
                if geom is not None:
                    self.settings["x"] = geom[0]
                    self.settings["y"] = geom[1]
                    save_settings(self.settings)
            return True
        return False

    def _on_draw(self, _w: Gtk.Widget, cr: cairo.Context) -> bool:
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        if self._scaled_surface is not None:
            cr.set_operator(cairo.OPERATOR_OVER)
            cr.set_source_surface(self._scaled_surface, 0, 0)
            cr.paint()
        return False

    def start_scrcpy(self) -> None:
        cmd = [
            self.scrcpy_bin,
            "--window-borderless",
            f"--window-title={self.unique_title}",
            f"--window-width={self.screen_w}",
            f"--window-height={self.screen_h}",
            f"--window-x={self.init_screen_x}",
            f"--window-y={self.init_screen_y}",
            f"--max-size={self.args.max_size}",
            f"--video-bit-rate={self.args.bitrate}",
        ]
        if self.always_on_top:
            cmd.append("--always-on-top")
        if self.adb.serial:
            cmd.append(f"--serial={self.adb.serial}")
        if self.args.no_audio:
            cmd.append("--no-audio")
        if self.args.stay_awake:
            cmd.append("--stay-awake")
        if self.args.turn_screen_off:
            cmd.append("--turn-screen-off")
        if self.args.codec:
            cmd.append(f"--video-codec={self.args.codec}")
        if self.args.encoder:
            cmd.append(f"--video-encoder={self.args.encoder}")
        if self.args.max_fps:
            cmd.append(f"--max-fps={self.args.max_fps}")

        env = os.environ.copy()
        env["ADB"] = self.adb.adb_bin
        log_path = os.environ.get("PHONE_MIRROR_LOG", "/tmp/scrcpy-frame.log")
        self._log_file = open(log_path, "wb")
        self.scrcpy_proc = subprocess.Popen(
            cmd, env=env, stdin=subprocess.DEVNULL, stdout=self._log_file, stderr=subprocess.STDOUT
        )
        GLib.timeout_add(60, self._poll_scrcpy_window)

    def _poll_scrcpy_window(self) -> bool:
        if self._closing:
            return False
        if self.scrcpy_proc is not None and self.scrcpy_proc.poll() is not None:
            print("scrcpy terminó antes de abrir la ventana. Revisa /tmp/scrcpy-frame.log", file=sys.stderr)
            self.close()
            return False

        xid = self.x11.find_window_by_title(self.unique_title, wm_class="scrcpy")
        if xid is None:
            self.poll_attempts += 1
            if self.poll_attempts > 180:
                print("Tiempo agotado esperando la ventana de scrcpy.", file=sys.stderr)
                self.close()
                return False
            return True

        geom = self.x11.get_window_geometry_root(xid)
        if geom is None:
            return True

        rx, ry, rw, rh, _vis = geom
        self.scrcpy_xid = xid
        self._rebuild_scaled_frame(rw, rh)
        self.set_size_request(self._total_w, self._total_h)
        self.resize(self._total_w, self._total_h)
        inset = 2 if self.bezel.pil_portrait is not None else 0
        self.x11.clip_rounded_corners(xid, rw, rh, max(1, self._screen_r_px - inset))
        self.last_geom = (rx, ry, rw, rh)

        self.show_all()
        gdk_win = self.get_window()
        if isinstance(gdk_win, GdkX11.X11Window):
            ov_xid = int(gdk_win.get_xid())
            self.x11.set_transient_for(ov_xid, xid)
            self.x11.raise_window(ov_xid)
        self._apply_input_shape()

        if self.show_toolbar:
            self.toolbar.show_all()
            gdk_tb = self.toolbar.get_window()
            if isinstance(gdk_tb, GdkX11.X11Window):
                tb_xid = int(gdk_tb.get_xid())
                self.x11.set_transient_for(tb_xid, xid)
                self.x11.raise_window(tb_xid)

        self._sync_positions(rx, ry)
        self.queue_draw()
        GLib.timeout_add(30, self._sync_loop)
        return False

    def _sync_loop(self) -> bool:
        if self._closing:
            return False
        if self.scrcpy_proc is not None and self.scrcpy_proc.poll() is not None:
            self.close()
            return False
        if self.scrcpy_xid is None:
            return False

        geom = self.x11.get_window_geometry_root(self.scrcpy_xid)
        if geom is None:
            self.close()
            return False

        rx, ry, rw, rh, visible = geom
        if not visible:
            if self.get_visible():
                self.hide()
            if self.toolbar.get_visible():
                self.toolbar.hide()
            return True
        if not self.get_visible():
            self._restore_overlays(rx, ry)
        elif self.show_toolbar and not self.toolbar.get_visible():
            self.toolbar.show_all()
            self.toolbar.set_keep_above(self.always_on_top)
            gdk_tb = self.toolbar.get_window()
            if isinstance(gdk_tb, GdkX11.X11Window):
                tb_xid = int(gdk_tb.get_xid())
                self.x11.set_transient_for(tb_xid, self.scrcpy_xid)
                self.x11.raise_window(tb_xid)
            self._sync_positions(rx, ry)

        if not self._dragging and (rx, ry, rw, rh) != self.last_geom:
            resized = self.last_geom is None or (rw, rh) != (self.last_geom[2], self.last_geom[3])
            if resized:
                self._rebuild_scaled_frame(rw, rh)
                self.set_size_request(self._total_w, self._total_h)
                self.resize(self._total_w, self._total_h)
                inset = 2 if self.bezel.pil_portrait is not None else 0
                self.x11.clip_rounded_corners(self.scrcpy_xid, rw, rh, max(1, self._screen_r_px - inset))
                self._apply_input_shape()
                self.queue_draw()
            self._sync_positions(rx, ry)
            self.last_geom = (rx, ry, rw, rh)
        return True

    def _on_destroy(self, _widget: Gtk.Widget) -> None:
        self._closing = True
        if self.record_proc is not None and self.record_proc.poll() is None:
            self.record_proc.send_signal(signal.SIGINT)
            try:
                self.record_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.record_proc.kill()
        self.toolbar.destroy()
        if self.scrcpy_proc is not None and self.scrcpy_proc.poll() is None:
            self.scrcpy_proc.terminate()
            try:
                self.scrcpy_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.scrcpy_proc.kill()
        if self._log_file:
            try:
                self._log_file.close()
            except Exception:
                pass
        self.x11.close()
        Gtk.main_quit()


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Phone Mirror ligero estilo Handset (frames escalables por modelo + scrcpy oficial)."
    )
    p.add_argument("--list-frames", action="store_true", help="Listar todos los modelos y marcos disponibles.")
    p.add_argument("--serial", "-s", help="Serial ADB del dispositivo.")
    p.add_argument("--frame", "-f", help="Marco a usar (auto, honor-x8b-midnight, obsidian, island-titanium, none, ...).")
    p.add_argument("--max-size", "-m", type=int, default=1920, help="Resolución máx. de scrcpy (default: 1920).")
    p.add_argument("--bitrate", "-b", default="16M", help="Bitrate de video (default: 16M).")
    p.add_argument("--codec", help="Códec de video (ej. h264, h265).")
    p.add_argument("--encoder", help="Encoder MediaCodec específico.")
    p.add_argument("--max-fps", type=int, help="FPS máximo.")
    p.add_argument("--screen-width", type=int, default=429, help="Ancho visual de pantalla (default: 429 = 2x de 858).")
    p.add_argument("--screen-height", type=int, help="Alto visual de pantalla en px.")
    p.add_argument("--x", type=int, help="Posición X inicial.")
    p.add_argument("--y", type=int, help="Posición Y inicial.")
    p.add_argument("--toolbar", dest="toolbar", action="store_true", default=None, help="Mostrar barra lateral.")
    p.add_argument("--no-toolbar", dest="toolbar", action="store_false", help="Ocultar barra lateral.")
    p.add_argument("--always-on-top", dest="always_on_top", action="store_true", default=None)
    p.add_argument("--no-always-on-top", dest="always_on_top", action="store_false")
    p.add_argument("--no-audio", action="store_true", default=True)
    p.add_argument("--audio", dest="no_audio", action="store_false", help="Activar audio del celular.")
    p.add_argument("--stay-awake", "-w", action="store_true", default=False)
    p.add_argument("--turn-screen-off", "-S", action="store_true", default=False)
    p.add_argument("--version", action="version", version=f"phone-mirror {APP_VERSION} (frames v{mf.GENERATOR_VERSION})")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    devices = mf.load_devices()
    if args.list_frames:
        print("auto                   Detecta el modelo conectado (Honor X8b -> honor-x8b-midnight)")
        for fid, dev, _col, _cols in mf.all_frame_entries(devices):
            models = f" [{', '.join(dev.models)}]" if dev.models else ""
            print(f"{fid:22} {dev.label}{models}")
        print("none                   Sin marco (solo pantalla)")
        return 0

    if os.environ.get("XDG_SESSION_TYPE") == "wayland" and not os.environ.get("DISPLAY"):
        print("Phone Mirror requiere X11/XWayland.", file=sys.stderr)
        return 1

    home = os.path.expanduser("~")
    adb_bin = resolve_bin(
        os.environ.get("ADB"),
        [os.path.join(home, "Android", "Sdk", "platform-tools", "adb")],
        "adb",
    )
    scrcpy_bin = resolve_bin(
        os.environ.get("SCRCPY"),
        [os.path.join(home, ".local", "bin", "scrcpy")],
        "scrcpy",
    )

    GLib.set_prgname("phone-mirror")
    settings = load_settings()
    adb = AdbClient(adb_bin, args.serial)
    specs = adb.detect_specs()
    x11 = X11Bridge()
    win = PhoneMirrorWindow(args, specs, scrcpy_bin, adb, x11, settings, devices)

    def _handle_sig(_sig: int, _frame: object) -> None:
        GLib.idle_add(win.close)

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    win.start_scrcpy()
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
