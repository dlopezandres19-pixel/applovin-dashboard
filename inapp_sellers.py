"""
inapp_sellers.py — Section ③ (In-App Gaming · supply side), step 1.

Weekly snapshot of the public IAB sellers.json files of AppLovin and peers.
Each file lists every account authorised to sell inventory through that ad
system (seller_id, name, domain, seller_type). Diffing the seller_id sets
between weekly runs gives exact gross adds and churn — the in-app analogue of
the BuiltWith live/expired logic used in Section ①.

Outputs (all under data/):
  sellers_weekly.csv              one row per (run_date, network)
  sellers_snapshots/<net>/<date>.json.gz  seller_ids of the last 8 accepted runs
  inapp.json                      {"sellers": {...}} block for the dashboard

Run:  python inapp_sellers.py            (uses today's date, UTC)
      python inapp_sellers.py --date 2026-12-12

Only the standard library is used, so requirements.txt does not change.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import io
import json
import os
import sys
import urllib.request

DATA_DIR = os.environ.get("INAPP_DATA_DIR", "data")
WEEKLY_CSV = os.path.join(DATA_DIR, "sellers_weekly.csv")
SNAP_DIR = os.path.join(DATA_DIR, "sellers_snapshots")
INAPP_JSON = os.path.join(DATA_DIR, "inapp.json")

# Candidate URLs are tried in order; the first that returns a valid
# sellers.json wins and is logged in the CSV (column url_used).
# Per the IAB spec the file lives at the root of the ad system's domain.
NETWORKS = {
    "applovin": {"label": "AppLovin", "urls": [
        "https://www.applovin.com/sellers.json",
        "https://applovin.com/sellers.json",
    ]},
    "unity": {"label": "Unity (ironSource)", "urls": [
        "https://www.ironsrc.com/sellers.json",
        "https://ironsrc.com/sellers.json",
        "https://unity.com/sellers.json",
    ]},
    "mintegral": {"label": "Mintegral", "urls": [
        "https://www.mintegral.com/sellers.json",
        "https://mintegral.com/sellers.json",
    ]},
}

# If a network's seller count falls by more than this vs. the last accepted
# run, treat the file as suspect (partial/broken publish): log it, but do not
# replace the snapshot, so a bad file never shows up as mass churn.
MAX_DROP = 0.30

FIELDS = ["run_date", "network", "status", "url_used", "total_sellers",
          "publishers", "intermediaries", "both", "confidential",
          "unique_domains", "gross_adds", "churned", "net_adds", "churn_pct",
          "file_version", "note"]


# ── fetching ────────────────────────────────────────────────────────────────
def fetch_json(url: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; applovin-dashboard/1.0)",
        "Accept": "application/json,*/*",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8-sig"))


def fetch_network(cfg: dict, fetcher=fetch_json):
    errors = []
    for url in cfg["urls"]:
        try:
            doc = fetcher(url)
            if isinstance(doc, dict) and isinstance(doc.get("sellers"), list):
                return url, doc, None
            errors.append(f"{url}: no 'sellers' list")
        except Exception as e:  # network errors, HTTP 4xx/5xx, bad JSON
            errors.append(f"{url}: {type(e).__name__}: {e}"[:200])
    return None, None, " | ".join(errors)


# ── parsing ─────────────────────────────────────────────────────────────────
def summarise(doc: dict) -> tuple[dict, set[str]]:
    ids, domains = set(), set()
    counts = {"PUBLISHER": 0, "INTERMEDIARY": 0, "BOTH": 0}
    confidential = 0
    for s in doc["sellers"]:
        sid = str(s.get("seller_id", "")).strip()
        if not sid or sid in ids:
            continue
        ids.add(sid)
        t = str(s.get("seller_type", "")).strip().upper()
        if t in counts:
            counts[t] += 1
        if s.get("is_confidential") in (1, True, "1"):
            confidential += 1
        d = str(s.get("domain", "") or "").strip().lower()
        if d:
            domains.add(d.removeprefix("www."))
    return {
        "total_sellers": len(ids),
        "publishers": counts["PUBLISHER"],
        "intermediaries": counts["INTERMEDIARY"],
        "both": counts["BOTH"],
        "confidential": confidential,
        "unique_domains": len(domains),
        "file_version": doc.get("version", ""),
    }, ids


# ── persistence ─────────────────────────────────────────────────────────────
KEEP_SNAPSHOTS = 8  # per network; older accepted snapshots are pruned


def snap_path(net: str, run_date: str) -> str:
    return os.path.join(SNAP_DIR, net, f"{run_date}.json.gz")


def load_snapshot(net: str, before: str):
    """Latest accepted snapshot strictly before `before` (so same-day re-runs
    diff against the previous week, not against themselves)."""
    d = os.path.join(SNAP_DIR, net)
    if not os.path.isdir(d):
        return None
    dates = sorted(f[:10] for f in os.listdir(d) if f.endswith(".json.gz") and f[:10] < before)
    if not dates:
        return None
    with gzip.open(snap_path(net, dates[-1]), "rt", encoding="utf-8") as f:
        return dates[-1], set(json.load(f)["seller_ids"])


def save_snapshot(net: str, run_date: str, ids: set[str]) -> None:
    d = os.path.join(SNAP_DIR, net)
    os.makedirs(d, exist_ok=True)
    with gzip.open(snap_path(net, run_date), "wt", encoding="utf-8") as f:
        json.dump({"run_date": run_date, "seller_ids": sorted(ids)}, f)
    for old in sorted(os.listdir(d))[:-KEEP_SNAPSHOTS]:
        os.remove(os.path.join(d, old))


def read_weekly() -> list[dict]:
    if not os.path.exists(WEEKLY_CSV):
        return []
    with open(WEEKLY_CSV, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_weekly(rows: list[dict]) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    rows = sorted(rows, key=lambda r: (r["run_date"], r["network"]))
    with open(WEEKLY_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})


# ── one weekly run ──────────────────────────────────────────────────────────
def run(run_date: str, fetcher=fetch_json, networks=NETWORKS) -> list[dict]:
    history = [r for r in read_weekly() if r["run_date"] != run_date]  # idempotent re-runs
    new_rows = []
    for net, cfg in networks.items():
        row = {"run_date": run_date, "network": net}
        url, doc, err = fetch_network(cfg, fetcher)
        if doc is None:
            row.update(status="fetch_failed", note=err)
            new_rows.append(row)
            print(f"[sellers] {net}: FETCH FAILED — {err}", file=sys.stderr)
            continue

        stats, ids = summarise(doc)
        row.update(stats, url_used=url)
        prev = load_snapshot(net, before=run_date)
        if prev is None:
            row.update(status="baseline", note="first run — adds/churn start next week")
            save_snapshot(net, run_date, ids)
        else:
            prev_date, prev_ids = prev
            if prev_ids and len(ids) < (1 - MAX_DROP) * len(prev_ids):
                row.update(status="suspect",
                           note=f"count fell {len(prev_ids)}→{len(ids)} vs {prev_date}; snapshot kept")
            else:
                adds, churn = len(ids - prev_ids), len(prev_ids - ids)
                row.update(status="ok", gross_adds=adds, churned=churn, net_adds=adds - churn,
                           churn_pct=round(100 * churn / len(prev_ids), 3) if prev_ids else "",
                           note=f"vs {prev_date}")
                save_snapshot(net, run_date, ids)
        new_rows.append(row)
        print(f"[sellers] {net}: {row['status']} · {stats['total_sellers']:,} sellers "
              f"({stats['publishers']:,} publishers) · adds {row.get('gross_adds', '–')} "
              f"churn {row.get('churned', '–')}")

    write_weekly(history + new_rows)
    write_dashboard_json(networks)
    return new_rows


# ── dashboard payload ───────────────────────────────────────────────────────
def write_dashboard_json(networks=NETWORKS) -> dict:
    rows = read_weekly()
    payload = {
        "networks": {k: v["label"] for k, v in networks.items()},
        "weekly": rows,  # template converts numeric strings, as in Section ①
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    blob = {}
    if os.path.exists(INAPP_JSON):
        with open(INAPP_JSON, encoding="utf-8") as f:
            blob = json.load(f)
    blob["sellers"] = payload          # leaves room for blob["appads"] (step 2)
    with open(INAPP_JSON, "w", encoding="utf-8") as f:
        json.dump(blob, f, indent=1)
    return blob


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=dt.datetime.now(dt.timezone.utc).date().isoformat())
    a = ap.parse_args()
    # Always exit 0 so a sellers.json outage never blocks the BuiltWith update;
    # failures are recorded in the CSV (status=fetch_failed) and shown on the dashboard.
    run(a.date)
