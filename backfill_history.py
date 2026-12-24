"""
Backfill היסטורי של forecasts.jsonl ו-observations.json מ-Open-Meteo.

מה שאפשר להביא:
- תחזיות היסטוריות של 5 המודלים (reforecasts, מה המודלים חזו באותו יום
  לאותו יום) — מ-/v1/forecast עם start_date/end_date בעבר.
- טמפרטורת max שנמדדה בפועל — מ-/v1/archive.

מה שאי אפשר:
- מחירי Polymarket היסטוריים (CLOB prices-history נסגר).

כלומר: אפשר להעמיק את מדידת דיוק המודל ולבדוק את ה-EV של האסטרטגיות
על מדגם רחב בהרבה, אבל לא לרוץ paper-trade עם מחירים אמיתיים של העבר.

הרצה:
    python backfill_history.py 2025-01-01 2026-04-12
"""
import datetime as dt
import json
import logging
import os
import sys
from typing import Dict, List, Optional

import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import (
    CITIES, FORECASTS_LOG as FORECASTS_JSONL, MODEL_WEIGHTS,
    OBSERVATIONS_JSON, USE_WEIGHTED_CONSENSUS, WEATHER_MODELS,
)

_session = requests.Session()
_session.mount("https://", HTTPAdapter(max_retries=Retry(
    total=5, backoff_factor=2.0,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET"],
)))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)


ARCHIVE_URL  = "https://archive-api.open-meteo.com/v1/archive"
FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"


def _get_with_retry(url, params, attempts=5):
    last = None
    for i in range(attempts):
        try:
            r = _session.get(url, params=params, timeout=90)
            r.raise_for_status()
            return r
        except Exception as e:
            last = e
            wait = 2 ** i
            log.warning("GET %s attempt %d/%d נכשל (%s). ממתין %ds.",
                        url.split("//")[-1][:30], i+1, attempts, type(e).__name__, wait)
            time.sleep(wait)
    raise last


def fetch_archive(lat: float, lon: float, tz: str,
                   start: str, end: str) -> Dict[str, float]:
    """תצפיות max בפועל, {date → temp}. מאחד את ה-API של Open-Meteo archive."""
    r = _get_with_retry(ARCHIVE_URL, {
        "latitude": lat, "longitude": lon,
        "start_date": start, "end_date": end,
        "daily": "temperature_2m_max",
        "timezone": tz,
    })
    d = r.json().get("daily", {})
    out = {}
    for date, temp in zip(d.get("time", []), d.get("temperature_2m_max", [])):
        if temp is not None:
            out[date] = float(temp)
    return out


def fetch_historical_forecasts(lat: float, lon: float, tz: str,
                                 start: str, end: str) -> Dict[str, Dict[str, Optional[float]]]:
    """
    תחזיות שהונפקו ליום לפני אותו יום (D-1 forecast → D observed).
    מחזיר {date → {model → max_temp}}.
    """
    model_slugs = list(WEATHER_MODELS.values())
    r = _get_with_retry(FORECAST_URL, {
        "latitude": lat, "longitude": lon,
        "start_date": start, "end_date": end,
        "daily": "temperature_2m_max",
        "timezone": tz,
        "models": ",".join(model_slugs),
    })
    d = r.json().get("daily", {})
    out: Dict[str, Dict[str, Optional[float]]] = {}
    times = d.get("time", [])
    for date in times:
        out[date] = {}
    for model_name, model_slug in WEATHER_MODELS.items():
        key = f"temperature_2m_max_{model_slug}"
        values = d.get(key, [])
        for date, v in zip(times, values):
            out.setdefault(date, {})[model_name] = float(v) if v is not None else None
    return out


def _load_jsonl(path: str) -> List[dict]:
    out = []
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _append_jsonl(path: str, rows: List[dict]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")


def _load_json(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)


def run(start: str, end: str, dry_run: bool = False) -> None:
    # קבצי היעד הקיימים
    existing_fcs = _load_jsonl(FORECASTS_JSONL)
    existing_obs = _load_json(OBSERVATIONS_JSON)

    existing_fc_keys = set()
    for r in existing_fcs:
        k = (r.get("city"), r.get("target_date"), "backfill" if r.get("source") == "backfill" else "live")
        existing_fc_keys.add(k)

    new_fc_rows: List[dict] = []
    obs_added = 0
    obs_overwritten = 0

    for city in CITIES:
        key = city["key"]
        log.info("=== %s (%s) ===", key, city["display_name_en"])

        # 1. תצפיות
        obs_map = fetch_archive(city["lat"], city["lon"], city["timezone"], start, end)
        log.info("[%s] archive: %d ימים", key, len(obs_map))

        city_obs = existing_obs.setdefault(key, {})
        for date, temp in obs_map.items():
            ov_rounded = int(round(temp))  # observations.json שומר integers (כמו METAR)
            if date in city_obs:
                if city_obs[date] != ov_rounded:
                    obs_overwritten += 1
                    log.debug("[%s] %s obs %s → %s (backfill)", key, date, city_obs[date], ov_rounded)
                    city_obs[date] = ov_rounded
            else:
                city_obs[date] = ov_rounded
                obs_added += 1

        # 2. תחזיות — API מחזיר תחזית יום-של אבל מה שה-reforecast מראה זה
        # המודלים כפי שעדכנו באותו יום (archive של תחזיות אמת-עבר).
        fc_map = fetch_historical_forecasts(city["lat"], city["lon"], city["timezone"],
                                              start, end)
        log.info("[%s] forecasts: %d ימים", key, len(fc_map))

        for date, models in fc_map.items():
            ts_iso = f"{date}T12:00:00+00:00"  # proxy ל-noon UTC
            k_tuple = (key, date, "backfill")
            if k_tuple in existing_fc_keys:
                continue
            # רק אם יש לנו לפחות 3 מודלים
            valid = {m: v for m, v in models.items() if v is not None}
            if len(valid) < 3:
                continue
            # Consensus — אותו חישוב כמו weather.consensus() (משוקלל אם מופעל)
            if USE_WEIGHTED_CONSENSUS:
                weights = {m: MODEL_WEIGHTS.get(m, 0.0) for m in valid}
                wsum = sum(weights.values())
                if wsum > 0:
                    consensus = sum(v * weights[m] for m, v in valid.items()) / wsum
                else:
                    consensus = sum(valid.values()) / len(valid)
            else:
                consensus = sum(valid.values()) / len(valid)
            new_fc_rows.append({
                "ts":            ts_iso,
                "city":          key,
                "target_date":   date,
                "models":        valid,
                "consensus":     consensus,
                "source":        "backfill",   # מסומן ברור
            })
            existing_fc_keys.add(k_tuple)

    log.info("סיכום: %d תצפיות חדשות, %d שעודכנו, %d תחזיות חדשות",
             obs_added, obs_overwritten, len(new_fc_rows))

    if dry_run:
        log.info("dry-run — לא שומר.")
        return

    if new_fc_rows:
        _append_jsonl(FORECASTS_JSONL, new_fc_rows)
        log.info("נוספו ל-%s: %d שורות", FORECASTS_JSONL, len(new_fc_rows))
    if obs_added or obs_overwritten:
        _save_json(OBSERVATIONS_JSON, existing_obs)
        log.info("עודכן %s", OBSERVATIONS_JSON)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("usage: python backfill_history.py START_DATE END_DATE [--dry-run]")
        print("  YYYY-MM-DD, למשל: python backfill_history.py 2025-01-01 2026-04-12")
        sys.exit(1)
    start, end = sys.argv[1], sys.argv[2]
    dry = "--dry-run" in sys.argv
    run(start, end, dry_run=dry)
