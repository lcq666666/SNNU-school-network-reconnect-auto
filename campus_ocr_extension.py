from __future__ import annotations

import base64
import json
import sys

from campus_captcha import _image_variants, _valid_code


def main() -> int:
    try:
        request = json.load(sys.stdin)
        image = base64.b64decode(request["image_b64"], validate=True)
        if not image or len(image) > 1024 * 1024:
            return 2
        import ddddocr
        recognizer = ddddocr.DdddOcr(show_ad=False, use_gpu=False)
        values = []
        for variant in _image_variants(image):
            try:
                value = _valid_code(recognizer.classification(variant))
            except Exception:
                value = None
            if value is not None:
                values.append(value)
        if not values:
            return 3
        counts = {}
        for value in values:
            counts[value] = counts.get(value, 0) + 1
        ordered = sorted(counts.items(), key=lambda item: item[1], reverse=True)
        if len(ordered) > 1 and ordered[0][1] == ordered[1][1]:
            return 4
        json.dump({"code": ordered[0][0]}, sys.stdout)
        return 0
    except Exception:
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
