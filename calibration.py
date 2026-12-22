"""
כיול אמפירי של our_prob.

הבעיה: מהניתוח של 612 סיגנלים post-Stage-1 — המודל אומר 97% ביטחון ובפועל
מנצח רק ב-53% מהמקרים (פער של 44pp). ההסתברויות היוצאות מ-edge.py הן
לא מכויילות: ביטחון-יתר שיטתי. ב-Kelly זה מתרגם ישר ל-stake מופרז.

פתרון: קובעים curve ממופה מההיסטוריה: raw_p → calibrated_p (אחוז הזכיות
בפועל בבאקט הזה). curve נשמר ל-docs/calibrator.json ונטען בכל ריצה.

אם calibrator.json לא קיים (או ההיסטוריה דלה) — החיבור מחזיר את raw_p
כפי שהוא, כדי לא לשבור את ה-pipeline. ברגע שיש ≥ CALIBRATOR_MIN_N
סיגנלים מסודרים — הכיול נכנס לפעולה.
"""
import datetime as dt
import json
import logging
import os
from typing import Dict, List, Optional

from config import CALIBRATOR_MIN_N, CALIBRATOR_PATH, SIGNALS_LOG

log = logging.getLogger(__name__)

# נקודות ה-anchor של ה-curve — קצוות ממוקמים בכוח כדי שלא נקבל
# ערכי קיצון מטעים מבאקט קטן (אם רק 2 סיגנלים ב-[0.95,1] גמרו 50/50,
# לא נאמין לזה כ-50% אבסולוטי). מצרפים anchor (0,0) ו-(1,1) בלבד
# אחרי שהקו חצה את המסלול שה-data תומך בו.
_BIN_EDGES = [0.00, 0.20, 0.35, 0.50, 0.65, 0.80, 0.90, 0.97, 1.001]


def fit_calibrator(signals_path: str = SIGNALS_LOG) -> dict:
    """בונה curve raw_p → empirical_wr לפי ההיסטוריה הסגורה."""
    if not os.path.exists(signals_path):
        return {"points": [], "n_total": 0, "fitted_at": None, "reason": "no_history"}
    settled: List[dict] = []
    with open(signals_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("status") in ("won", "lost") and r.get("our_prob") is not None:
                settled.append(r)
    if len(settled) < CALIBRATOR_MIN_N:
        return {"points": [], "n_total": len(settled), "fitted_at": None,
                "reason": f"insufficient_history (<{CALIBRATOR_MIN_N})"}

    bins: List[Dict] = []
    for lo, hi in zip(_BIN_EDGES[:-1], _BIN_EDGES[1:]):
        rows = [r for r in settled if lo <= float(r["our_prob"]) < hi]
        if not rows:
            continue
        won = sum(1 for r in rows if r["status"] == "won")
        bins.append({
            "raw_lo":      lo,
            "raw_hi":      hi,
            "raw_mid":     sum(float(r["our_prob"]) for r in rows) / len(rows),
            "empirical":   won / len(rows),
            "n":           len(rows),
        })

    # Pool בינס עם N<10 לשכן (noise-robust): איחוד עם השכן הצפוף יותר
    _pool_small_bins(bins, min_n=10)

    # Monotonic smoothing (isotonic) — ממוצע משקלול של בינס עוקבים
    # שבהם הכיול יורד במקום לעלות. תוצאה: עקומה לא יורדת.
    _enforce_monotonic(bins)

    points = [(b["raw_mid"], b["empirical"], b["n"]) for b in bins]
    return {
        "points":    points,
        "n_total":   len(settled),
        "fitted_at": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "reason":    "fitted",
    }


def _pool_small_bins(bins: List[dict], min_n: int) -> None:
    """ממזג בינס קטנים לשכן כדי להפחית רעש; פועל על אותה רשימה."""
    i = 0
    while i < len(bins):
        if bins[i]["n"] >= min_n:
            i += 1
            continue
        # מצרף לשכן הגדול יותר (ימין בעדיפות אם זמין)
        if i + 1 < len(bins):
            right = bins[i + 1]
            total_n = bins[i]["n"] + right["n"]
            right["raw_mid"] = (
                bins[i]["raw_mid"] * bins[i]["n"] +
                right["raw_mid"] * right["n"]
            ) / total_n
            right["empirical"] = (
                bins[i]["empirical"] * bins[i]["n"] +
                right["empirical"] * right["n"]
            ) / total_n
            right["raw_lo"] = bins[i]["raw_lo"]
            right["n"] = total_n
            bins.pop(i)
        elif i > 0:
            left = bins[i - 1]
            total_n = bins[i]["n"] + left["n"]
            left["raw_mid"] = (
                left["raw_mid"] * left["n"] +
                bins[i]["raw_mid"] * bins[i]["n"]
            ) / total_n
            left["empirical"] = (
                left["empirical"] * left["n"] +
                bins[i]["empirical"] * bins[i]["n"]
            ) / total_n
            left["raw_hi"] = bins[i]["raw_hi"]
            left["n"] = total_n
            bins.pop(i)
        else:
            break


def _enforce_monotonic(bins: List[dict]) -> None:
    """Pool-adjacent-violators: מייצר עקומה לא יורדת."""
    changed = True
    while changed:
        changed = False
        for i in range(len(bins) - 1):
            if bins[i]["empirical"] > bins[i + 1]["empirical"]:
                total_n = bins[i]["n"] + bins[i + 1]["n"]
                merged = (
                    bins[i]["empirical"] * bins[i]["n"] +
                    bins[i + 1]["empirical"] * bins[i + 1]["n"]
                ) / total_n
                bins[i]["empirical"] = merged
                bins[i + 1]["empirical"] = merged
                changed = True


def calibrate(raw_p: float, calibrator: Optional[dict]) -> float:
    """
    מפעיל את ה-curve על הסתברות גולמית. אם אין curve (או המודל לא הוכשר) —
    מחזיר raw_p בלי שינוי כדי לא לשבור משהו.
    """
    if calibrator is None or not calibrator.get("points"):
        return raw_p
    pts = calibrator["points"]
    if not pts:
        return raw_p
    raw_p = max(0.0, min(1.0, float(raw_p)))

    # קצוות: משתמשים בנקודה הקיצונית הקרובה (clamping ולא extrapolation)
    if raw_p <= pts[0][0]:
        return pts[0][1]
    if raw_p >= pts[-1][0]:
        return pts[-1][1]

    for i in range(len(pts) - 1):
        x0, y0, _ = pts[i]
        x1, y1, _ = pts[i + 1]
        if x0 <= raw_p <= x1:
            if x1 == x0:
                return y0
            frac = (raw_p - x0) / (x1 - x0)
            return y0 + frac * (y1 - y0)
    return raw_p


def load_calibrator(path: str = CALIBRATOR_PATH) -> Optional[dict]:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def save_calibrator(cal: dict, path: str = CALIBRATOR_PATH) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cal, f, ensure_ascii=False, indent=2)


def refit_and_save() -> dict:
    """נקודת כניסה: קורא signals.jsonl, בונה curve, שומר ל-disk."""
    cal = fit_calibrator()
    save_calibrator(cal)
    if cal.get("points"):
        log.info("[calibration] curve הופק מ-%d סיגנלים, %d נקודות",
                 cal["n_total"], len(cal["points"]))
    else:
        log.info("[calibration] לא הוכשר: %s (N=%d)",
                 cal.get("reason"), cal.get("n_total", 0))
    return cal


if __name__ == "__main__":
    import sys, io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cal = refit_and_save()
    print(json.dumps(cal, ensure_ascii=False, indent=2))
    if cal.get("points"):
        print("\nעמודת בדיקה: raw → calibrated")
        for raw in [0.1, 0.3, 0.5, 0.7, 0.85, 0.95, 0.99]:
            c = calibrate(raw, cal)
            print(f"  {raw:.2f} → {c:.2f}  (פער {(c-raw)*100:+.0f}pp)")
