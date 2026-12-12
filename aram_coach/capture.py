"""Screenshot van het midden van het scherm (waar de augmentkaarten staan)."""
from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageChops

# Het midden van het scherm: kaarten + reroll-knoppen, zonder de rest van de HUD.
CROP = (0.12, 0.10, 0.88, 0.90)  # links, boven, rechts, onder (fractie)
MAX_WIDTH = 1400
THUMB_WIDTH = 192


@dataclass
class Shot:
    image: Image.Image   # uitsnede op volle resolutie
    left: int            # schermcoördinaten van de linkerbovenhoek van de uitsnede
    top: int

    @property
    def width(self) -> int:
        return self.image.width

    @property
    def height(self) -> int:
        return self.image.height

    def jpeg(self) -> bytes:
        img = self.image
        if img.width > MAX_WIDTH:
            img = img.resize((MAX_WIDTH, round(img.height * MAX_WIDTH / img.width)), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()

    def thumb(self) -> Image.Image:
        """Klein grijswaardenbeeld om snel te vergelijken (zonder Claude)."""
        h = max(1, round(self.image.height * THUMB_WIDTH / self.image.width))
        return self.image.convert("L").resize((THUMB_WIDTH, h), Image.BILINEAR)


def crop_center(img: Image.Image, left: int = 0, top: int = 0) -> Shot:
    w, h = img.size
    box = (int(w * CROP[0]), int(h * CROP[1]), int(w * CROP[2]), int(h * CROP[3]))
    return Shot(img.crop(box), left + box[0], top + box[1])


def grab_center(monitor: int = 1) -> Shot:
    """Grijpt alleen het middenstuk van het scherm (minder werk dan het hele scherm)."""
    import mss

    with mss.mss() as sct:
        mon = sct.monitors[min(monitor, len(sct.monitors) - 1)]
        w, h = mon["width"], mon["height"]
        region = {"left": mon["left"] + int(w * CROP[0]), "top": mon["top"] + int(h * CROP[1]),
                  "width": int(w * CROP[2]) - int(w * CROP[0]),
                  "height": int(h * CROP[3]) - int(h * CROP[1])}
        raw = sct.grab(region)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    return Shot(img, region["left"], region["top"])


# Standaardplek van de chat: linksonder (ruim genomen, je kan hem verplaatst hebben).
CHAT_CROP = (0.0, 0.45, 0.42, 0.97)


def grab_chat(monitor: int = 1) -> bytes:
    """JPEG van het chatgebied linksonder."""
    import mss

    with mss.mss() as sct:
        mon = sct.monitors[min(monitor, len(sct.monitors) - 1)]
        w, h = mon["width"], mon["height"]
        region = {"left": mon["left"] + int(w * CHAT_CROP[0]), "top": mon["top"] + int(h * CHAT_CROP[1]),
                  "width": int(w * CHAT_CROP[2]) - int(w * CHAT_CROP[0]),
                  "height": int(h * CHAT_CROP[3]) - int(h * CHAT_CROP[1])}
        raw = sct.grab(region)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    return Shot(img, region["left"], region["top"]).jpeg()


def changed_fraction(before: Image.Image, after: Image.Image, x0: float, x1: float,
                     y0: float = 0.0, y1: float = 1.0) -> float:
    """Deel van de pixels in het vak [x0..x1] x [y0..y1] (fracties) dat duidelijk veranderde."""
    if before.size != after.size:
        after = after.resize(before.size)
    w, h = before.size
    left, top = max(0, int(w * x0)), max(0, int(h * y0))
    box = (left, top, min(w, max(left + 1, int(w * x1))), min(h, max(top + 1, int(h * y1))))
    diff = ImageChops.difference(before.crop(box), after.crop(box))
    hist = diff.histogram()
    changed = sum(hist[30:])
    total = sum(hist) or 1
    return changed / total
