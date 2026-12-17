"""Generate the PWA icons (run from the project root: python3 tools/make_icons.py)."""
from PIL import Image, ImageDraw

BG1, BG2, FG = (79, 70, 229), (99, 102, 241), (255, 255, 255)   # matches the app accent (indigo)


def icon(size, maskable=False):
    S = size * 4                                                   # supersample for smooth edges
    img = Image.new("RGBA", (S, S), BG1)
    d = ImageDraw.Draw(img)
    for y in range(S):                                             # vertical gradient
        t = y / S
        d.line([(0, y), (S, y)], fill=tuple(int(BG1[i] + (BG2[i] - BG1[i]) * t) for i in range(3)) + (255,))
    scale = 0.62 if maskable else 0.8                              # maskable keeps content in the safe zone
    cx, cy = S / 2, S * 0.56
    u = S * scale / 2
    # broadcast arcs
    for r, w in ((0.95, 0.09), (0.66, 0.09), (0.38, 0.09)):
        box = [cx - u * r, cy - u * r - u * 0.35, cx + u * r, cy + u * r - u * 0.35]
        d.arc(box, 215, 325, fill=FG, width=int(u * w * 1.3))
    # antenna mast + dot
    d.ellipse([cx - u * 0.12, cy - u * 0.47, cx + u * 0.12, cy - u * 0.23], fill=FG)
    d.polygon([(cx - u * 0.07, cy - u * 0.2), (cx + u * 0.07, cy - u * 0.2), (cx + u * 0.3, cy + u * 0.75), (cx - u * 0.3, cy + u * 0.75)], fill=FG)
    if not maskable:                                               # rounded corners for the 'any' icons
        mask = Image.new("L", (S, S), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 0.22), fill=255)
        img.putalpha(mask)
    return img.resize((size, size), Image.LANCZOS)


out = "server/icons/"
icon(192).save(out + "icon-192.png")
icon(512).save(out + "icon-512.png")
icon(512, maskable=True).save(out + "icon-maskable-512.png")
icon(180, maskable=True).convert("RGB").save(out + "apple-touch-icon.png")
icon(32).save(out + "favicon-32.png")
print("icons written")
