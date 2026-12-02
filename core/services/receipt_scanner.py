"""Optional AI Receipt Scanner powered by Gemini Vision."""
from __future__ import annotations

import base64
import json
import logging
from typing import Any

import httpx
from django.conf import settings

logger = logging.getLogger(__name__)

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"


def scan_receipt_image(
    image_bytes: bytes, mime_type: str, category_names: list[str], api_key: str = ""
) -> dict[str, Any]:
    effective_key = (api_key or getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    if not effective_key:
        return {
            "ok": False,
            "error": "Add a Gemini API key in Settings → AI Receipt Scanner (or set GEMINI_API_KEY in server .env) to enable receipt scanning.",
        }
    if not image_bytes:
        return {"ok": False, "error": "No image data uploaded."}

    cats_csv = ", ".join(category_names) if category_names else "Groceries, Dining Out, Auto Maintenance, Home & Yard"
    prompt = (
        "Extract the receipt details as strict JSON with keys: "
        '{"merchant": string, "amount": number, "date": "YYYY-MM-DD", "category": string, "notes": string}. '
        f"Pick category from: [{cats_csv}]. Return ONLY raw JSON with no markdown fences."
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": mime_type or "image/jpeg",
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }

    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(GEMINI_URL, params={"key": effective_key}, json=payload)
            resp.raise_for_status()
            data = resp.json()
        text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "{}")
        )
        parsed = json.loads(text)
        return {
            "ok": True,
            "merchant": str(parsed.get("merchant") or "").strip(),
            "amount": parsed.get("amount"),
            "date": str(parsed.get("date") or "").strip(),
            "category": str(parsed.get("category") or "").strip(),
            "notes": str(parsed.get("notes") or "").strip(),
        }
    except Exception as exc:
        logger.warning("Receipt scan failed: %s", exc)
        return {"ok": False, "error": f"Receipt scan failed: {exc}"}
