#!/usr/bin/env python3
"""Generador bajo demanda de marcos de teléfono PNG + metadatos .frame.

Basado en `frames/make_frames.py` de Handset (https://github.com/davidamunga/handset),
licencia Apache-2.0. Adaptado para:
- Leer perfiles declarativos desde `devices.json` (+ `~/.config/phone-mirror/devices.json`).
- Soportar recortes reales por coordenadas (`cutout: "pill"`, ej. Honor X8b / Magic Capsule)
  y cualquier modelo Android nuevo sin editar código.
- Generar cada frame bajo demanda en caché para mantener la instalación ultra ligera.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

GENERATOR_VERSION = 1
SS = 3  # supersampling factor (misma calidad que Handset)
MARGIN = 70  # margen transparente para botones y sombra

BASE_DIR = Path(__file__).resolve().parent
SYSTEM_CATALOG = (
    BASE_DIR.parent / "devices.json"
    if (BASE_DIR.parent / "devices.json").is_file()
    else BASE_DIR / "devices.json"
)
USER_CATALOG = Path(os.path.expanduser("~/.config/phone-mirror/devices.json"))
CACHE_DIR = Path(os.path.expanduser("~/.cache/phone-mirror/frames"))


@dataclass
class Device:
    id: str
    label: str
    screen: tuple[int, int]
    radius: int
    bezel: tuple[int, int, int, int]
    rail: int
    cutout: str = "none"  # none | punch | pill | island | notch | drop | home | tablet | fold | flip | rugged-top
    cutout_rect: tuple[int, int, int, int] | None = None
    buttons: tuple[tuple[str, int, int], ...] = (("r", 520, 170), ("r", 800, 300))
    body_inset: int = 8
    body_radius: int = 0
    rugged: bool = False
    models: tuple[str, ...] = ()
    colours: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = field(
        default_factory=dict
    )


def _parse_device(raw: dict) -> Device:
    colours = {}
    for cname, cols in raw.get("colours", {}).items():
        colours[cname] = (tuple(cols[0]), tuple(cols[1]), tuple(cols[2]))
    cr = raw.get("cutout_rect")
    cutout_rect = tuple(cr) if isinstance(cr, list) and len(cr) == 4 else None
    return Device(
        id=str(raw["id"]),
        label=str(raw.get("label", raw["id"])),
        screen=(int(raw["screen"][0]), int(raw["screen"][1])),
        radius=int(raw.get("radius", 96)),
        bezel=tuple(int(v) for v in raw.get("bezel", [24, 24, 24, 24])),
        rail=int(raw.get("rail", 14)),
        cutout=str(raw.get("cutout", "punch")),
        cutout_rect=cutout_rect,
        buttons=tuple((str(b[0]), int(b[1]), int(b[2])) for b in raw.get("buttons", [])),
        body_inset=int(raw.get("body_inset", 8)),
        body_radius=int(raw.get("body_radius", 0)),
        rugged=bool(raw.get("rugged", False)),
        models=tuple(str(m) for m in raw.get("models", [])),
        colours=colours,
    )


def load_devices() -> list[Device]:
    """Carga el catálogo base y fusiona/sobrescribe con ~/.config/phone-mirror/devices.json."""
    by_id: dict[str, Device] = {}
    for path in (SYSTEM_CATALOG, USER_CATALOG):
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        for raw in data.get("devices", []):
            dev = _parse_device(raw)
            by_id[dev.id] = dev
    return list(by_id.values())


def all_frame_entries(devices: list[Device] | None = None) -> list[tuple[str, Device, str, tuple]]:
    """Devuelve [(frame_id, device, colour_name, (light, dark, glass)), ...]."""
    devs = devices if devices is not None else load_devices()
    out = []
    for d in devs:
        for colour, cols in d.colours.items():
            fid = colour if d.id == "classic" else f"{d.id}-{colour}"
            out.append((fid, d, colour, cols))
    return out


def match_device_for_model(model: str, devices: list[Device] | None = None) -> Device | None:
    norm = model.strip().upper().replace("_", "-")
    for d in (devices if devices is not None else load_devices()):
        for m in d.models:
            if m.strip().upper().replace("_", "-") == norm:
                return d
    return None


def make_dynamic_device(
    model: str,
    width: int,
    height: int,
    corner_radius: int,
    cutout_rect: tuple[int, int, int, int] | None,
) -> Device:
    """Crea un perfil automático para cualquier celular nuevo no listado en devices.json."""
    slug = "".join(c.lower() if c.isalnum() else "-" for c in model).strip("-") or "generic"
    # Radio circular equivalente al squircle reportado por Android
    rad = max(24, min(int(round(corner_radius * 0.74)), 120)) if corner_radius > 0 else 64
    cutout = "none"
    if cutout_rect and cutout_rect[2] > cutout_rect[0] and cutout_rect[3] > cutout_rect[1]:
        cw = cutout_rect[2] - cutout_rect[0]
        ch = cutout_rect[3] - cutout_rect[1]
        cutout = "pill" if (cw / max(1, ch)) >= 1.25 else "punch"
    is_tablet = (min(width, height) / max(1, max(width, height))) > 0.6
    bezel = (60, 60, 60, 60) if is_tablet else (24, 24, 24, 26)
    return Device(
        id=f"auto-{slug}",
        label=f"{model} (auto)",
        screen=(width, height),
        radius=rad,
        bezel=bezel,
        rail=14,
        cutout="tablet" if is_tablet else cutout,
        cutout_rect=cutout_rect,
        buttons=(("r", int(height * 0.22), int(height * 0.07)), ("r", int(height * 0.33), int(height * 0.13))),
        colours={"obsidian": ((92, 95, 102), (28, 29, 33), (6, 6, 8))},
    )


def _rrect(draw: ImageDraw.ImageDraw, box, r, fill, corners=None) -> None:
    draw.rounded_rectangle(box, radius=r, fill=fill, corners=corners)


def _vgrad(size: tuple[int, int], top, bottom) -> Image.Image:
    w, h = size
    col = Image.new("RGB", (1, h))
    for y in range(h):
        t = y / max(1, h - 1)
        col.putpixel((0, y), tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
    return col.resize((w, h))


def _luma(c) -> float:
    return 0.3 * c[0] + 0.59 * c[1] + 0.11 * c[2]


def build_frame(
    d: Device,
    light: tuple[int, int, int],
    dark: tuple[int, int, int],
    glass_col: tuple[int, int, int],
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Renderiza el bisel PNG + rectángulo del hueco (x, y, w, h) — algoritmo de Handset."""
    s = SS
    sw, sh = d.screen
    bl, bt, br, bb = d.bezel
    body_w = sw + bl + br + 2 * d.rail
    body_h = sh + bt + bb + 2 * d.rail
    W, H = body_w + 2 * MARGIN, body_h + 2 * MARGIN
    body_r = d.body_radius or (d.radius + min(d.bezel) + d.rail - d.body_inset)
    bx, by = MARGIN, MARGIN

    img = Image.new("RGBA", (W * s, H * s), (0, 0, 0, 0))

    def layer() -> Image.Image:
        return Image.new("RGBA", img.size, (0, 0, 0, 0))

    # --- sombra suave (idéntica a Handset)
    sh_mask = Image.new("L", img.size, 0)
    _rrect(
        ImageDraw.Draw(sh_mask),
        [bx * s, (by + 14) * s, (bx + body_w) * s, (by + body_h + 14) * s],
        body_r * s,
        150,
    )
    sh_mask = sh_mask.filter(ImageFilter.GaussianBlur(26 * s))
    shadow = layer()
    shadow.putalpha(sh_mask)
    img = Image.alpha_composite(img, shadow)

    # --- botones laterales bajo el rail
    btn = layer()
    bd = ImageDraw.Draw(btn)
    for side, top, length in d.buttons:
        if side == "r":
            x0, x1 = bx + body_w - 6, bx + body_w + 9
        else:
            x0, x1 = bx - 9, bx + 6
        _rrect(bd, [x0 * s, (by + top) * s, x1 * s, (by + top + length) * s], 6 * s, (*dark, 255))
        inner = (
            [x0 * s, (by + top) * s, (x1 - 5) * s, (by + top + length) * s]
            if side == "r"
            else [(x0 + 5) * s, (by + top) * s, x1 * s, (by + top + length) * s]
        )
        _rrect(bd, inner, 5 * s, (*light, 255))
    img = Image.alpha_composite(img, btn)

    # --- rail metálico con gradiente vertical + brillo de borde
    mask = Image.new("L", img.size, 0)
    _rrect(ImageDraw.Draw(mask), [bx * s, by * s, (bx + body_w) * s, (by + body_h) * s], body_r * s, 255)
    grad = _vgrad((body_w * s, body_h * s), light, dark).convert("RGBA")
    rail = layer()
    rail.paste(grad, (bx * s, by * s))
    rail.putalpha(mask)
    img = Image.alpha_composite(img, rail)

    edge = Image.new("L", img.size, 0)
    ed = ImageDraw.Draw(edge)
    _rrect(ed, [bx * s, by * s, (bx + body_w) * s, (by + body_h) * s], body_r * s, 255)
    _rrect(ed, [(bx + 3) * s, (by + 3) * s, (bx + body_w - 3) * s, (by + body_h - 3) * s], max(1, body_r - 3) * s, 0)
    hi = Image.new("RGBA", img.size, (255, 255, 255, 0))
    hi.putalpha(edge.point(lambda v: int(v * 0.35)))
    img = Image.alpha_composite(img, hi)

    # --- rugged bumper
    if d.rugged:
        t = 22
        outer = [bx * s, by * s, (bx + body_w) * s, (by + body_h) * s]
        ring = Image.new("L", img.size, 0)
        _rrect(ImageDraw.Draw(ring), outer, body_r * s, 255)
        _rrect(
            ImageDraw.Draw(ring),
            [(bx + t) * s, (by + t) * s, (bx + body_w - t) * s, (by + body_h - t) * s],
            max(1, body_r - t) * s,
            0,
        )
        rub = layer()
        rub.paste(Image.new("RGBA", img.size, (30, 30, 33, 255)), (0, 0), ring)
        img = Image.alpha_composite(img, rub)
        guards = layer()
        gd = ImageDraw.Draw(guards)
        g = 150
        for gx, gy, corners in (
            (bx, by, (True, False, False, False)),
            (bx + body_w - g, by, (False, True, False, False)),
            (bx, by + body_h - g, (False, False, False, True)),
            (bx + body_w - g, by + body_h - g, (False, False, True, False)),
        ):
            _rrect(gd, [gx * s, gy * s, (gx + g) * s, (gy + g) * s], body_r * s, (44, 44, 48, 255), corners)
        guards.putalpha(ImageChops.multiply(guards.getchannel("A"), ring))
        img = Image.alpha_composite(img, guards)
        scr = layer()
        sd = ImageDraw.Draw(scr)
        for sx_c, sy_c in (
            (bx + 52, by + 52),
            (bx + body_w - 52, by + 52),
            (bx + 52, by + body_h - 52),
            (bx + body_w - 52, by + body_h - 52),
        ):
            sd.ellipse([(sx_c - 11) * s, (sy_c - 11) * s, (sx_c + 11) * s, (sy_c + 11) * s], fill=(150, 152, 158, 255))
            sd.line([(sx_c - 7) * s, sy_c * s, (sx_c + 7) * s, sy_c * s], fill=(50, 50, 54, 255), width=3 * s)
            sd.line([sx_c * s, (sy_c - 7) * s, sx_c * s, (sy_c + 7) * s], fill=(50, 50, 54, 255), width=3 * s)
        img = Image.alpha_composite(img, scr)

    # --- bisel de cristal
    ix, iy = bx + d.rail, by + d.rail
    iw, ih = body_w - 2 * d.rail, body_h - 2 * d.rail
    glass = layer()
    _rrect(
        ImageDraw.Draw(glass),
        [ix * s, iy * s, (ix + iw) * s, (iy + ih) * s],
        max(body_r - d.rail, 4) * s,
        (*glass_col, 255),
    )
    img = Image.alpha_composite(img, glass)

    # --- perforar el hueco transparente de la pantalla
    sx, sy = ix + bl, iy + bt
    hole = Image.new("L", img.size, 255)
    _rrect(ImageDraw.Draw(hole), [sx * s, sy * s, (sx + sw) * s, (sy + sh) * s], d.radius * s, 0)
    img.putalpha(ImageChops.multiply(img.getchannel("A"), hole))

    # --- detalles frontales (cámara, cápsula, notch, sensores)
    det = layer()
    dd = ImageDraw.Draw(det)
    cx = sx + sw // 2
    detail = (46, 46, 52, 255) if _luma(glass_col) < 100 else (206, 206, 210, 255)

    def dot(x, y, r, fill):
        dd.ellipse([(x - r) * s, (y - r) * s, (x + r) * s, (y + r) * s], fill=fill)

    def lens(x, y, r):
        dot(x, y, r + 3, (0, 0, 0, 255))
        dot(x, y, r * 0.52, (20, 26, 48, 255))
        dot(x, y, r * 0.28, (8, 10, 22, 255))
        dot(x - r * 0.3, y - r * 0.35, r * 0.22, (110, 134, 198, 210))

    c = d.cutout
    if c == "punch":
        if d.cutout_rect:
            cx = sx + (d.cutout_rect[0] + d.cutout_rect[2]) // 2
            cy = sy + max(54, (d.cutout_rect[1] + d.cutout_rect[3]) // 2)
        else:
            cy = sy + 62
        lens(cx, cy, 24)
    elif c == "pill":
        # Cápsula frontal tipo Honor X8b (Magic Capsule: cámara 50MP + flash suave frontal)
        if d.cutout_rect:
            cl, ct, cr_x, cb = d.cutout_rect
            box_w = cr_x - cl
            box_h = cb - ct
            cx = sx + (cl + cr_x) // 2
            pw = min(max(150, int(box_w * 0.90)), 220)
            ph = min(max(46, int(box_h * 0.58)), 64)
            py0 = sy + max(18, (box_h - ph) // 2 + ct + 4)
        else:
            pw, ph = 180, 60
            py0 = sy + 28
        py1 = py0 + ph
        cy = (py0 + py1) // 2
        _rrect(dd, [(cx - pw // 2) * s, py0 * s, (cx + pw // 2) * s, py1 * s], (ph // 2) * s, (0, 0, 0, 255))
        # Subtle inner ring for crisp separation on dark status bars
        dd.rounded_rectangle(
            [(cx - pw // 2) * s, py0 * s, (cx + pw // 2) * s, py1 * s],
            radius=(ph // 2) * s,
            outline=(255, 255, 255, 34),
            width=max(1, s),
        )
        # Flash suave frontal (izquierda) + lente principal (derecha)
        dot(cx - pw // 2 + ph // 2 + 4, cy, ph * 0.22, (34, 32, 30, 255))
        dot(cx - pw // 2 + ph // 2 + 4, cy, ph * 0.13, (66, 62, 54, 210))
        lens(cx + pw // 2 - ph // 2 - 4, cy, ph * 0.29)
    elif c == "island":
        _rrect(dd, [(cx - 125) * s, (sy + 34) * s, (cx + 125) * s, (sy + 106) * s], 36 * s, (0, 0, 0, 255))
        lens(cx + 82, sy + 70, 14)
    elif c == "notch":
        _rrect(
            dd,
            [(cx - 230) * s, (sy - 6) * s, (cx + 230) * s, (sy + 80) * s],
            40 * s,
            (0, 0, 0, 255),
            (False, False, True, True),
        )
        _rrect(dd, [(cx - 62) * s, (sy + 22) * s, (cx + 62) * s, (sy + 34) * s], 6 * s, (34, 34, 38, 255))
        lens(cx + 120, sy + 36, 12)
    elif c == "drop":
        _rrect(
            dd,
            [(cx - 84) * s, (sy - 6) * s, (cx + 84) * s, (sy + 64) * s],
            36 * s,
            (0, 0, 0, 255),
            (False, False, True, True),
        )
        lens(cx, sy + 28, 11)
    elif c == "tablet":
        dot(cx, iy + bt / 2, 10, (22, 24, 34, 255))
        dot(cx, iy + bt / 2, 5, (8, 10, 22, 255))
    elif c == "fold":
        lens(sx + sw - 70, sy + 56, 16)
    elif c == "flip":
        lens(cx, sy + 62, 22)
    elif c == "rugged-top":
        mid = iy + bt / 2
        _rrect(dd, [(cx - 90) * s, (mid - 8) * s, (cx + 90) * s, (mid + 8) * s], 8 * s, detail)
        dot(cx - 190, mid, 13, detail)
        dot(cx + 160, mid, 6, detail)
        bmid = sy + sh + bb / 2
        for k, x in enumerate((-220, 0, 220)):
            if k == 0:
                dd.polygon(
                    [((cx + x + 20) * s, (bmid - 24) * s), ((cx + x + 20) * s, (bmid + 24) * s), ((cx + x - 22) * s, bmid * s)],
                    outline=detail,
                    width=4 * s,
                )
            elif k == 1:
                dd.ellipse([(cx + x - 24) * s, (bmid - 24) * s, (cx + x + 24) * s, (bmid + 24) * s], outline=detail, width=4 * s)
            else:
                dd.rounded_rectangle(
                    [(cx + x - 22) * s, (bmid - 22) * s, (cx + x + 22) * s, (bmid + 22) * s],
                    radius=5 * s,
                    outline=detail,
                    width=4 * s,
                )
    img = Image.alpha_composite(img, det)

    # --- pliegue sutil para fold / flip
    if c in ("fold", "flip"):
        crease = layer()
        cd = ImageDraw.Draw(crease)
        if c == "fold":
            xm = sx + sw // 2
            cd.rectangle([(xm - 22) * s, sy * s, (xm + 22) * s, (sy + sh) * s], fill=(0, 0, 0, 22))
            cd.rectangle([(xm - 2) * s, sy * s, (xm + 2) * s, (sy + sh) * s], fill=(0, 0, 0, 60))
            cd.rectangle([(xm + 3) * s, sy * s, (xm + 6) * s, (sy + sh) * s], fill=(255, 255, 255, 26))
            for yy in (by, by + body_h - 6):
                cd.rectangle([(xm - 40) * s, yy * s, (xm + 40) * s, (yy + 6) * s], fill=(*dark, 255))
        else:
            ym = sy + sh // 2
            cd.rectangle([sx * s, (ym - 20) * s, (sx + sw) * s, (ym + 20) * s], fill=(0, 0, 0, 20))
            cd.rectangle([sx * s, (ym - 2) * s, (sx + sw) * s, (ym + 2) * s], fill=(0, 0, 0, 56))
            cd.rectangle([sx * s, (ym + 3) * s, (sx + sw) * s, (ym + 6) * s], fill=(255, 255, 255, 24))
            for xx in (bx - 4, bx + body_w - 4):
                cd.rectangle([xx * s, (ym - 36) * s, (xx + 8) * s, (ym + 36) * s], fill=(*dark, 255))
        img = Image.alpha_composite(img, crease)

    img = img.resize((W, H), Image.LANCZOS)
    return img, (sx, sy, sw, sh)


def ensure_frame_cached(
    frame_id: str,
    device: Device,
    cols: tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
    force: bool = False,
) -> tuple[Path, tuple[int, int, int, int], int]:
    """Genera (si no existe o cambió versión) y cachea PNG + .frame bajo ~/.cache/phone-mirror/frames."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    png_path = CACHE_DIR / f"frame-{frame_id}.png"
    meta_path = CACHE_DIR / f"frame-{frame_id}.frame"
    if not force and png_path.is_file() and meta_path.is_file():
        parts = meta_path.read_text(encoding="utf-8").strip().split()
        if len(parts) >= 5 and parts[0] == f"v{GENERATOR_VERSION}":
            return png_path, (int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])), device.radius
        if len(parts) == 4:
            return png_path, (int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])), device.radius

    img, hole = build_frame(device, cols[0], cols[1], cols[2])
    img.save(png_path, optimize=True)
    meta_path.write_text(f"v{GENERATOR_VERSION} {hole[0]} {hole[1]} {hole[2]} {hole[3]}\n", encoding="utf-8")
    return png_path, hole, device.radius


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv
    if "--list" in sys.argv:
        for fid, dev, _col, _cols in all_frame_entries():
            models = f" [{', '.join(dev.models)}]" if dev.models else ""
            print(f"{fid:22} {dev.label}{models}")
        return 0

    targets = set(args)
    entries = all_frame_entries()
    for fid, dev, _col, cols in entries:
        if targets and fid not in targets and dev.id not in targets:
            continue
        p, hole, _r = ensure_frame_cached(fid, dev, cols, force=force)
        print(f"cached {p} hole={hole} size={p.stat().st_size}B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
