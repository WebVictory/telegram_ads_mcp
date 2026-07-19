"""Async Playwright client for ads.telegram.org (server-rendered HTML forms)."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)

from telegram_ads_mcp.exceptions import AuthExpiredError
from telegram_ads_mcp.parsing import _AD_ID_RE, extract_ad_id, parse_decimal, parse_int_commas
from telegram_ads_mcp.paths import ensure_secure_file, resolve_auth_state_path

BASE = "https://ads.telegram.org"
DEFAULT_AUTH_STATE = resolve_auth_state_path()

TargetType = Literal["search", "bots", "channels"]
AdStatus = Literal["Active", "On Hold"]
StatsPeriod = Literal["day", "days", "5min"]


@dataclass
class DryRunResult:
    action: str
    params: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"dry_run": True, "action": self.action, **self.params}


def choose_account(
    accounts: list[dict[str, str]], preferred_name: str | None
) -> dict[str, str]:
    """Pick an account by substring match, or auto-select when unambiguous."""
    if not accounts:
        raise ValueError("No accounts available")

    if preferred_name:
        needle = preferred_name.lower()
        match = next(
            (a for a in accounts if needle in a["name"].lower()),
            None,
        )
        if match is None:
            names = ", ".join(a["name"] for a in accounts)
            raise ValueError(
                f"Account '{preferred_name}' not found. Available: {names}"
            )
        return match

    if len(accounts) == 1:
        return accounts[0]

    names = ", ".join(a["name"] for a in accounts)
    raise ValueError(
        f"TELEGRAM_ADS_ACCOUNT is not set. Set it to one of: {names}"
    )


class TelegramAdsClient:
    def __init__(
        self,
        storage_state: str | Path = DEFAULT_AUTH_STATE,
        headless: bool = True,
        account_name: str | None = None,
    ) -> None:
        self._storage_state = Path(storage_state)
        if not self._storage_state.exists():
            raise FileNotFoundError(
                f"Auth state not found: {self._storage_state}. "
                "Run: python -m telegram_ads_mcp.auth_setup"
            )
        self._headless = headless
        self._account_name = account_name or os.environ.get("TELEGRAM_ADS_ACCOUNT")
        self._p: Playwright | None = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self._account_ready = False
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ lifecycle

    async def _ensure_started(self) -> Page:
        if self.page is not None:
            return self.page
        self._p = await async_playwright().start()
        self.browser = await self._p.chromium.launch(headless=self._headless)
        self.context = await self.browser.new_context(
            storage_state=str(self._storage_state)
        )
        self.page = await self.context.new_page()
        return self.page

    async def close(self) -> None:
        if self.browser:
            await self.browser.close()
        if self._p:
            await self._p.stop()
        self.page = None
        self.context = None
        self.browser = None
        self._p = None
        self._account_ready = False

    async def __aenter__(self) -> TelegramAdsClient:
        await self._ensure_started()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    # ------------------------------------------------------------------ navigation

    async def _dismiss_ad_blocker(self, page: Page) -> None:
        blocker = page.locator("text=Turn off ad blocker")
        if await blocker.count() > 0 and await blocker.first.is_visible():
            close = page.get_by_role("button", name="Close")
            if await close.count() > 0:
                await close.first.click()

    async def _check_auth(self, page: Page) -> None:
        url = page.url
        if "ads.telegram.org" not in url:
            raise AuthExpiredError()
        for text in ("Log in with Telegram", "Login with Telegram"):
            marker = page.get_by_text(text, exact=False)
            if await marker.count() > 0 and await marker.first.is_visible():
                raise AuthExpiredError()

    async def list_accounts(self) -> list[dict[str, str]]:
        async with self._lock:
            return await self._list_accounts_unlocked()

    async def _list_accounts_unlocked(self) -> list[dict[str, str]]:
        page = await self._ensure_started()
        await page.goto(
            f"{BASE}/choose_account?to=account", wait_until="domcontentloaded"
        )
        await self._check_auth(page)
        accounts: list[dict[str, str]] = []
        for link in await page.locator("a[href^='/choose_account/']").all():
            href = await link.get_attribute("href") or ""
            if href.endswith("/new"):
                continue
            text = (await link.inner_text()).strip().replace("\n", " ")
            token = href.rsplit("/", 1)[-1]
            accounts.append({"name": text, "token": token, "href": href})
        seen: set[str] = set()
        unique: list[dict[str, str]] = []
        for acc in accounts:
            if acc["token"] in seen:
                continue
            seen.add(acc["token"])
            unique.append(acc)
        return unique

    async def _ensure_account(self, page: Page) -> None:
        if self._account_ready and "/choose_account" not in page.url:
            return
        if "/choose_account" not in page.url:
            # Probe whether account is already selected
            await page.goto(f"{BASE}/account", wait_until="domcontentloaded")
            await self._dismiss_ad_blocker(page)
            await self._check_auth(page)
            if "/choose_account" not in page.url:
                self._account_ready = True
                return

        accounts = await self._list_accounts_unlocked()
        if not accounts:
            raise AuthExpiredError("No accounts available — session may be expired")

        match = choose_account(accounts, self._account_name)

        await page.goto(f"{BASE}{match['href']}", wait_until="domcontentloaded")
        await self._dismiss_ad_blocker(page)
        await self._check_auth(page)
        if "/choose_account" in page.url and "Please complete" in await page.locator(
            "body"
        ).inner_text():
            raise RuntimeError(
                f"Account '{match['name']}' requires profile completion before use"
            )
        if self.context:
            await self.context.storage_state(path=str(self._storage_state))
            ensure_secure_file(self._storage_state)
        self._account_ready = True

    async def _goto(self, path: str) -> Page:
        page = await self._ensure_started()
        await self._ensure_account(page)
        await page.goto(f"{BASE}{path}", wait_until="domcontentloaded")
        await self._dismiss_ad_blocker(page)
        await self._check_auth(page)
        if "/choose_account" in page.url:
            self._account_ready = False
            await self._ensure_account(page)
            await page.goto(f"{BASE}{path}", wait_until="domcontentloaded")
            await self._dismiss_ad_blocker(page)
            await self._check_auth(page)
        # Surface site 404s clearly
        body = await page.locator("body").inner_text()
        if "404 Not Found" in body or page.url.endswith("/404"):
            raise RuntimeError(f"404 Not Found for {path} (url={page.url})")
        return page

    def _dry_or_run(
        self, action: str, params: dict[str, Any], *, confirm: bool
    ) -> dict[str, Any] | None:
        if not confirm:
            return DryRunResult(action, params).as_dict()
        return None

    async def _read_validation_errors(self, page: Page) -> list[str]:
        errors: list[str] = []
        for selector in (".error", "[class*='invalid']", "[class*='error']"):
            loc = page.locator(selector)
            for i in range(await loc.count()):
                text = (await loc.nth(i).inner_text()).strip()
                if text:
                    errors.append(text)
        return errors

    async def _selected_radio(self, page: Page, names: list[str]) -> str | None:
        for name in names:
            radio = page.get_by_role("radio", name=name)
            if await radio.count() > 0 and await radio.first.is_checked():
                return name
        return None

    async def _read_targets(self, page: Page) -> list[dict[str, str]]:
        """Targets live in the first .pr-form-info-block (channels/bots/queries)."""
        block = page.locator(".pr-form-info-block").first
        if await block.count() == 0:
            return []
        targets: list[dict[str, str]] = []
        for el in await block.locator("a.value, span.value").all():
            text = (await el.inner_text()).strip()
            if not text:
                continue
            href = await el.get_attribute("href")
            item: dict[str, str] = {"name": text}
            if href:
                item["url"] = href
            targets.append(item)
        return targets

    async def _read_excluded_countries(self, page: Page) -> list[str]:
        blocks = page.locator(".pr-form-info-block")
        if await blocks.count() < 2:
            return []
        block = blocks.nth(1)
        return [
            (await el.inner_text()).strip()
            for el in await block.locator("span.value").all()
            if (await el.inner_text()).strip()
        ]

    async def _extract_ad_id_from_row(self, row) -> int | None:
        for link in await row.locator("a[href*='/account/ad/']").all():
            ad_id = extract_ad_id(await link.get_attribute("href"))
            if ad_id is not None:
                return ad_id
        return None

    # ------------------------------------------------------------------ list_ads

    async def list_ads(self) -> list[dict[str, Any]]:
        async with self._lock:
            page = await self._goto("/account")
            await page.wait_for_selector("table tbody tr", timeout=15_000)
            await page.wait_for_timeout(500)

            rows = page.locator("table tbody tr")
            result: list[dict[str, Any]] = []

            for i in range(await rows.count()):
                row = rows.nth(i)
                cells = row.locator("td")
                n = await cells.count()
                if n < 15:
                    continue
                text0 = (await cells.nth(0).inner_text()).strip()
                if not text0 or text0 == "Loading...":
                    continue

                ad_id = await self._extract_ad_id_from_row(row)
                title_cell = cells.nth(0)
                title_link = title_cell.locator("a").first
                title = (
                    (await title_link.inner_text()).strip()
                    if await title_link.count()
                    else text0.split("\n", 1)[0]
                )

                promo_href = None
                for link in await title_cell.locator("a").all():
                    href = await link.get_attribute("href") or ""
                    if "t.me" in href:
                        promo_href = href
                        break

                budget_link = cells.nth(11).locator("a[href*='edit_budget']").first
                status_link = cells.nth(13).locator("a[href*='edit_status']").first

                result.append(
                    {
                        "id": ad_id,
                        "title": title,
                        "promo_url": promo_href,
                        "views": parse_int_commas(await cells.nth(1).inner_text()),
                        "opened": parse_int_commas(await cells.nth(2).inner_text()),
                        "clicks": parse_int_commas(await cells.nth(3).inner_text()),
                        "actions": parse_int_commas(await cells.nth(4).inner_text()),
                        "ctr": (await cells.nth(5).inner_text()).strip(),
                        "cvr": (await cells.nth(6).inner_text()).strip(),
                        "cpm": parse_decimal(await cells.nth(7).inner_text()),
                        "cpc": parse_decimal(await cells.nth(8).inner_text()),
                        "cpa": parse_decimal(await cells.nth(9).inner_text()),
                        "spent": parse_decimal(await cells.nth(10).inner_text()),
                        "budget": parse_decimal(await cells.nth(11).inner_text()),
                        "budget_edit_url": (
                            await budget_link.get_attribute("href")
                            if await budget_link.count()
                            else None
                        ),
                        "target": (await cells.nth(12).inner_text()).strip(),
                        "status": (await cells.nth(13).inner_text()).strip(),
                        "status_edit_url": (
                            await status_link.get_attribute("href")
                            if await status_link.count()
                            else None
                        ),
                        "date_added": (await cells.nth(14).inner_text()).strip(),
                    }
                )

            return result

    # ------------------------------------------------------------------ get_ad_info

    async def get_ad_info(self, ad_id: int) -> dict[str, Any]:
        async with self._lock:
            page = await self._goto(f"/account/ad/{ad_id}")
            await page.wait_for_selector("input[name=title]", timeout=10_000)

            # Search ads have no ad text field; channels/bots do.
            text_loc = page.locator("textarea[name=text]")
            text = (
                await text_loc.input_value() if await text_loc.count() > 0 else None
            )

            cpm = await page.locator("input[name=cpm]").input_value()
            daily = await page.locator("input[name=daily_budget]").input_value()

            target_type = None
            tt = page.locator("input[name=target_type]")
            if await tt.count() > 0:
                target_type = await tt.input_value()

            status_map = {"1": "Active", "0": "On Hold"}
            status = None
            for radio in await page.locator("input[name=active]").all():
                if await radio.is_checked():
                    status = status_map.get(await radio.input_value())
                    break

            views_limit = None
            for radio in await page.locator("input[name=views_per_user]").all():
                if await radio.is_checked():
                    views_limit = await radio.input_value()
                    break

            picture = page.locator("input[name=picture]")
            show_bot_picture = (
                await picture.is_checked() if await picture.count() > 0 else False
            )

            return {
                "id": ad_id,
                "title": await page.locator("input[name=title]").input_value(),
                "text": text,
                "url": await page.locator("input[name=promote_url]").input_value(),
                "website_name": await self._optional_input(
                    page.locator("input[name=website_name]")
                ),
                "show_bot_picture": show_bot_picture,
                "cpm": cpm,
                "daily_budget": daily or None,
                "daily_views_limit": views_limit,
                "status": status,
                "target_type": target_type,
                "targets": await self._read_targets(page),
                "excluded_countries": await self._read_excluded_countries(page),
                "targets_readonly": True,
            }

    async def get_ad_decline_reason(self, ad_id: int) -> dict[str, Any]:
        """Parse decline reason from a declined ad page."""
        async with self._lock:
            page = await self._goto(f"/account/ad/{ad_id}")
            await page.wait_for_timeout(500)

            # Try common decline message containers
            reason = None
            for selector in (
                ".pr-alert--error",
                "[class*='decline']",
                "[class*='reject']",
                ".alert.alert-danger",
                ".alert-danger",
                ".banner--error",
                "[class*='banner']",
            ):
                loc = page.locator(selector)
                if await loc.count() > 0:
                    text = (await loc.first.inner_text()).strip()
                    if text:
                        reason = text
                        break

            # Fallback: scan body for anything between "Declined" and next section
            if not reason:
                body = await page.locator("body").inner_text()
                lines = [l.strip() for l in body.split("\n") if l.strip()]
                for i, line in enumerate(lines):
                    if "Declined" in line or "declined" in line.lower():
                        # Grab next 1-3 lines as the reason
                        next_lines = lines[i + 1 : i + 4]
                        reason = " ".join(next_lines) if next_lines else line
                        break

            return {
                "ad_id": ad_id,
                "reason": reason,
                "parsed": True,
            }

    async def _optional_input(self, locator) -> str | None:
        if await locator.count() == 0:
            return None
        value = await locator.first.input_value()
        return value or None

    async def _safe_checkbox(self, page: Page, label: str) -> bool:
        cb = page.get_by_label(label)
        if await cb.count() == 0:
            return False
        return await cb.first.is_checked()

    # ------------------------------------------------------------------ update_ad

    async def update_ad(
        self,
        ad_id: int,
        *,
        title: str | None = None,
        text: str | None = None,
        url: str | None = None,
        website_name: str | None = None,
        show_bot_picture: bool | None = None,
        daily_budget: float | None = None,
        daily_views_limit: int | None = None,
        status: AdStatus | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        params = {
            k: v
            for k, v in {
                "ad_id": ad_id,
                "title": title,
                "text": text,
                "url": url,
                "website_name": website_name,
                "show_bot_picture": show_bot_picture,
                "daily_budget": daily_budget,
                "daily_views_limit": daily_views_limit,
                "status": status,
            }.items()
            if v is not None
        }
        if dry := self._dry_or_run("update_ad", params, confirm=confirm):
            return dry

        async with self._lock:
            page = await self._goto(f"/account/ad/{ad_id}")

            # Build update params
            update_data: dict[str, Any] = {}
            if title is not None:
                update_data["title"] = title
            if text is not None:
                update_data["text"] = text
            if url is not None:
                update_data["url"] = url
            if website_name is not None:
                update_data["website_name"] = website_name
            if daily_views_limit is not None:
                update_data["daily_views_limit"] = daily_views_limit
            if status is not None:
                update_data["status"] = status

            if not update_data:
                return {"ok": True, "ad_id": ad_id}

            # Fill via JS with React-compatible setters
            await page.evaluate(
                """
                async (data) => {
                    const timeout = (ms) => new Promise(r => setTimeout(r, ms));
                    const qs = (s) => document.querySelector(s);

                    const setInput = (el, val) => {
                        if (!el) return;
                        const proto = el.tagName === "TEXTAREA"
                            ? window.HTMLTextAreaElement.prototype
                            : window.HTMLInputElement.prototype;
                        const nativeSetter = Object.getOwnPropertyDescriptor(proto, "value").set;
                        nativeSetter.call(el, val);
                        el.dispatchEvent(new Event("input", { bubbles: true }));
                        el.dispatchEvent(new Event("change", { bubbles: true }));
                    };

                    if (data.title) setInput(qs('input[name="title"]'), data.title);
                    if (data.text) setInput(qs('textarea[name="text"]'), data.text);
                    if (data.url) setInput(qs('input[name="promote_url"]'), data.url);
                    if (data.website_name) setInput(qs('input[name="website_name"]'), data.website_name);

                    if (data.daily_views_limit) {
                        const viewsLabel = qs(
                            'label.pr-radio-button input[name="views_per_user"][value="' + data.daily_views_limit + '"]'
                        )?.closest("label");
                        if (viewsLabel) viewsLabel.click();
                    }

                    if (data.status) {
                        const sv = data.status === "Active" ? "1" : "0";
                        const statusLabel = qs(
                            'label.radio-item input[name="active"][value="' + sv + '"]'
                        )?.closest("label");
                        if (statusLabel) statusLabel.click();
                    }

                    await timeout(500);
                }
                """,
                update_data,
            )

            await page.wait_for_timeout(300)

            # Click Save Changes
            await page.evaluate("document.querySelector('button.pr-btn')?.click()")
            await page.wait_for_timeout(3000)

            errors = await self._read_validation_errors(page)
            if errors:
                return {"ok": False, "errors": errors}

            return {"ok": True, "ad_id": ad_id}

    async def archive_ad(self, ad_id: int, *, confirm: bool = False) -> dict[str, Any]:
        """Archive (delete) an ad via the API directly."""
        params = {"ad_id": ad_id}
        if dry := self._dry_or_run("archive_ad", params, confirm=confirm):
            return dry

        async with self._lock:
            page = await self._goto("/account")
            await page.wait_for_selector("table tbody tr", timeout=15_000)
            await page.wait_for_timeout(500)

            api_url = await page.evaluate("() => (typeof Aj !== 'undefined' && Aj.apiUrl) ? Aj.apiUrl : null")
            owner_id = await page.evaluate(
                "() => (typeof Aj !== 'undefined' && Aj.state && Aj.state.ownerId) ? Aj.state.ownerId : null"
            )
            if not api_url or not owner_id:
                return {"ok": False, "error": "Missing apiUrl or owner_id"}

            api_url = api_url.replace("\\/", "/")

            async def _api_call(page, api_url, body):
                return await page.evaluate(
                    f"""
                    async () => {{
                        const resp = await fetch('{api_url}', {{
                            method: 'POST',
                            headers: {{
                                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                                'X-Requested-With': 'XMLHttpRequest',
                                'Accept': 'application/json, text/javascript, */*; q=0.01'
                            }},
                            body: '{body}',
                            credentials: 'include'
                        }});
                        return await resp.json();
                    }}
                """
                )

            # Step 1: request delete, get confirm_hash
            step1 = await _api_call(
                page, api_url, f"owner_id={owner_id}&ad_id={ad_id}&method=deleteAd"
            )
            effective_owner_id = owner_id
            if step1.get("error"):
                # Ad is active — pause on edit_status page, then retry
                await self._goto(f"/account/ad/{ad_id}/edit_status")
                edit_api_url = await page.evaluate("() => (typeof Aj !== 'undefined' && Aj.apiUrl) ? Aj.apiUrl : null")
                if not edit_api_url:
                    return {"ok": False, "error": "Missing apiUrl on edit_status page"}
                edit_api_url = edit_api_url.replace("\\/", "/")

                # Extract owner_id and ad_id from form hidden fields
                form_ids = await page.evaluate(
                    """
                    () => {
                        const ownerEl = document.querySelector('[name="owner_id"]');
                        const adEl = document.querySelector('[name="ad_id"]');
                        return {
                            owner_id: ownerEl ? ownerEl.value : null,
                            ad_id: adEl ? adEl.value : null
                        };
                    }
                    """
                )
                effective_owner_id = form_ids.get("owner_id") or owner_id
                effective_ad_id = form_ids.get("ad_id") or ad_id

                pause = await _api_call(
                    page, edit_api_url, f"owner_id={effective_owner_id}&ad_id={effective_ad_id}&method=editAdStatus&active=0"
                )
                if pause.get("error"):
                    return {"ok": False, "error": f"Could not pause: {pause}"}
                await page.wait_for_timeout(500)

                # Go back to account and re-extract api_url (owner_id stays from form)
                page = await self._goto("/account")
                await page.wait_for_selector("table tbody tr", timeout=15_000)
                await page.wait_for_timeout(500)
                api_url = await page.evaluate("() => (typeof Aj !== 'undefined' && Aj.apiUrl) ? Aj.apiUrl : null")
                if not api_url:
                    return {"ok": False, "error": "Missing apiUrl after returning to account"}
                api_url = api_url.replace("\\/", "/")

                step1 = await _api_call(
                    page, api_url, f"owner_id={effective_owner_id}&ad_id={ad_id}&method=deleteAd"
                )
                if step1.get("error"):
                    import re
                    match = re.search(r'(\d+)\s*minutes?', step1["error"])
                    if match:
                        wait_minutes = int(match.group(1))
                        for attempt in range(wait_minutes * 6):  # check every 10s
                            await page.wait_for_timeout(10_000)
                            step1 = await _api_call(
                                page, api_url, f"owner_id={effective_owner_id}&ad_id={ad_id}&method=deleteAd"
                            )
                            if not step1.get("error"):
                                break
                    if step1.get("error"):
                        return {"ok": False, "error": f"Could not delete after pausing: {step1}"}

            confirm_hash = (step1.get("data", {}) or {}).get("confirm_hash") or step1.get("confirm_hash")
            if not confirm_hash:
                return {"ok": False, "error": f"No confirm_hash: {step1}"}

            step2 = await _api_call(
                page, api_url,
                f"owner_id={effective_owner_id}&ad_id={ad_id}&method=deleteAd&confirm_hash={confirm_hash}"
            )
            if step2.get("error"):
                return {"ok": False, "error": f"Confirm failed: {step2}"}

            return {"ok": True, "ad_id": ad_id, "action": "archived"}

    # ------------------------------------------------------------------ modals

    async def set_cpm(
        self, ad_id: int, cpm: float, *, confirm: bool = False
    ) -> dict[str, Any]:
        params = {"ad_id": ad_id, "cpm": cpm}
        if dry := self._dry_or_run("set_cpm", params, confirm=confirm):
            return dry

        async with self._lock:
            page = await self._goto(f"/account/ad/{ad_id}/edit_cpm")
            await page.locator("form input").first.fill(str(cpm))
            await page.get_by_role("button", name="Save").click()
            return {"ok": True, "ad_id": ad_id, "cpm": cpm}

    async def set_status(
        self,
        ad_id: int,
        status: AdStatus,
        *,
        confirm: bool = False,
    ) -> dict[str, Any]:
        params = {"ad_id": ad_id, "status": status}
        if dry := self._dry_or_run("set_status", params, confirm=confirm):
            return dry

        async with self._lock:
            page = await self._goto(f"/account/ad/{ad_id}/edit_status")
            await page.wait_for_timeout(500)

            api_url = await page.evaluate("() => (typeof Aj !== 'undefined' && Aj.apiUrl) ? Aj.apiUrl : null")
            owner_id = await page.evaluate(
                """
                () => {
                    const el = document.querySelector('[name="owner_id"]');
                    return el ? el.value : null;
                }
                """
            )
            if not api_url or not owner_id:
                return {"ok": False, "error": "Missing apiUrl or owner_id"}
            api_url = api_url.replace("\\/", "/")

            active = "1" if status == "Active" else "0"
            result = await page.evaluate(
                f"""
                async () => {{
                    const resp = await fetch('{api_url}', {{
                        method: 'POST',
                        headers: {{
                            'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                            'X-Requested-With': 'XMLHttpRequest',
                            'Accept': 'application/json, text/javascript, */*; q=0.01'
                        }},
                        body: 'owner_id={owner_id}&ad_id={ad_id}&method=editAdStatus&active={active}',
                        credentials: 'include'
                    }});
                    return await resp.json();
                }}
                """
            )
            if result.get("error"):
                return {"ok": False, "ad_id": ad_id, "error": result["error"]}
            return {"ok": True, "ad_id": ad_id, "status": status}

    async def increase_budget(
        self,
        ad_id: int,
        amount: float,
        *,
        confirm: bool = False,
    ) -> dict[str, Any]:
        params = {"ad_id": ad_id, "delta_ton": amount}
        if dry := self._dry_or_run("increase_budget", params, confirm=confirm):
            return dry

        async with self._lock:
            page = await self._goto(f"/account/ad/{ad_id}/edit_budget")
            await page.wait_for_timeout(500)

            api_url = await page.evaluate("() => (typeof Aj !== 'undefined' && Aj.apiUrl) ? Aj.apiUrl : null")
            owner_id = await page.evaluate(
                """
                () => {
                    const el = document.querySelector('[name="owner_id"]');
                    return el ? el.value : null;
                }
                """
            )
            if not api_url or not owner_id:
                return {"ok": False, "error": "Missing apiUrl or owner_id"}
            api_url = api_url.replace("\\/", "/")

            result = await page.evaluate(
                f"""
                async () => {{
                    const resp = await fetch('{api_url}', {{
                        method: 'POST',
                        headers: {{
                            'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                            'X-Requested-With': 'XMLHttpRequest',
                            'Accept': 'application/json, text/javascript, */*; q=0.01'
                        }},
                        body: 'owner_id={owner_id}&ad_id={ad_id}&method=incrAdBudget&amount={amount}&popup=1',
                        credentials: 'include'
                    }});
                    return await resp.json();
                }}
                """
            )
            if result.get("error"):
                return {"ok": False, "ad_id": ad_id, "error": result["error"]}
            return {"ok": True, "ad_id": ad_id, "added_ton": amount}

    async def set_budget(
        self,
        ad_id: int,
        target_budget: float,
        *,
        confirm: bool = False,
    ) -> dict[str, Any]:
        # Dry-run must short-circuit before any Playwright I/O, so the delta is
        # only computed against the live budget once confirm=True.
        if dry := self._dry_or_run(
            "set_budget", {"ad_id": ad_id, "target_budget": target_budget}, confirm=confirm
        ):
            return dry

        ads = await self.list_ads()
        current = next((a for a in ads if a.get("id") == ad_id), None)
        if current is None:
            raise ValueError(f"Ad {ad_id} not found")
        delta = round(target_budget - current["budget"], 4)
        if delta <= 0:
            raise ValueError(
                f"Target budget {target_budget} must exceed current {current['budget']}"
            )
        return await self.increase_budget(ad_id, delta, confirm=True)

    # ------------------------------------------------------------------ stats

    async def get_ad_stats_csv(
        self,
        ad_id: int,
        period: StatsPeriod = "days",
        *,
        confirm: bool = False,
    ) -> dict[str, Any] | bytes:
        params = {"ad_id": ad_id, "period": period}
        if dry := self._dry_or_run("get_ad_stats_csv", params, confirm=confirm):
            return dry

        # Site uses period=day (singular); accept "days" as alias.
        site_period = "day" if period in ("day", "days") else "5min"

        async with self._lock:
            page = await self._goto(
                f"/account/ad/{ad_id}/stats?period={site_period}"
            )
            # Querystring alone may not switch the chart; click the period tab.
            tab_name = "Days" if site_period == "day" else "5 min"
            tab = page.get_by_role("link", name=tab_name)
            if await tab.count() > 0:
                await tab.first.click()
                await page.wait_for_timeout(400)

            # Chart CSV; avoid budget-chart CSV and monthly report CSV.
            csv_link = page.locator(
                f"a.csv_link[href*='/csv?'][href*='period={site_period}']:not([href*='budget'])"
            ).first
            if await csv_link.count() == 0:
                csv_link = page.locator("#chart_count_stats_wrap a.csv_link").first
            async with page.expect_download() as dl_info:
                await csv_link.click()
            download = await dl_info.value
            path = await download.path()
            if path is None:
                raise RuntimeError("Download path is unavailable")
            return Path(path).read_bytes()

    # ------------------------------------------------------------------ create_ad

    async def create_ad(
        self,
        *,
        title: str,
        text: str,
        url: str,
        cpm: float,
        initial_budget: float,
        target_type: TargetType = "channels",
        targets: list[str] | None = None,
        website_name: str | None = None,
        show_bot_picture: bool = False,
        daily_views_limit: int = 4,
        status: AdStatus = "Active",
        clear_draft: bool = True,
        confirm: bool = False,
    ) -> dict[str, Any]:
        params = {
            "title": title,
            "text": text,
            "url": url,
            "cpm": cpm,
            "initial_budget": initial_budget,
            "target_type": target_type,
            "targets": targets or [],
            "website_name": website_name,
            "show_bot_picture": show_bot_picture,
            "daily_views_limit": daily_views_limit,
            "status": status,
            "clear_draft": clear_draft,
        }
        if dry := self._dry_or_run("create_ad", params, confirm=confirm):
            return dry

        async with self._lock:
            page = await self._goto("/account/ad/new")

            if clear_draft:
                clear = page.get_by_role("link", name="Clear Draft")
                if await clear.count() == 0:
                    clear = page.get_by_text("Clear Draft", exact=True)
                if await clear.count() > 0 and await clear.first.is_visible():
                    await clear.first.click()
                    await page.wait_for_load_state("networkidle")

            # Fill form via JS with React-compatible native setters
            await page.evaluate(
                """
                async (params) => {
                    const qs = (s) => document.querySelector(s);
                    const timeout = (ms) => new Promise(r => setTimeout(r, ms));

                    const setInput = (el, val) => {
                        if (!el) return;
                        const nativeSetter = Object.getOwnPropertyDescriptor(
                            el.tagName === "TEXTAREA"
                                ? window.HTMLTextAreaElement.prototype
                                : window.HTMLInputElement.prototype,
                            "value"
                        ).set;
                        nativeSetter.call(el, val);
                        el.dispatchEvent(new Event("input", { bubbles: true }));
                        el.dispatchEvent(new Event("change", { bubbles: true }));
                    };

                    // Target type — click visible label
                    const targetLabel = qs(
                        'label.pr-radio-tab input[name="target_type"][value="' + params.target_type + '"]'
                    )?.closest("label");
                    if (targetLabel) targetLabel.click();
                    await timeout(800);

                    // Bot picture toggle
                    if (params.show_bot_picture && params.target_type === "bots") {
                        const pic = qs('input[name="picture"]');
                        if (pic && !pic.checked) {
                            pic.checked = true;
                            pic.dispatchEvent(new Event("change", { bubbles: true }));
                        }
                    }

                    // Text fields
                    setInput(qs('input[name="title"]'), params.title);
                    setInput(qs('textarea[name="text"]'), params.text);
                    setInput(qs('input[name="promote_url"]'), params.url);
                    if (params.website_name) setInput(qs('input[name="website_name"]'), params.website_name);

                    await timeout(100);

                    // CPM & Budget
                    setInput(qs('input[name="cpm"]'), String(params.cpm));
                    setInput(qs('input[name="budget"]'), String(params.initial_budget));

                    await timeout(100);

                    // Daily views — click label
                    const viewsLabel = qs(
                        'label.pr-radio-button input[name="views_per_user"][value="' + params.daily_views_limit + '"]'
                    )?.closest("label");
                    if (viewsLabel) viewsLabel.click();

                    // Status — click label
                    const sv = params.status === "Active" ? "1" : "0";
                    const statusLabel = qs(
                        'label.radio-item input[name="active"][value="' + sv + '"]'
                    )?.closest("label");
                    if (statusLabel) statusLabel.click();

                    // Targets (channels / bots)
                    if (params.targets?.length) {
                        const placeholder = params.target_type === "bots"
                            ? 't.me bot URL'
                            : 't.me channel URL';
                        const targetField = qs(
                            'div[contenteditable="true"][data-placeholder*="' + placeholder + '"]'
                        );
                        if (targetField) {
                            for (const t of params.targets) {
                                targetField.textContent = t;
                                targetField.dispatchEvent(new Event("input", { bubbles: true }));
                                targetField.dispatchEvent(new Event("change", { bubbles: true }));
                                targetField.dispatchEvent(new KeyboardEvent("keydown", {
                                    key: "Enter", keyCode: 13, bubbles: true
                                }));
                                await timeout(300);
                            }
                        }
                    }

                    await timeout(500);

                    // Terms checkbox
                    const confirmed = qs('input[name="confirmed"]');
                    if (confirmed) {
                        confirmed.checked = true;
                        confirmed.dispatchEvent(new Event("change", { bubbles: true }));
                    }

                    await timeout(500);

                    // Return button state
                    const btn = qs('button.create-new-ad-btn');
                    return { btn_exists: !!btn, btn_disabled: btn?.disabled };
                }
                """,
                {
                    "target_type": target_type,
                    "title": title,
                    "text": text,
                    "url": url,
                    "website_name": website_name,
                    "cpm": cpm,
                    "initial_budget": initial_budget,
                    "daily_views_limit": daily_views_limit,
                    "status": status,
                    "targets": targets or [],
                    "show_bot_picture": show_bot_picture,
                },
            )

            await page.wait_for_timeout(500)

            # Click submit — form may use AJAX
            await page.evaluate("document.querySelector('button.create-new-ad-btn')?.click()")

            # Wait for URL to change to /account/ad/<id> (AJAX redirect)
            for _ in range(40):
                await page.wait_for_timeout(500)
                match = _AD_ID_RE.search(page.url)
                if match:
                    new_id = int(match.group(1))
                    return {"ok": True, "ad_id": new_id, "title": title}
                # Check for errors on page
                errors = await self._read_validation_errors(page)
                if errors:
                    return {"ok": False, "errors": errors}

            return {"ok": False, "errors": [f"Timeout waiting for ad creation. URL: {page.url}"]}

    async def check_bots_targets(self, bot_usernames: list[str]) -> list[dict[str, Any]]:
        """Check which bots are valid targets (1000+ daily users). Creates a draft ad, tests each bot, then clears draft."""
        async with self._lock:
            page = await self._goto("/account/ad/new")

            # Clear any existing draft
            clear = page.get_by_role("link", name="Clear Draft")
            if await clear.count() == 0:
                clear = page.get_by_text("Clear Draft", exact=True)
            if await clear.count() > 0 and await clear.first.is_visible():
                await clear.first.click()
                await page.wait_for_load_state("networkidle")

            # Switch to bots tab
            await page.evaluate(
                """
                () => {
                    const label = document.querySelector('label.pr-radio-tab input[name="target_type"][value="bots"]')?.closest("label");
                    if (label) label.click();
                }
            """
            )
            await page.wait_for_timeout(500)

            # Fill dummy required fields so form is valid
            await page.evaluate(
                """
                () => {
                    const setInput = (el, val) => {
                        if (!el) return;
                        const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
                        const nativeSetter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                        nativeSetter.call(el, val);
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    };
                    setInput(document.querySelector('input[name="title"]'), 'Test');
                    setInput(document.querySelector('textarea[name="text"]'), 'Test ad for checking bots');
                    setInput(document.querySelector('input[name="promote_url"]'), 't.me/kalpa_ai_bot');
                    setInput(document.querySelector('input[name="cpm"]'), '0.13');
                    setInput(document.querySelector('input[name="budget"]'), '1');
                }
            """
            )
            await page.wait_for_timeout(300)

            results: list[dict[str, Any]] = []
            for bot in bot_usernames:
                # Clear target field using Playwright's built-in locator
                target_field = page.locator('div[contenteditable="true"][data-placeholder*="t.me bot URL"]')
                if await target_field.count() == 0:
                    target_field = page.get_by_placeholder("t.me bot URL")
                if await target_field.count() > 0:
                    await target_field.first.click()
                    await target_field.first.fill("")
                    await page.wait_for_timeout(200)

                    # Fill bot URL properly like _add_targets does
                    await target_field.first.fill(bot)
                    await target_field.first.press("Enter")
                    await page.wait_for_timeout(500)

                # Try to submit and check errors
                await page.evaluate("document.querySelector('button.create-new-ad-btn')?.click()")
                await page.wait_for_timeout(1000)

                errors = await self._read_validation_errors(page)
                if errors:
                    error_text = " ".join(errors)
                    if "1000+ daily users" in error_text or "must have" in error_text:
                        results.append({"bot": bot, "valid": False, "reason": "less than 1000 daily users"})
                    elif "not found" in error_text.lower() or "choose specific" in error_text.lower():
                        results.append({"bot": bot, "valid": False, "reason": "bot not found"})
                    else:
                        results.append({"bot": bot, "valid": False, "reason": error_text[:200]})
                else:
                    # Bot is valid — check URL for ad ID
                    match = _AD_ID_RE.search(page.url)
                    if match:
                        results.append({"bot": bot, "valid": True, "ad_id": int(match.group(1))})
                    else:
                        results.append({"bot": bot, "valid": True})

                # Go back to new ad page if we were redirected
                if "/account/ad/" in page.url and re.search(r"/account/ad/\d+", page.url):
                    page = await self._goto("/account/ad/new")
                    # Re-setup bots tab and dummy fields
                    await page.evaluate(
                        """
                        () => {
                            const label = document.querySelector('label.pr-radio-tab input[name="target_type"][value="bots"]')?.closest("label");
                            if (label) label.click();
                        }
                    """
                    )
                    await page.wait_for_timeout(500)
                    await page.evaluate(
                        """
                        () => {
                            const setInput = (el, val) => {
                                if (!el) return;
                                const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
                                const nativeSetter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                                nativeSetter.call(el, val);
                                el.dispatchEvent(new Event('input', { bubbles: true }));
                                el.dispatchEvent(new Event('change', { bubbles: true }));
                            };
                            setInput(document.querySelector('input[name="title"]'), 'Test');
                            setInput(document.querySelector('textarea[name="text"]'), 'Test ad for checking bots');
                            setInput(document.querySelector('input[name="promote_url"]'), 't.me/kalpa_ai_bot');
                            setInput(document.querySelector('input[name="cpm"]'), '0.13');
                            setInput(document.querySelector('input[name="budget"]'), '1');
                        }
                    """
                    )
                    await page.wait_for_timeout(300)

            # Clear draft at the end
            clear = page.get_by_role("link", name="Clear Draft")
            if await clear.count() == 0:
                clear = page.get_by_text("Clear Draft", exact=True)
            if await clear.count() > 0 and await clear.first.is_visible():
                await clear.first.click()
                await page.wait_for_load_state("networkidle")

            return results

    async def _add_targets(
        self, page: Page, target_type: TargetType, targets: list[str]
    ) -> None:
        placeholders = {
            "channels": "t.me channel URL",
            "bots": "t.me bot URL",
            "search": "search query",
        }
        placeholder = placeholders[target_type]
        field = page.get_by_placeholder(placeholder)
        if await field.count() == 0:
            field = page.locator(f"div[contenteditable='true'][data-placeholder*='{placeholder.split()[0]}']")
        if await field.count() == 0:
            field = page.locator(f"input[placeholder*='{placeholder.split()[0]}']")
        for target in targets:
            await field.first.click()
            await field.first.fill(target)
            await field.first.press("Enter")

    # ------------------------------------------------------------------ read-only

    async def get_account_budget(self) -> dict[str, Any]:
        """Account-level budget page: current balance + transaction ledger."""
        async with self._lock:
            page = await self._goto("/account/budget")
            await page.wait_for_timeout(300)

            current = None
            budget_link = page.locator("a[href='/account/budget']").first
            if await budget_link.count() > 0:
                current = parse_decimal(await budget_link.inner_text())

            fragment = page.get_by_role("link", name="Add Funds on Fragment")
            fragment_url = (
                await fragment.get_attribute("href")
                if await fragment.count()
                else None
            )

            transactions: list[dict[str, Any]] = []
            rows = page.locator("table tbody tr")
            for i in range(await rows.count()):
                cells = rows.nth(i).locator("td")
                if await cells.count() < 3:
                    continue
                desc = (await cells.nth(0).inner_text()).strip()
                amount_raw = (await cells.nth(1).inner_text()).strip()
                date = (await cells.nth(2).inner_text()).strip()
                sign = -1 if amount_raw.lstrip().startswith("-") else 1
                amount = sign * parse_decimal(amount_raw)
                ad_link = cells.nth(0).locator("a[href*='/account/ad/']").first
                ad_id = None
                ad_title = None
                if await ad_link.count() > 0:
                    ad_id = extract_ad_id(await ad_link.get_attribute("href"))
                    ad_title = (await ad_link.inner_text()).strip()
                transactions.append(
                    {
                        "description": desc,
                        "amount": amount,
                        "date": date,
                        "ad_id": ad_id,
                        "ad_title": ad_title,
                    }
                )

            return {
                "current_budget": current,
                "fragment_url": fragment_url,
                "transactions": transactions,
            }
