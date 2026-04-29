import asyncio
import json
import re
from pathlib import Path
from typing import Dict, List

from playwright.async_api import async_playwright

TOKENS_DIR = Path(r"c:\max\export_8581467542_1776988871")
OUTPUT_PATH = Path(r"c:\max\max-token-results-browser-verbose.json")

APP_URL = "https://web.max.ru/"
LOAD_TIMEOUT_MS = 30000
WAIT_AFTER_RELOAD_MS = 7000
WORKERS = 4

AUTH_LINE_RE = re.compile(r"^localStorage\.setItem\('__oneme_auth','(.+)'\);$")
DEVICE_LINE_RE = re.compile(r"^localStorage\.setItem\('__oneme_device_id','(.+)'\);$")


def parse_token_file(text: str) -> Dict:
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if len(lines) < 4:
        return {"ok": False, "error": "not_enough_lines"}

    auth_match = AUTH_LINE_RE.match(lines[3])
    if not auth_match:
        return {"ok": False, "error": "auth_line_not_found"}

    try:
        auth = json.loads(auth_match.group(1))
    except Exception:
        return {"ok": False, "error": "bad_auth_json"}

    token = auth.get("token")
    viewer_id = auth.get("viewerId")
    device_id = None
    device_match = DEVICE_LINE_RE.match(lines[2]) if len(lines) > 2 else None
    if device_match:
        device_id = device_match.group(1)

    if not isinstance(token, str) or not token.startswith("An_"):
        return {"ok": False, "error": "bad_token"}
    if not isinstance(viewer_id, int):
        return {"ok": False, "error": "bad_viewerId"}

    return {
        "ok": True,
        "token": token,
        "viewerId": viewer_id,
        "deviceId": device_id,
    }


def classify_page(text: str) -> Dict[str, str]:
    t = (text or "").lower()
    if "sign in to max via qr code" in t or "scan the qr code" in t:
        return {"status": "dead", "reason": "qr_login_screen_en"}

    # Localized fallback for cp1251 mojibake / russian qr wording.
    if ("qr" in t and len(t.strip()) < 1500) or "qr-код" in t or "qr-���" in t:
        return {"status": "dead", "reason": "qr_login_screen_ru"}

    return {"status": "alive", "reason": "content_loaded"}


async def check_one(browser, entry: Dict, idx: int, total: int) -> Dict:
    context = await browser.new_context(
        viewport={"width": 1366, "height": 900},
        locale="ru-RU",
        timezone_id="Europe/Moscow",
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
    )
    page = await context.new_page()
    try:
        await page.goto(APP_URL, wait_until="domcontentloaded", timeout=LOAD_TIMEOUT_MS)
        await page.evaluate(
            """({token, viewerId, deviceId}) => {
                sessionStorage.clear();
                localStorage.clear();
                if (deviceId) localStorage.setItem("__oneme_device_id", deviceId);
                localStorage.setItem("__oneme_auth", JSON.stringify({ token, viewerId }));
            }""",
            {
                "token": entry["token"],
                "viewerId": entry["viewerId"],
                "deviceId": entry.get("deviceId"),
            },
        )

        await page.reload(wait_until="domcontentloaded", timeout=LOAD_TIMEOUT_MS)
        await page.wait_for_timeout(WAIT_AFTER_RELOAD_MS)
        text = await page.inner_text("body")
        cls = classify_page(text)

        return {
            "file": entry["file"],
            "viewerId": entry["viewerId"],
            "status": cls["status"],
            "reason": cls["reason"],
            "idx": idx,
            "total": total,
        }
    except Exception as exc:
        return {
            "file": entry["file"],
            "viewerId": entry["viewerId"],
            "status": "error",
            "reason": f"exception:{type(exc).__name__}",
            "idx": idx,
            "total": total,
        }
    finally:
        await page.close()
        await context.close()


async def main():
    files = sorted(TOKENS_DIR.glob("*.txt"))
    parsed: List[Dict] = []
    for f in files:
        data = parse_token_file(f.read_text(encoding="utf-8", errors="replace"))
        parsed.append({"file": f.name, **data})

    results: List[Dict] = [
        {"file": row["file"], "status": "parse_error", "reason": row["error"]}
        for row in parsed
        if not row["ok"]
    ]
    to_check = [row for row in parsed if row["ok"]]

    print("=== MAX Token Browser Check (Verbose) ===")
    print(f"Found files: {len(files)}")
    print(f"Valid for check: {len(to_check)}")
    print(f"Workers: {WORKERS}")
    print("Logs: each line = [done/total] file -> status (reason)")
    print()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )

        sem = asyncio.Semaphore(WORKERS)
        done = 0
        alive = 0
        dead = 0
        err = 0

        async def run_guarded(entry: Dict, idx: int, total: int):
            nonlocal done, alive, dead, err
            async with sem:
                r = await check_one(browser, entry, idx, total)
                results.append(r)
                done += 1
                if r["status"] == "alive":
                    alive += 1
                elif r["status"] == "dead":
                    dead += 1
                elif r["status"] == "error":
                    err += 1

                print(
                    f"[{done}/{len(to_check)}] {r['file']} -> {r['status']} "
                    f"({r.get('reason', '-')}) | alive={alive} dead={dead} error={err}"
                )

        tasks = [
            asyncio.create_task(run_guarded(entry, i, len(to_check)))
            for i, entry in enumerate(to_check, start=1)
        ]
        await asyncio.gather(*tasks)
        await browser.close()

    summary = {
        "total": len(results),
        "alive": sum(1 for x in results if x["status"] == "alive"),
        "dead": sum(1 for x in results if x["status"] == "dead"),
        "parse_error": sum(1 for x in results if x["status"] == "parse_error"),
        "error": sum(1 for x in results if x["status"] == "error"),
        "mode": "browser-headless-verbose",
    }

    OUTPUT_PATH.write_text(
        json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print()
    print("SUMMARY:", summary)
    print(f"Saved: {OUTPUT_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
