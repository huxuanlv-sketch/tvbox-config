#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fetch upcoming Premier League fixtures from official API, translate team names to Chinese,
try to match live match streams from public migu relay feed, and write epl_schedule.json.
Designed to run in GitHub Actions (or manually) so TV clients never need a local PC.
"""
import json
import os
import re
import time
import datetime
import urllib.request
import ssl

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_PATH = os.path.join(ROOT, "epl_schedule.json")

EPL_API = "https://footballapi.pulselive.com/football/fixtures?comps=1&pageSize=60&sort=asc&statuses=U&altIds=true"
MIGU_FEED = "https://iptv.acgomo.top/interface.m3u"

TEAM_CN = {
    # name / shortName -> 中文
    "arsenal": "阿森纳", "aston villa": "阿斯顿维拉", "bournemouth": "伯恩茅斯",
    "brentford": "布伦特福德", "brighton": "布莱顿", "brighton and hove albion": "布莱顿",
    "brighton & hove albion": "布莱顿", "burnley": "伯恩利", "chelsea": "切尔西",
    "coventry city": "考文垂", "coventry": "考文垂", "crystal palace": "水晶宫",
    "everton": "埃弗顿", "fulham": "富勒姆", "hull city": "赫尔城", "hull": "赫尔城",
    "leeds united": "利兹联", "leeds": "利兹联", "liverpool": "利物浦",
    "luton town": "卢顿", "luton": "卢顿", "manchester city": "曼城", "manchester united": "曼联",
    "man city": "曼城", "man united": "曼联", "man utd": "曼联",
    "newcastle united": "纽卡斯尔联", "newcastle": "纽卡斯尔联", "norwich city": "诺维奇",
    "nottingham forest": "诺丁汉森林", "forest": "诺丁汉森林", "sheffield united": "谢菲尔德联",
    "sheffield utd": "谢菲尔德联", "southampton": "南安普顿", "sunderland": "桑德兰",
    "tottenham hotspur": "热刺", "tottenham": "热刺", "spurs": "热刺",
    "watford": "沃特福德", "west ham united": "西汉姆联", "west ham": "西汉姆联",
    "wolverhampton wanderers": "狼队", "wolves": "狼队", "leicester city": "莱斯特城",
    "leicester": "莱斯特城", "ipswich town": "伊普斯维奇", "ipswich": "伊普斯维奇",
    "birmingham city": "伯明翰城",
}

# Extra keywords to find a match in the migu feed: map Chinese team name to common English/Chinese keywords in feed
TEAM_KEYWORDS = {
    "阿森纳": ["阿森纳", "Arsenal"], "切尔西": ["切尔西", "Chelsea"], "利物浦": ["利物浦", "Liverpool"],
    "曼城": ["曼城", "曼彻斯特城", "Man City"], "曼联": ["曼联", "曼彻斯特联", "Man United"],
    "热刺": ["热刺", "托特纳姆"], "纽卡斯尔联": ["纽卡", "纽卡斯尔"], "阿斯顿维拉": ["维拉", "阿斯顿维拉"],
    "西汉姆联": ["西汉姆", "铁锤帮"], "狼队": ["狼队"], "布莱顿": ["布莱顿"], "水晶宫": ["水晶宫"],
    "埃弗顿": ["埃弗顿"], "富勒姆": ["富勒姆"], "布伦特福德": ["布伦特福德", "布伦特"],
    "伯恩茅斯": ["伯恩茅斯"], "诺丁汉森林": ["诺丁汉", "森林"], "伯恩利": ["伯恩利"],
    "桑德兰": ["桑德兰"], "利兹联": ["利兹联", "利兹"], "考文垂": ["考文垂"], "赫尔城": ["赫尔城"],
}

WEEK_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def http_get(url, headers=None, timeout=15, insecure=True):
    ctx = ssl._create_unverified_context() if insecure else ssl.create_default_context()
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def team_cn(team_obj):
    t = team_obj.get("team", {}) or {}
    club = t.get("club", {}) or {}
    cands = [
        club.get("name", ""), t.get("name", ""), club.get("shortName", ""), t.get("shortName", "")
    ]
    for c in cands:
        if c and c.lower().strip() in TEAM_CN:
            return TEAM_CN[c.lower().strip()]
    return t.get("shortName") or club.get("shortName") or t.get("name") or "未知队"


def fetch_migu_streams():
    # Returns list of (label, url) for migu relayed match streams
    try:
        txt = http_get(MIGU_FEED, timeout=15)
    except Exception as e:
        print("Migu feed fetch failed:", e)
        return []
    lines = txt.replace("\r", "").split("\n")
    out = []
    for i, l in enumerate(lines):
        if l.startswith("#EXTINF") and ("migu" in l.lower() or "咪咕" in l) and i + 1 < len(lines):
            label = l.split(",")[-1].strip()
            url = lines[i + 1].strip()
            if url.startswith("http"):
                out.append((label, url))
    return out


def find_stream_for(home, away, streams):
    if not streams:
        return "", ""
    home_kws = TEAM_KEYWORDS.get(home, [home])
    away_kws = TEAM_KEYWORDS.get(away, [away])
    for label, url in streams:
        if any(k in label for k in home_kws) and any(k in label for k in away_kws):
            return url, label
    # Only match if single-team explicit mention with 英超 tag (rare)
    return "", ""


def main():
    raw = http_get(EPL_API, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Origin": "https://www.premierleague.com",
        "Accept": "application/json",
    }, timeout=15)
    data = json.loads(raw)
    fixtures = data.get("content", [])
    print("Official fixtures fetched:", len(fixtures))

    tz_cst = datetime.timezone(datetime.timedelta(hours=8))
    now_ts = time.time() * 1000
    now_dt = datetime.datetime.fromtimestamp(now_ts / 1000, tz=tz_cst)
    # Window: from 3 hours ago to 14 days ahead
    min_ts = now_ts - 3 * 3600 * 1000
    max_ts = now_ts + 14 * 24 * 3600 * 1000

    streams = fetch_migu_streams()
    print("Migu relay streams available:", len(streams))

    matches = []
    seen = set()
    for f in fixtures:
        kickoff = f.get("kickoff", {}) or {}
        millis = int(float(kickoff.get("millis", 0)))
        if millis < min_ts or millis > max_ts or millis <= 0:
            continue
        fid = str(int(float(f.get("id", 0))))
        if fid in seen:
            continue
        seen.add(fid)
        teams = f.get("teams", [])
        if len(teams) < 2:
            continue
        home = team_cn(teams[0])
        away = team_cn(teams[1])
        dt = datetime.datetime.fromtimestamp(millis / 1000, tz=tz_cst)
        gw_obj = f.get("gameweek", {}) or {}
        gw = int(float(gw_obj.get("gameweek", 0)))
        s_url, s_name = find_stream_for(home, away, streams)
        matches.append({
            "id": fid,
            "gw": gw,
            "ts": millis,
            "dateLabel": f"{dt.month}月{dt.day}日 {WEEK_CN[dt.weekday()]}",
            "timeLabel": dt.strftime("%H:%M"),
            "home": home,
            "away": away,
            "title": f"{home} vs {away}",
            "platform": "咪视界/咪咕",
            "streamUrl": s_url,
            "streamName": s_name,
        })

    out = {
        "updatedAt": now_dt.strftime("%Y-%m-%d %H:%M"),
        "note": "英超国内版权主要在咪视界(咪咕)；标绿「可直看」表示已匹配到赛事流可本机直接播放。",
        "matches": matches,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as fp:
        json.dump(out, fp, ensure_ascii=False, indent=2)
    print(f"Wrote {len(matches)} matches to {OUT_PATH}")
    for m in matches[:10]:
        print(" ", m["dateLabel"], m["timeLabel"], m["title"], "stream=" + ("YES" if m["streamUrl"] else "no"))


if __name__ == "__main__":
    main()
