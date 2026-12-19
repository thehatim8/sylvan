"""Single-pass Gemini Vision bounding-box grounding for icons, thumbnails, and spatial UI targets."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Optional

from google import genai
from google.genai import types
from PIL import Image

from sylvan.windows.screen import encode_image_to_jpeg


def _strip_json_fences(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def parse_grounding_response(
    raw_text: str,
    screen_width: int,
    screen_height: int,
    offset_x: int = 0,
    offset_y: int = 0,
) -> dict[str, Any]:
    """Parse Gemini 0-1000 [ymin, xmin, ymax, xmax] JSON into clamped screen pixel coordinates."""
    if screen_width <= 0 or screen_height <= 0:
        return {"status": "error", "detail": "Invalid screen dimensions for visual grounding."}

    cleaned = _strip_json_fences(raw_text)
    if not cleaned:
        return {"status": "error", "detail": "Visual grounding returned an empty response."}

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return {"status": "error", "detail": f"Invalid JSON from visual grounding: {exc}"}

    if isinstance(data, list):
        merged: dict[str, Any] = {}
        for entry in data:
            if isinstance(entry, dict):
                if "box_2d" in entry and "box_2d" not in merged:
                    merged.update(entry)
                elif "found" in entry and "found" not in merged:
                    merged["found"] = entry["found"]
                elif "label" in entry and "label" not in merged:
                    merged["label"] = entry["label"]
        if "box_2d" in merged and "found" not in merged:
            merged["found"] = True
        data = merged

    if not isinstance(data, dict) or not data:
        return {"status": "error", "detail": "Visual grounding response was not a JSON object."}

    if not data.get("found", False):
        reason = str(data.get("label") or data.get("reason") or "Target not found on screen.")
        return {"status": "error", "detail": reason}

    box = data.get("box_2d")
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return {"status": "error", "detail": "Visual grounding response missing valid 'box_2d' [ymin, xmin, ymax, xmax]."}

    try:
        ymin, xmin, ymax, xmax = (float(v) for v in box)
    except (TypeError, ValueError):
        return {"status": "error", "detail": "Visual grounding 'box_2d' contained non-numeric coordinates."}

    ymin = max(0.0, min(1000.0, ymin))
    xmin = max(0.0, min(1000.0, xmin))
    ymax = max(0.0, min(1000.0, ymax))
    xmax = max(0.0, min(1000.0, xmax))

    if ymax <= ymin or xmax <= xmin:
        return {"status": "error", "detail": f"Visual grounding returned degenerate bounding box {box}."}

    x1 = offset_x + int((xmin / 1000.0) * screen_width)
    y1 = offset_y + int((ymin / 1000.0) * screen_height)
    x2 = offset_x + int((xmax / 1000.0) * screen_width)
    y2 = offset_y + int((ymax / 1000.0) * screen_height)

    cx = offset_x + int((((xmin + xmax) / 2.0) / 1000.0) * screen_width)
    cy = offset_y + int((((ymin + ymax) / 2.0) / 1000.0) * screen_height)

    max_x = offset_x + screen_width - 1
    max_y = offset_y + screen_height - 1
    x1 = max(offset_x, min(max_x, x1))
    x2 = max(offset_x, min(max_x, x2))
    y1 = max(offset_y, min(max_y, y1))
    y2 = max(offset_y, min(max_y, y2))
    cx = max(offset_x, min(max_x, cx))
    cy = max(offset_y, min(max_y, cy))

    label = str(data.get("label") or "visual target").strip() or "visual target"
    return {
        "status": "ok",
        "x": cx,
        "y": cy,
        "rect": [x1, y1, x2, y2],
        "box_2d": [ymin, xmin, ymax, xmax],
        "label": label,
    }


async def locate_visual_target(
    image: Image.Image,
    target: str,
    api_key: str,
    model_id: str = "gemini-3.5-flash-lite",
    client: Optional[Any] = None,
    screen_rect: Optional[tuple[int, int, int, int]] = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Locate a visual UI target on a clean screenshot using Gemini 2D bounding-box grounding."""
    query = target.strip()
    if not query:
        return {"status": "error", "detail": "Visual target description cannot be empty."}
    if client is None and not api_key:
        return {"status": "error", "detail": "GEMINI_API_KEY is missing for visual grounding."}

    offset_x, offset_y, screen_w, screen_h = screen_rect or (0, 0, image.width, image.height)
    jpeg_bytes, _w, _h = encode_image_to_jpeg(
        image,
        max_width=1024,
        max_height=576,
        quality=75,
        controls=None,
        draw_grid=False,
    )

    prompt = (
        "Locate the exact UI element, icon, thumbnail, or region on this desktop screenshot matching:\n"
        f"Target: {query}\n\n"
        "Return ONLY JSON with keys:\n"
        '- "found": boolean (true if clearly visible, false otherwise)\n'
        '- "box_2d": [ymin, xmin, ymax, xmax] in 0-1000 normalized image coordinates tightly around the clickable target\n'
        '- "label": short description of the matched element\n'
    )

    try:
        active_client = client or genai.Client(api_key=api_key)
        contents = [
            types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
            prompt,
        ]
        try:
            resp = await asyncio.wait_for(
                active_client.aio.models.generate_content(
                    model=model_id,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.0,
                        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL),
                    ),
                ),
                timeout=timeout,
            )
        except Exception as exc:
            err_msg = str(exc).upper()
            if "400" in err_msg or "INVALID_ARGUMENT" in err_msg or "THINKING" in err_msg:
                resp = await asyncio.wait_for(
                    active_client.aio.models.generate_content(
                        model=model_id,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=0.0,
                        ),
                    ),
                    timeout=timeout,
                )
            else:
                raise
        raw_text = (getattr(resp, "text", None) or "").strip()
    except asyncio.TimeoutError:
        return {"status": "error", "detail": f"Visual grounding timed out after {timeout:.0f}s."}
    except Exception as exc:
        return {"status": "error", "detail": f"Visual grounding failed: {exc}"}

    return parse_grounding_response(
        raw_text=raw_text,
        screen_width=screen_w,
        screen_height=screen_h,
        offset_x=offset_x,
        offset_y=offset_y,
    )
