"""MoDOT I-70 Wentzville <-> Foristell live HLS camera integration."""
from __future__ import annotations

import logging
import re
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MODOT_STREAMING_CAMS_URL = "https://traveler.modot.org/timconfig/feed/desktop/StreamingCams2.json"

WENTZVILLE_FORISTELL_CAMERAS: list[dict[str, Any]] = [
    {
        "id": "modot-123",
        "name": "I-70 @ Hwy T/W (Foristell, MM 203.9)",
        "mile_marker": 203.9,
        "lat": 38.8167,
        "lon": -90.9534,
        "stream_url": "https://sfs03-traveler.modot.mo.gov/rtplive/MODOT_CAM_123/playlist.m3u8",
    },
    {
        "id": "modot-102",
        "name": "I-70 E/O Foristell (MM 205.2)",
        "mile_marker": 205.2,
        "lat": 38.8094,
        "lon": -90.9272,
        "stream_url": "https://sfs03-traveler.modot.mo.gov/rtplive/MODOT_CAM_102/playlist.m3u8",
    },
    {
        "id": "modot-103",
        "name": "I-70 E/O Hwy T/W (MM 206.8)",
        "mile_marker": 206.8,
        "lat": 38.8056,
        "lon": -90.9084,
        "stream_url": "https://sfs01-traveler.modot.mo.gov/rtplive/MODOT_CAM_103/playlist.m3u8",
    },
    {
        "id": "modot-104",
        "name": "I-70 W/O Wentzville Pkwy",
        "mile_marker": 207.7,
        "lat": 38.8043,
        "lon": -90.8937,
        "stream_url": "https://sfs02-traveler.modot.mo.gov/rtplive/MODOT_CAM_104/playlist.m3u8",
    },
    {
        "id": "modot-244",
        "name": "I-70 @ Wentzville Pkwy (MM 208.3)",
        "mile_marker": 208.3,
        "lat": 38.8101,
        "lon": -90.8745,
        "stream_url": "https://sfs01-traveler.modot.mo.gov/rtplive/MODOT_CAM_244/playlist.m3u8",
    },
    {
        "id": "modot-124",
        "name": "I-70 E/O Wentzville Pkwy (MM 208.8)",
        "mile_marker": 208.8,
        "lat": 38.8101,
        "lon": -90.8700,
        "stream_url": "https://sfs01-traveler.modot.mo.gov/rtplive/MODOT_CAM_124/playlist.m3u8",
    },
    {
        "id": "modot-105",
        "name": "I-70 @ Hwy Z (MM 209.6)",
        "mile_marker": 209.6,
        "lat": 38.8055,
        "lon": -90.8537,
        "stream_url": "https://sfs03-traveler.modot.mo.gov/rtplive/MODOT_CAM_105/playlist.m3u8",
    },
    {
        "id": "modot-125",
        "name": "I-70 @ I-64 (Wentzville, MM 210.5)",
        "mile_marker": 210.5,
        "lat": 38.8065,
        "lon": -90.8395,
        "stream_url": "https://sfs02-traveler.modot.mo.gov/rtplive/MODOT_CAM_125/playlist.m3u8",
    },
]


def _extract_mm(location: str, lon: float) -> float:
    m = re.search(r"MM\s*([0-9]+(?:\.[0-9]+)?)", location or "", re.IGNORECASE)
    if m:
        return float(m.group(1))
    # Fallback approximate west->east ordering by longitude
    return round(203.0 + (lon + 90.96) * 60.0, 1)


def parse_modot_corridor_feed(raw_cams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter MoDOT camera JSON for the I-70 Wentzville <-> Foristell corridor."""
    results: list[dict[str, Any]] = []
    for cam in raw_cams:
        stream_url = cam.get("html") or cam.get("stream_url") or ""
        if not stream_url:
            continue
        loc = str(cam.get("location") or "")
        lat = float(cam.get("y") or cam.get("lat") or 0.0)
        lon = float(cam.get("x") or cam.get("lon") or 0.0)
        in_bbox = (38.78 <= lat <= 38.85) and (-90.99 <= lon <= -90.82)
        in_name = any(
            kw in loc.lower()
            for kw in ("wentzville", "foristell", "70 at t-w", "70 e/o t-w", "70 at z", "70 at 64")
        )
        if not (in_bbox or in_name):
            continue
        cam_id = re.sub(r"[^a-z0-9]+", "-", loc.lower()).strip("-") or "modot-cam"
        m = re.search(r"MODOT_CAM_(\d+)", stream_url)
        if m:
            cam_id = f"modot-{m.group(1)}"
        results.append(
            {
                "id": cam_id,
                "name": loc,
                "mile_marker": _extract_mm(loc, lon),
                "lat": lat,
                "lon": lon,
                "stream_url": stream_url,
            }
        )
    results.sort(key=lambda item: (item["mile_marker"], item["lon"]))
    return results


def refresh_modot_corridor_cameras(household) -> list[dict[str, Any]]:
    """Fetch fresh MoDOT camera feed and update household.traffic_cameras_json."""
    try:
        with httpx.Client(timeout=12.0) as client:
            resp = client.get(MODOT_STREAMING_CAMS_URL, headers={"User-Agent": "Hearth/1.0"})
            resp.raise_for_status()
            parsed = parse_modot_corridor_feed(resp.json())
            if parsed:
                household.traffic_cameras_json = parsed
                household.save(update_fields=["traffic_cameras_json"])
                return parsed
    except Exception as exc:
        logger.warning("MoDOT camera refresh failed: %s", exc)
    if not household.traffic_cameras_json:
        household.traffic_cameras_json = list(WENTZVILLE_FORISTELL_CAMERAS)
        household.save(update_fields=["traffic_cameras_json"])
    return household.traffic_cameras_json
