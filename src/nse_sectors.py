"""
NSE stock -> trading sector, for the screener's sector strength.

The sector groups and the split rules (PSU banks apart from private banks,
insurance and capital-market names apart from NBFCs, defence apart from
capital goods, ...) come from Market Lab by heysanjeevv
(https://github.com/heysanjeevv/market-lab, MIT licence, (c) 2026 Market
Lab contributors) - sm/feed.py sector_of().

The industry of each stock comes from NSE's Nifty 500 list, a public CSV,
downloaded at most once a week and kept in data/nse_sectors.json. If the
download is blocked, put that CSV at data/ind_nifty500list.csv yourself
(nseindia.com -> Indices -> Nifty 500 -> download the constituents list).
Stocks not in the list are "OTHERS".
"""
from __future__ import annotations

import csv
import io
import json
import logging
import time
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "nse_sectors.json"
LOCAL_CSV = ROOT / "data" / "ind_nifty500list.csv"
CSV_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
REFRESH_SECONDS = 7 * 86400
RETRY_SECONDS = 6 * 3600

# --- from Market Lab (MIT) ------------------------------------------------------
INSURANCE = {"SBILIFE", "HDFCLIFE", "ICICIPRULI", "ICICIGI", "LICI", "POLICYBZR", "NIACL", "GICRE", "STARHEALTH"}
CAP_MKTS = {"BSE", "MCX", "CDSL", "CAMS", "ANGELONE", "KFINTECH", "NUVAMA", "360ONE", "HDFCAMC", "NAM-INDIA",
            "MOTILALOFS", "IIFL", "UTIAMC", "ABSLAMC"}
PSU_BANK = {"SBIN", "BANKBARODA", "PNB", "CANBK", "UNIONBANK", "INDIANB", "BANKINDIA", "IOB", "UCOBANK",
            "CENTRALBK", "MAHABANK"}
DEFENCE = {"HAL", "BEL", "BDL", "MAZDOCK", "COCHINSHIP", "GRSE", "BEML", "DATAPATTNS", "SOLARINDS", "ASTRAMICRO",
           "PARAS", "MIDHANI"}
NEW_AGE = {"ETERNAL", "ZOMATO", "PAYTM", "NYKAA", "SWIGGY", "IXIGO", "CARTRADE", "NAUKRI"}
LOGISTICS = {"DELHIVERY", "CONCOR", "BLUEDART", "TCI", "ADANIPORTS", "GMRAIRPORT", "JSWINFRA", "INDIGO"}
TELECOM = {"BHARTIARTL", "IDEA", "INDUSTOWER", "TATACOMM", "HFCL", "TEJASNET"}
PRIVATE_BANKS = {"HDFCBANK", "ICICIBANK", "AXISBANK", "KOTAKBANK", "INDUSINDBK", "FEDERALBNK", "IDFCFIRSTB",
                 "BANDHANBNK", "AUBANK", "RBLBANK", "YESBANK", "CUB"}
GROUP = {"Oil Gas & Consumable Fuels": "OIL & GAS", "Consumer Durables": "CONSUMER", "Consumer Services": "CONSUMER",
         "Textiles": "CONSUMER", "Capital Goods": "CAP GOODS", "Construction": "CAP GOODS", "Metals & Mining": "METAL",
         "Construction Materials": "CEMENT", "Power": "POWER", "Automobile and Auto Components": "AUTO",
         "Healthcare": "HEALTHCARE", "Chemicals": "CHEM", "Realty": "REALTY", "Information Technology": "IT",
         "Fast Moving Consumer Goods": "FMCG", "Telecommunication": "TELECOM", "Services": "LOGISTICS",
         "Media Entertainment & Publication": "OTHERS", "Diversified": "OTHERS", "Forest Materials": "OTHERS"}
PHARMA_HINT = {"SUNPHARMA", "CIPLA", "DRREDDY", "DIVISLAB", "LUPIN", "AUROPHARMA", "ZYDUSLIFE", "ALKEM", "TORNTPHARM",
               "BIOCON", "GLENMARK", "LAURUSLABS", "MANKIND", "IPCALAB", "GRANULES", "PPLPHARMA", "AJANTPHARM",
               "NATCOPHARM", "ABBOTINDIA"}


def sector_of(sym: str, industry: str | None) -> str:
    for group, name in ((INSURANCE, "INSURANCE"), (CAP_MKTS, "CAP MKTS"), (PSU_BANK, "PSU BANK"),
                        (DEFENCE, "DEFENCE"), (NEW_AGE, "NEW-AGE"), (LOGISTICS, "LOGISTICS"), (TELECOM, "TELECOM")):
        if sym in group:
            return name
    if industry == "Financial Services":
        return "BANK" if sym.endswith("BANK") or sym in PRIVATE_BANKS else "NBFC"
    if industry == "Healthcare":
        return "PHARMA" if sym in PHARMA_HINT else "HEALTHCARE"
    return GROUP.get(industry or "", "OTHERS")
# --- end of the Market Lab part -----------------------------------------------


def parse_csv(text: str) -> dict[str, str]:
    """NSE index constituents CSV -> {symbol: industry}."""
    out = {}
    for row in csv.DictReader(io.StringIO(text.lstrip("﻿"))):
        sym = (row.get("Symbol") or "").strip().upper()
        if sym:
            out[sym] = (row.get("Industry") or "").strip()
    return out


def _download() -> str:
    req = urllib.request.Request(CSV_URL, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
        "Accept": "text/csv,*/*", "Referer": "https://www.nseindia.com/"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


class SectorMap:
    """symbol -> sector, refreshed weekly. Never raises: without a list every
    stock is OTHERS and `note` says why."""

    def __init__(self, cache: Path = CACHE, local_csv: Path = LOCAL_CSV, fetch=_download):
        self.cache, self.local_csv, self.fetch = Path(cache), Path(local_csv), fetch
        self.industry: dict[str, str] = {}
        self.updated: float | None = None
        self.note: str | None = None
        self._tried: float | None = None
        self._load_cache()

    def _load_cache(self):
        try:
            d = json.loads(self.cache.read_text())
            self.industry, self.updated = d.get("industry") or {}, d.get("updated")
        except (OSError, ValueError):
            pass

    def _save(self):
        try:
            self.cache.parent.mkdir(parents=True, exist_ok=True)
            self.cache.write_text(json.dumps({"updated": self.updated, "industry": self.industry}))
        except OSError:
            logger.debug("Saving the sector map failed", exc_info=True)

    def refresh(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        fresh = self.industry and self.updated and now - self.updated < REFRESH_SECONDS
        if fresh or (self._tried is not None and now - self._tried < RETRY_SECONDS):
            return
        self._tried = now
        if self.local_csv.exists():
            try:
                got = parse_csv(self.local_csv.read_text(encoding="utf-8", errors="replace"))
                if got:
                    self.industry, self.updated, self.note = got, now, None
                    self._save()
                    return
            except OSError:
                pass
        try:
            got = parse_csv(self.fetch())
            if len(got) < 50:
                raise ValueError(f"only {len(got)} rows")
            self.industry, self.updated, self.note = got, now, None
            self._save()
            logger.info("NSE sector map refreshed: %d stocks", len(got))
        except Exception as exc:  # noqa: BLE001
            self.note = (f"couldn't download NSE's Nifty 500 list ({exc}); "
                         f"{'using the copy from ' + time.strftime('%d %b', time.localtime(self.updated)) if self.industry else 'only the built-in groups (PSU banks, insurance, defence, telecom, ...) are known, other stocks count as OTHERS'}"
                         f" - or save the CSV as {self.local_csv}")
            logger.warning("Sector map: %s", self.note)

    def sector(self, symbol: str) -> str:
        sym = str(symbol).upper().split(".", 1)[-1].removesuffix("-EQ")
        return sector_of(sym, self.industry.get(sym))
