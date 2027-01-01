# -*- coding: utf-8 -*-
"""
Maintain ISP live txt playlists (telecom / mobile / guangdian):
- 6 fixed channel groups (native ISP lines first; cross-network/external primaries tagged with （外部源）)
- Top-level groups 英超赛程 and 88直播 refreshed dynamically from 88kanqiu (long-lived txSecret streams only)
- Unstarted EPL fixtures point to self-hosted HLS schedule cards (never expire, never fake-play another channel)
"""
import argparse
import base64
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
from urllib.parse import unquote

import requests

BASE_HOST = 'https://www.88kanqiu.bar'
# gh-proxy.com caches @main/raw branch URLs for only 60s (vs 12-24h on jsDelivr @main),
# so both live txt and newly generated schedule cards propagate within ~1 minute.
CDN_BASE = 'https://gh-proxy.com/https://raw.githubusercontent.com/huxuanlv-sketch/tvbox-config/main'
PC_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
TZ8 = datetime.timezone(datetime.timedelta(hours=8))

# Native ISP URL fingerprint rules (verified via IP-API AS numbers / official domains)
def is_native_host(isp, host):
    h = host.lower()
    if isp == 'telecom':
        # China Telecom AS4134 IPTV sources verified
        return h.startswith(('120.40.39.246:', '222.223.41.27:', '183.129.255.66:'))
    if isp == 'mobile':
        # China Mobile AS9808 IPTV & official CDN
        if 'chinamobile.com' in h:
            return True
        return h.startswith(('120.238.94.82:', '120.196.235.42:', '112.27.5.218:'))
    if isp == 'guangdian':
        # Zhejiang Broadcasting (浙江广电新蓝网/华数) official CDN
        return h.endswith('cztv.com') or 'wasu' in h or h.endswith('cztv.com:80')
    return False

CURATED_SP = [
    ('CCTV16奥林匹克', [
        'http://183.129.255.66:8480/hls/17/index.m3u8',
        'http://hwltc.tv.cdn.zj.chinamobile.com/PLTV/88888888/224/3221232705/382070497.smil/index.m3u8?fmt=ts2hls',
    ]),
    ('风云足球', [
        'http://38.75.136.137:98/gslb/dsdqpub/fyzq.m3u8?auth=testpub',
    ]),
    ('广东体育', [
        'http://120.238.94.82:9901/tsfile/live/1012_1.m3u8',
    ]),
    ('高尔夫网球', [
        'http://38.75.136.137:98/gslb/dsdqpub/gefwq.m3u8?auth=testpub',
    ]),
    ('央视台球', [
        'http://38.75.136.137:98/gslb/dsdqpub/ystq.m3u8?auth=testpub',
    ]),
    ('精品体育', [
        'http://hwltc.tv.cdn.zj.chinamobile.com/PLTV/88888888/224/3221236300/index.m3u8',
    ]),
    ('睛彩竞技', [
        'http://hwltc.tv.cdn.zj.chinamobile.com/PLTV/88888888/224/3221232629/357220554.smil/index.m3u8?fmt=ts2hls',
    ]),
]

CURATED_ENT_EXTRA = [
    ('风云音乐', [
        'http://38.75.136.137:98/gslb/dsdqpub/fyyy.m3u8?auth=testpub',
    ]),
    ('广东珠江', [
        'http://120.238.94.82:9901/tsfile/live/1010_1.m3u8',
    ]),
]


def make_session():
    s = requests.Session()
    s.trust_env = False
    s.headers.update({'User-Agent': PC_UA})
    return s


def probe_m3u8(url, timeout=6):
    try:
        r = requests.get(url, headers={'User-Agent': 'ExoPlayerLib/2.19.1'}, timeout=timeout)
        return r.status_code == 200 and r.text.lstrip().startswith('#EXTM3U')
    except Exception:
        return False


def parse_groups(txt):
    groups = {}
    order = []
    cur = None
    for raw in txt.replace('\r\n', '\n').split('\n'):
        line = raw.strip()
        if not line:
            continue
        if line.endswith(',#genre#'):
            cur = line.split(',', 1)[0].strip()
            if cur not in groups:
                groups[cur] = []
                order.append(cur)
        elif ',' in line and cur is not None:
            groups[cur].append(line)
    return order, groups


def dump_groups(order, groups):
    lines = []
    for g in order:
        lines.append(f'{g},#genre#')
        lines.extend(groups[g])
    return '\n'.join(lines) + '\n'


def build_row_for_isp(name, urls, isp, alive_check=True, tag_external=True):
    # Deduplicate URLs keeping order
    us = list(dict.fromkeys([u.strip() for u in urls if u and u.strip().startswith('http')]))
    if alive_check and us:
        alive_flags = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(us))) as ex:
            for ok in ex.map(probe_m3u8, us):
                alive_flags.append(ok)
        alive_us = [u for u, ok in zip(us, alive_flags) if ok]
        if alive_us:
            us = alive_us
    if not us:
        return None
    native = [u for u in us if is_native_host(isp, u.split('/')[2])]
    ext = [u for u in us if not is_native_host(isp, u.split('/')[2])]
    ordered = native + ext
    label = name if (native or not tag_external) else f'{name}（外部源）'
    # Up to 4 lines in URL chain to keep line options tidy
    return label + ',' + '#'.join(ordered[:4])


def build_static_groups(isp, baseline_txt):
    order0, g0 = parse_groups(baseline_txt)
    out = {}
    # 中央台 / 省台卫视台 / 地方台 (clean channel names; native URLs promoted first in chain)
    name_map = {'中央台': '中央台', '卫视精选': '省台卫视台', '地方官方台': '地方台'}
    for old_g, new_g in name_map.items():
        rows_native, rows_ext = [], []
        for line in g0.get(old_g, []):
            name, urls = line.split(',', 1)
            name = name.strip()
            if new_g == '地方台' and name == '浙江影视娱乐':
                continue
            us = urls.split('#')
            row = build_row_for_isp(name, us, isp, alive_check=False, tag_external=False)
            if row:
                # sort by whether native ISP urls present
                urls_part = row.split(',', 1)[1]
                has_native = any(is_native_host(isp, u.split('/')[2]) for u in urls_part.split('#'))
                if has_native:
                    rows_native.append(row)
                else:
                    rows_ext.append(row)
        out[new_g] = rows_native + rows_ext

    # 海外台: 港台精选 (凤凰/TVB) + 国外频道 (clean names, external by nature)
    hk_ov_rows = []
    for old_g in ['港台精选', '国外频道']:
        for line in g0.get(old_g, []):
            name, urls = line.split(',', 1)
            row = build_row_for_isp(name.strip(), urls.split('#'), isp, alive_check=False, tag_external=False)
            if row:
                hk_ov_rows.append(row)
    out['海外台'] = hk_ov_rows

    # 体育休闲台 (curated verified channels)
    sp_rows = []
    for name, us in CURATED_SP:
        row = build_row_for_isp(name, us, isp, alive_check=True)
        if row:
            sp_rows.append(row)
    # Put native ISP sports rows first, external-tagged after
    out['体育休闲台'] = ([r for r in sp_rows if '（外部源）' not in r.split(',', 1)[0]] +
                         [r for r in sp_rows if '（外部源）' in r.split(',', 1)[0]])

    # 影视娱乐台: 浙江影视娱乐 (moved from 地方台) + 风云音乐 + 广东珠江
    ent_rows = []
    for line in g0.get('地方官方台', []):
        n, u = line.split(',', 1)
        if n.strip() == '浙江影视娱乐':
            row = build_row_for_isp('浙江影视娱乐', u.split('#'), isp, alive_check=False)
            if row:
                ent_rows.append(row)
    for name, us in CURATED_ENT_EXTRA:
        row = build_row_for_isp(name, us, isp, alive_check=True)
        if row:
            ent_rows.append(row)
    out['影视娱乐台'] = ([r for r in ent_rows if '（外部源）' not in r.split(',', 1)[0]] +
                         [r for r in ent_rows if '（外部源）' in r.split(',', 1)[0]])

    order = ['中央台', '省台卫视台', '地方台', '海外台', '体育休闲台', '影视娱乐台']
    return order, out


# ---------------- 88kanqiu parsing & long-lived streams ----------------

def fetch_cat(s, cid, retries=2):
    url = f'{BASE_HOST}/match/{cid}/live'
    for attempt in range(retries + 1):
        try:
            r = s.get(url, headers={'Referer': BASE_HOST + '/'}, timeout=12)
            if r.status_code != 200:
                time.sleep(1)
                continue
            parts = re.split(r'(<li[^>]*>)', r.text)
            cur_date = ''
            out = []
            for i in range(1, len(parts), 2):
                tag, body = parts[i], parts[i + 1]
                if 'group-game-item' not in tag:
                    dm = re.search(r'([0-9]{4}-[0-9]{2}-[0-9]{2})', body[:150]) if 'date' in body[:80] else None
                    if dm:
                        cur_date = dm.group(1)
                    continue
                mh = re.search(r'/live/(\d+)/play', body)
                teams = re.findall(r'team-name"[^>]*title="([^"]+)"', body)
                lg_m = re.search(r'game-type"[^>]*>(.*?)</span>', body, re.S)
                lg = re.sub(r'<[^>]+>', '', lg_m.group(1)).strip() if lg_m else ''
                tm = re.search(r'category-game-time"[^>]*>\s*([^<]+)', body)
                t = tm.group(1).strip() if tm else ''
                if not mh or len(teams) < 2 or not cur_date:
                    continue
                ended = '已结束' in body
                is_live = ('直播中' in body) and not ended
                out.append({
                    'gid': mh.group(1),
                    'date': cur_date,
                    'time': t,
                    'lg': lg,
                    'title': teams[0].strip() + ' vs ' + teams[1].strip(),
                    'live': is_live,
                    'ended': ended,
                    'cid': str(cid),
                })
            return out
        except Exception:
            time.sleep(1)
    return []


def get_long_links(s, gid, min_life_h=30.0):
    # TVBox live playlist OkGo cache TTL is 1 day by default; picking >=48h (or >=30h) remaining
    # txTime life ensures streams survive a full 24h playlist refresh cycle plus cloud update lag.
    now = time.time()
    try:
        rj = s.get(
            f'{BASE_HOST}/live/{gid}/source?share_id=',
            headers={'Referer': f'{BASE_HOST}/live/{gid}/play', 'X-Requested-With': 'XMLHttpRequest'},
            timeout=12,
        ).json()
        data = rj.get('data') or ''
        if len(data) <= 8:
            return []
        try:
            pj = json.loads(base64.b64decode(data[6:-2]).decode('utf-8', 'replace'))
        except Exception:
            pj = json.loads(unquote(data))
        links = pj.get('links') or []
        cands = []
        seen = set()
        for lk in links:
            if lk.get('shareLock', 0) != 0:
                continue
            u = lk.get('url', '')
            if 'm3u8.html?url=' not in u:
                continue
            real = unquote(u.split('?url=', 1)[1].split('#', 1)[0])
            if not real.startswith('http') or real in seen:
                continue
            mt = re.search(r'txTime=([0-9A-Fa-f]+)', real)
            if not mt or 'txSecret' not in real:
                continue
            life_h = (int(mt.group(1), 16) - now) / 3600.0
            if life_h >= min_life_h:
                seen.add(real)
                cands.append((real, life_h))
        # Fallback floor (22h) only if fewer than 2 long-lived candidates exist
        if len(cands) < 2:
            for lk in links:
                if lk.get('shareLock', 0) != 0:
                    continue
                u = lk.get('url', '')
                if 'm3u8.html?url=' not in u:
                    continue
                real = unquote(u.split('?url=', 1)[1].split('#', 1)[0])
                if not real.startswith('http') or real in seen:
                    continue
                mt = re.search(r'txTime=([0-9A-Fa-f]+)', real)
                if not mt or 'txSecret' not in real:
                    continue
                life_h = (int(mt.group(1), 16) - now) / 3600.0
                if life_h >= 22.0:
                    seen.add(real)
                    cands.append((real, life_h))

        def lang_rank(u):
            return 0 if ('hd-zh' in u or '_zh' in u or 'gqzm' in u) else (1 if 'hd-en' in u else 2)

        # Bucket 0: >=48h life first; within same bucket prefer Chinese audio then longest life
        cands.sort(key=lambda t: (0 if t[1] >= 48.0 else 1, lang_rank(t[0]), -t[1]))
        to_probe = [t[0] for t in cands[:8]]
        # Probe in parallel and preserve priority order in results
        ordered_alive = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(probe_m3u8, to_probe))
            for u, ok in zip(to_probe, results):
                if ok:
                    ordered_alive.append(u)
        return ordered_alive[:3]
    except Exception:
        return []


# ---------------- EPL schedule HLS cards ----------------

def find_cjk_font():
    cands = [
        r'C:\Windows\Fonts\msyh.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
        '/usr/share/fonts/truetype/arphic/uming.ttc',
    ]
    for p in cands:
        if os.path.exists(p):
            return p
    try:
        r = subprocess.run(['fc-list', ':lang=zh', 'file'], capture_output=True, text=True, timeout=10)
        first = r.stdout.strip().splitlines()[0]
        return first.split(':')[0].strip()
    except Exception:
        return None


def find_ffmpeg():
    w = shutil.which('ffmpeg')
    if w:
        return w
    p = r'C:\Users\huxua\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.1-full_build\bin\ffmpeg.exe'
    return p if os.path.exists(p) else 'ffmpeg'


def ensure_card(gid, round_label, title, date_str, time_str, cards_dir):
    from PIL import Image, ImageDraw, ImageFont

    os.makedirs(cards_dir, exist_ok=True)
    manifest_path = os.path.join(cards_dir, 'cards_manifest.json')
    manifest = {}
    if os.path.exists(manifest_path):
        try:
            manifest = json.load(open(manifest_path, encoding='utf-8'))
        except Exception:
            manifest = {}

    home, away = [x.strip() for x in title.split(' vs ', 1)] if ' vs ' in title else (title, '')
    mtime = manifest.get(gid, {})
    sig_src = f'{home}|{away}|{date_str}|{time_str}|{round_label}'
    sig = hashlib.md5(sig_src.encode('utf-8')).hexdigest()

    ts_path = os.path.join(cards_dir, f'card_{gid}.ts')
    m3u8_path = os.path.join(cards_dir, f'card_{gid}.m3u8')
    if (mtime.get('sig') == sig and os.path.exists(ts_path) and os.path.exists(m3u8_path)
            and os.path.getsize(ts_path) > 1000):
        return f'{CDN_BASE}/epl_cards/card_{gid}.m3u8', False

    dt = datetime.datetime.strptime(date_str, '%Y-%m-%d')
    week_cn = '周' + '一二三四五六日'[dt.weekday()]

    W, H = 1280, 720
    img = Image.new('RGB', (W, H))
    px = img.load()
    for y in range(H):
        r = int(13 + 10 * y / H)
        g = int(26 + 18 * y / H)
        b = int(58 + 32 * y / H)
        for x in range(W):
            px[x, y] = (r, g, b)
    d = ImageDraw.Draw(img)
    font_path = find_cjk_font()

    def F(size):
        if font_path:
            try:
                return ImageFont.truetype(font_path, size)
            except Exception:
                pass
        return ImageFont.load_default()

    gold = (255, 200, 40)
    white = (248, 250, 255)
    soft = (185, 205, 240)

    # Accent top bar and side bars
    d.rectangle([0, 0, W, 10], fill=gold)
    d.rounded_rectangle([80, 56, 560, 116], radius=12, fill=(255, 196, 0))
    d.text((108, 66), '英超赛程 · 开球信息卡', font=F(32), fill=(20, 30, 60))
    if round_label:
        rw = d.textlength(round_label, font=F(32))
        d.text((W - 100 - rw, 68), round_label, font=F(32), fill=soft)

    # Teams centered row
    f_team = F(72) if max(len(home), len(away)) <= 5 else F(60)
    d.text((330, 245), home, font=f_team, fill=white, anchor='mm')
    d.text((640, 245), 'VS', font=F(56), fill=gold, anchor='mm')
    d.text((950, 245), away, font=f_team, fill=white, anchor='mm')
    d.line([(120, 345), (W - 120, 345)], fill=(70, 110, 180), width=2)

    kick_line = f'{int(dt.month)}月{int(dt.day)}日 {week_cn}  {time_str} 开球'
    d.text((640, 405), '北京时间  ' + kick_line, font=F(46), fill=gold, anchor='mm')

    # Bottom box
    d.rounded_rectangle([110, 505, W - 110, 650], radius=18, fill=(18, 42, 92), outline=(55, 100, 180), width=2)
    d.text((640, 550), '本场尚未开球 · 当前展示赛程信息卡', font=F(32), fill=white, anchor='mm')
    d.text((640, 610), '开球后自动刷新为直播流，也可到「88直播」分组看实时比赛', font=F(25), fill=soft, anchor='mm')

    png_path = os.path.join(cards_dir, f'_tmp_{gid}.png')
    img.save(png_path)
    ff = find_ffmpeg()
    cmd = [
        ff, '-y', '-hide_banner', '-loglevel', 'error',
        '-loop', '1', '-i', png_path, '-t', '12',
        '-vf', 'scale=1280:720,format=yuv420p',
        '-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'stillimage',
        '-r', '25', '-g', '50', '-keyint_min', '50', '-sc_threshold', '0',
        '-an', '-bsf:v', 'h264_mp4toannexb', '-f', 'mpegts', ts_path,
    ]
    subprocess.run(cmd, timeout=90, check=True)
    try:
        os.remove(png_path)
    except Exception:
        pass

    pl = ['#EXTM3U', '#EXT-X-VERSION:3', '#EXT-X-TARGETDURATION:12', '#EXT-X-MEDIA-SEQUENCE:0', '#EXT-X-PLAYLIST-TYPE:EVENT']
    for _ in range(60):
        pl.append('#EXTINF:12.0,')
        pl.append(f'card_{gid}.ts')
    open(m3u8_path, 'w', encoding='utf-8', newline='\n').write('\n'.join(pl) + '\n')
    manifest[gid] = {'sig': sig, 'title': title, 'date': date_str, 'time': time_str}
    json.dump(manifest, open(manifest_path, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
    return f'{CDN_BASE}/epl_cards/card_{gid}.m3u8', True


# ---------------- Sports blocks builder ----------------

def collect_all_matches(s):
    cats = ['8', '12', '9', '10', '1', '2']
    # Discover 德甲/法甲/中超 category IDs from homepage nav anchors if reachable
    try:
        r = s.get(BASE_HOST + '/', timeout=10)
        for m in re.finditer(r'<a[^>]*href=[\'"]/match/(\d+)[^\'"]*[\'"][^>]*>([^<]{1,8})</a>', r.text):
            cid, label = m.group(1), m.group(2).strip()
            if any(k in label for k in ['德甲', '法甲', '中超']) and cid not in cats:
                cats.append(cid)
    except Exception:
        pass

    all_matches = []
    seen_gid = set()
    # Parallel fetch categories
    def fc(c):
        s2 = make_session()
        return fetch_cat(s2, c)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        res = list(ex.map(fc, cats))
    for c, items in zip(cats, res):
        for m in items:
            if m['gid'] not in seen_gid:
                seen_gid.add(m['gid'])
                all_matches.append(m)
    return all_matches


def build_sports_blocks(s, cards_dir):
    matches = collect_all_matches(s)
    now_dt = datetime.datetime.now(TZ8).replace(tzinfo=None)

    def kick_dt(m):
        try:
            return datetime.datetime.strptime(m['date'] + ' ' + m['time'], '%Y-%m-%d %H:%M')
        except Exception:
            return now_dt + datetime.timedelta(days=30)

    # 1) 英超赛程: live EPL with long links first + next 14 upcoming fixtures (with schedule cards)
    epl_items = [m for m in matches if m['cid'] == '8' and not m['ended'] and kick_dt(m) >= now_dt - datetime.timedelta(hours=2)]
    epl_items.sort(key=kick_dt)
    live_epl = [m for m in epl_items if m['live']]
    up_epl = [m for m in epl_items if not m['live']][:14]

    epl_rows = []
    for m in live_epl:
        links = get_long_links(s, m['gid'])
        label = f"{m['title']}（{m['date'][5:]}）"
        if links:
            epl_rows.append(label + ',' + '#'.join(links))
        else:
            # Live but only short links -> card for its slot time
            u, _ = ensure_card(m['gid'], m['lg'], m['title'], m['date'], m['time'], cards_dir)
            epl_rows.append(label + ',' + u)

    for m in up_epl:
        u, _ = ensure_card(m['gid'], m['lg'], m['title'], m['date'], m['time'], cards_dir)
        label = f"{m['title']}（{m['date'][5:]} {m['time']}）"
        epl_rows.append(label + ',' + u)

    # 2) 88直播: currently live matches across top categories that have verified long-lived (>18h) links
    live_all = [m for m in matches if m['live'] and not m['ended'] and m['time']]
    # Sort football leagues before basketball for user preference
    foot_cats = {'8', '12', '9', '10'}
    live_all.sort(key=lambda m: (0 if m['cid'] in foot_cats else 1, kick_dt(m)))

    # Cap candidate live matches to check streams for (avoid excessive API calls)
    live_cands = live_all[:28]
    s_pool = make_session()

    def check_live(m):
        s2 = make_session()
        links = get_long_links(s2, m['gid'])
        return (m, links)

    checked = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        for res in ex.map(check_live, live_cands):
            checked.append(res)

    baba_rows = []
    used_names = set()
    for m, links in checked:
        if not links:
            continue
        label = f"{m['title']}（{m['date'][5:]}）"
        if label in used_names:
            lg_short = m['lg'][:4]
            label = f"{m['title']}（{m['date'][5:]}·{lg_short}）"
        if label in used_names:
            continue
        used_names.add(label)
        baba_rows.append(label + ',' + '#'.join(links[:3]))
        if len(baba_rows) >= 20:
            break

    # Also append upcoming-24h popular football fixtures as schedule cards so 88直播 doubles as a handy match guide
    used_gids = set()
    for m, links in checked:
        if m['title'] in [r.split(',')[0].split('（')[0] for r in baba_rows]:
            used_gids.add(m['gid'])
    upcoming_foot = [m for m in matches if not m['live'] and not m['ended']
                     and m['cid'] in foot_cats and m['gid'] not in used_gids
                     and now_dt - datetime.timedelta(hours=1) <= kick_dt(m) <= now_dt + datetime.timedelta(hours=24)]
    upcoming_foot.sort(key=kick_dt)
    add_cards = 5 if len(baba_rows) < 5 else 5
    added = 0
    for m in upcoming_foot:
        label = f"{m['title']}（{m['date'][5:]} {m['time']}）"
        if label in used_names:
            continue
        u, _ = ensure_card(m['gid'], m['lg'], m['title'], m['date'], m['time'], cards_dir)
        baba_rows.append(label + ',' + u)
        used_names.add(label)
        added += 1
        if added >= add_cards:
            break

    # Safety fallback: never leave a group with zero rows
    if not epl_rows and up_epl:
        m = up_epl[0]
        u, _ = ensure_card(m['gid'], m['lg'], m['title'], m['date'], m['time'], cards_dir)
        epl_rows.append(f"{m['title']}（{m['date'][5:]} {m['time']}）," + u)

    return epl_rows, baba_rows


def clean_card_dir(cards_dir, keep_gids):
    # Remove stale card files not referenced anymore to keep repo tidy (only files we manage)
    if not os.path.isdir(cards_dir):
        return
    for fname in os.listdir(cards_dir):
        if not fname.startswith('card_'):
            continue
        gid = fname[len('card_'):].split('.')[0]
        if gid not in keep_gids:
            try:
                os.remove(os.path.join(cards_dir, fname))
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--repo', default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument('--mode', choices=['full', 'sports-only'], default='sports-only')
    ap.add_argument('--baseline', default='')
    args = ap.parse_args()

    repo = args.repo
    cards_dir = os.path.join(repo, 'epl_cards')
    s = make_session()

    baseline_data = None
    if args.mode == 'full':
        if not args.baseline or not os.path.exists(args.baseline):
            raise SystemExit('--mode full requires --baseline pointing to isp_baseline_snapshot.json')
        baseline_data = json.load(open(args.baseline, encoding='utf-8'))

    epl_rows, baba_rows = build_sports_blocks(s, cards_dir)
    print(f'Sports blocks built: 英超赛程={len(epl_rows)} rows, 88直播={len(baba_rows)} rows')

    keep_gids = set()
    for r in epl_rows + baba_rows:
        m = re.search(r'/card_(\d+)\.m3u8', r)
        if m:
            keep_gids.add(m.group(1))
    clean_card_dir(cards_dir, keep_gids)

    for isp in ['telecom', 'mobile', 'guangdian']:
        path = os.path.join(repo, f'live_isp_{isp}.txt')
        if args.mode == 'full':
            order, groups = build_static_groups(isp, baseline_data[isp])
        else:
            txt = open(path, encoding='utf-8').read()
            order, groups = parse_groups(txt)
        groups['英超赛程'] = epl_rows
        groups['88直播'] = baba_rows
        # Keep sports blocks pinned at the bottom; preserve all static/custom groups before them
        custom_order = [g for g in order if g not in ('英超赛程', '88直播')]
        if not custom_order:
            custom_order = ['中央台', '省台卫视台', '地方台', '海外台', '体育休闲台', '影视娱乐台']
        final_order = custom_order + ['英超赛程', '88直播']
        out_txt = dump_groups(final_order, groups)
        open(path, 'w', encoding='utf-8', newline='\n').write(out_txt)
        print(f'Wrote {path}: {len(final_order)} groups, {sum(len(groups[g]) for g in final_order)} total rows')


if __name__ == '__main__':
    main()
