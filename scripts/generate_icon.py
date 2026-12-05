#!/usr/bin/env python3
"""Generate LocalTTSBridge icon (green circle + white speaker glyph).

Produces:
  - assets/icon.png (256x256 RGBA)
  - assets/icon.ico (multi-size: 16, 24, 32, 48, 64, 128, 256)
"""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw


def draw_tts_icon(size: int = 256) -> Image.Image:
    # Draw at 4x supersampling for crisp anti-aliased edges
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Green circle background (paired with LocalSTTBridge green circle + white mic)
    margin = int(s * 0.04)
    circle_color = (34, 168, 96, 255)  # #22A860
    draw.ellipse((margin, margin, s - margin, s - margin), fill=circle_color)

    white = (255, 255, 255, 255)

    # Speaker body (left rectangle + trapezoid cone)
    box_x0 = int(s * 0.23)
    box_x1 = int(s * 0.37)
    box_y0 = int(s * 0.39)
    box_y1 = int(s * 0.61)
    draw.rounded_rectangle((box_x0, box_y0, box_x1, box_y1), radius=int(s * 0.03), fill=white)

    cone = [
        (int(s * 0.34), int(s * 0.39)),
        (int(s * 0.54), int(s * 0.24)),
        (int(s * 0.56), int(s * 0.24)),
        (int(s * 0.56), int(s * 0.76)),
        (int(s * 0.54), int(s * 0.76)),
        (int(s * 0.34), int(s * 0.61)),
    ]
    draw.polygon(cone, fill=white)

    # Sound waves (2 clean arcs)
    wave_w = max(1, int(s * 0.055))
    cx = int(s * 0.54)
    cy = int(s * 0.50)

    r1 = int(s * 0.14)
    draw.arc((cx - r1, cy - r1, cx + r1, cy + r1), start=-42, end=42, fill=white, width=wave_w)

    r2 = int(s * 0.25)
    draw.arc((cx - r2, cy - r2, cx + r2, cy + r2), start=-46, end=46, fill=white, width=wave_w)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    assets_dir = repo_root / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    img256 = draw_tts_icon(256)
    png_path = assets_dir / "icon.png"
    ico_path = assets_dir / "icon.ico"

    img256.save(png_path, format="PNG")
    img256.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Generated {png_path} and {ico_path}")


if __name__ == "__main__":
    main()
