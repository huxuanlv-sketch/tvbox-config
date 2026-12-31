#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
影视仓「朋友自动维护版」云端自动换源与直播备线维护脚本
纯 Python 标准库 + 系统 curl 实现，无需 pip 安装任何依赖。
功能：
1) 检测影视仓 type=1 苹果CMS采集站（搜索 -> 详情取播放地址 -> m3u8可达），挂掉的自动降为手动源，
   并从健康候选池/现有手动源中补充健康源，保持约11个自动搜源。
2) 候选池不足时，从 harvest_feeds.json 指定的公开配置仓库自动采集新候选源并实测入库。
3) 检测 live_ysc_unified.txt 直播流，按频道合并/补足多条可用线路（单线路用 url1#url2 格式），
   频道名和分组保持原样，绝不删频道。
4) 内置多重熔断保护：如果一批源大面积同时失败（很可能是运行环境网络故障而非源真死），
   自动放弃本轮修改，宁可保守也不把好配置改坏。
"""
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
CFG_PATH = os.path.join(ROOT, "config_friend_v1.json")
LIVE_PATH = os.path.join(ROOT, "live_ysc_unified.txt")
POOL_VOD_PATH = os.path.join(ROOT, "candidate_vod_pool.json")
FEEDS_PATH = os.path.join(ROOT, "harvest_feeds.json")
STATUS_PATH = os.path.join(ROOT, "maintenance_status.json")

CURL = shutil.which("curl.exe") or shutil.which("curl") or "curl"

# 可维护的直播默认列表必须跟 main 分支走（jsdmirror 缓存约5分钟）
MUTABLE_LIVE_TXT = "https://cdn.jsdmirror.com/gh/huxuanlv-sketch/tvbox-config@main/live_ysc_unified.txt"
RAW_BASE = "https://raw.githubusercontent.com/huxuanlv-sketch/tvbox-config/main/"
MIRROR_BASE = "https://cdn.jsdmirror.com/gh/huxuanlv-sketch/tvbox-config@main/"

# 直播补线路目标数（中央台、卫视、体育、温州本地给3条，其他给2条）
CORE_LIVE_GROUPS = {"中央台", "卫视", "体育赛事", "浙江温州"}

BAD_LABEL_KEYS = ["福利", "成人", "伦理", "午夜", "色情", "无码", "無碼", "澳门", "澳門", "赌场", "賭場", "彩票", "AV", "18+"]

BACKUP_LIVE_FILES = [
    "live_zjyd_hd.m3u8",
    "live_zjyd_hd.txt",
    "live.m3u8",
    "live_ext_select_ysc.m3u8",
    "live_sports_public_plus.m3u8",
]


def log(msg):
    print(f"[maint {datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def mirror_of(url):
    m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)$", url)
    if m:
        branch = m.group(3)
        if branch == "HEAD":
            branch = "main"
        path = urllib.parse.unquote(m.group(4))
        path = "/".join(urllib.parse.quote(part) for part in path.split("/"))
        return f"https://cdn.jsdmirror.com/gh/{m.group(1)}/{m.group(2)}@{branch}/{path}"
    return url


def http_get(url, timeout=12, prefer_mirror=False, ua="Mozilla/5.0 (Linux; Android 12) AppleWebKit/537.36 Chrome/110.0 Mobile Safari/537.36"):
    urls = []
    if prefer_mirror:
        urls.append(mirror_of(url))
        urls.append(url)
    else:
        urls.append(url)
        if url.startswith("https://raw.githubusercontent.com/") or "jsdmirror" in url:
            urls.append(mirror_of(url))
    for u in urls:
        try:
            cmd = [CURL, "-s", "-k", "-L", "--max-time", str(timeout), "-A", ua, u]
            p = subprocess.run(cmd, capture_output=True, timeout=timeout + 5)
            if p.returncode == 0 and p.stdout:
                return p.stdout
        except Exception:
            pass
    return b""


def parse_json_loose(raw):
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    raw = raw.strip()
    s1 = raw.find("{")
    s2 = raw.rfind("}")
    if s1 < 0 or s2 <= s1:
        return None
    try:
        return json.loads(raw[s1:s2 + 1])
    except Exception:
        return None


def norm_api(api):
    if not isinstance(api, str):
        return None
    a = api.strip()
    if not a.startswith("http"):
        return None
    if "provide/vod" not in a and "apijson" not in a:
        return None
    a = a.split("wd=")[0].rstrip("&?")
    if "?ac=" in a and len(a.split("?")[1]) <= 12:
        a = a.split("?")[0]
    return a


def clean_label(raw_name, api):
    s = str(raw_name or "").strip()
    s = re.split(r"[┃|【\(\（]", s)[0].strip()
    # 去掉开头的emoji/符号，保留中文或简短英文
    s_clean = re.sub(r"^[^\u4e00-\u9fa5A-Za-z0-9]+", "", s)
    if any(k in s_clean for k in BAD_LABEL_KEYS):
        return None
    if re.search(r"[\u4e00-\u9fa5]", s_clean) and 2 <= len(s_clean) <= 10 and "http" not in s_clean.lower() and "qq" not in s_clean.lower():
        return s_clean
    dom = re.search(r"https?://([^/:]+)", api)
    tag = dom.group(1).split(".")[0][:8] if dom else "auto"
    return f"云播{tag}"


def maccms_health(api, timeout=10):
    """两步测试：搜索西游记 -> 详情页取m3u8 -> m3u8拉通。返回 (ok, reason)"""
    sep = "&" if "?" in api else "?"
    su = api + sep + "wd=" + urllib.parse.quote("西游记") + "&pg=1"
    d = parse_json_loose(http_get(su, timeout=timeout, ua="okhttp/3.15"))
    if not d:
        return False, "search json fail"
    lst = d.get("list")
    if not isinstance(lst, list) or not lst:
        return False, "empty list"
    # 相关性检查：前5个标题里至少有一个带“西游”（过滤纯噪音站）
    names = [str(x.get("vod_name", "")) for x in lst[:5] if isinstance(x, dict)]
    if names and not any("西游" in n for n in names):
        return False, "irrelevant search"
    vid = None
    for it in lst[:5]:
        if isinstance(it, dict) and it.get("vod_id") is not None:
            vid = it["vod_id"]
            break
    if vid is None:
        return False, "no vod_id"
    du = api + sep + "ac=detail&ids=" + str(vid)
    dd = parse_json_loose(http_get(du, timeout=timeout, ua="okhttp/3.15"))
    if not dd or not dd.get("list"):
        return False, "detail fail"
    m3u = None
    for item in dd["list"][:2]:
        pu = item.get("vod_play_url") or ""
        for grp in pu.split("$$$"):
            for ep in grp.split("#")[:2]:
                play = ep.split("$")[-1].strip()
                if play.startswith("http") and "m3u8" in play:
                    m3u = play
                    break
            if m3u:
                break
        if m3u:
            break
    if not m3u:
        return False, "no m3u8 url"
    body = http_get(m3u, timeout=timeout, ua="okhttp/3.15")
    if b"#EXTM3U" not in body[:4000]:
        return False, "m3u8 unreachable"
    return True, "ok"


def live_url_ok(u, timeout=10):
    body = http_get(u, timeout=timeout, ua="okhttp/3.15")
    if b"#EXTM3U" in body[:4000] or b"#EXTINF" in body[:4000]:
        return True
    # 有些直链是 TS 分片流，首字节同步头 0x47
    if len(body) >= 188 and body[0] == 0x47:
        return True
    return False


def canon(name):
    s = re.sub(r"[\s\-_·]+", "", name.upper().strip())
    if s.startswith("CCTV"):
        s = s.replace("综合", "").replace("高清", "").replace("频道", "")
        m = re.match(r"^CCTV0*(\d+)$", s)
        if m:
            return f"CCTV{int(m.group(1))}"
        return s
    amap = {
        "凤凰中文台": "凤凰中文", "凤凰卫视中文台": "凤凰中文",
        "凤凰资讯台": "凤凰资讯", "凤凰卫视资讯台": "凤凰资讯",
    }
    return amap.get(s, s)


def parse_live_txt(txt):
    groups = []
    cur = None
    for line in txt.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.endswith("#genre#") and "," in s:
            cur = {"name": s.split(",")[0].strip(), "channels": []}
            groups.append(cur)
        elif "," in s:
            if cur is None:
                cur = {"name": "默认", "channels": []}
                groups.append(cur)
            nm, u = s.split(",", 1)
            urls = [x.strip() for x in u.strip().split("#") if x.strip().startswith(("http", "rtmp", "rtp"))]
            cur["channels"].append({"name": nm.strip(), "urls": urls})
    return groups


def serialize_live_txt(groups):
    out = []
    for g in groups:
        out.append(f"{g['name']},#genre#")
        for ch in g["channels"]:
            if ch["urls"]:
                out.append(f"{ch['name']},{'#'.join(ch['urls'])}")
        out.append("")
    return "\n".join(out)


def parse_m3u_or_txt(txt):
    pairs = []
    lines = txt.splitlines()
    if lines and "#EXTM3U" in lines[0]:
        i = 0
        while i < len(lines):
            if lines[i].startswith("#EXTINF"):
                nm = lines[i].split(",")[-1].strip()
                j = i + 1
                while j < len(lines) and (not lines[j].strip() or lines[j].startswith("#")):
                    j += 1
                if j < len(lines):
                    pairs.append((nm, lines[j].strip()))
                i = j + 1
            else:
                i += 1
    else:
        for l in lines:
            s = l.strip()
            if "," in s and not s.endswith("#genre#"):
                nm, u = s.split(",", 1)
                for part in u.split("#"):
                    if part.strip().startswith("http"):
                        pairs.append((nm.strip(), part.strip()))
    return pairs


def load_local_or_remote(filename):
    p = os.path.join(ROOT, filename)
    if os.path.exists(p):
        return open(p, encoding="utf-8").read()
    raw = http_get(RAW_BASE + filename, prefer_mirror=True)
    return raw.decode("utf-8", errors="replace")


def save_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def harvest_new_candidates(existing_apis, pool):
    if not os.path.exists(FEEDS_PATH):
        return []
    feeds = json.load(open(FEEDS_PATH, encoding="utf-8"))[:12]
    found = {}
    with concurrent.futures.ThreadPoolExecutor(10) as ex:
        results = list(ex.map(lambda u: http_get(u, timeout=15, prefer_mirror=True), feeds))
    for raw in results:
        d = parse_json_loose(raw)
        if not d:
            continue
        for s in d.get("sites") or []:
            if not isinstance(s, dict):
                continue
            a = norm_api(s.get("api", ""))
            if not a or a in existing_apis:
                continue
            lbl = clean_label(s.get("name", ""), a)
            if lbl and a not in found:
                found[a] = lbl
    items = list(found.items())[:45]
    log(f"harvest: testing {len(items)} newly collected candidate APIs from feeds...")
    good = []
    with concurrent.futures.ThreadPoolExecutor(20) as ex:
        oks = list(ex.map(lambda kv: maccms_health(kv[0])[0], items))
    for (a, lbl), ok in zip(items, oks):
        if ok:
            good.append({"api": a, "label": lbl})
    return good


def maintain_vod(cfg, status):
    sites = cfg.get("sites", [])
    # 保证豆瓣精选永远是第一个源（首页海报墙依赖）
    douban_idx = next((i for i, s in enumerate(sites) if s.get("key") == "douban_vod_curated"), 0)
    douban = sites.pop(douban_idx)
    sites.insert(0, douban)

    t1_sites = [s for s in sites if s.get("type") == 1]
    with concurrent.futures.ThreadPoolExecutor(16) as ex:
        res = list(ex.map(lambda s: maccms_health(str(s.get("api")))[0], t1_sites))
    health_map = {str(s.get("api")): ok for s, ok in zip(t1_sites, res)}
    for s, ok in zip(t1_sites, res):
        log(f"vod current: {'OK' if ok else 'BAD'} {s.get('name')} ({s.get('api')})")

    # 加载候选池
    pool = []
    if os.path.exists(POOL_VOD_PATH):
        pool = json.load(open(POOL_VOD_PATH, encoding="utf-8"))

    # 测试池里还没进配置的候选源（最多45个）
    in_cfg_apis = {norm_api(s.get("api")) or str(s.get("api")) for s in sites}
    to_test_pool = [p for p in pool if p.get("api") not in in_cfg_apis][:45]
    pool_ok = {}
    if to_test_pool:
        with concurrent.futures.ThreadPoolExecutor(16) as ex:
            oks = list(ex.map(lambda p: maccms_health(p["api"])[0], to_test_pool))
        pool_ok = {p["api"]: ok for p, ok in zip(to_test_pool, oks)}
    log(f"pool candidates tested: {sum(pool_ok.values())}/{len(pool_ok)} healthy")

    # 熔断保护：现有自动搜源几乎全灭且池子也没测出健康源 -> 判定为运行环境网络故障，放弃修改
    auto_t1 = [s for s in t1_sites if s.get("searchable") == 1]
    auto_bad = sum(1 for s in auto_t1 if not health_map.get(str(s.get("api")), False))
    healthy_pool_now = [p for p in pool if p.get("api") not in in_cfg_apis and (pool_ok.get(p["api"], False) or p.get("preverified", False))]
    if auto_t1 and auto_bad / len(auto_t1) > 0.75 and sum(pool_ok.values()) < 3:
        log("CIRCUIT BREAKER (vod): >75% current sources failed and pool check also failed -> skip vod changes")
        return cfg, pool

    # 1) 挂掉的自动搜 type=1 降级为手动
    demoted = []
    for s in auto_t1:
        if not health_map.get(str(s.get("api")), False):
            s["searchable"] = 0
            demoted.append(s.get("name"))

    # 2) 计算目标：自动搜总数目标11（csp自动搜不变），type=1自动搜补到 desired_t1
    csp_auto_count = sum(1 for s in sites if s.get("type") == 3 and s.get("searchable") == 1)
    desired_t1 = max(7, min(9, 11 - csp_auto_count))
    cur_healthy_t1_auto = [s for s in t1_sites if s.get("searchable") == 1]
    need = max(0, desired_t1 - len(cur_healthy_t1_auto))

    promoted = []
    used_apis = set(str(s.get("api")) for s in sites)
    used_apis_norm = {norm_api(u) or u for u in used_apis}
    if need > 0:
        # 先提拔配置里已有但设为手动的健康 type=1
        for s in sites:
            if need <= 0:
                break
            if s.get("type") == 1 and s.get("searchable") == 0 and health_map.get(str(s.get("api")), False):
                s["searchable"] = 1
                promoted.append(s.get("name"))
                need -= 1
        # 再从候选池补
        pool_candidates_ok = []
        for p in pool:
            a = p["api"]
            na = norm_api(a) or a
            if na in used_apis_norm:
                continue
            ok = pool_ok.get(a, False)
            if ok:
                pool_candidates_ok.append(p)
        for p in pool_candidates_ok[:need]:
            api = p["api"]
            lbl = p.get("label") or clean_label("", api)
            new_site = {
                "key": "auto_" + hashlib.md5(api.encode()).hexdigest()[:10],
                "name": lbl,
                "type": 1,
                "api": api,
                "searchable": 1,
                "changeable": 1,
            }
            sites.append(new_site)
            used_apis.add(api)
            used_apis_norm.add(norm_api(api) or api)
            promoted.append(lbl)
            need -= 1

    # 3) 候选池补充（池内健康项少于18时自动从种子库抓新候选）
    # 重新整理候选池：保留本轮测活通过或未测但历史保留的，剔除本轮明确挂掉的
    tested_bad_apis = {p["api"] for p in to_test_pool if not pool_ok.get(p["api"], False)}
    new_pool = [p for p in pool if p["api"] not in tested_bad_apis][:50]
    existing_all = {str(s.get("api")) for s in sites} | {p["api"] for p in new_pool}
    if len(new_pool) < 30:
        log(f"pool size {len(new_pool)} below 30, running harvest from seed feeds...")
        extra = harvest_new_candidates(existing_all, new_pool)
        have = {p["api"] for p in new_pool}
        for e in extra:
            if e["api"] not in have and len(new_pool) < 50:
                new_pool.append(e)
                have.add(e["api"])

    # 清理 labels：对新增源确保 name 干净；原有源名称不动
    for s in sites:
        if str(s.get("key", "")).startswith("auto_"):
            if any(k in str(s.get("name", "")) for k in BAD_LABEL_KEYS):
                s["name"] = clean_label("", str(s.get("api")))

    cfg["sites"] = sites
    status["vod"] = {
        "demoted": demoted,
        "promoted": promoted,
        "active_t1_auto": sum(1 for s in sites if s.get("type") == 1 and s.get("searchable") == 1),
        "total_auto_search": sum(1 for s in sites if s.get("searchable") == 1),
        "pool_size": len(new_pool),
    }
    log(f"vod summary: demoted={demoted}, promoted={promoted}, auto_t1={status['vod']['active_t1_auto']}, total_auto={status['vod']['total_auto_search']}, pool={len(new_pool)}")
    return cfg, new_pool


def maintain_live():
    txt = load_local_or_remote("live_ysc_unified.txt")
    groups = parse_live_txt(txt)
    all_channels = [ch for g in groups for ch in g["channels"]]
    unique_urls = list(dict.fromkeys(u for ch in all_channels for u in ch["urls"]))
    log(f"live: {len(all_channels)} channels, {len(unique_urls)} unique current urls to check")

    with concurrent.futures.ThreadPoolExecutor(24) as ex:
        first = list(ex.map(live_url_ok, unique_urls))
    # 失败的再复查一次，防抖动误判
    retry_urls = [u for u, ok in zip(unique_urls, first) if not ok]
    retry_ok = {}
    if retry_urls:
        time.sleep(2)
        with concurrent.futures.ThreadPoolExecutor(16) as ex:
            retry_ok = dict(zip(retry_urls, ex.map(live_url_ok, retry_urls)))
    working = {u for u, ok in zip(unique_urls, first) if ok}
    for u, ok in retry_ok.items():
        if ok:
            working.add(u)

    fail_ratio = 1.0 - (len(working) / len(unique_urls) if unique_urls else 1.0)
    log(f"live current healthy: {len(working)}/{len(unique_urls)} (fail ratio {fail_ratio:.2f})")

    # 熔断：>35% 直播流集体失败，极可能是运行服务器海外网络问题 -> 不改直播文件
    if unique_urls and fail_ratio > 0.35:
        log("CIRCUIT BREAKER (live): >35% streams failed -> skip live rewrite to protect good config")
        return False, {"skipped": True, "healthy": len(working), "total": len(unique_urls)}

    # 建立仓库其它直播列表的备线索引
    backup_index = {}
    for bf in BACKUP_LIVE_FILES:
        btxt = load_local_or_remote(bf)
        for nm, u in parse_m3u_or_txt(btxt):
            if u.startswith("http"):
                k = canon(nm)
                backup_index.setdefault(k, [])
                if u not in backup_index[k]:
                    backup_index[k].append(u)

    # 先批量测出所有频道备线候选里可用的流，避免串行测试慢
    cand_to_test = set()
    for g in groups:
        target = 3 if g["name"] in CORE_LIVE_GROUPS else 2
        for ch in g["channels"]:
            cur_good = [u for u in ch["urls"] if u in working]
            if len(cur_good) < target:
                for u in backup_index.get(canon(ch["name"]), [])[:6]:
                    if u not in cur_good:
                        cand_to_test.add(u)
    cand_list = list(cand_to_test)
    log(f"live: testing {len(cand_list)} backup candidate urls")
    cand_working = set()
    if cand_list:
        with concurrent.futures.ThreadPoolExecutor(24) as ex:
            coks = list(ex.map(live_url_ok, cand_list))
        cand_working = {u for u, ok in zip(cand_list, coks) if ok}

    changed_channels = 0
    zero_after_fallback = 0
    for g in groups:
        target = 3 if g["name"] in CORE_LIVE_GROUPS else 2
        for ch in g["channels"]:
            orig = ch["urls"]
            good = list(dict.fromkeys(u for u in orig if u in working))
            if len(good) < target:
                for u in backup_index.get(canon(ch["name"]), []):
                    if len(good) >= target:
                        break
                    if u not in good and u in cand_working:
                        good.append(u)
            if not good:
                # 实在找不到活的备线，也保留原地址，绝不把频道删空
                good = orig
                zero_after_fallback += 1
            if good != orig:
                changed_channels += 1
            ch["urls"] = good

    new_txt = serialize_live_txt(groups)
    old_norm = open(LIVE_PATH, encoding="utf-8").read() if os.path.exists(LIVE_PATH) else ""
    changed_file = new_txt.strip() != old_norm.strip()
    if changed_file:
        with open(LIVE_PATH, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_txt)
    info = {
        "skipped": False,
        "total_channels": len(all_channels),
        "changed_channels": changed_channels,
        "channels_without_verified_line": zero_after_fallback,
        "file_updated": changed_file,
    }
    log(f"live summary: {info}")
    return changed_file, info


def main():
    t0 = time.time()
    cfg = json.load(open(CFG_PATH, encoding="utf-8"))
    # 直播默认源改指 main 分支可变地址（爬虫 jar 保持固定快照不动）
    if cfg.get("lives"):
        cfg["lives"][0]["url"] = MUTABLE_LIVE_TXT

    status = {"run_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    cfg, new_pool = maintain_vod(cfg, status)
    live_changed, live_info = maintain_live()

    save_json(CFG_PATH, cfg)
    save_json(POOL_VOD_PATH, new_pool)
    status["live"] = live_info
    status["elapsed_seconds"] = round(time.time() - t0, 1)
    save_json(STATUS_PATH, status)
    log(f"done in {status['elapsed_seconds']}s. Status saved.")


if __name__ == "__main__":
    main()
