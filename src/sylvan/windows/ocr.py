"""Fast local Windows OCR with word-level matching and dark-mode inversion fallback."""

from __future__ import annotations

import difflib
import re
from typing import Any, Optional

from PIL import Image, ImageOps


def _run_winocr(image: Image.Image) -> dict[str, Any]:
    try:
        import winocr
    except ImportError:
        return {}
    try:
        return winocr.recognize_pil_sync(image, "en") or {}
    except Exception:
        return {}


def _extract_lines_and_words(res: dict[str, Any], max_lines: int = 120) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    lines_out: list[dict[str, Any]] = []
    words_out: list[dict[str, Any]] = []

    for line in res.get("lines", []):
        text = (line.get("text") or "").strip()
        words = line.get("words") or []
        if not text or not words:
            continue

        xs1: list[float] = []
        ys1: list[float] = []
        xs2: list[float] = []
        ys2: list[float] = []

        for w in words:
            w_text = (w.get("text") or "").strip()
            rect = w.get("bounding_rect") or {}
            x = float(rect.get("x", 0.0))
            y = float(rect.get("y", 0.0))
            width = float(rect.get("width", 0.0))
            height = float(rect.get("height", 0.0))
            if width > 0 and height > 0:
                xs1.append(x)
                ys1.append(y)
                xs2.append(x + width)
                ys2.append(y + height)
                if w_text:
                    words_out.append({
                        "type": "OcrWord",
                        "name": w_text[:60],
                        "x": int(x + width / 2),
                        "y": int(y + height / 2),
                        "rect": [int(x), int(y), int(x + width), int(y + height)],
                    })

        if xs1 and len(lines_out) < max_lines:
            x1, y1, x2, y2 = int(min(xs1)), int(min(ys1)), int(max(xs2)), int(max(ys2))
            lines_out.append({
                "type": "OcrText",
                "name": text[:80],
                "x": (x1 + x2) // 2,
                "y": (y1 + y2) // 2,
                "rect": [x1, y1, x2, y2],
            })

    return lines_out, words_out


def _is_dark_image(image: Image.Image) -> bool:
    """Quickly estimate whether the screen is predominantly dark-mode."""
    small = image.convert("L").resize((64, 36))
    pixels = list(small.getdata())
    return (sum(pixels) / max(1, len(pixels))) < 95.0


def _merge_unique_lines(
    primary: list[dict[str, Any]],
    secondary: list[dict[str, Any]],
    max_lines: int,
) -> list[dict[str, Any]]:
    """Merge secondary (inverted) OCR lines that aren't already covered near the same position."""
    merged = list(primary)
    for item in secondary:
        if len(merged) >= max_lines:
            break
        ix, iy, iname = item["x"], item["y"], item["name"].strip().lower()
        duplicate = any(
            abs(m["x"] - ix) < 40 and abs(m["y"] - iy) < 18
            and (iname in m["name"].lower() or m["name"].lower() in iname)
            for m in merged
        )
        if not duplicate:
            merged.append(item)
    return merged[:max_lines]


def extract_ocr_lines(image: Image.Image, max_lines: int = 120) -> list[dict[str, Any]]:
    """Run Windows built-in OCR on a PIL image (with dark-mode inversion merge) and return clickable line boxes."""
    lines, _ = _extract_lines_and_words(_run_winocr(image), max_lines=max_lines)
    if len(lines) < 15 or _is_dark_image(image):
        inv_img = ImageOps.invert(image.convert("RGB"))
        inv_lines, _ = _extract_lines_and_words(_run_winocr(inv_img), max_lines=max_lines)
        lines = _merge_unique_lines(lines, inv_lines, max_lines=max_lines)
    return lines


def extract_screen_text(image: Image.Image, max_chars: int = 4500) -> str:
    """Extract visible text in reading order, preserving column boundaries on multi-column layouts."""
    lines = extract_ocr_lines(image, max_lines=250)
    if not lines:
        return ""

    def _x_bounds(it: dict[str, Any]) -> tuple[int, int]:
        rect = it.get("rect")
        if isinstance(rect, (list, tuple)) and len(rect) >= 4:
            return int(rect[0]), int(rect[2])
        cx = int(it.get("x", 0))
        return cx, cx

    img_w = getattr(image, "width", 0) or max((_x_bounds(it)[1] for it in lines), default=0)
    wide_lines: list[dict[str, Any]] = []
    narrow_lines: list[tuple[int, int, dict[str, Any]]] = []
    for it in lines:
        if not it.get("name"):
            continue
        x1, x2 = _x_bounds(it)
        if img_w > 0 and (x2 - x1) > img_w * 0.45:
            wide_lines.append(it)
        else:
            narrow_lines.append((x1, x2, it))

    narrow_lines.sort(key=lambda item: (item[0], item[2].get("y", 0)))
    clusters: list[list[Any]] = []
    for x1, x2, it in narrow_lines:
        if clusters and x1 <= clusters[-1][1] + 4:
            clusters[-1][1] = max(clusters[-1][1], x2)
            clusters[-1][2].append(it)
        else:
            clusters.append([x1, x2, [it]])

    substantial = [c for c in clusters if len(c[2]) >= 2]
    if len(substantial) >= 2:
        # Attach isolated 1-line fragments to the nearest substantial column if within 30px
        for c in clusters:
            if len(c[2]) < 2:
                cx1, cx2, citems = c
                best = min(
                    substantial,
                    key=lambda sc: min(abs(cx1 - sc[1]), abs(sc[0] - cx2), abs((cx1 + cx2) - (sc[0] + sc[1])) // 2),
                )
                dist = max(0, cx1 - best[1], best[0] - cx2)
                if dist <= 30:
                    best[0] = min(best[0], cx1)
                    best[1] = max(best[1], cx2)
                    best[2].extend(citems)
                else:
                    wide_lines.extend(citems)

        substantial.sort(key=lambda sc: sc[0])
        sections: list[str] = []
        if wide_lines:
            wide_lines.sort(key=lambda it: (it["y"] // 12, it["x"]))
            sections.append("\n".join(it["name"] for it in wide_lines))
        for idx, (_x1, _x2, items) in enumerate(substantial, start=1):
            items.sort(key=lambda it: (it["y"] // 12, it["x"]))
            col_text = "\n".join(it["name"] for it in items)
            sections.append(f"[Column {idx}]\n{col_text}")
        return "\n\n".join(sections)[:max_chars]

    # Single-column layout: preserve simple top-to-bottom reading order
    all_items = [it for it in lines if it.get("name")]
    all_items.sort(key=lambda it: (it["y"] // 12, it["x"]))
    joined = "\n".join(it["name"] for it in all_items)
    return joined[:max_chars]


def _norm_alnum(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _best_match(
    items: list[dict[str, Any]],
    needle: str,
    prefer_content_y: int = 0,
) -> Optional[dict[str, Any]]:
    def _y_rank(it: dict[str, Any]) -> int:
        return 1 if (prefer_content_y > 0 and int(it.get("y", 9999)) <= prefer_content_y) else 0

    exact = [it for it in items if it["name"].strip().lower() == needle]
    if exact:
        exact.sort(key=_y_rank)
        return exact[0]

    # Whole-word match before general substring (prevents 'play' matching 'Settings—iGameplay')
    word_pat = re.compile(rf"\b{re.escape(needle)}\b")
    word_hits = [it for it in items if word_pat.search(it["name"].lower())]
    if word_hits:
        word_hits.sort(key=lambda it: (_y_rank(it), len(it["name"])))
        return word_hits[0]

    # For short single-word queries, require word-start boundary so 'play' won't match 'gameplay'
    if " " not in needle and len(needle) <= 5:
        prefix_pat = re.compile(rf"\b{re.escape(needle)}")
        subs = [it for it in items if prefix_pat.search(it["name"].lower())]
    else:
        subs = [it for it in items if needle in it["name"].lower()]
    if subs:
        # Prefer webpage content over browser toolbar, then shortest matching text
        subs.sort(key=lambda it: (_y_rank(it), len(it["name"])))
        return subs[0]

    # Fuzzy token-overlap fallback for OCR typos (e.g. "b'pe a message" matching "type a message").
    # A partial overlap alone is not enough: "Chats" must not match "Locked chats", nor "message" match
    # "Type a message", nor a banner containing "new"+"chat" match "Search or start a new chat". Unless every
    # token is present, the whole candidate must also read like the query.
    tokens = [t for t in needle.split() if len(t) >= 3]
    if len(tokens) >= 2:
        scored: list[tuple[int, int, int, dict[str, Any]]] = []
        for it in items:
            cand = it["name"].lower()
            hits = sum(1 for t in tokens if t in cand)
            if hits < max(1, (len(tokens) + 1) // 2) or len(cand) > len(needle) + 25:
                continue
            if hits < len(tokens) and difflib.SequenceMatcher(None, needle, cand.strip()).ratio() < 0.72:
                continue
            scored.append((_y_rank(it), -hits, len(cand), it))
        if scored:
            scored.sort(key=lambda s: (s[0], s[1], s[2]))
            return scored[0][3]

    # Single-word / short-name fuzzy similarity fallback (e.g. 'JAI_AALI' -> 'Jalaali')
    n_norm = _norm_alnum(needle)
    if len(n_norm) >= 4:
        fuzzy: list[tuple[int, float, int, dict[str, Any]]] = []
        max_diff = max(3, len(n_norm) // 2)
        for it in items:
            c_norm = _norm_alnum(it["name"])
            if len(c_norm) < 3 or abs(len(c_norm) - len(n_norm)) > max_diff:
                continue
            ratio = difflib.SequenceMatcher(None, n_norm, c_norm).ratio()
            # Multi-word queries must nearly match; otherwise 'message' would pass for 'Type a message'.
            if ratio >= (0.72 if " " not in needle else 0.88):
                fuzzy.append((_y_rank(it), -ratio, len(it["name"]), it))
        if fuzzy:
            fuzzy.sort(key=lambda s: (s[0], s[1], s[2]))
            return fuzzy[0][3]
    return None


def find_text_in_image(
    image: Image.Image,
    query: str,
    prefer_content_y: int = 0,
) -> Optional[dict[str, Any]]:
    """Find exact or fuzzy word/line match in image, retrying with inverted contrast for dark-mode pills."""
    needle = query.strip().lower()
    if not needle:
        return None

    # Pass 1: native image (words first for single-word queries, then lines)
    lines, words = _extract_lines_and_words(_run_winocr(image), max_lines=200)
    candidates = (words + lines) if " " not in needle else (lines + words)
    hit = _best_match(candidates, needle, prefer_content_y=prefer_content_y)
    in_toolbar = hit is not None and prefer_content_y > 0 and int(hit.get("y", 9999)) <= prefer_content_y
    if hit is not None and not in_toolbar and hit["name"].strip().lower() == needle:
        return hit

    # Pass 2: inverted image for dark-mode white-on-grey pills (e.g., YouTube 'Subscribed', Discord)
    inv_img = ImageOps.invert(image.convert("RGB"))
    inv_lines, inv_words = _extract_lines_and_words(_run_winocr(inv_img), max_lines=200)
    inv_candidates = (inv_words + inv_lines) if " " not in needle else (inv_lines + inv_words)
    inv_hit = _best_match(inv_candidates, needle, prefer_content_y=prefer_content_y)
    if inv_hit is not None:
        if hit is None:
            return inv_hit

        def _rank(item: dict[str, Any]) -> tuple[int, int, int, int]:
            low = item["name"].strip().lower()
            is_exact = 0 if low == needle else 1
            is_toolbar = 1 if (prefer_content_y > 0 and int(item.get("y", 9999)) <= prefer_content_y) else 0
            is_word = 0 if re.search(rf"\b{re.escape(needle)}\b", low) else 1
            return (is_exact, is_toolbar, is_word, len(item["name"]))

        if _rank(inv_hit) < _rank(hit):
            return inv_hit

    return hit
