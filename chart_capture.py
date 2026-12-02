from playwright.sync_api import sync_playwright

def capture_dashboard_chart(
    url: str = "http://127.0.0.1:8000",
    selector: str | None = "#chartsPanel",
    width: int = 1280,
    height: int = 720,
    wait_ms: int = 1000,
    save_path: str | None = None,
) -> bytes:
    """
    Opens the local dashboard in a headless Chromium browser and returns
    a high-fidelity PNG screenshot as raw bytes.
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            # device_scale_factor=2 gives sharp, retina-level chart text and candles
            context = browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=2,
            )
            page = context.new_page()
            page.goto(url, wait_until="networkidle")

            # Brief pause so any JS charting library finishes drawing
            if wait_ms > 0:
                page.wait_for_timeout(wait_ms)

            # Capture either a specific chart container or the full viewport
            if selector:
                element = page.locator(selector)
                element.wait_for(state="visible")
                image_bytes = element.screenshot(path=save_path, type="png")
            else:
                image_bytes = page.screenshot(path=save_path, type="png")

            return image_bytes
        finally:
            browser.close()
