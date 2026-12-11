"""
inapp_appads.py — Section ③b (In-App Supply · top games), step 2.

Which ad networks do the top mobile games authorise to sell their ads?
Every developer that sells ad inventory publishes an IAB app-ads.txt file at
the root of its website, with one line per authorised network, e.g.
    applovin.com, 9eaf9ad6dc92..., DIRECT
This script:
  1. builds a fixed universe of top games (App Store top free + top grossing,
     Games genre, several countries) and finds each developer's website
     (refreshed every UNIVERSE_DAYS so the panel does not drift week to week);
  2. downloads app-ads.txt from every developer domain;
  3. records which networks each domain lists as DIRECT / RESELLER;
  4. compares with the previous run -> which games added or dropped AppLovin.

app-ads.txt is per developer, not per app, so the headline metric weights each
domain by how many of the top games it publishes ("% of top games").
Android is covered implicitly: the file lives on the developer's website,
which is the same for its iOS and Android games.

Outputs (all under data/):
  game_universe.csv                  top games + developer domain
  appads_weekly.csv                  one row per (run_date, network)
  appads_changes.csv                 every add / drop detected
  appads_snapshots/<date>.csv.gz     per-domain result of the last 8 runs
  inapp.json                         adds the "appads" block for the dashboard

Run:  python inapp_appads.py [--date YYYY-MM-DD] [--refresh-universe]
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
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests

DATA_DIR = os.environ.get("INAPP_DATA_DIR", "data")
UNIVERSE_CSV = os.path.join(DATA_DIR, "game_universe.csv")
UNIVERSE_META = os.path.join(DATA_DIR, "game_universe_meta.json")
WEEKLY_CSV = os.path.join(DATA_DIR, "appads_weekly.csv")
CHANGES_CSV = os.path.join(DATA_DIR, "appads_changes.csv")
SNAP_DIR = os.path.join(DATA_DIR, "appads_snapshots")
INAPP_JSON = os.path.join(DATA_DIR, "inapp.json")

# ── universe settings ───────────────────────────────────────────────────────
# Apple's legacy RSS returns at most 100 games per chart (limit=200 is ignored),
# so breadth comes from more storefronts. Adding a country here triggers an
# automatic rebuild of the universe on the next run.
# Chosen to cover the top-10 in-app ad revenue markets for mobile games
# (Tenjin Q3 2026, iOS + Android), plus IT/ES. Russia left out on purpose.
COUNTRIES = ["us", "jp", "gb", "ca", "de", "au", "fr", "kr",
             "br", "mx", "tr", "sa", "it", "es"]
CHARTS = ["topgrossingapplications", "topfreeapplications"]
GENRE_GAMES = 6014
CHART_LIMIT = 100
UNIVERSE_DAYS = 28                 # rebuild the list of games every ~4 weeks
LOOKUP_BATCH = 100
LOOKUP_PAUSE_S = 3.5               # iTunes Search API allows ~20 calls/minute

# Hosts that are not a developer's own website (no app-ads.txt there).
NOT_DEV_SITES = ("apple.com", "google.com", "facebook.com", "instagram.com",
                 "twitter.com", "x.com", "youtube.com", "tiktok.com", "discord.gg",
                 "discord.com", "linktr.ee", "reddit.com", "linkedin.com")

# ── networks to look for in app-ads.txt ─────────────────────────────────────
NETWORKS = {
    "applovin":   {"label": "AppLovin",     "domains": ["applovin.com"]},
    "unity":      {"label": "Unity Ads",    "domains": ["unity.com", "unity3d.com"]},
    "ironsource": {"label": "ironSource",   "domains": ["ironsrc.com", "ironsource.com"]},
    "mintegral":  {"label": "Mintegral",    "domains": ["mintegral.com", "mobvista.com"]},
    "google":     {"label": "Google AdMob", "domains": ["google.com"]},
    "meta":       {"label": "Meta",         "domains": ["facebook.com"]},
}
# Combined groups reported as extra rows (OR of their members).
GROUPS = {"unity_all": {"label": "Unity (incl. ironSource)", "members": ["unity", "ironsource"]}}

MAX_ERROR_SHARE = 0.30             # more errors than this -> run flagged "suspect"
KEEP_SNAPSHOTS = 8
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126 Safari/537.36",
      "Accept": "text/plain,*/*;q=0.8"}

UNIVERSE_FIELDS = ["app_id", "name", "developer", "seller_url", "domain",
                   "countries", "charts", "best_rank", "universe_date"]
WEEKLY_FIELDS = ["run_date", "network", "status", "universe_date", "domains_total",
                 "domains_ok", "domains_no_file", "domains_error", "apps_total", "apps_ok",
                 "direct_domains", "direct_apps", "direct_pct_apps", "direct_pct_domains",
                 "any_apps", "any_pct_apps", "adds", "drops", "compared_domains", "note"]
CHANGE_FIELDS = ["run_date", "prev_run", "network", "change", "domain", "top_game", "games_in_top"]


# ── small IO helpers ────────────────────────────────────────────────────────
def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(path, fields, rows):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})


def http_get_json(url, params=None):
    r = requests.get(url, params=params, headers={**UA, "Accept": "application/json"}, timeout=30)
    r.raise_for_status()
    return r.json()


# ── 1. universe of top games ────────────────────────────────────────────────
def dev_domain(seller_url: str) -> str:
    if not seller_url:
        return ""
    u = seller_url if "://" in seller_url else "http://" + seller_url
    host = (urlparse(u).hostname or "").lower().strip(".")
    host = host.removeprefix("www.").removeprefix("m.")
    if not host or "." not in host:
        return ""
    if any(host == d or host.endswith("." + d) for d in NOT_DEV_SITES):
        return ""
    return host


def fetch_charts(get_json=http_get_json):
    """{app_id: {"name", "developer", "countries", "charts", "best_rank", "lookup_cc"}}"""
    apps = {}
    for cc in COUNTRIES:
        for chart in CHARTS:
            url = f"https://itunes.apple.com/{cc}/rss/{chart}/limit={CHART_LIMIT}/genre={GENRE_GAMES}/json"
            try:
                entries = (get_json(url).get("feed") or {}).get("entry") or []
            except Exception as e:
                print(f"[appads] chart {cc}/{chart} failed: {e}", file=sys.stderr)
                continue
            if isinstance(entries, dict):
                entries = [entries]
            for rank, e in enumerate(entries, 1):
                try:
                    aid = e["id"]["attributes"]["im:id"]
                except (KeyError, TypeError):
                    continue
                a = apps.setdefault(aid, {"name": (e.get("im:name") or {}).get("label", ""),
                                          "developer": (e.get("im:artist") or {}).get("label", ""),
                                          "countries": set(), "charts": set(),
                                          "best_rank": rank, "lookup_cc": cc})
                a["countries"].add(cc)
                a["charts"].add("grossing" if "grossing" in chart else "free")
                a["best_rank"] = min(a["best_rank"], rank)
            time.sleep(0.3)
    return apps


def lookup_seller_urls(apps, get_json=http_get_json, pause=LOOKUP_PAUSE_S):
    by_cc = {}
    for aid, a in apps.items():
        by_cc.setdefault(a["lookup_cc"], []).append(aid)
    out = {}
    for cc, ids in by_cc.items():
        for i in range(0, len(ids), LOOKUP_BATCH):
            batch = ids[i:i + LOOKUP_BATCH]
            try:
                res = get_json("https://itunes.apple.com/lookup",
                               {"id": ",".join(batch), "country": cc, "entity": "software"})
                for r in res.get("results", []):
                    if r.get("trackId"):
                        out[str(r["trackId"])] = r.get("sellerUrl") or ""
            except Exception as e:
                print(f"[appads] lookup {cc} batch {i} failed: {e}", file=sys.stderr)
            time.sleep(pause)
    return out


def build_universe(run_date, get_json=http_get_json, pause=LOOKUP_PAUSE_S):
    apps = fetch_charts(get_json)
    urls = lookup_seller_urls(apps, get_json, pause)
    rows = []
    for aid, a in apps.items():
        su = urls.get(aid, "")
        rows.append({"app_id": aid, "name": a["name"], "developer": a["developer"],
                     "seller_url": su, "domain": dev_domain(su),
                     "countries": "|".join(sorted(a["countries"])),
                     "charts": "|".join(sorted(a["charts"])),
                     "best_rank": a["best_rank"], "universe_date": run_date})
    rows.sort(key=lambda r: int(r["best_rank"]))
    return rows


def get_universe(run_date, refresh=False, get_json=http_get_json, pause=LOOKUP_PAUSE_S):
    cur = read_csv(UNIVERSE_CSV)
    if cur and not refresh:
        age = (dt.date.fromisoformat(run_date) - dt.date.fromisoformat(cur[0]["universe_date"])).days
        try:
            with open(UNIVERSE_META, encoding="utf-8") as f:
                built_with = set(json.load(f)["countries"])
        except (OSError, ValueError, KeyError):     # older files: infer from the rows
            built_with = {cc for r in cur for cc in r["countries"].split("|") if cc}
        new_countries = set(COUNTRIES) - built_with
        if new_countries:
            print(f"[appads] new countries in config ({', '.join(sorted(new_countries))}); rebuilding universe")
        elif 0 <= age < UNIVERSE_DAYS:
            return cur, False
    new = build_universe(run_date, get_json, pause)
    with_domain = sum(1 for r in new if r["domain"])
    if len(new) < 100 or with_domain < 50:          # Apple feed broken -> keep the old list
        print(f"[appads] universe rebuild looks broken ({len(new)} apps, {with_domain} with a "
              f"website); keeping previous list", file=sys.stderr)
        if cur:
            return cur, False
    write_csv(UNIVERSE_CSV, UNIVERSE_FIELDS, new)
    with open(UNIVERSE_META, "w", encoding="utf-8") as f:
        json.dump({"countries": COUNTRIES, "charts": CHARTS, "per_chart": CHART_LIMIT,
                   "built": run_date}, f)
    return new, True


# ── 2. app-ads.txt download + parse ─────────────────────────────────────────
def candidate_hosts(domain):
    """Per the IAB spec / AdMob crawler: the host itself, then one level up."""
    hosts = [domain]
    parts = domain.split(".")
    second_level_cc = len(parts[-1]) == 2 and parts[-2] in ("co", "com", "net", "org", "ac", "ne", "or")
    if len(parts) > 2 and not (len(parts) == 3 and second_level_cc):
        hosts.append(".".join(parts[1:]))
    return hosts


def http_get_text(url):
    r = requests.get(url, headers=UA, timeout=(6, 15), allow_redirects=True, stream=True)
    body = r.raw.read(2_000_000, decode_content=True)
    r.close()
    return r.status_code, body.decode(r.encoding or "utf-8", errors="replace"), r.headers.get("Content-Type", "")


def parse_appads(text):
    """{ad_system_domain: {"DIRECT", "RESELLER"}}; ignores comments and variables."""
    out = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip().lstrip("﻿")
        if not line or "=" in line.split(",")[0]:
            continue
        f = [x.strip() for x in line.split(",")]
        if len(f) < 3:
            continue
        rel = f[2].upper()
        if rel not in ("DIRECT", "RESELLER"):
            continue
        ad = f[0].lower().removeprefix("www.")
        out.setdefault(ad, set()).add(rel)
    return out


def fetch_domain(domain, http_get=http_get_text):
    """-> (status, records, url_used) with status in ok | no_file | error."""
    saw_error, last_err = False, ""
    for host in candidate_hosts(domain):
        for scheme in ("https", "http"):
            url = f"{scheme}://{host}/app-ads.txt"
            try:
                code, text, ctype = http_get(url)
            except Exception as e:
                saw_error, last_err = True, type(e).__name__
                continue
            if code == 200:
                if "html" in ctype.lower() or text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
                    continue                     # soft-404 page, not a file
                recs = parse_appads(text)
                if recs:
                    return "ok", recs, url
                continue
            if code in (404, 410):
                continue
            saw_error, last_err = True, f"HTTP {code}"
    return ("error" if saw_error else "no_file"), {}, last_err


def flags_for(records):
    """{network: "D" | "R" | "DR" | ""} for NETWORKS."""
    out = {}
    for net, cfg in NETWORKS.items():
        rels = set()
        for d in cfg["domains"]:
            rels |= records.get(d, set())
        out[net] = ("D" if "DIRECT" in rels else "") + ("R" if "RESELLER" in rels else "")
    return out


# ── 3. snapshots ────────────────────────────────────────────────────────────
SNAP_FIELDS = ["domain", "status"] + list(NETWORKS)


def save_snapshot(run_date, rows):
    os.makedirs(SNAP_DIR, exist_ok=True)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=SNAP_FIELDS)
    w.writeheader()
    w.writerows(rows)
    with gzip.open(os.path.join(SNAP_DIR, f"{run_date}.csv.gz"), "wt", encoding="utf-8") as f:
        f.write(buf.getvalue())
    for old in sorted(os.listdir(SNAP_DIR))[:-KEEP_SNAPSHOTS]:
        os.remove(os.path.join(SNAP_DIR, old))


def load_prev_snapshot(before):
    if not os.path.isdir(SNAP_DIR):
        return None, {}
    dates = sorted(f[:10] for f in os.listdir(SNAP_DIR) if f.endswith(".csv.gz") and f[:10] < before)
    if not dates:
        return None, {}
    with gzip.open(os.path.join(SNAP_DIR, f"{dates[-1]}.csv.gz"), "rt", encoding="utf-8") as f:
        return dates[-1], {r["domain"]: r for r in csv.DictReader(f)}


# ── 4. one weekly run ───────────────────────────────────────────────────────
def has(flag_row, net):
    if net in GROUPS:
        return any("D" in flag_row.get(m, "") for m in GROUPS[net]["members"])
    return "D" in flag_row.get(net, "")


def has_any(flag_row, net):
    members = GROUPS[net]["members"] if net in GROUPS else [net]
    return any(flag_row.get(m, "") for m in members)


def run(run_date, refresh_universe=False, http_get=http_get_text, get_json=http_get_json,
        workers=24, pause=LOOKUP_PAUSE_S):
    universe, rebuilt = get_universe(run_date, refresh_universe, get_json, pause)
    if not universe:
        print("[appads] no universe of games available; nothing to do", file=sys.stderr)
        return []
    udate = universe[0]["universe_date"]
    apps_per_domain, top_game = {}, {}
    for g in universe:                               # universe is sorted by best rank
        d = g["domain"]
        if d:
            apps_per_domain[d] = apps_per_domain.get(d, 0) + 1
            top_game.setdefault(d, g["name"])
    domains = sorted(apps_per_domain)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = dict(zip(domains, ex.map(lambda d: fetch_domain(d, http_get), domains)))

    snap = []
    for d in domains:
        status, recs, _ = results[d]
        snap.append({"domain": d, "status": status, **flags_for(recs)})
    by_dom = {r["domain"]: r for r in snap}
    n_ok = sum(r["status"] == "ok" for r in snap)
    n_err = sum(r["status"] == "error" for r in snap)
    n_nf = len(snap) - n_ok - n_err
    apps_total = sum(apps_per_domain.values())
    apps_ok = sum(apps_per_domain[d] for d in domains if by_dom[d]["status"] == "ok")
    suspect = len(snap) and n_err / len(snap) > MAX_ERROR_SHARE
    status = "suspect" if suspect else "ok"

    prev_date, prev = load_prev_snapshot(run_date)
    common = [d for d in domains if by_dom[d]["status"] == "ok"
              and d in prev and prev[d]["status"] == "ok"]

    weekly = [r for r in read_csv(WEEKLY_CSV) if r["run_date"] != run_date]
    changes = [r for r in read_csv(CHANGES_CSV) if r["run_date"] != run_date]
    weekly.append({"run_date": run_date, "network": "_run", "status": status,
                   "universe_date": udate, "domains_total": len(snap), "domains_ok": n_ok,
                   "domains_no_file": n_nf, "domains_error": n_err, "apps_total": apps_total,
                   "apps_ok": apps_ok, "compared_domains": len(common) if prev_date else "",
                   "note": ("universe rebuilt; " if rebuilt else "") +
                           (f"vs {prev_date}" if prev_date else "first run — changes start next week")})

    for net in list(NETWORKS) + list(GROUPS):
        ok_doms = [d for d in domains if by_dom[d]["status"] == "ok"]
        dd = [d for d in ok_doms if has(by_dom[d], net)]
        da = sum(apps_per_domain[d] for d in dd)
        anya = sum(apps_per_domain[d] for d in ok_doms if has_any(by_dom[d], net))
        row = {"run_date": run_date, "network": net, "status": status, "universe_date": udate,
               "domains_ok": n_ok, "apps_ok": apps_ok, "direct_domains": len(dd), "direct_apps": da,
               "direct_pct_apps": round(100 * da / apps_ok, 2) if apps_ok else "",
               "direct_pct_domains": round(100 * len(dd) / n_ok, 2) if n_ok else "",
               "any_apps": anya, "any_pct_apps": round(100 * anya / apps_ok, 2) if apps_ok else ""}
        if prev_date and not suspect:
            adds = [d for d in common if has(by_dom[d], net) and not has(prev[d], net)]
            drops = [d for d in common if has(prev[d], net) and not has(by_dom[d], net)]
            row.update(adds=len(adds), drops=len(drops))
            for kind, lst in (("added", adds), ("dropped", drops)):
                for d in lst:
                    changes.append({"run_date": run_date, "prev_run": prev_date, "network": net,
                                    "change": kind, "domain": d, "top_game": top_game[d],
                                    "games_in_top": apps_per_domain[d]})
        weekly.append(row)

    weekly.sort(key=lambda r: (r["run_date"], r["network"]))
    write_csv(WEEKLY_CSV, WEEKLY_FIELDS, weekly)
    write_csv(CHANGES_CSV, CHANGE_FIELDS, changes)
    if not suspect:
        save_snapshot(run_date, snap)                # a bad crawl never becomes the baseline

    al = next(r for r in weekly if r["run_date"] == run_date and r["network"] == "applovin")
    print(f"[appads] {run_date}: {len(universe)} games, {len(snap)} developer domains "
          f"(ok {n_ok}, no file {n_nf}, error {n_err}) · AppLovin DIRECT in "
          f"{al['direct_pct_apps']}% of top games · status {status}")
    write_dashboard_json()
    return weekly


# ── dashboard payload ───────────────────────────────────────────────────────
def write_dashboard_json():
    blob = {}
    if os.path.exists(INAPP_JSON):
        with open(INAPP_JSON, encoding="utf-8") as f:
            blob = json.load(f)
    universe = read_csv(UNIVERSE_CSV)
    try:
        with open(UNIVERSE_META, encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        meta = {"countries": sorted({cc for r in universe for cc in r["countries"].split("|") if cc}),
                "per_chart": CHART_LIMIT}
    blob["appads"] = {
        "networks": {**{k: v["label"] for k, v in NETWORKS.items()},
                     **{k: v["label"] for k, v in GROUPS.items()}},
        "weekly": read_csv(WEEKLY_CSV),
        "changes": read_csv(CHANGES_CSV)[-300:],
        "universe": {"date": universe[0]["universe_date"] if universe else "",
                     "games": len(universe),
                     "games_with_site": sum(1 for g in universe if g["domain"]),
                     "countries": meta["countries"], "charts": ["top grossing", "top free"],
                     "per_chart": meta.get("per_chart", CHART_LIMIT)},
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(INAPP_JSON, "w", encoding="utf-8") as f:
        json.dump(blob, f, indent=1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=dt.datetime.now(dt.timezone.utc).date().isoformat())
    ap.add_argument("--refresh-universe", action="store_true")
    a = ap.parse_args()
    # Never fails the workflow: problems are recorded in the CSVs and shown on the dashboard.
    try:
        run(a.date, a.refresh_universe)
    except Exception as e:  # noqa: BLE001
        print(f"[appads] FAILED: {type(e).__name__}: {e}", file=sys.stderr)
