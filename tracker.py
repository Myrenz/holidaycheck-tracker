#!/usr/bin/env python3
"""
HolidayCheck-Preistracker (GitHub Actions mit FRITZ!Box-VPN / optionalem Proxy & Lokal)

Features dieser Version:
- Camoufox (Anti-Detect-Firefox mit echtem Windows-Fingerabdruck & Humanize-Mausbewegung)
  als Standard-Engine gegen Akamai-400-Sperren auf Linux-Servern (Chrome/Patchright weiter wählbar)
- Verbessertes Warmup mit echten Maus-/Scroll-Signalen, Usercentrics-Banner & _abck-Diagnose
- Live-Preis-Check: wartet auf Abschluss von "wir kontaktieren den Veranstalter"
  und liest die live geprüften Angebotskarten direkt aus der Seite aus (keine unbestätigten KISS-Cache-Preise)
- Paket-Aufteilung (--chunk 1/7 bis 7/7 oder all) + gemeinsamer RUN_TIMESTAMP für Gesamt-Scans
- Automatische /hi/ -> /ho/ Umwandlung & sofortige Info-Redirect-Erkennung
- Automatische Stammdaten-Ergänzung (Region, Ort, Sterne, Tags, Bild, RU-Fokus)
- Optionaler HTTP/SOCKS-Proxy via Umgebungsvariable PROXY_URL (leer = direkt/VPN)
"""
import argparse
import csv
import datetime as dt
import io
import json
import os
import random
import re
import shutil
import sys
import time
import uuid
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

import requests

# ----------------------------- KONFIGURATION ---------------------------------
SHEET_ID = (os.getenv("SHEET_ID") or "").strip()
WEBHOOK_URL = (os.getenv("WEBHOOK_URL") or "").strip()
WEBHOOK_TOKEN = (os.getenv("WEBHOOK_TOKEN") or "123456789").strip()
PROXY_URL = (os.getenv("PROXY_URL") or "").strip()

BROWSER_ENGINE = (os.getenv("BROWSER_ENGINE") or "camoufox").strip().lower()
BROWSER_CHANNEL = os.getenv("BROWSER_CHANNEL", "chrome").strip()
API_HINT = os.getenv("API_HINT", "all-offers-service")

# False = regulärer Gesamtpreis vor Cashback (z. B. 2.080 €)
# True  = effektiver Gesamtpreis nach Abzug von Cashback (z. B. 1.965 €)
USE_CASHBACK_PRICE = False

# EXAKTE SUCHPARAMETER (14.06.2027 - 28.06.2027, 7 Tage, Abflug FMO, 2 Erw.)
SEARCH_QUERY = "?_offer=adults:2,airport:~FMO,departureDate:2027-06-14,duration:7,returnDate:2027-06-28,rooms:a-a"
# -----------------------------------------------------------------------------

MIN_OK, MAX_OK = 1000, 20000
PAUSE_HOTEL = (4.5, 8.0)               # ruhiges Tempo pro Hotel
PAUSE_BATCH = (45, 70)                 # reine Abkühlpause alle 25 Hotels (Session & Tab bleiben offen)
BLOCK_COOLDOWNS = (75, 140, 210)       # gestaffelte Pause bei echtem Block
MAX_CONSECUTIVE_FAILS = 3              # sauberer Abbruch zur IP-Schonung
WAIT_FOR_API_S = 40
LIVE_CHECK_WAIT_S = 20                 # max. Wartezeit auf Live-Prüfung beim Veranstalter
FLUSH_EVERY = 25
POST_CHUNK = 100

BASE = Path(__file__).resolve().parent
PROFILE_DIR = BASE / "browser_profile"
DEBUG_DIR = BASE / "debug"
BACKUP_CSV = BASE / "preishistorie_backup.csv"

UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)
HI_URL_RE = re.compile(
    r"^(https?://[^/]+)/hi/([^/]+)/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.I,
)
BLOCK_TEXT_RE = re.compile(
    r"diese funktionalität steht gerade nicht zur verfügung|access denied|zugriff verweigert|bitte kontaktieren sie unseren support mit dieser referenz",
    re.I,
)
RECALC_TEXT_RE = re.compile(
    r"wir kontaktieren den veranstalter|einen moment bitte",
    re.I,
)

RU_CHAINS = [
    "rixos", "granada", "orange county", "justiniano", "lonicera", "dobedan",
    "alva donna", "kaya", "papillon", "aska", "utopia", "transatlantik",
    "mirage park", "asteria", "limak", "crystal", "fame residence", "nirvana",
    "selectum", "sueno", "vonresort", "port nature", "sirene",
]

# ------------------------- Standort-Klassifizierung --------------------------
SUB_LOCATIONS = [
    (r"\bokurcalar\b", "Alanya", "Okurcalar"),
    (r"\b(incekum|i̇ncekum)\b", "Alanya", "İncekum"),
    (r"\bavsallar\b", "Alanya", "Avsallar"),
    (r"\b(türkler|turkler|türklek|fugla)\b", "Alanya", "Türkler"),
    (r"\b(konaklı|konakli)\b", "Alanya", "Konaklı"),
    (r"\bpayallar\b", "Alanya", "Payallar"),
    (r"\b(kargıcak|kargicak)\b", "Alanya", "Kargıcak"),
    (r"\bmahmutlar\b", "Alanya", "Mahmutlar"),
    (r"\bkestel\b", "Alanya", "Kestel"),
    (r"\btosmur\b", "Alanya", "Tosmur"),
    (r"\b(obagöl|obagol|oba\b|cikcilli)\b", "Alanya", "Oba"),
    (r"\b(kleopatra|cleopatra|damlataş|damlatas|kızlarpınarı|kizlarpinari)\b", "Alanya", "Kleopatra-Strand"),
    (r"\b(kumköy|kumkoy|kumkoey|ılıca|ilica)\b", "Side", "Kumköy"),
    (r"\bevrenseki\b", "Side", "Evrenseki"),
    (r"\b(çolaklı|colakli)\b", "Side", "Çolaklı"),
    (r"\b(gündoğdu|gundogdu)\b", "Side", "Gündoğdu"),
    (r"\bsorgun\b", "Side", "Sorgun"),
    (r"\b(titreyengöl|titreyengol)\b", "Side", "Titreyengöl"),
    (r"\b(kızılağaç|kizilagac)\b", "Side", "Kızılağaç"),
    (r"\b(kızılot|kizilot)\b", "Side", "Kızılot"),
    (r"\b(çenger|cenger)\b", "Side", "Çenger"),
    (r"\b(boğazkent|bogazkent)\b", "Belek", "Boğazkent"),
    (r"\bkadriye\b", "Belek", "Kadriye"),
    (r"\bbeldibi\b", "Kemer", "Beldibi"),
    (r"\b(göynük|goynuk|goynük)\b", "Kemer", "Göynük"),
    (r"\b(kiriş|kiris)\b", "Kemer", "Kiriş"),
    (r"\b(çamyuva|camyuva)\b", "Kemer", "Çamyuva"),
    (r"\btekirova\b", "Kemer", "Tekirova"),
    (r"\bkundu\b", "Antalya", "Lara / Kundu"),
    (r"\b(lara|kemerağzı|kemeragzi|güzeloba|guzeloba)\b", "Antalya", "Lara"),
    (r"\b(konyaaltı|konyaalti)\b", "Antalya", "Konyaaltı"),
]


def _find_sublocation(text: str, allowed_region: str | None = None):
    if not text:
        return None
    best_match, best_pos = None, 10**9
    for pattern, reg, sub_ort in SUB_LOCATIONS:
        if allowed_region and reg != allowed_region:
            continue
        m = re.search(pattern, text, flags=re.IGNORECASE)
        if m and m.start() < best_pos:
            best_pos = m.start()
            best_match = (reg, sub_ort)
    return best_match


def _detect_main_region(text: str) -> str | None:
    if not text:
        return None
    t = text.lower()
    sub = _find_sublocation(t)
    if sub:
        return sub[0]
    patterns = [
        (r"\balanya\b", "Alanya"),
        (r"\b(belek|serik)\b", "Belek"),
        (r"\bkemer\b", "Kemer"),
        (r"\b(side|manavgat)\b", "Side"),
        (r"\b(aksu|muratpaşa|muratpasa|lara|kundu|konyaaltı|konyaalti)\b", "Antalya"),
    ]
    best_reg, best_pos = None, 10**9
    for pat, reg in patterns:
        m = re.search(pat, t)
        if m and m.start() < best_pos:
            best_pos = m.start()
            best_reg = reg
    return best_reg


def classify_location(hotel_name: str, breadcrumbs: str, address_line: str, body_text: str) -> tuple[str, str]:
    name_low = (hotel_name or "").lower()
    bread_low = (breadcrumbs or "").lower()
    addr_low = (address_line or "").lower()
    clean_body = re.sub(r"[^\n]*flughafen[^\n]*", "", body_text or "", flags=re.IGNORECASE)

    locked_region = _detect_main_region(name_low)
    if not locked_region and "antalya" in name_low:
        locked_region = "Antalya"

    zip_m = re.search(r"\b(07\d{3})\b", addr_low)
    if zip_m and not locked_region:
        z = int(zip_m.group(1))
        if 7400 <= z <= 7499:
            locked_region = "Alanya"
        elif 7600 <= z <= 7699:
            locked_region = "Side"
        elif 7500 <= z <= 7599:
            locked_region = "Belek"
        elif 7980 <= z <= 7999:
            locked_region = "Kemer"
        elif 7000 <= z <= 7299:
            locked_region = "Antalya"

    if not locked_region:
        locked_region = _detect_main_region(bread_low) or _detect_main_region(addr_low) or _detect_main_region(clean_body[:1500])
    if not locked_region:
        locked_region = "Antalya" if "antalya" in addr_low else "Side"

    for src in (name_low, bread_low, addr_low, clean_body[:1500].lower()):
        sub = _find_sublocation(src, allowed_region=locked_region)
        if sub:
            return locked_region, sub[1]

    return locked_region, ""


def extract_tags_from_text(text: str) -> str:
    low = (text or "").lower()
    tags = []
    if "direkt am strand" in low or "direkter strand" in low or "eigenem strand" in low:
        tags.append("Direkt am Strand")
    elif "strand" in low:
        tags.append("Strandnah")
    if "aquapark" in low or "wasserrutsch" in low:
        tags.append("Aquapark")
    if "swim-up" in low or "swim up" in low:
        tags.append("Swim-Up Option")
    if "adults only" in low or "erwachsenenhotel" in low or "ab 16" in low or "ab 18" in low:
        tags.append("Adults Only")
    elif "kinderclub" in low or "miniclub" in low or "familien" in low:
        tags.append("Familienhotel")
    if "ultra all inclusive" in low or "24 stunden" in low or "24h" in low:
        tags.append("All Inclusive Plus / 24h")
    if "wlan" in low or "wi-fi" in low:
        tags.append("WLAN kostenfrei")
    return ", ".join(tags[:5]) if tags else "All Inclusive, Strandnah"


def fallback_name_from_url(url: str) -> str:
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    for p in parts:
        if p.startswith("angebote-"):
            slug = p[len("angebote-"):]
            return " ".join(w.capitalize() for w in slug.split("-") if w)
    if len(parts) >= 2 and parts[0].lower() == "hi":
        slug = re.sub(r"-hotel$", "", parts[1], flags=re.I)
        return " ".join(w.capitalize() for w in slug.split("-") if w)
    return "Neues Hotel"


def normalize_offer_url(raw_url: str) -> str:
    """Wandelt /hi/<slug>/<uuid> automatisch in die Angebotsseite /ho/angebote-<slug>/<uuid>/package um."""
    base_url = raw_url.split("?")[0].rstrip("/")
    m_hi = HI_URL_RE.match(base_url)
    if m_hi:
        host, slug, hc_uuid = m_hi.groups()
        base_url = f"{host}/ho/angebote-{slug}/{hc_uuid}/package"
    return base_url + SEARCH_QUERY


def slice_chunk(hotels: list[dict], chunk_str: str) -> tuple[list[dict], int, int]:
    """Teilt die Hotelliste lückenlos in gleichmäßige Pakete (z. B. '1/7'..'7/7' oder 'all')."""
    s = (chunk_str or "").strip().lower()
    if not s or s == "all":
        return hotels, 1, len(hotels)
    if "/" not in s:
        raise ValueError(f"Ungültiges Chunk-Format '{chunk_str}' (erwartet z. B. 1/7 .. 7/7 oder all)")
    part_s, total_s = s.split("/", 1)
    part, total = int(part_s), int(total_s)
    if not (1 <= part <= total):
        raise ValueError(f"Ungültiger Chunk '{chunk_str}'")
    n = len(hotels)
    start = (part - 1) * n // total
    end = part * n // total
    return hotels[start:end], start + 1, end


def parse_proxy(proxy_url: str) -> dict | None:
    if not proxy_url:
        return None
    u = urlparse(proxy_url)
    if not u.hostname:
        return None
    scheme = u.scheme or "http"
    server = f"{scheme}://{u.hostname}:{u.port}" if u.port else f"{scheme}://{u.hostname}"
    cfg = {"server": server}
    if u.username:
        cfg["username"] = u.username
    if u.password:
        cfg["password"] = u.password
    return cfg


# ------------------------------ Zeit -----------------------------------------
def _last_sunday(year: int, month: int) -> dt.date:
    d = dt.date(year, month, 31)
    return d - dt.timedelta(days=(d.weekday() + 1) % 7)


def berlin_now(now_utc: dt.datetime | None = None) -> dt.datetime:
    utc = now_utc or dt.datetime.now(dt.timezone.utc)
    start = dt.datetime.combine(_last_sunday(utc.year, 3), dt.time(1, 0), tzinfo=dt.timezone.utc)
    end = dt.datetime.combine(_last_sunday(utc.year, 10), dt.time(1, 0), tzinfo=dt.timezone.utc)
    offset = 2 if start <= utc < end else 1
    return utc.astimezone(dt.timezone(dt.timedelta(hours=offset)))


# ------------------------------ Hotelliste -----------------------------------
def load_hotels(xlsx: str | None) -> list[dict]:
    if xlsx:
        import openpyxl
        ws = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)["hotels"]
        rows = list(ws.iter_rows(values_only=True))
        head = [str(c).strip().lower() for c in rows[0]]
        recs = [dict(zip(head, r)) for r in rows[1:]]
    else:
        if not SHEET_ID:
            raise RuntimeError("SHEET_ID fehlt (weder Umgebungsvariable noch Fallback gesetzt).")
        r = requests.get(
            f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq",
            params={"tqx": "out:csv", "sheet": "hotels", "headers": 1},
            timeout=60,
        )
        r.raise_for_status()
        reader = csv.DictReader(io.StringIO(r.content.decode("utf-8")))
        recs = [{(k or "").strip().lower(): v for k, v in row.items()} for row in reader]

    hotels = []
    for x in recs:
        raw_url = str(x.get("url") or "").strip()
        if not raw_url.startswith("http"):
            continue

        active_raw = str(x.get("active") or "").strip().lower()
        if active_raw in ("false", "0", "nein", "no", "falsch"):
            continue

        row_id = str(x.get("id") or "").strip()
        name = str(x.get("name") or "").strip()
        region = str(x.get("region") or "").strip()
        ort = str(x.get("ort") or "").strip()
        stars = str(x.get("stars") or "").strip()
        tags = str(x.get("tags") or "").strip()
        image = str(x.get("image") or "").strip()
        ru_focus = str(x.get("ru_focus") or "").strip()

        base_url = raw_url.split("?")[0].rstrip("/")
        scrape_url = normalize_offer_url(raw_url)

        m_uuid = UUID_RE.search(base_url)
        hc_uuid = m_uuid.group(1).lower() if m_uuid else ""

        auto_update = {}
        if not row_id:
            auto_update["id"] = hc_uuid or str(uuid.uuid4())
        if not active_raw:
            auto_update["active"] = "TRUE"
        if not image and hc_uuid:
            auto_update["image"] = f"https://www.holidaycheck.de/main-photo-redirect/{hc_uuid}/w_640,h_480,c_fill,q_auto,f_auto"

        need_page_meta = not (name and region and stars and tags)

        hotels.append({
            "name": name or fallback_name_from_url(base_url),
            "has_name": bool(name),
            "has_region": bool(region),
            "has_ort": bool(ort),
            "has_stars": bool(stars),
            "has_tags": bool(tags),
            "has_ru_focus": bool(ru_focus),
            "raw_url": raw_url,
            "scrape_url": scrape_url,
            "auto_update": auto_update,
            "need_page_meta": need_page_meta,
        })
    return hotels


# ------------------------------ Preis-Parser ---------------------------------
def to_number(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.replace("€", "").replace("EUR", "").strip()
        if "," in s:
            s = s.replace(".", "").replace(",", ".")
        elif re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
            s = s.replace(".", "")
        try:
            return float(s)
        except ValueError:
            return None
    return None


def extract_dom_offers(page) -> list[dict]:
    """Liest die live geprüften Angebotskarten ('Zur Buchung') direkt aus der gerenderten Seite aus."""
    try:
        raw_cards = page.evaluate(r"""() => {
            const results = [];
            const seenCards = new Set();
            const candidates = Array.from(document.querySelectorAll('a, button'));
            for (const el of candidates) {
                const label = (el.innerText || '').trim();
                if (!/zur buchung/i.test(label)) continue;

                let card = el.parentElement;
                for (let depth = 0; depth < 8 && card; depth++) {
                    const txt = card.innerText || '';
                    const bookingMatches = txt.match(/zur buchung/gi) || [];
                    if (bookingMatches.length === 1 && /€/.test(txt)) {
                        break;
                    }
                    card = card.parentElement;
                }
                if (!card || seenCards.has(card)) continue;
                const txt = card.innerText || '';
                const bookingMatches = txt.match(/zur buchung/gi) || [];
                if (bookingMatches.length !== 1) continue;
                seenCards.add(card);

                const matches = Array.from(txt.matchAll(/(\d{1,3}(?:\.\d{3})*(?:,\d{2})?)\s*€/g)).map(m => m[1]);
                results.push({ text: txt.slice(0, 600), amounts: matches });
            }
            return results;
        }""")
    except Exception:
        return []

    parsed_cards = []
    for c in raw_cards or []:
        txt = c.get("text") or ""
        if RECALC_TEXT_RE.search(txt) or re.search(r"nicht mehr verfügbar|ausgebucht", txt, re.I):
            continue
        vals = []
        for raw_amt in c.get("amounts") or []:
            v = to_number(raw_amt)
            if v is not None and MIN_OK <= v <= MAX_OK:
                vals.append(v)
        if vals:
            parsed_cards.append({
                "regular": max(vals),
                "after_cashback": min(vals),
            })
    return parsed_cards


def select_best_price(dom_offers: list[dict], payloads: list) -> tuple[float | None, str]:
    """Bevorzugt die live geprüften Angebotskarten der Webseite; API dient als Fallback."""
    if dom_offers:
        if USE_CASHBACK_PRICE:
            best = min(dom_offers, key=lambda c: c["after_cashback"])
            price = best["after_cashback"]
            src = "dom=live_cb"
            if best["regular"] > price:
                src += f"|before_cb={best['regular']:.2f}"
            return price, src
        else:
            best = min(dom_offers, key=lambda c: c["regular"])
            price = best["regular"]
            src = "dom=live"
            if best["after_cashback"] < price:
                src += f"|after_cb={best['after_cashback']:.2f}"
            return price, src

    return extract_price(payloads)


def extract_price(payloads: list) -> tuple[float | None, str]:
    """Fallback auf die API-Antwort (bevorzugt Angebote ohne unbestätigten Cache-Status)."""
    for data in reversed(payloads):
        if not isinstance(data, dict):
            continue
        data_obj = data.get("data")
        if not isinstance(data_obj, dict) or "offers" not in data_obj:
            continue
        offers = data_obj.get("offers")
        if not isinstance(offers, list):
            continue
        if len(offers) == 0:
            return None, ""

        verified = [o for o in offers if isinstance(o, dict) and o.get("vacancyCheckState") != "NEEDED"]
        pool = verified if verified else offers

        best_price = None
        best_source = ""
        for offer in pool:
            if not isinstance(offer, dict):
                continue
            val, src = None, ""
            tp = offer.get("totalPrice", {})
            if isinstance(tp, dict):
                v = to_number(tp.get("amount") or tp.get("value"))
                if v is not None and MIN_OK <= v <= MAX_OK:
                    val, src = v, "api=totalPrice"
            elif isinstance(tp, (int, float)):
                if MIN_OK <= float(tp) <= MAX_OK:
                    val, src = float(tp), "api=totalPrice(raw)"

            if val is None:
                p = offer.get("price", {})
                if isinstance(p, dict):
                    v = to_number(p.get("amount") or p.get("value"))
                    if v is not None and MIN_OK <= v <= MAX_OK:
                        val, src = v, "api=price"

            if val is not None and (best_price is None or val < best_price):
                best_price = val
                best_source = src

        if best_price is not None:
            return best_price, best_source
    return None, ""


def classify_failure(payloads: list, blocked: bool, redirected_to_info: bool = False) -> str:
    if blocked:
        return "blocked"
    if redirected_to_info:
        return "no_offer"
    if not payloads:
        return "no_response"
    for data in reversed(payloads):
        if isinstance(data, dict):
            offers = (data.get("data") or {}).get("offers")
            if isinstance(offers, list):
                return "no_offer" if len(offers) == 0 else "unparsed"
    return "unparsed"


def build_details(base: str, rating: str, rec: str, count: str) -> str:
    parts = [base] if base else []
    if rating:
        parts.append(f"rating={rating}")
    if rec:
        parts.append(f"rec={rec}")
    if count:
        parts.append(f"count={count}")
    return "|".join(parts)


# ------------------------------ Browser --------------------------------------
def click_consent_if_present(page) -> bool:
    selectors = [
        'button[data-testid="uc-accept-all-button"]',
        'button:has-text("Alle akzeptieren")',
        'button:has-text("Akzeptieren")',
        'button:has-text("Zustimmen")',
        'button:has-text("Einverstanden")',
    ]
    for frame in page.frames:
        for sel in selectors:
            try:
                btn = frame.locator(sel).first
                if btn.is_visible(timeout=800):
                    btn.click(timeout=2500)
                    return True
            except Exception:
                pass
    return False


def reset_profile() -> None:
    """Löscht gespeicherte Browser-Cookies/Profil, damit geflaggte Akamai-Sessions verworfen werden."""
    shutil.rmtree(PROFILE_DIR, ignore_errors=True)


class BrowserSession:
    """Kapselt Camoufox (Standard) und Patchright/Chrome mit einheitlicher Start-/Close-Logik."""

    def __init__(self, engine: str, show: bool):
        self.engine = (engine or "camoufox").strip().lower()
        self.show = show
        self._cm = None
        self._pw_cm = None
        self._browser = None
        self.ctx = None

    def start(self):
        proxy_cfg = parse_proxy(PROXY_URL)
        proxy_info = f", Proxy: {proxy_cfg['server']}" if proxy_cfg else ""

        if self.engine == "camoufox":
            try:
                from camoufox.sync_api import Camoufox
                cf_kwargs = {
                    "headless": not self.show,
                    "os": "windows",
                    "humanize": True,
                    "locale": "de-DE",
                }
                if proxy_cfg:
                    cf_kwargs["proxy"] = proxy_cfg
                self._cm = Camoufox(**cf_kwargs)
                self._browser = self._cm.__enter__()
                self.ctx = self._browser.new_context(no_viewport=True, timezone_id="Europe/Berlin")
                print(f"Browser-Engine: Camoufox (Anti-Detect Firefox / Windows-Profil{proxy_info})")
                return self.ctx
            except ImportError:
                print("WARNUNG: Camoufox nicht installiert – Fallback auf Patchright/Chrome.")
                self.engine = "chrome"

        try:
            from patchright.sync_api import sync_playwright
            print("Browser-Engine: Patchright (Stealth aktiv)")
        except ImportError:
            from playwright.sync_api import sync_playwright
            print("WARNUNG: Patchright nicht installiert (Fallback auf Playwright).")

        existed = PROFILE_DIR.exists() and any(PROFILE_DIR.iterdir())
        PROFILE_DIR.mkdir(exist_ok=True)
        args = ["--lang=de-DE"]
        if sys.platform != "win32":
            args.extend(["--no-sandbox", "--disable-dev-shm-usage", "--window-size=1920,1080"])

        base_kwargs = {
            "headless": not self.show,
            "no_viewport": True,
            "args": args,
        }
        if proxy_cfg:
            base_kwargs["proxy"] = proxy_cfg

        channels = []
        if BROWSER_CHANNEL and BROWSER_CHANNEL != "chromium":
            channels.append(BROWSER_CHANNEL)
        if "chrome" not in channels:
            channels.append("chrome")
        if sys.platform == "win32" and "msedge" not in channels:
            channels.append("msedge")
        channels.append(None)

        self._pw_cm = sync_playwright()
        p = self._pw_cm.__enter__()
        last_err = None
        for ch in channels:
            kwargs = dict(base_kwargs)
            if ch:
                kwargs["channel"] = ch
            try:
                self.ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), **kwargs)
                print(f"Browser-Kanal: {ch or 'chromium'} (Profil: {'gecacht' if existed else 'frisch'}{proxy_info})")
                return self.ctx
            except Exception as e:
                last_err = e
        self.close()
        raise last_err

    def close(self):
        if self.ctx is not None:
            try:
                self.ctx.close()
            except Exception:
                pass
            self.ctx = None
        if self._cm is not None:
            try:
                self._cm.__exit__(None, None, None)
            except Exception:
                pass
            self._cm = None
            self._browser = None
        if self._pw_cm is not None:
            try:
                self._pw_cm.__exit__(None, None, None)
            except Exception:
                pass
            self._pw_cm = None


def describe_abck(ctx) -> str:
    """Gibt den Validierungsstatus des Akamai-_abck-Cookies für die Diagnose aus (ohne Geheimdaten)."""
    try:
        cookies = ctx.cookies(["https://www.holidaycheck.de"])
        for c in cookies:
            if c.get("name") == "_abck":
                val = c.get("value") or ""
                if "~0~" in val:
                    return "valid (~0~)"
                if "~-1~" in val:
                    return "unvalidated (~-1~)"
                return "vorhanden (sonstig)"
        return "fehlt"
    except Exception:
        return "unbekannt"


def warmup_session(ctx):
    """Besucht holidaycheck.de mit natürlichen Maus-/Scroll-Signalen für valide Akamai-Cookies."""
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    try:
        print("Wärme HolidayCheck-Session auf ...")
        try:
            resp = page.goto("https://www.holidaycheck.de/", wait_until="load", timeout=45_000)
        except Exception:
            resp = page.goto("https://www.holidaycheck.de/", wait_until="domcontentloaded", timeout=45_000)
        status = resp.status if resp is not None else None
        page.wait_for_timeout(2000)

        try:
            page.mouse.move(random.randint(300, 750), random.randint(220, 460))
            page.wait_for_timeout(random.randint(500, 900))
            page.mouse.wheel(0, random.randint(150, 320))
            page.wait_for_timeout(random.randint(600, 1100))
            page.mouse.move(random.randint(450, 950), random.randint(260, 560))
        except Exception:
            pass

        for _ in range(3):
            if click_consent_if_present(page):
                print("   ↳ Cookie-Banner akzeptiert")
                page.wait_for_timeout(2000)
                break
            page.wait_for_timeout(1200)

        page.wait_for_timeout(2000)
        print(f"   ↳ Warmup fertig (HTTP={status}, _abck={describe_abck(ctx)})")
    except Exception as e:
        print(f"   ↳ Warmup-Hinweis: {type(e).__name__}")
    return page


def rotate_browser(session: BrowserSession, wait_s: float,
