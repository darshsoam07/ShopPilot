"""Browser integration test: checkout double-submit lock & 409 stock-conflict surfacing."""
import asyncio
import os
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit
from playwright.async_api import async_playwright, expect

WEB = Path(__file__).resolve().parents[1]
API = "http://fixture.invalid"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def exercise(origin: str) -> None:
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel=os.getenv("PW_CHANNEL", "chrome") or None)
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        await page.add_init_script("sessionStorage.setItem('shoppilot_access_token', 'fixture')")

        product = dict(
            id=2,
            sku="AUD-NOVA-001",
            name="Nova Wireless Headphones",
            brand="Nova",
            category="Audio",
            specifications={"Finish": "Obsidian", "Configuration": "Standard"},
            price="4999.00",
            stock_quantity=1,
            description="Studio wireless headphones",
            image_url="/demo/nova.jpg",
            gallery_images=[],
            family="nova",
            is_active=True,
        )
        checkout_posts = []
        in_flight = asyncio.Event()
        release_response = asyncio.Event()

        async def respond(route):
            path = urlsplit(route.request.url).path
            if path.endswith("/auth/me"):
                return await route.fulfill(json=dict(id=1, role="customer", full_name="Resilience Tester", email="r@example.invalid"))
            if path.endswith("/addresses"):
                return await route.fulfill(json=[dict(id=10, is_default=True, details=dict(
                    recipient_name="Resilience Tester", phone="9876543210", address_line1="42 Market St",
                    city="Delhi", postal_code="110001", country="India",
                ))])
            if path.endswith("/cart"):
                return await route.fulfill(json=dict(id=1, items=[dict(id=1, product_id=2, quantity=1, product=product)],
                                                     item_count=1, subtotal="4999.00", updated_at="2026-12-02T00:00:00Z"))
            if path.endswith("/orders/checkout"):
                checkout_posts.append(route.request.post_data_json)
                in_flight.set()
                await release_response.wait()
                return await route.fulfill(status=409, json={"detail": "Insufficient stock for Nova Wireless Headphones"})
            return await route.fulfill(json=[])

        await page.route(API + "/**", respond)
        await page.goto(origin + "/checkout", wait_until="domcontentloaded")
        await page.get_by_role("button", name="Continue to payment").click()
        await page.get_by_role("button", name="Review order").click()

        place_btn = page.get_by_role("button", name="Place order")
        await expect(place_btn).to_be_enabled()

        # Fire two synchronous clicks in the same frame before React re-renders disabled state.
        await place_btn.evaluate("el => { el.click(); el.click(); }")
        await asyncio.wait_for(in_flight.wait(), timeout=5)
        await expect(place_btn).to_be_disabled()
        # Even dispatching another click while in-flight must not emit a second request.
        await place_btn.dispatch_event("click")
        assert len(checkout_posts) == 1, f"Expected 1 checkout POST while in-flight, saw {len(checkout_posts)}"

        release_response.set()
        alert = page.get_by_role("alert")
        await expect(alert).to_contain_text("Insufficient stock for Nova Wireless Headphones")
        await expect(place_btn).to_be_enabled()
        await browser.close()
        print("PASS checkout_resilience_browser")


def run() -> None:
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        ["node", "node_modules/vite/bin/vite.js", "--host", "127.0.0.1", "--port", str(port), "--strictPort"],
        cwd=WEB,
        env={**os.environ, "VITE_API_URL": API},
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                if server.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Vite did not start")
                time.sleep(0.1)
        asyncio.run(exercise(origin))
    finally:
        server.terminate()
        server.wait(timeout=10)


if __name__ == "__main__":
    run()
