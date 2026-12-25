"""Synthetic 4-digit CAPTCHA OCR accuracy bench (offline, deterministic).

Generates captcha-style images in six difficulty groups and measures both
the production path (campus_captcha.recognize_digits: preprocessing
variants + consensus vote) and a single raw ddddocr classification.

Synthetic images are NOT the real Portal captcha: font, size, noise model
and distortion of the real image are unknown, so treat the numbers as a
lower-bound sanity check of the OCR pipeline, not a field success rate.

Usage: python tools/ocr_accuracy_bench.py [--per-group 25] [--seed 20261225]
       [--json out.json]
"""
import argparse
import io
import json
import random
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

FONTS = {
    "arial": r"C:\Windows\Fonts\arial.ttf",
    "arialbd": r"C:\Windows\Fonts\arialbd.ttf",
    "times": r"C:\Windows\Fonts\times.ttf",
    "consola": r"C:\Windows\Fonts\consola.ttf",
    "cour": r"C:\Windows\Fonts\cour.ttf",
}
W, H = 120, 44
GROUPS = ("clean", "noise", "lines", "rotate", "color_font", "hard", "extreme", "portal_style")


def _font(name, size=30):
    path = FONTS.get(name)
    if path and Path(path).is_file():
        return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _draw_digits(rng, group):
    code = "".join(rng.choice("0123456789") for _ in range(4))
    if group == "extreme":
        bg = tuple(rng.randint(200, 235) for _ in range(3))
        gray = rng.randint(90, 160)
        fg = (gray, gray, gray)
        font_name = rng.choice(list(FONTS))
    elif group in ("color_font", "hard"):
        bg = tuple(rng.randint(225, 255) for _ in range(3))
        fg = (rng.randint(0, 120), rng.randint(0, 120), rng.randint(0, 160))
        font_name = rng.choice(list(FONTS))
    else:
        bg, fg, font_name = (255, 255, 255), (0, 0, 0), "arial"
    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)
    font = _font(font_name, 22 if group == "extreme" else 30)
    for i, ch in enumerate(code):
        x = 14 + i * (19 if group == "extreme" else 27)
        if group in ("rotate", "hard", "extreme"):
            tile = Image.new("RGBA", (30, 40), (0, 0, 0, 0))
            td = ImageDraw.Draw(tile)
            td.text((4, 2), ch, font=font, fill=fg + (255,))
            tile = tile.rotate(rng.uniform(-25, 25) if group == "extreme" else rng.uniform(-18, 18), resample=Image.BICUBIC,
                               expand=False)
            img.paste(tile, (x - 2, rng.randint(0, 5)), tile)
        else:
            draw.text((x, rng.randint(4, 8)), ch, font=font, fill=fg)
    draw = ImageDraw.Draw(img)
    if group in ("noise", "hard", "extreme"):
        for _ in range(600 if group == "extreme" else 300):
            px, py = rng.randint(0, W - 1), rng.randint(0, H - 1)
            gray = rng.randint(120, 220)
            draw.point((px, py), fill=(gray, gray, gray))
    if group in ("lines", "hard", "extreme"):
        for _ in range(6 if group == "extreme" else 3):
            y1, y2 = rng.randint(0, H - 1), rng.randint(0, H - 1)
            shade = rng.randint(100, 200)
            draw.line([(0, y1), (W, y2)], fill=(shade, shade, shade), width=1)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return code, buf.getvalue()


PORTAL_FONTS = ("timesbd", "times", "arialbd", "georgiab")


def _draw_portal_style(rng):
    """Mimic the real SNNU Portal captcha: 80x26, dark-green digits,
    slight tilt/offset, thin gray scratch lines crossing the digits."""
    code = "".join(rng.choice("0123456789") for _ in range(4))
    img = Image.new("RGB", (80, 26), (255, 255, 255))
    font_path = "C:\\Windows\\Fonts\\" + rng.choice(PORTAL_FONTS) + ".ttf"
    font = (ImageFont.truetype(font_path, rng.randint(19, 22))
            if Path(font_path).is_file() else ImageFont.load_default())
    for i, ch in enumerate(code):
        tile = Image.new("RGBA", (22, 26), (0, 0, 0, 0))
        td = ImageDraw.Draw(tile)
        fg = (rng.randint(0, 40), rng.randint(60, 110), rng.randint(0, 40))
        td.text((2, 1), ch, font=font, fill=fg + (255,))
        tile = tile.rotate(rng.uniform(-8, 8), resample=Image.BICUBIC, expand=False)
        img.paste(tile, (4 + i * 19, rng.randint(-2, 2)), tile)
    draw = ImageDraw.Draw(img)
    for _ in range(rng.randint(10, 18)):
        x, y = rng.randint(-5, 75), rng.randint(0, 25)
        ln, ang = rng.randint(8, 26), rng.uniform(0.5, 1.2)
        shade = rng.randint(90, 170)
        draw.line([(x, y), (x + ln * 0.6, y + ln * ang * 0.7)],
                  fill=(shade, shade, shade), width=1)
    for _ in range(rng.randint(20, 60)):
        shade = rng.randint(140, 220)
        draw.point((rng.randint(0, 79), rng.randint(0, 25)),
                   fill=(shade, shade, shade))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return code, buf.getvalue()


def _score(truth, guess):
    if not guess or len(guess) != 4 or not guess.isdigit():
        return 0, 0
    chars = sum(1 for a, b in zip(truth, guess) if a == b)
    return (1 if guess == truth else 0), chars


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--per-group", type=int, default=25)
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--json", default="")
    parser.add_argument("--groups", default=",".join(GROUPS))
    args = parser.parse_args()

    from campus_captcha import recognize_digits
    import ddddocr
    raw_ocr = ddddocr.DdddOcr(show_ad=False, use_gpu=False)

    rng = random.Random(args.seed)
    report = {"seed": args.seed, "per_group": args.per_group, "groups": {}}
    for group in [g for g in args.groups.split(",") if g in GROUPS]:
        stats = {"n": 0, "prod_exact": 0, "prod_chars": 0, "prod_invalid": 0,
                 "raw_exact": 0, "raw_chars": 0, "raw_invalid": 0,
                 "prod_ms": []}
        for _ in range(args.per_group):
            truth, png = (_draw_portal_style(rng) if group == "portal_style"
                          else _draw_digits(rng, group))
            stats["n"] += 1
            start = time.perf_counter()
            try:
                guess = recognize_digits(png)
            except Exception:
                guess = None
            stats["prod_ms"].append((time.perf_counter() - start) * 1000)
            exact, chars = _score(truth, guess)
            stats["prod_exact"] += exact
            stats["prod_chars"] += chars
            stats["prod_invalid"] += 0 if guess else 1
            try:
                raw_guess = str(raw_ocr.classification(png) or "").strip()
            except Exception:
                raw_guess = None
            exact, chars = _score(truth, raw_guess)
            stats["raw_exact"] += exact
            stats["raw_chars"] += chars
            stats["raw_invalid"] += 0 if raw_guess and len(raw_guess) == 4 \
                and raw_guess.isdigit() else 1
        n = stats["n"]
        p = stats["prod_exact"] / n
        stats["prod_exact_rate"] = round(p, 4)
        stats["prod_char_rate"] = round(stats["prod_chars"] / (4 * n), 4)
        stats["raw_exact_rate"] = round(stats["raw_exact"] / n, 4)
        stats["raw_char_rate"] = round(stats["raw_chars"] / (4 * n), 4)
        # Production login retries with a fresh captcha (max 3 attempts);
        # independence assumption, estimate only.
        stats["prod_within_3_est"] = round(1 - (1 - p) ** 3, 4)
        stats["prod_ms_median"] = round(statistics.median(stats["prod_ms"]), 1)
        del stats["prod_ms"]
        report["groups"][group] = stats
        print(group, json.dumps(stats))
    total_n = sum(g["n"] for g in report["groups"].values())
    for key in ("prod_exact", "raw_exact"):
        total = sum(g[key] for g in report["groups"].values())
        report[key + "_rate_all"] = round(total / total_n, 4)
    print("ALL", json.dumps({k: v for k, v in report.items()
                             if k != "groups"}))
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2),
                                   encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

