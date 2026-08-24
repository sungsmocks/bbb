#!/usr/bin/env python3

from __future__ import annotations

import base64
import csv
import io
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from seleniumbase import Driver

GITHUB_API = "https://api.github.com"

PAGE_TIMEOUT_S = 30
SUBMIT_TIMEOUT_S = 25
HTTP_TIMEOUT_S = 30

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

COLUMN_ALIASES = {
    "first_name": {"first_name", "first-name", "firstname", "first name", "fname", "given_name"},
    "last_name": {"last_name", "last-name", "lastname", "last name", "lname", "surname", "family_name"},
    "email": {"email", "email_address", "email-address", "emailaddress", "e-mail", "mail"},
    "dial_code": {"dial_code", "dial-code", "dialcode", "dial code", "country_code", "prefix"},
    "phone": {"phone", "phone_number", "phone-number", "phonenumber", "mobile", "mobile_phone", "telephone", "tel"},
    "country": {"country", "country_name", "country_region", "nation"},
}

REQUIRED_COLUMNS = ("first_name", "last_name", "email", "phone")

COUNTRY_ISO_MAP = {
    "united kingdom": "GB", "great britain": "GB", "uk": "GB", "england": "GB", "gb": "GB",
    "united states": "US", "united states of america": "US", "usa": "US", "us": "US",
    "germany": "DE", "deutschland": "DE", "de": "DE",
    "france": "FR", "fr": "FR",
    "netherlands": "NL", "holland": "NL", "nl": "NL",
    "belgium": "BE", "be": "BE",
    "spain": "ES", "espana": "ES", "es": "ES",
    "italy": "IT", "italia": "IT", "it": "IT",
    "ireland": "IE", "republic of ireland": "IE", "ie": "IE",
    "australia": "AU", "au": "AU",
    "sweden": "SE", "sverige": "SE", "se": "SE",
    "norway": "NO", "norge": "NO", "no": "NO",
    "denmark": "DK", "danmark": "DK", "dk": "DK",
    "finland": "FI", "suomi": "FI", "fi": "FI",
    "switzerland": "CH", "schweiz": "CH", "suisse": "CH", "ch": "CH",
    "austria": "AT", "osterreich": "AT", "at": "AT",
    "poland": "PL", "polska": "PL", "pl": "PL",
    "portugal": "PT", "pt": "PT",
    "canada": "CA", "ca": "CA",
    "new zealand": "NZ", "nz": "NZ",
    "mexico": "MX", "mx": "MX",
    "brazil": "BR", "brasil": "BR", "br": "BR",
    "japan": "JP", "jp": "JP",
}


class BotError(Exception):
    pass


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}Z] {msg}", flush=True)


def fail(msg: str = "") -> BotError:
    return BotError(msg)


def mask_email(email: str) -> str:
    try:
        local, domain = email.split("@", 1)
    except ValueError:
        return "***"
    head = local[:2] if len(local) >= 2 else local[:1]
    return f"{head}***@{domain}"


def add_mask(value: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true" and value:
        print(f"::add-mask::{value}", flush=True)


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise fail(f"Missing environment variable: {name}")
    return val


class RepoVariable:
    def __init__(self, token: str, repo: str) -> None:
        self.repo = repo
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Authorization": f"token {token}",
        })

    def _url(self, name: str) -> str:
        return f"{GITHUB_API}/repos/{self.repo}/actions/variables/{name}"

    def read(self, name: str) -> int | None:
        r = self.session.get(self._url(name), timeout=HTTP_TIMEOUT_S)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        try:
            return int(r.json().get("value", ""))
        except (ValueError, TypeError):
            raise fail()

    def write(self, name: str, value: int) -> None:
        body = {"name": name, "value": str(value)}
        r = self.session.patch(self._url(name), json=body, timeout=HTTP_TIMEOUT_S)
        if r.status_code == 404:
            r = self.session.post(
                f"{GITHUB_API}/repos/{self.repo}/actions/variables",
                json=body, timeout=HTTP_TIMEOUT_S,
            )
        if r.status_code not in (201, 204):
            raise fail()

    def claim_next_row(self) -> int:
        current = self.read("NEXT_ROW")
        if current is None:
            current = 0
        self.write("NEXT_ROW", current + 1)
        return current


def load_csv_rows() -> tuple[list[dict], int]:
    raw_b64 = os.environ.get("DATA_CSV_B64", "").strip()
    if raw_b64:
        try:
            raw = base64.b64decode(raw_b64).decode("utf-8-sig")
        except Exception:
            raise fail()
    else:
        local_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.csv")
        if not os.path.exists(local_path):
            local_path = os.path.join(os.getcwd(), "data.csv")
        if not os.path.exists(local_path):
            raise fail()
        with open(local_path, "r", encoding="utf-8-sig") as f:
            raw = f.read()

    reader = csv.reader(io.StringIO(raw))
    rows = [r for r in reader if any(cell.strip() for cell in r)]
    if len(rows) < 2:
        raise fail()

    header = [h.strip().lower() for h in rows[0]]
    col_map: dict[str, int] = {}
    for canon, aliases in COLUMN_ALIASES.items():
        for idx, h in enumerate(header):
            if h in aliases:
                col_map[canon] = idx
                break

    missing = [c for c in REQUIRED_COLUMNS if c not in col_map]
    if missing:
        raise fail()

    data_rows = []
    for r in rows[1:]:
        rec = {}
        for canon, idx in col_map.items():
            rec[canon] = r[idx].strip() if idx < len(r) else ""
        data_rows.append(rec)
    return data_rows, len(data_rows)


def validate_and_clean_row(rec: dict) -> dict:
    rec["first_name"] = re.sub(r"[^A-Za-z\s\-']", "", rec["first_name"]).strip()
    rec["last_name"] = re.sub(r"[^A-Za-z\s\-']", "", rec["last_name"]).strip()
    rec["email"] = rec["email"].strip()

    if not rec["first_name"] or not rec["last_name"]:
        raise fail()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", rec["email"]):
        raise fail()

    raw_phone = rec.get("phone", "").strip()
    dial = rec.get("dial_code", "").strip()

    if dial and not raw_phone.startswith("+"):
        if dial.startswith("+"):
            combined = f"{dial}{raw_phone.lstrip('0')}"
        else:
            combined = f"+{dial}{raw_phone.lstrip('0')}"
    else:
        combined = raw_phone

    clean_phone = re.sub(r"[^\d+]", "", combined)
    if len(clean_phone) < 6:
        raise fail()
    rec["clean_phone"] = clean_phone

    country_val = rec.get("country", "").strip()
    country_iso = COUNTRY_ISO_MAP.get(country_val.lower(), country_val.upper())
    rec["country_iso"] = country_iso
    return rec


def send_discord(webhook: str, *, ok: bool, event: str, row: int,
                 masked_email: str, detail: str) -> None:
    embed = {
        "title": "confirmed" if ok else "denied",
        "color": 0x2ECC71 if ok else 0xE74C3C,
        "fields": [
            {"name": "Event", "value": event, "inline": True},
            {"name": "CSV row", "value": str(row), "inline": True},
            {"name": "Email", "value": masked_email, "inline": True},
            {"name": "Detail", "value": detail, "inline": False},
        ],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        requests.post(webhook, json={"embeds": [embed]}, timeout=HTTP_TIMEOUT_S)
    except requests.RequestException:
        pass


def submit_with_selenium(form_url: str, rec: dict) -> bool:
    driver = Driver(headless=True, uc=True)
    try:
        driver.get(form_url)
        time.sleep(2)

        cookie_selectors = [
            "#onetrust-accept-btn-handler",
            "button#onetrust-accept-btn-handler",
            ".accept-cookies-button",
            "button[aria-label='Accept All']",
            "button.cookie-agree",
        ]
        for sel in cookie_selectors:
            if driver.is_element_visible(sel):
                driver.click(sel)
                time.sleep(0.5)
                break

        driver.wait_for_element_visible("#field_first_name", timeout=PAGE_TIMEOUT_S)
        driver.type("#field_first_name", rec["first_name"])
        driver.type("#field_last_name", rec["last_name"])
        driver.type("#field_email_address", rec["email"])
        driver.type("#field_mobile_phone", rec["clean_phone"])

        country_iso = rec.get("country_iso", "GB")
        try:
            js_script = """
            var select = document.getElementById('field_country_region');
            if (select) {
                var target = arguments[0];
                var found = false;
                for (var i = 0; i < select.options.length; i++) {
                    if (select.options[i].value.toUpperCase() === target.toUpperCase() ||
                        select.options[i].text.toLowerCase() === target.toLowerCase()) {
                        select.selectedIndex = i;
                        select.value = select.options[i].value;
                        found = true;
                        break;
                    }
                }
                select.dispatchEvent(new Event('change', { bubbles: true }));
                if (window.jQuery) {
                    window.jQuery(select).val(select.value).trigger('change');
                }
            }
            """
            driver.execute_script(js_script, country_iso)
        except Exception:
            pass

        try:
            driver.execute_script("""
            var chk = document.querySelector("input[name='confirmation_email'], input[name='triggered_sends[]']");
            if (chk) { chk.checked = true; }
            """)
        except Exception:
            pass

        time.sleep(1)

        submit_btn = "#submit_form" if driver.is_element_present("#submit_form") else "button[type='submit']"
        driver.click(submit_btn)

        start_t = time.time()
        while time.time() - start_t < SUBMIT_TIMEOUT_S:
            page_text = driver.get_text("body").upper()
            if "THANK YOU" in page_text:
                return True

            error_elems = driver.find_elements(".error, .alert-danger, .form-error, .invalid-feedback")
            for elem in error_elems:
                if elem.is_displayed() and elem.text.strip():
                    return False

            time.sleep(1)

        page_text = driver.get_text("body").upper()
        if "THANK YOU" in page_text:
            return True

        return False

    finally:
        try:
            driver.quit()
        except Exception:
            pass


def run() -> int:
    log("running")

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    pat = os.environ.get("PAT_TOKEN", "").strip()
    form_url = require_env("FORM_URL")
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

    parsed = urlparse(form_url)
    event = parsed.path.strip("/").split("/")[0].capitalize() or "Event"

    if not repo or not pat:
        try:
            row_idx = int(os.environ.get("ROW_IDX", "0").strip())
        except ValueError:
            raise fail()
    else:
        if "/" not in repo:
            raise fail()
        claim = RepoVariable(pat, repo)
        row_idx = claim.claim_next_row()

    rows, total = load_csv_rows()
    if row_idx >= total:
        log("not successful")
        if webhook:
            send_discord(webhook, ok=False, event=event, row=row_idx,
                         masked_email="n/a", detail="not successful")
        return 1

    rec = rows[row_idx]
    validate_and_clean_row(rec)
    add_mask(rec["email"])
    masked = mask_email(rec["email"])

    ok = submit_with_selenium(form_url, rec)
    if ok:
        log("successful")
        if webhook:
            send_discord(webhook, ok=True, event=event, row=row_idx,
                         masked_email=masked, detail="successful")
        return 0

    log("not successful")
    if webhook:
        send_discord(webhook, ok=False, event=event, row=row_idx,
                     masked_email=masked, detail="not successful")
    return 1


def main() -> int:
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    event = "Event"
    try:
        return run()
    except Exception:
        log("not successful")
        if webhook:
            send_discord(webhook, ok=False, event=event, row=-1,
                         masked_email="n/a", detail="not successful")
        return 1


if __name__ == "__main__":
    sys.exit(main())
