#!/usr/bin/env python3
"""
HolidayCheck-Preistracker (GitHub Actions mit FRITZ!Box-VPN / optionalem Proxy & Lokal)

Features dieser Version:
- Camoufox (Anti-Detect-Firefox mit echtem Windows-Fingerabdruck & Humanize-Mausbewegung)
  als Standard-Engine gegen Akamai-400-Sperren auf Linux-Servern (Chrome/Patchright weiter wählbar)
- Verbessertes Warmup mit echten Maus-/Scroll-Signalen, Usercentrics-Banner & _abck-Diagnose
- Live-Preis-Check: wartet auf Abschluss der Veranstalter-Prüfung und liest den tatsächlich
  buchbaren Live-Preis direkt aus den Angebotskarten ("Zur Buchung") statt aus ungeprüften
  API-Cache-Lockpreisen
- Ignoriert durchgestrichene Streichpreise (z. B. Frühbucher-UVP) und validiert
  Cashback-Karten über Endpreis + Cashback = regulärer Gesamtpreis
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

# 0 = regulärer Gesamtpreis VOR Cashback (konsistent mit bisheriger Preishistorie)
# 1 = effektiver Endpreis NACH Abzug des HolidayCheck-Cashbacks
USE_CASHBACK_PRICE = os.getenv("USE_CASHBACK_PRICE", "0").strip().lower() in (
    "1", "true", "yes", "ja"
)

# EXAKTE SUCHPARAMETER (14.06.2027 - 28.06.2027, 7 Tage, Abflug FMO, 2 Erw.)
SEARCH_QUERY = "?_offer=adults:2,airport:~FMO,departureDate:2027-06-14,duration:7,returnDate:2027-06-28,rooms:a-a"
# -----------------------------------------------------------------------------

MIN_OK, MAX_OK = 1000, 20000
PAUSE_HOTEL = (4.5, 8.0)               # ruhiges Tempo pro Hotel
PAUSE_BATCH = (45, 70)                 # reine Abkühlpause alle 25 Hotels (Session & Tab bleiben offen)
BLOCK_COOLDOWNS = (75, 140, 210)       # gestaffelte Pause bei echtem Block
MAX_CONSECUTIVE_FAILS = 3              # sauberer Abbruch zur IP-Schonung
WAIT_FOR_API_S = 40
LIVE_CHECK_WAIT_S = 25                 # max. Wartezeit auf Live-Prüfung beim Veranstalter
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
    r"wir kontaktieren den veranstalter|einen moment bitte|verfügbarkeit wird geprüft|angebot wird geprüft|preis wird geprüft|preise werden aktualisiert",
    re.I,
)
NO_OFFER_TEXT_RE = re.compile(
    r"leider\s+keine\s+(?:passenden\s+)?angebote|keine\s+angebote\s+für\s+deine\s+suche|derzeit\s+keine\s+angebote|aktuell\s+keine\s+angebote|momentan\s+keine\s+angebote",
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
    """Teilt die Hotelliste lückenlos in gleichmäßige Pakete (z. B. '1/7' bis '7/7' oder 'all')."""
    s = (chunk_str or "").strip().lower()
    if not s or s == "all":
        return hotels, 1, len(hotels)
    if "/" not in s:
        raise ValueError(f"Ungültiges Chunk-Format '{chunk_str}' (erwartet z. B. 1/7 bis 7/7 oder all)")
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


def extract_price(payloads: list) -> tuple[float | None, str]:
    """API-Fallback: wertet die neueste API-Antwort aus, falls kein Live-DOM-Preis gelesen wurde."""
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

        best_price = None
        best_source = ""
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            avail = offer.get("availability")
            if isinstance(avail, dict) and str(avail.get("status") or "").upper() in ("UNAVAILABLE", "NOT_AVAILABLE", "SOLD_OUT"):
                continue

            val, src = None, ""
            tp = offer.get("totalPrice", {})
            if isinstance(tp, dict):
                v = to_number(tp.get("amount") or tp.get("value"))
                if v is not None and MIN_OK <= v <= MAX_OK:
                    val, src = v, "api-fallback=totalPrice"
            elif isinstance(tp, (int, float)):
                if MIN_OK <= float(tp) <= MAX_OK:
                    val, src = float(tp), "api-fallback=totalPrice(raw)"

            if val is None:
                p = offer.get("price", {})
                if isinstance(p, dict):
                    v = to_number(p.get("amount") or p.get("value"))
                    if v is not None and MIN_OK <= v <= MAX_OK:
                        val, src = v, "api-fallback=price"

            if val is not None and (best_price is None or val < best_price):
                best_price = val
                best_source = src

        if best_price is not None:
            return best_price, best_source
    return None, ""


def extract_live_dom_price(page) -> tuple[float | None, str, bool]:
    """
    Liest die live geprüften, tatsächlich buchbaren Preise direkt aus den fertigen
    Angebotskarten ("Zur Buchung") auf der gerenderten HolidayCheck-Seite.
    Ignoriert durchgestrichene Streichpreise (z. B. Frühbucher-UVP) und prüft
    bei Cashback-Angeboten den Zusammenhang Endpreis + Cashback = Bruttopreis.
    """
    try:
        res = page.evaluate(
            r"""([minOk, maxOk, useCashback]) => {
                const isVisible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
                        return false;
                    }
                    if (style.display === 'contents') return true;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };

                const isStrikethroughEl = (el) => {
                    const tag = (el.tagName || '').toUpperCase();
                    if (tag === 'S' || tag === 'DEL' || tag === 'STRIKE') return true;
                    const st = window.getComputedStyle(el);
                    const td = (st.textDecorationLine || st.textDecoration || '').toLowerCase();
                    return td.includes('line-through');
                };

                const extractCleanText = (node) => {
                    if (!node) return '';
                    if (node.nodeType === 3) return node.nodeValue || '';
                    if (node.nodeType !== 1) return '';
                    if (!isVisible(node) || isStrikethroughEl(node)) return '';
                    const tag = (node.tagName || '').toUpperCase();
                    if (tag === 'BR') return '\n';
                    const st = window.getComputedStyle(node);
                    const isBlock = /^(block|flex|grid|table|table-row|list-item)$/i.test(st.display || '');
                    let out = '';
                    for (const child of node.childNodes) {
                        out += extractCleanText(child);
                    }
                    return isBlock ? `\n${out}\n` : out;
                };

                const parseEuroMatches = (line) => {
                    const out = [];
                    const re = /(\d{1,2}(?:\.\d{3})+(?:,\d{1,2})?|\d{4,5}(?:,\d{1,2})?)\s*€/g;
                    let m;
                    while ((m = re.exec(line)) !== null) {
                        const s = m[1].replace(/\./g, '').replace(',', '.');
                        const n = parseFloat(s);
                        if (Number.isFinite(n) && n >= minOk && n <= maxOk) {
                            out.push(n);
                        }
                    }
                    return out;
                };

                const bodyText = document.body ? document.body.innerText.slice(0, 15000) : '';
                const noOfferMsg = /leider\s+keine\s+(?:passenden\s+)?angebote|keine\s+angebote\s+für\s+deine\s+suche|derzeit\s+keine\s+angebote|aktuell\s+keine\s+angebote|momentan\s+keine\s+angebote/i.test(bodyText);

                const candidates = Array.from(document.querySelectorAll('a, button')).filter(el => {
                    if (!isVisible(el)) return false;
                    if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                    const t = (el.innerText || '').trim();
                    return /^zur\s+buchung/i.test(t);
                });

                const countBookingBtns = (root) => {
                    return Array.from(root.querySelectorAll('a, button')).filter(el => {
                        if (!isVisible(el)) return false;
                        return /^zur\s+buchung/i.test((el.innerText || '').trim());
                    }).length;
                };

                const cards = [];
                for (const btn of candidates) {
                    let priceBlock = null;
                    let cardRoot = btn.parentElement;
                    let cur = btn.parentElement;

                    for (let depth = 0; depth < 12 && cur && cur !== document.body; depth++) {
                        if (countBookingBtns(cur) > 1) break;
                        const txt = cur.innerText || '';
                        if (txt.length > 3500) break;
                        cardRoot = cur;
                        if (!priceBlock && /(\d{1,2}(?:\.\d{3})+(?:,\d{1,2})?|\d{4,5}(?:,\d{1,2})?)\s*€/.test(txt)) {
                            priceBlock = cur;
                        }
                        cur = cur.parentElement;
                    }

                    if (!priceBlock) continue;
                    const cardText = (cardRoot ? cardRoot.innerText : priceBlock.innerText) || '';
                    if (/nicht\s+mehr\s+verfügbar|ausgebucht|nicht\s+buchbar|leider\s+nicht\s+verfügbar/i.test(cardText)) {
                        continue;
                    }

                    const cleanText = extractCleanText(priceBlock);
                    const hasCashback = /cashback/i.test(cleanText);
                    const cbMatch =
                        cleanText.match(/-\s*cashback\s+(\d+(?:[.,]\d+)?)\s*€/i) ||
                        cleanText.match(/(\d+(?:[.,]\d+)?)\s*€\s*cashback/i) ||
                        cleanText.match(/cashback\s*(?:von|:)?\s*(\d+(?:[.,]\d+)?)\s*€/i);
                    const cashbackAmt = cbMatch
                        ? parseFloat(cbMatch[1].replace(/\./g, '').replace(',', '.'))
                        : null;

                    const lines = cleanText.split('\n').map(l => l.trim()).filter(Boolean);
                    const prices = [];

                    for (const line of lines) {
                        if (/pro\s*person|p\.\s*p\.|\/\s*pers|\bab\s+\d/i.test(line)) {
                            continue;
                        }
                        for (const p of parseEuroMatches(line)) {
                            prices.push(p);
                        }
                    }

                    if (prices.length === 0) continue;
                    const net = Math.min(...prices);
                    let gross = Math.max(...prices);
                    if (hasCashback && Number.isFinite(cashbackAmt)) {
                        const matchedGross = prices.find(p => Math.abs(p - (net + cashbackAmt)) <= 1.5);
                        if (matchedGross !== undefined) {
                            gross = matchedGross;
                        }
                    }

                    const chosen = (hasCashback && !useCashback) ? gross : net;
                    cards.push({ chosen, gross, net, hasCashback });
                }

                if (cards.length === 0) {
                    return { price: null, details: '', noOffer: noOfferMsg };
                }

                cards.sort((a, b) => a.chosen - b.chosen);
                const best = cards[0];
                let det = useCashback ? 'dom=live_cb' : 'dom=live';
                if (best.hasCashback && best.gross !== best.net) {
                    det += useCashback ? `|gross=${best.gross}` : `|net=${best.net}`;
                }
                return { price: best.chosen, details: det, noOffer: false };
            }""",
            [MIN_OK, MAX_OK, USE_CASHBACK_PRICE],
        )
        if isinstance(res, dict):
            p = res.get("price")
            return (float(p) if p is not None else None), str(res.get("details") or ""), bool(res.get("noOffer"))
    except Exception:
        pass
    return None, "", False


def classify_failure(payloads: list, blocked: bool, redirected_to_info: bool = False, dom_no_offer: bool = False) -> str:
    if blocked:
        return "blocked"
    if redirected_to_info or dom_no_offer:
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

        # Kurze natürliche Bewegung & Scroll für Akamai-Sensordaten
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


def rotate_browser(session: BrowserSession, wait_s: float, reason: str):
    """Schließt Browser, löscht Profil, wartet ab und startet eine frische Session."""
    print(f"   ↳ {reason} ({wait_s:.0f}s Pause + frisches Profil) ...", flush=True)
    session.close()
    reset_profile()
    time.sleep(wait_s)
    ctx = session.start()
    page = warmup_session(ctx)
    return ctx, page


def wait_for_live_offer_check(page) -> None:
    """Wartet, bis HolidayCheck die Live-Vakanzprüfung beim Veranstalter abgeschlossen hat."""
    page.wait_for_timeout(2000)
    t_live = time.time()
    stable_hits = 0
    while time.time() - t_live < LIVE_CHECK_WAIT_S:
        try:
            txt = page.evaluate("() => document.body ? document.body.innerText.slice(0, 15000) : ''") or ""
            if RECALC_TEXT_RE.search(txt):
                stable_hits = 0
                page.wait_for_timeout(800)
                continue

            if NO_OFFER_TEXT_RE.search(txt):
                page.wait_for_timeout(1000)
                break

            has_booking = page.evaluate(
                r"""() => Array.from(document.querySelectorAll('a, button')).some(el => {
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden') return false;
                    const rect = el.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) return false;
                    if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                    return /^zur\s+buchung/i.test((el.innerText || '').trim());
                })"""
            )
            if has_booking:
                stable_hits += 1
                if stable_hits >= 3:
                    break
            else:
                stable_hits = 0
        except Exception:
            break
        page.wait_for_timeout(750)
    page.wait_for_timeout(1000)


def _offers_count(hits: list) -> int:
    for r in reversed(list(hits)):
        try:
            data = r.json()
            if isinstance(data, dict) and isinstance(data.get("data"), dict) and "offers" in data["data"]:
                offers = data["data"].get("offers")
                if isinstance(offers, list):
                    return len(offers)
        except Exception:
            pass
    return -1


def fetch_offers(page, url: str, need_meta: bool = False):
    hits, seen = [], []
    api_blocked_status = None

    def on_response(resp):
        nonlocal api_blocked_status
        try:
            if resp.request.resource_type not in ("xhr", "fetch"):
                return
            ctype = (resp.headers.get("content-type") or "").lower()
            if "json" in ctype or API_HINT in resp.url or "offer" in resp.url.lower():
                seen.append((resp.status, resp.url))
            if API_HINT in resp.url:
                if resp.status == 200:
                    hits.append(resp)
                elif resp.status in (400, 403, 429):
                    api_blocked_status = resp.status
        except Exception:
            pass

    page.on("response", on_response)
    blocked = False
    block_reason = ""
    redirected_to_info = False
    dom_price = None
    dom_details = ""
    dom_no_offer = False
    meta = {}
    try:
        main = page.goto(url, wait_until="domcontentloaded", timeout=60_000, referer="https://www.holidaycheck.de/")
        if main is not None and main.status in (400, 403, 429):
            blocked = True
            block_reason = f"page:{main.status}"

        if not blocked and "/hi/" in (page.url or "") and "/ho/" not in (page.url or ""):
            redirected_to_info = True

        t0 = time.time()
        clicked_consent = False
        checked_block_text = False
        offers_n = -1
        while not blocked and not redirected_to_info and (time.time() - t0 < WAIT_FOR_API_S):
            if api_blocked_status is not None:
                blocked = True
                block_reason = f"api:{api_blocked_status}"
                break
            if hits:
                offers_n = _offers_count(hits)
                if offers_n >= 0:
                    break
            if not checked_block_text and not hits and (time.time() - t0) >= 2.5:
                checked_block_text = True
                try:
                    txt = page.evaluate("() => document.body ? document.body.innerText.slice(0, 600) : ''") or ""
                    if BLOCK_TEXT_RE.search(txt):
                        blocked = True
                        block_reason = "akamai-page"
                        break
                except Exception:
                    pass
            if not clicked_consent and not hits and (time.time() - t0) >= 4:
                clicked_consent = True
                click_consent_if_present(page)
            page.wait_for_timeout(500)

        if offers_n > 0:
            wait_for_live_offer_check(page)
            dom_price, dom_details, dom_no_offer = extract_live_dom_price(page)
        elif offers_n == 0:
            dom_no_offer = True
        elif not redirected_to_info and re.search(r"access denied|zugriff verweigert|robot|captcha", page.title() or "", re.I):
            blocked = True
            block_reason = block_reason or "title-block"

        if not hits:
            try:
                body_preview = re.sub(
                    r"\s+", " ", page.evaluate("() => document.body ? document.body.innerText : ''") or ""
                )[:250]
                if BLOCK_TEXT_RE.search(body_preview):
                    blocked = True
                    block_reason = block_reason or "akamai-page"
            except Exception:
                body_preview = ""
            frame_urls = [f.url for f in page.frames if f.url and f.url != page.url][:3]
            seen.insert(0, (
                main.status if main else None,
                f"URL={page.url} | TITLE={page.title()} | FRAMES={frame_urls} | TEXT={body_preview}",
            ))

        payloads = []
        for r in list(hits):
            try:
                payloads.append(r.json())
            except Exception:
                pass

        rating, rec, count = "", "", ""
        if not blocked:
            try:
                rating, rec, count = page.evaluate(r"""() => {
                    let ratingText = "", recText = "", countText = "";
                    const reviewBar = document.querySelector('[data-trackid="hotel-review-bar"]') || document.querySelector('.HotelReviewBar');
                    if (reviewBar) {
                        const text = reviewBar.innerText;
                        const recMatch = text.match(/(\d{2,3})\s*%/);
                        if (recMatch) recText = recMatch[1];
                        const sunMatch = text.match(/([0-9][.,][0-9])\s*\/\s*6/);
                        if (sunMatch) ratingText = sunMatch[1].replace(',', '.');
                        const countMatch = text.match(/([\d.]+)\s*Bewertungen/i);
                        if (countMatch) countText = countMatch[1].replace(/\./g, '');
                    }
                    return [ratingText, recText, countText];
                }""")
            except Exception:
                pass

        if need_meta and not blocked:
            try:
                raw_meta = page.evaluate(r"""() => {
                    const h1 = document.querySelector('h1') ? document.querySelector('h1').innerText.trim() : '';
                    const fullText = document.body ? document.body.innerText : '';
                    let addressLine = '';
                    const mapIdx = fullText.indexOf('Auf Karte anzeigen');
                    if (mapIdx !== -1) {
                        const chunk = fullText.substring(Math.max(0, mapIdx - 250), mapIdx).trim();
                        const lines = chunk.split('\n').map(l => l.trim()).filter(Boolean);
                        if (lines.length > 0) addressLine = lines[lines.length - 1];
                    }
                    let breadcrumbs = '';
                    document.querySelectorAll('nav, [aria-label*="readcrumb"], [class*="breadcrumb"]').forEach(el => {
                        breadcrumbs += ' ' + el.innerText;
                    });
                    let stars = '';
                    let ogImage = '';
                    const ogEl = document.querySelector('meta[property="og:image"]');
                    if (ogEl) ogImage = ogEl.getAttribute('content') || '';
                    document.querySelectorAll('script[type="application/ld+json"]').forEach(s => {
                        try {
                            const data = JSON.parse(s.innerText);
                            const items = Array.isArray(data) ? data : [data];
                            items.forEach(item => {
                                if (item.starRating && item.starRating.ratingValue) stars = String(item.starRating.ratingValue);
                                if (item.address) addressLine += ' ' + JSON.stringify(item.address);
                            });
                        } catch(e) {}
                    });
                    return { h1, addressLine, breadcrumbs, stars, ogImage, bodyText: fullText.substring(0, 6000) };
                }""")
                clean_h1 = re.sub(r"[•★*]+.*$", "", raw_meta.get("h1") or "").strip()
                clean_h1 = re.sub(r"^(Angebote|Hotelbewertungen)\s+", "", clean_h1, flags=re.I).strip()
                if clean_h1:
                    meta["name"] = clean_h1
                if raw_meta.get("stars"):
                    meta["stars"] = raw_meta["stars"]
                else:
                    meta["stars"] = "5"
                reg, sub_ort = classify_location(
                    clean_h1,
                    raw_meta.get("breadcrumbs", ""),
                    raw_meta.get("addressLine", ""),
                    raw_meta.get("bodyText", ""),
                )
                meta["region"] = reg
                if sub_ort:
                    meta["ort"] = sub_ort
                meta["tags"] = extract_tags_from_text(raw_meta.get("bodyText", ""))
                if raw_meta.get("ogImage"):
                    meta["og_image"] = raw_meta["ogImage"]
            except Exception:
                pass

        return (
            payloads, blocked, block_reason, redirected_to_info, seen,
            rating, rec, count, meta, dom_price, dom_details, dom_no_offer
        )
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass


# ------------------------------ Versand --------------------------------------
def append_backup(rows: list) -> None:
    new_file = not BACKUP_CSV.exists()
    with open(BACKUP_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["Zeitstempel", "Hotel", "Günstigster_Preis_EUR", "Details"])
        w.writerows(rows)


def post_rows(rows: list, hotel_updates: list | None = None) -> bool:
    payload = {"token": WEBHOOK_TOKEN, "rows": rows}
    if hotel_updates:
        payload["hotel_updates"] = hotel_updates

    for i in range(1, 4):
        try:
            r = requests.post(WEBHOOK_URL, json=payload, timeout=120)
            if r.ok and r.text.strip().startswith("ok"):
                print(f"   ↳ Webhook: {r.text.strip()}")
                return True
            print(f"   ↳ Webhook-Antwort: {r.status_code} {r.text.strip()[:120]}")
        except requests.RequestException as e:
            print(f"   ↳ Webhook-Fehler: {type(e).__name__}")
        time.sleep(5 * i)
    return False


def flush_rows(buffer: list, updates_buffer: list) -> bool:
    if not buffer and not updates_buffer:
        return True
    while buffer or updates_buffer:
        chunk = buffer[:POST_CHUNK]
        upd_chunk = list(updates_buffer)
        if not post_rows(chunk, upd_chunk):
            return False
        del buffer[:len(chunk)]
        updates_buffer.clear()
    return True


def verify_webhook_and_push_images(hotels: list[dict]) -> bool:
    if not WEBHOOK_URL:
        print("ABBRUCH: WEBHOOK_URL fehlt!")
        return False

    print(f"Teste Webhook-Verbindung ({WEBHOOK_URL[:55]}...) ...")
    initial_updates = []

    for h in hotels:
        upd = dict(h["auto_update"])
        if not h["has_ru_focus"]:
            if any(chain in h["name"].lower() for chain in RU_CHAINS):
                upd["ru_focus"] = "TRUE"
        if upd:
            upd["url"] = h["raw_url"]
            upd["name"] = h["name"]
            initial_updates.append(upd)
        h["auto_update"] = {}

    if initial_updates:
        print(f"Sende direkt {len(initial_updates)} Stammdaten-Updates an Google Sheets ...")
        return post_rows([], initial_updates)

    try:
        r = requests.post(WEBHOOK_URL, json={"token": WEBHOOK_TOKEN, "ping": True}, timeout=30)
        if r.ok and r.text.strip().startswith("ok"):
            print(f"   ↳ Webhook-Test erfolgreich: {r.text.strip()}\n")
            return True
        print(f"   ↳ Webhook-Test FEHLGESCHLAGEN: {r.status_code} {r.text.strip()[:120]}")
        return False
    except requests.RequestException as e:
        print(f"   ↳ Webhook-Test Netzwerkfehler: {e}")
        return False


# ------------------------------ Modi -----------------------------------------
def mode_setup(engine: str):
    session = BrowserSession(engine, show=True)
    try:
        ctx = session.start()
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.holidaycheck.de/", timeout=60_000)
        input("Cookie-Banner bestätigen. Dann hier ENTER drücken ... ")
    finally:
        session.close()


def mode_probe(hotels, show: bool, engine: str):
    h = hotels[0]
    print(f"PROBE mit: {h['name']}\n{h['scrape_url']}\n")
    session = BrowserSession(engine, show=show)
    try:
        ctx = session.start()
        page = warmup_session(ctx)
        (
            payloads, blocked, block_reason, redirected_to_info, seen,
            rating, rec, count, meta, dom_price, dom_details, dom_no_offer
        ) = fetch_offers(page, h["scrape_url"], need_meta=True)
    finally:
        session.close()
    print(f"Blockiert: {blocked} ({block_reason}) | Info-Redirect: {redirected_to_info} | DOM no_offer: {dom_no_offer}")
    print(f"Gesehene APIs ({len(seen)}): {seen[:10]}")
    print(f"Bewertung: {rating} / 6 | {rec}% | {count} Reviews")
    print(f"Erkannte Stammdaten: {meta}")
    api_price, api_details = extract_price(payloads)
    print(f"Live-DOM-Preis: {dom_price} [{dom_details}]")
    print(f"API-Rohpreis:   {api_price} [{api_details}]")
    final_price = dom_price if dom_price is not None else (None if dom_no_offer else api_price)
    print(f"Gewählter Preis: {final_price} | Status: {classify_failure(payloads, blocked, redirected_to_info, dom_no_offer) if final_price is None else 'ok'}")
    DEBUG_DIR.mkdir(exist_ok=True)
    out = DEBUG_DIR / "probe_payloads.json"
    out.write_text(json.dumps(payloads, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Rohdaten gespeichert: {out} ({len(payloads)} API-Antworten)")


def mode_run(hotels, show: bool, engine: str, chunk_label: str = "all") -> int:
    if not verify_webhook_and_push_images(hotels):
        print("ABBRUCH VOR START: Bitte Google Apps Script als 'Neue Version' bereitstellen!")
        return 2

    ts = (os.getenv("RUN_TIMESTAMP") or "").strip() or berlin_now().strftime("%Y-%m-%d %H:%M")
    print(f"Starte Lauf (Paket: {chunk_label}, {len(hotels)} Hotels, Engine: {engine}, Zeitstempel: {ts})\n")
    buffer: list = []
    updates_buffer: list = []
    stats: dict = defaultdict(int)
    consecutive = 0
    block_level = 0
    aborted = False
    post_ok = True

    session = BrowserSession(engine, show=show)
    try:
        ctx = session.start()
        page = warmup_session(ctx)
        for i, h in enumerate(hotels, 1):
            name = h["name"]
            scrape_url = h["scrape_url"]
            need_meta = h["need_page_meta"]

            print(f"[{i}/{len(hotels)}] {name} ... ", end="", flush=True)
            price, details, status = None, "", ""
            payloads, blocked, block_reason, redirected_to_info, seen = [], False, "", False, []
            dom_price, dom_details, dom_no_offer = None, "", False
            rating = rec = count = ""
            meta = {}

            for attempt in (1, 2):
                try:
                    (
                        payloads, blocked, block_reason, redirected_to_info, seen,
                        rating, rec, count, meta, dom_price, dom_details, dom_no_offer
                    ) = fetch_offers(page, scrape_url, need_meta=need_meta)

                    if dom_price is not None:
                        price, details = dom_price, dom_details
                    elif dom_no_offer or redirected_to_info:
                        price, details = None, ""
                    else:
                        price, details = extract_price(payloads)

                    status = ""
                    if price is not None:
                        block_level = 0
                        break
                    if redirected_to_info or dom_no_offer:
                        break
                    if blocked:
                        if attempt == 1:
                            wait_s = BLOCK_COOLDOWNS[min(block_level, len(BLOCK_COOLDOWNS) - 1)] + random.randint(0, 20)
                            block_level += 1
                            print("")
                            if block_level == 1:
                                print(f"   ↳ Block erkannt ({block_reason or 'unbekannt'}) – kühle {wait_s}s ab (Profil bleibt) ...", flush=True)
                                time.sleep(wait_s)
                            else:
                                ctx, page = rotate_browser(
                                    session, wait_s, f"Block erkannt ({block_reason or 'unbekannt'})"
                                )
                            print(f"   ↳ Wiederhole [{i}/{len(hotels)}] {name} ... ", end="", flush=True)
                        else:
                            break
                    elif attempt == 1:
                        time.sleep(random.uniform(3, 5))
                except Exception as e:
                    payloads, blocked, block_reason, redirected_to_info = [], False, "", False
                    dom_price, dom_details, dom_no_offer = None, "", False
                    err_msg = str(e).splitlines()[0][:80] if str(e) else ""
                    status = f"error:{type(e).__name__}({err_msg})"
                    print("")
                    ctx, page = rotate_browser(
                        session, random.uniform(10, 15), f"Browser-Neustart nach {type(e).__name__}"
                    )

            upd = dict(h["auto_update"])
            if not h["has_name"] and meta.get("name"):
                name = meta["name"]
                upd["name"] = name
            if not h["has_region"] and meta.get("region"):
                upd["region"] = meta["region"]
            if not h["has_ort"] and meta.get("ort"):
                upd["ort"] = meta["ort"]
            if not h["has_stars"] and meta.get("stars"):
                upd["stars"] = meta["stars"]
            if not h["has_tags"] and meta.get("tags"):
                upd["tags"] = meta["tags"]
            if "image" not in upd and meta.get("og_image"):
                upd["image"] = meta["og_image"]

            if not h["has_ru_focus"]:
                if any(chain in name.lower() for chain in RU_CHAINS):
                    upd["ru_focus"] = "TRUE"

            if upd:
                upd["url"] = h["raw_url"]
                if not upd.get("name"):
                    upd["name"] = name
                updates_buffer.append(upd)

            if price is not None:
                row = [ts, name, price, build_details(details, rating, rec, count)]
                stats["ok"] += 1
                consecutive = 0
                print(f"{price:.2f} EUR ({details})")
            else:
                status = status or classify_failure(payloads, blocked, redirected_to_info, dom_no_offer)
                row = [ts, name, "", build_details(f"status={status}", rating, rec, count)]
                stats[status.split(":")[0]] += 1
                consecutive = 0 if status == "no_offer" else consecutive + 1
                reason_info = f" ({block_reason})" if block_reason else (" (info-redirect)" if redirected_to_info else (" (dom-no-offer)" if dom_no_offer else ""))
                print(f"{status}{reason_info}")
                if consecutive == 1 and status in ("no_response", "blocked"):
                    print("   ↳ DEBUG gesehen:", seen[:6])

            append_backup([row])
            buffer.append(row)

            if consecutive >= MAX_CONSECUTIVE_FAILS:
                print(f"\nAbbruch: {consecutive} Fehlschläge in Folge (IP-Schonung)")
                aborted = True
                break

            if i % FLUSH_EVERY == 0:
                post_ok = flush_rows(buffer, updates_buffer) and post_ok
                if i < len(hotels) and not blocked:
                    batch_wait = random.uniform(*PAUSE_BATCH)
                    print(f"   ↳ Geplante Pause nach {i} Hotels ({batch_wait:.0f}s, Session & Tab bleiben aktiv) ...", flush=True)
                    time.sleep(batch_wait)

            if blocked and consecutive > 0:
                wait_s = BLOCK_COOLDOWNS[min(block_level, len(BLOCK_COOLDOWNS) - 1)] + random.randint(0, 20)
                ctx, page = rotate_browser(session, wait_s, "Abkühlpause vor nächstem Hotel")
            elif i % FLUSH_EVERY != 0:
                time.sleep(random.uniform(*PAUSE_HOTEL))
    finally:
        session.close()

    post_ok = flush_rows(buffer, updates_buffer) and post_ok
    print("\nZusammenfassung:", dict(stats))
    if not post_ok:
        print(f"Webhook-Versand unvollständig – alle Zeilen liegen in {BACKUP_CSV}")
        return 2
    if aborted:
        return 3
    return 0 if stats["ok"] > 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--setup", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--chunk", type=str, default="all", help="Teilbereich, z. B. 1/7 bis 7/7 oder all")
    ap.add_argument("--engine", type=str, default=BROWSER_ENGINE, help="Browser-Engine: camoufox oder chrome")
    args, _ = ap.parse_known_args()

    if args.setup:
        return mode_setup(args.engine) or 0
    hotels = load_hotels(None)
    total_all = len(hotels)
    hotels, start_idx, end_idx = slice_chunk(hotels, args.chunk)
    if args.limit:
        hotels = hotels[: args.limit]
    if not hotels:
        return 1
    if args.probe:
        return mode_probe(hotels, args.show, args.engine) or 0
    chunk_label = f"{args.chunk} (Hotels {start_idx}-{end_idx} von {total_all})" if args.chunk.lower() != "all" else f"all ({total_all})"
    return mode_run(hotels, args.show, args.engine, chunk_label=chunk_label)


if __name__ == "__main__":
    sys.exit(main())
