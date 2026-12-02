"""On-demand visual chart analysis using Playwright + Groq Vision."""
from __future__ import annotations

import base64
import json
import os
import time
from typing import Any

from groq import Groq

DEFAULT_VISION_MODEL = "qwen/qwen3.8-27b"
DEFAULT_DASHBOARD_URL = "http://127.0.0.1:8000/"


def _capture_chart_png(url: str) -> bytes:
    """Capture the #chartsPanel element from the local AXIOM dashboard."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 1400})
            page.goto(url, wait_until="networkidle", timeout=15000)
            panel = page.locator("#chartsPanel")
            panel.wait_for(state="visible", timeout=10000)
            return panel.screenshot(type="png")
        finally:
            browser.close()


def analyze_charts(
    market: dict[str, Any] | None = None,
    spot: float | None = None,
    model: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Capture the 1m/5m/15m chart panel and return structured Groq Vision analysis."""
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is not configured on the server.")

    vision_model = os.environ.get("GROQ_VISION_MODEL", DEFAULT_VISION_MODEL).strip() or DEFAULT_VISION_MODEL
    dashboard_url = os.environ.get("VISION_DASHBOARD_URL", DEFAULT_DASHBOARD_URL).strip() or DEFAULT_DASHBOARD_URL

    png_bytes = _capture_chart_png(dashboard_url)
    b64_img = base64.b64encode(png_bytes).decode("ascii")

    target = (market or {}).get("target")
    ticker = (market or {}).get("ticker")
    prob_above = (model or {}).get("prob_above")

    prompt = (
        "You are a technical chart analyst reviewing BTC/USD 1m, 5m, and 15m BRTI candlestick charts "
        "with a dashed horizontal contract target line. "
        f"Context: ticker={ticker}, spot={spot}, target={target}, model_prob_above={prob_above}. "
        'Respond ONLY with a valid JSON object containing exactly two keys: '
        '"bias" (one of "ABOVE", "BELOW", or "NEUTRAL") and '
        '"summary" (2-3 concise sentences describing trend, structure, and distance to the target line).'
    )

    client = Groq(api_key=api_key)
    completion = client.chat.completions.create(
        model=vision_model,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64_img}"},
                    },
                ],
            }
        ],
    )

    raw_content = completion.choices[0].message.content or "{}"
    parsed = json.loads(raw_content)
    bias = str(parsed.get("bias", "NEUTRAL")).upper()
    if bias not in ("ABOVE", "BELOW", "NEUTRAL"):
        bias = "NEUTRAL"

    return {
        "available": True,
        "bias": bias,
        "summary": str(parsed.get("summary", "")).strip() or "No summary returned.",
        "model": vision_model,
        "updated_at": time.time(),
    }
