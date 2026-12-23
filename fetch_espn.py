"""Pulls NBA game logs from ESPN and writes data.js for the site.
Run:  python3 fetch_espn.py
"""
import json, time, sys
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import requests

# ESPN season = year the season ENDS. Newest first. First = "current".
SEASONS = [2027, 2026, 2025]
SEASON_LABELS = ["2026-27", "2025-26", "2024-25"]
MIN_GAMES = 5      # skip players with fewer games this season
MIN_MPG = 10       # skip players averaging fewer minutes
WORKERS = 6

SITE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
WEB = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba"
HEAD = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}
ABBR = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}
fix = lambda a: ABBR.get(a, a)

S = requests.Session()
S.headers.update(HEAD)


def get(url, params=None, tries=4):
    for i in range(tries):
        try:
            r = S.get(url, params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                return None
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return None


def to_int(x):
    try:
        return int(float(str(x).split("-")[0]))
    except Exception:
        return 0


def to_pair(x):
    """'9-18' -> (9, 18); anything unreadable -> (0, 0)"""
    try:
        a, b = str(x).split("-")
        return int(float(a)), int(float(b))
    except Exception:
        return 0, 0


def parse_gamelog(data, season_idx):
    """-> list of [date, opp, home, min, pts, reb, ast, fg3, stl, blk, seasonIdx,
                   fgm, fga, tpa, ftm, fta, tov]   (the last six feed the possession simulator)"""
    if not data or "labels" not in data:
        return []
    L = data["labels"]
    ix = {l: i for i, l in enumerate(L)}
    need = ["MIN", "PTS", "REB", "AST", "STL", "BLK"]
    if any(k not in ix for k in need):
        return []
    i3 = ix.get("3PT", ix.get("3PM"))
    iFG, iFT, iTO = ix.get("FG"), ix.get("FT"), ix.get("TO")
    meta = data.get("events", {})
    seen, out = set(), []
    for st in data.get("seasonTypes", []):
        if "regular" not in st.get("displayName", "").lower():
            continue
        for cat in st.get("categories", []):
            for ev in cat.get("events", []):
                eid = str(ev.get("eventId"))
                if eid in seen or eid not in meta:
                    continue
                seen.add(eid)
                m, s = meta[eid], ev.get("stats", [])
                if len(s) < len(L):
                    continue
                opp = fix((m.get("opponent") or {}).get("abbreviation", "?"))
                home = 1 if m.get("homeAway") == "home" else 0
                out.append([
                    str(m.get("gameDate", ""))[:10], opp, home,
                    to_int(s[ix["MIN"]]), to_int(s[ix["PTS"]]), to_int(s[ix["REB"]]),
                    to_int(s[ix["AST"]]), to_int(s[i3]) if i3 is not None else 0,
                    to_int(s[ix["STL"]]), to_int(s[ix["BLK"]]), season_idx,
                    *(to_pair(s[iFG]) if iFG is not None else (0, 0)),
                    to_pair(s[i3])[1] if i3 is not None else 0,
                    *(to_pair(s[iFT]) if iFT is not None else (0, 0)),
                    to_int(s[iTO]) if iTO is not None else 0,
                ])
    return out


def fetch_log(pid, season_idx):
    d = get(f"{WEB}/athletes/{pid}/gamelog", {"season": SEASONS[season_idx]})
    return parse_gamelog(d, season_idx)


# 1. teams + rosters
print("Loading teams and rosters...")
teams = get(f"{SITE}/teams")
if not teams:
    sys.exit("Could not reach ESPN teams list.")
team_list = [t["team"] for t in teams["sports"][0]["leagues"][0]["teams"]]
logos = {}
for t in team_list:
    lg = (t.get("logos") or [{}])[0].get("href")
    if lg:
        logos[fix(t["abbreviation"])] = lg

roster = {}  # id -> (name, team)
def load_roster(t):
    d = get(f"{SITE}/teams/{t['id']}/roster")
    res = []
    if d:
        for a in d.get("athletes", []):
            for p in (a.get("items") or [a]):
                if p.get("id") and p.get("fullName"):
                    img = (p.get("headshot") or {}).get("href") or f"https://a.espncdn.com/i/headshots/nba/players/full/{p['id']}.png"
                    res.append((p["id"], p["fullName"], fix(t["abbreviation"]), img))
    return res

with ThreadPoolExecutor(WORKERS) as ex:
    for res in ex.map(load_roster, team_list):
        for pid, name, ab, img in res:
            roster[pid] = (name, ab, img)
print(f"  {len(roster)} players on rosters")
if not roster:
    sys.exit("Roster list came back empty.")

# 2. current season logs
print("Fetching current-season game logs (this takes a few minutes)...")
cur = {}
ids = list(roster)
def job(pid):
    return pid, fetch_log(pid, 0)
with ThreadPoolExecutor(WORKERS) as ex:
    for n, (pid, games) in enumerate(ex.map(job, ids), 1):
        cur[pid] = games
        if n % 50 == 0:
            print(f"  {n}/{len(ids)}")

keep = []
for pid, g in cur.items():
    if len(g) >= MIN_GAMES and sum(x[3] for x in g) / len(g) >= MIN_MPG:
        keep.append(pid)
print(f"  {len(keep)} rotation players kept")
if not keep:
    print("No games parsed. Sample response for debugging:")
    sample = get(f"{WEB}/athletes/{ids[0]}/gamelog", {"season": SEASONS[0]})
    print(json.dumps(sample, default=str)[:1500])
    sys.exit(1)

# 3. older seasons for head-to-head history
all_games = {pid: list(cur[pid]) for pid in keep}
for si in range(1, len(SEASONS)):
    print(f"Fetching {SEASON_LABELS[si]}...")
    def job2(pid, si=si):
        return pid, fetch_log(pid, si)
    with ThreadPoolExecutor(WORKERS) as ex:
        for pid, games in ex.map(job2, keep):
            all_games[pid].extend(games)

# 3b. injury report
BODY = ["knee", "ankle", "achilles", "calf", "hamstring", "quad", "groin", "hip", "back", "foot", "toe", "heel",
        "shin", "thigh", "shoulder", "elbow", "wrist", "hand", "finger", "thumb", "neck", "rib", "head",
        "concussion", "illness", "rest", "reconditioning", "personal", "suspension", "surgery"]


def short_body(det, note, status):
    """A one-word reason like 'Toe' or 'Knee' for the compact injury lists."""
    import re
    for key in ("type", "location"):
        v = str(det.get(key) or "").strip()
        if 0 < len(v) <= 18 and v.lower() not in ("injury", "other", "undisclosed"):
            return v[:1].upper() + v[1:]
    text = f"{note} {status}".lower()
    for w in BODY:
        if re.search(r"\b" + w, text):
            return w.capitalize()
    return ""


def parse_injuries(d):
    """-> ({athlete_id: info}, {name: info}) where info = {"s": status, "n": note}"""
    by_id, by_name = {}, {}
    for entry in (d or {}).get("injuries", []):
        items = entry.get("injuries") if isinstance(entry.get("injuries"), list) else [entry]
        for it in items:
            ath = it.get("athlete") or {}
            name = ath.get("displayName") or ath.get("fullName") or it.get("displayName")
            status = it.get("status") or (it.get("type") or {}).get("description") or ""
            det = it.get("details") or {}
            note = it.get("shortComment") or ", ".join(
                str(x) for x in [det.get("type"), det.get("location"), det.get("detail")] if x) or ""
            if not status or not (name or ath.get("id")):
                continue
            info = {"s": str(status)[:30], "n": str(note)[:400], "b": short_body(det, str(note), str(status))}
            if ath.get("id") is not None:
                by_id[str(ath["id"])] = info
            if name:
                by_name[name] = info
    return by_id, by_name


inj_id, inj_name = parse_injuries(get(f"{SITE}/injuries"))
print(f"Injury report: {len(inj_name) or len(inj_id)} players listed")

players = {}
for pid in keep:
    name, team, img = roster[pid]
    g = sorted(all_games[pid], key=lambda x: x[0], reverse=True)
    players[name] = {"team": team, "img": img, "games": g}
    inj = inj_id.get(str(pid)) or inj_name.get(name)
    if inj:
        players[name]["inj"] = inj

# 4. today's games (US Eastern date; skips finished games and other days)
from zoneinfo import ZoneInfo
ET = ZoneInfo("America/New_York")


def parse_scoreboard(sb, today_et):
    games = []
    for ev in (sb or {}).get("events", []):
        try:
            st = ev["status"]["type"]
            if st.get("completed") or st.get("state") == "post":
                continue
            when = datetime.fromisoformat(ev["date"].replace("Z", "+00:00")).astimezone(ET)
            if when.strftime("%Y%m%d") != today_et:
                continue
            c = ev["competitions"][0]["competitors"]
            away = [x for x in c if x["homeAway"] == "away"][0]["team"]["abbreviation"]
            home = [x for x in c if x["homeAway"] == "home"][0]["team"]["abbreviation"]
            games.append([fix(away), fix(home)])
        except Exception:
            pass
    return games


from datetime import timedelta
now_et = datetime.now(ET)
DAYS_AHEAD = 8   # today plus the next 7 days
schedule = {}
for k in range(DAYS_AHEAD):
    day = now_et + timedelta(days=k)
    key = day.strftime("%Y%m%d")
    schedule[day.strftime("%Y-%m-%d")] = parse_scoreboard(get(f"{SITE}/scoreboard", {"dates": key}), key)
today = schedule[now_et.strftime("%Y-%m-%d")]
print("Schedule: " + ", ".join(f"{d[5:]}: {len(g)}" for d, g in schedule.items()))

# 5. Kalshi player props: which players/stats/lines Kalshi lists for each game, and the Yes price in cents
import re

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
KSERIES = {"KXNBAPTS": "PTS", "KXNBAREB": "REB", "KXNBAAST": "AST", "KXNBA3PT": "3PM"}
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def kget(path, params=None, tries=5):
    for i in range(tries):
        try:
            r = requests.get(KALSHI + path, params=params, headers=HEAD, timeout=30)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                time.sleep(2 * (i + 1))
                continue
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return None


def event_date(ticker):
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", ticker or "")
    if not m or m.group(2) not in MONTHS:
        return None
    return f"20{m.group(1)}-{MONTHS[m.group(2)]:02d}-{m.group(3)}"


def yes_cents(m):
    """The price to buy Yes, in cents (asking price, else last trade)."""
    for key in ("yes_ask_dollars", "last_price_dollars", "yes_bid_dollars"):
        v = m.get(key)
        try:
            if v not in (None, "") and float(v) > 0:
                return int(round(float(v) * 100))
        except (TypeError, ValueError):
            pass
    for key in ("yes_ask", "last_price", "yes_bid"):
        v = m.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return int(round(v))
    return None


def add_markets(out, event_ticker, markets, stat):
    date = event_date(event_ticker)
    if not date:
        return 0
    n = 0
    for m in markets or []:
        if m.get("status") not in (None, "", "active", "open"):
            continue
        t = m.get("yes_sub_title") or m.get("title") or ""
        mm = re.match(r"^(.*?):\s*(\d+)\+", t)
        c = yes_cents(m)
        if not mm or c is None or not (1 <= c <= 99):
            continue
        out.setdefault(date, {}).setdefault(mm.group(1).strip(), {}).setdefault(stat, {})[mm.group(2)] = c
        n += 1
    return n


def fetch_kalshi(schedule):
    out, total = {}, 0
    for series, stat in KSERIES.items():
        cursor = None
        while True:
            params = {"series_ticker": series, "status": "open", "with_nested_markets": "true", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            d = kget("/events", params)
            if not d:
                break
            for ev in d.get("events", []):
                total += add_markets(out, ev.get("event_ticker"), ev.get("markets"), stat)
            cursor = d.get("cursor")
            if not cursor:
                break
            time.sleep(0.3)
        time.sleep(0.3)
    if total == 0:
        # fallback: ask for each game's event directly (SERIES-YYMONDD + away + home)
        for date, games in schedule.items():
            y, mo, dd = date.split("-")
            stamp = f"{y[2:]}{list(MONTHS)[int(mo) - 1]}{dd}"
            for away, home in games:
                for series, stat in KSERIES.items():
                    tk = f"{series}-{stamp}{away}{home}"
                    d = kget(f"/events/{tk}", {"with_nested_markets": "true"})
                    if d:
                        total += add_markets(out, tk, d.get("markets") or (d.get("event") or {}).get("markets"), stat)
                    time.sleep(0.2)
    return out, total


try:
    kalshi, k_total = fetch_kalshi(schedule)
except Exception as e:
    print("Kalshi lookup failed (site still works):", e)
    kalshi, k_total = {}, 0
k_players = len({p for day in kalshi.values() for p in day})
print(f"Kalshi: {k_total} markets, {k_players} players, dates: {', '.join(sorted(kalshi)) or 'none'}")

data = {
    "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    "seasons": SEASON_LABELS,
    "today": today,
    "todayDate": now_et.strftime("%Y-%m-%d"),
    "schedule": schedule,
    "logos": logos,
    "kalshi": kalshi,
    "players": players,
}
with open("data.js", "w") as f:
    f.write("window.NBA_DATA = " + json.dumps(data, separators=(",", ":")) + ";")
print(f"Done: {len(players)} players ({sum(1 for p in players.values() if p.get('inj'))} on the injury report), {len(today)} games today, schedule through {max(schedule)} -> data.js")
