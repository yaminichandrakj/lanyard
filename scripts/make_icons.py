"""Draws the Lanyard icon and writes every size and format the apps use.

Run it after changing the drawing:  python scripts/make_icons.py [website_icon_folder]
Needs PySide6-Essentials and pillow, both already in pc_server/requirements.txt.

  pc_server/icon.svg, icon.png, icon.ico      Windows app, tray and taskbar
  pc_server/unlock_provider/tile.bmp          the sign-in option on the Windows lock screen
  app/src/main/res/drawable/ic_*.xml          Android launcher, themed icon and status bar
"""

import io
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PIL import Image
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

ROOT = Path(__file__).resolve().parents[1]
PC = ROOT / "pc_server"
RES = ROOT / "app" / "src" / "main" / "res" / "drawable"

# The drawing, on a 512 x 512 canvas: a phone worn as a badge on a neck strap.
LOOP_BACK = "M256,41 C160,41 104,58 104,92 C104,126 190,150 262,226"
LOOP_FRONT = "M256,41 C352,41 408,58 408,92 C408,126 322,150 250,226"
BADGE = (106, 206, 300, 290, 66)  # x, y, width, height, corner radius
CLIP = (202, 180, 108, 54, 22)
POINTER = "M204,288 V438 L246,400 H308 Z"
POINTER_BOLD = "M196,276 V442 L244,400 H316 Z"  # for small sizes
POINTER_HOLE = "M184,250 V468 L249,411 H346 Z"  # the bold pointer with its rounding, as one shape to cut out

STRAP = (("0", "#0B4FC4"), ("0.5", "#1682EE"), ("1", "#45D2FF"))
BODY = (("0", "#53DBFF"), ("0.48", "#1B8DF6"), ("1", "#3B4FE0"))
TILE = (("0", "#16386F"), ("1", "#081429"))  # behind the icon where it can't be see-through


def rounded(x, y, w, h, r):
    return (f"M{x + r},{y} h{w - 2 * r} a{r},{r} 0 0 1 {r},{r} v{h - 2 * r} a{r},{r} 0 0 1 {-r},{r} "
            f"h{-(w - 2 * r)} a{r},{r} 0 0 1 {-r},{-r} v{-(h - 2 * r)} a{r},{r} 0 0 1 {r},{-r} z")


def _stops(stops):
    return "".join(f'<stop offset="{o}" stop-color="{c}"/>' for o, c in stops)


def svg(small=False, tile=False, corner=0):
    """small drops the fine detail that turns to mush at 16-24 px. tile adds a solid background."""
    x, y, w, h, r = BADGE
    strap = 56 if small else 50
    art = [
        f'<path d="{LOOP_BACK}" fill="none" stroke="url(#s)" stroke-width="{strap}"/>',
        f'<path d="{LOOP_FRONT}" fill="none" stroke="url(#s)" stroke-width="{strap}"/>',
        f'<path d="{rounded(*BADGE)}" fill="url(#b)"/>',
    ]
    if small:
        art.append(f'<path d="{POINTER_BOLD}" fill="#fff" stroke="#fff" stroke-width="22" stroke-linejoin="round"/>')
    else:
        inset = 5
        art += [
            f'<path d="{rounded(x + inset, y + inset, w - 2 * inset, h - 2 * inset, r - inset)}" fill="none" '
            'stroke="url(#e)" stroke-width="10"/>',
            f'<path d="{rounded(CLIP[0], CLIP[1] + 9, *CLIP[2:])}" fill="#0A2C78" fill-opacity="0.28"/>',
            f'<path d="{rounded(*CLIP)}" fill="url(#c)"/>',
            f'<path transform="translate(7 11)" d="{POINTER}" fill="#0A2C78" fill-opacity="0.26" stroke="#0A2C78" '
            'stroke-opacity="0.26" stroke-width="22" stroke-linejoin="round"/>',
            f'<path d="{POINTER}" fill="url(#p)" stroke="url(#p)" stroke-width="22" stroke-linejoin="round"/>',
        ]
    body = "".join(art)
    if tile:
        body = f'<rect width="512" height="512" rx="{corner}" fill="url(#t)"/><g transform="translate(31 31) scale(0.88)">{body}</g>'
    user = 'gradientUnits="userSpaceOnUse"'
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><defs>'
        f'<linearGradient id="s" {user} x1="80" y1="0" x2="432" y2="0">{_stops(STRAP)}</linearGradient>'
        f'<linearGradient id="b" {user} x1="{x}" y1="{y}" x2="{x + w}" y2="{y + h}">{_stops(BODY)}</linearGradient>'
        f'<linearGradient id="e" {user} x1="0" y1="{y}" x2="0" y2="{y + h}"><stop offset="0" stop-color="#fff" '
        'stop-opacity="0.55"/><stop offset="0.5" stop-color="#fff" stop-opacity="0.06"/></linearGradient>'
        f'<linearGradient id="c" {user} x1="0" y1="{CLIP[1]}" x2="0" y2="{CLIP[1] + CLIP[3]}">'
        '<stop offset="0" stop-color="#fff"/><stop offset="1" stop-color="#C4DDF5"/></linearGradient>'
        f'<linearGradient id="p" {user} x1="204" y1="288" x2="270" y2="438"><stop offset="0" stop-color="#fff"/>'
        '<stop offset="1" stop-color="#DCEEFF"/></linearGradient>'
        f'<linearGradient id="t" {user} x1="0" y1="0" x2="512" y2="512">{_stops(TILE)}</linearGradient>'
        f'</defs>{body}</svg>'
    )


def render(source, size):
    """Drawn at 4x and scaled down, which keeps small sizes crisp."""
    big = size * 4
    image = QImage(big, big, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(QByteArray(source.encode())).render(painter, QRectF(0, 0, big, big))
    painter.end()
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    # Scaling premultiplied pixels avoids a dark fringe around the see-through edges.
    return (Image.open(io.BytesIO(bytes(data.data()))).convert("RGBa")
            .resize((size, size), Image.Resampling.LANCZOS).convert("RGBA"))


def icon(size):
    return render(svg(small=size <= 24), size)


NOTE = "<!-- Lanyard: a phone worn as a badge on a neck strap. Written by scripts/make_icons.py. -->\n"


def _vector(size, body, viewport=None, aapt=False):
    names = '\n    xmlns:aapt="http://schemas.android.com/aapt"' if aapt else ""
    v = viewport or size
    return (f'{NOTE}<vector xmlns:android="http://schemas.android.com/apk/res/android"{names}\n'
            f'    android:width="{size}dp"\n    android:height="{size}dp"\n'
            f'    android:viewportWidth="{v}"\n    android:viewportHeight="{v}">\n{body}</vector>\n')


def _gradient(attr, stops, x1, y1, x2, y2):
    items = "".join(f'                    <item android:offset="{o}" android:color="{c}"/>\n' for o, c in stops)
    return (f'            <aapt:attr name="android:{attr}">\n'
            f'                <gradient android:type="linear" android:startX="{x1}" android:startY="{y1}" '
            f'android:endX="{x2}" android:endY="{y2}">\n{items}                </gradient>\n            </aapt:attr>\n')


def _path(data, attrs, inner=""):
    head = f'        <path\n            android:pathData="{data}"' + "".join(f'\n            android:{a}' for a in attrs)
    return f"{head}>\n{inner}        </path>\n" if inner else f"{head}/>\n"


def android_files():
    x, y, w, h, _ = BADGE
    white = "#FFFFFFFF"
    strap = _gradient("strokeColor", STRAP, 80, 0, 432, 0)
    color = (
        _path(LOOP_BACK, ['strokeWidth="50"'], strap) + _path(LOOP_FRONT, ['strokeWidth="50"'], strap)
        + _path(rounded(*BADGE), [], _gradient("fillColor", BODY, x, y, x + w, y + h))
        + _path(rounded(*CLIP), ['fillColor="#FFF1F7FD"'])
        + _path(POINTER, [f'fillColor="{white}"', f'strokeColor="{white}"', 'strokeWidth="22"', 'strokeLineJoin="round"'])
    )
    mono = "".join(_path(loop, [f'strokeColor="{white}"', 'strokeWidth="50"']) for loop in (LOOP_BACK, LOOP_FRONT))
    mono += _path(f"{rounded(*BADGE)} {POINTER_HOLE}", [f'fillColor="{white}"', 'fillType="evenOdd"'])
    # 1/8 scale keeps the whole badge inside the 66dp circle every launcher shape leaves visible.
    group = ('    <group android:scaleX="0.125" android:scaleY="0.125" android:translateX="22" android:translateY="22">\n'
             "{}    </group>\n")
    backdrop = _path("M0,0h108v108h-108z", [], _gradient("fillColor", TILE, 0, 0, 108, 108))
    return {
        "ic_launcher_background.xml": _vector(108, backdrop, aapt=True),
        "ic_launcher_foreground.xml": _vector(108, group.format(color), aapt=True),
        "ic_launcher_monochrome.xml": _vector(108, group.format(mono)),
        "ic_stat_companion.xml": _vector(24, mono, viewport=512),
    }


def main():
    (PC / "icon.svg").write_text(svg() + "\n", encoding="utf-8", newline="\n")
    icon(256).save(PC / "icon.png", optimize=True)
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    frames = [icon(size) for size in sizes]
    frames[-1].save(PC / "icon.ico", sizes=[(n, n) for n in sizes], append_images=frames[:-1])
    # Solid, not see-through: Windows doesn't say whether the lock screen honours transparency.
    render(svg(tile=True), 128).save(PC / "unlock_provider" / "tile.bmp")
    for name, text in android_files().items():
        (RES / name).write_text(text, encoding="utf-8", newline="\n")
    if len(sys.argv) > 1:
        site = Path(sys.argv[1])
        rounded_tile = svg(tile=True, corner=116)  # every app on the website sits on a rounded tile
        (site / "lanyard.svg").write_text(rounded_tile + "\n", encoding="utf-8", newline="\n")
        render(rounded_tile, 256).save(site / "lanyard.png", optimize=True)


if __name__ == "__main__":
    app = QGuiApplication([])
    main()
