#!/usr/bin/env python3
"""Match Alex's YouTube videos to Group Buy Radar items and write media.json.

Runs in GitHub Actions. No API key needed: it reads the channel's public RSS
feed (latest ~15 uploads). Add a YT_API_KEY repository secret to also scan the
full upload history (recommended once, then the RSS feed keeps it current).

Files it uses:
  data.json          Radar items (read only)
  media.json         Output: { updated, channel, links: {item_id: [ {t,u,title,date,auto} ]} }
  media-ignore.json  Optional: { "videos": ["VIDEOID"], "pairs": ["item-id:VIDEOID"] }
                     to stop a wrong match. Manual links in data.json "media" always win.
"""
import json, os, re, sys, urllib.request, urllib.parse, datetime, xml.etree.ElementTree as ET

HANDLE = os.environ.get('YT_HANDLE', '@alexotos')
KEY = os.environ.get('YT_API_KEY', '').strip()
UA = {'User-Agent': 'Mozilla/5.0 (GroupBuyRadar media matcher)', 'Accept-Language': 'en'}

def get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode('utf-8', 'replace')

def channel_id():
    cid = os.environ.get('YT_CHANNEL_ID', '').strip()
    if cid: return cid
    html = get('https://www.youtube.com/' + HANDLE)
    m = re.search(r'"(?:channelId|externalId)":"(UC[\w-]{22})"', html) or re.search(r'channel/(UC[\w-]{22})', html)
    if not m: sys.exit('Could not find the channel id for ' + HANDLE + '. Set YT_CHANNEL_ID in the workflow.')
    return m.group(1)

def from_rss(cid):
    x = get('https://www.youtube.com/feeds/videos.xml?channel_id=' + cid)
    ns = {'a': 'http://www.w3.org/2005/Atom', 'yt': 'http://www.youtube.com/xml/schemas/2015', 'media': 'http://search.yahoo.com/mrss/'}
    out = []
    for e in ET.fromstring(x).findall('a:entry', ns):
        vid = e.findtext('yt:videoId', '', ns)
        out.append({'id': vid, 'title': e.findtext('a:title', '', ns),
                    'desc': (e.find('media:group', ns).findtext('media:description', '', ns) if e.find('media:group', ns) is not None else ''),
                    'date': e.findtext('a:published', '', ns)[:10], 'url': 'https://www.youtube.com/watch?v=' + vid})
    return out

def from_api(cid):
    up = 'UU' + cid[2:]
    out, tok = [], ''
    for _ in range(40):
        q = {'part': 'snippet', 'playlistId': up, 'maxResults': 50, 'key': KEY}
        if tok: q['pageToken'] = tok
        d = json.loads(get('https://www.googleapis.com/youtube/v3/playlistItems?' + urllib.parse.urlencode(q)))
        for it in d.get('items', []):
            sn = it['snippet']; vid = sn['resourceId']['videoId']
            out.append({'id': vid, 'title': sn['title'], 'desc': sn.get('description', ''), 'date': sn['publishedAt'][:10],
                        'url': 'https://www.youtube.com/watch?v=' + vid})
        tok = d.get('nextPageToken')
        if not tok: break
    return out

# ---- matching -------------------------------------------------------------
GENERIC = {'gmk','cyl','keycaps','keycap','keyboard','keyboards','kit','kits','edition','ed','gb','group','buy','the','and','of','ver','version',
           'set','base','pbtfans','pbt','sa','mt3','dcs','kat','r1','r2','r3','r4','v1','v2','v3','extras','deskmat','deskpad','tkl','65','60','75','80'}
def norm(s): return re.sub(r'[^a-z0-9]+', ' ', s.lower().replace('&', ' and ')).strip()
def toks(s): return norm(s).split()
def key_tokens(name):
    t = [w for w in toks(name) if w not in GENERIC and len(w) >= 2]
    return t or [w for w in toks(name) if len(w) >= 2]

def kind(title):
    t = title.lower()
    # a red dot or "live" in the title marks a live stream
    if '\U0001f534' in title or re.search(r'\blive\b|\bstream', t): return 'stream'
    if 'sound test' in t or 'typing test' in t or 'sound' in t and 'test' in t: return 'sound'
    if 'hyperlapse' in t or re.search(r'\bvod\b', t): return 'vod'
    if re.search(r'\breview(ed|ing)?\b', t) or ' vs ' in t or 'thoughts' in t \
            or 'is it good' in t or 'worth it' in t or 'impressions' in t: return 'review'
    if re.search(r'\bbuild(ing)?\b|\bassembl', t): return 'build'
    return 'video'

ACCESSORY = {'deskmat', 'deskmats', 'deskpad', 'deskpads', 'artisan', 'artisans', 'novelties', 'wrist', 'rest', 'cable', 'case'}
def accessory_ok(item, title):
    # "Onibi Deskmat" must not match a video about the Onibi keyboard
    need = [w for w in toks(item['name']) if w in ACCESSORY]
    t = ' ' + norm(title) + ' '
    return all((' ' + w.rstrip('s') + ' ') in t or (' ' + w + ' ') in t or (' ' + w + 's ') in t for w in need)

def matches(item, v):
    title = ' ' + norm(v['title']) + ' '
    if not accessory_ok(item, v['title']): return False
    kt = key_tokens(item['name'])
    # every distinctive word of the product name must appear as a whole word in the title
    if kt and all((' ' + w + ' ') in title for w in kt):
        # a lone short/numeric token is too weak on its own
        if not (len(kt) == 1 and (len(kt[0]) < 4 or kt[0].isdigit())): return True
    # short names like "CAT 60": the whole name must appear as a phrase
    full = norm(item['name'])
    if len(full) >= 5 and (' ' + full + ' ') in title: return True
    # or the full product name appears in the first lines of the description (skips long affiliate link lists)
    head = norm('\n'.join(v.get('desc', '').splitlines()[:4]))
    return len(full) >= 8 and len(kt) >= 2 and (' ' + full + ' ') in (' ' + head + ' ')

def main():
    data = json.load(open('data.json'))
    old = json.load(open('media.json')) if os.path.exists('media.json') else {'links': {}}
    ign = json.load(open('media-ignore.json')) if os.path.exists('media-ignore.json') else {}
    ig_v, ig_p = set(ign.get('videos', [])), set(ign.get('pairs', []))
    cid = channel_id()
    vids = []
    try: vids += from_rss(cid)
    except Exception as e: print('RSS failed:', e)
    if KEY:
        try: vids += from_api(cid)
        except Exception as e: print('API failed:', e)
    seen = {}; [seen.setdefault(v['id'], v) for v in vids]
    vids = list(seen.values())
    print(len(vids), 'videos checked for', len(data['items']), 'items')
    links = {k: [l for l in v if l.get('auto')] for k, v in old.get('links', {}).items()}
    # per video keep only the most specific items (e.g. "Tiga 2 Grand Machina" beats "Tiga 2")
    best = {}
    for v in vids:
        hit = [it for it in data['items'] if matches(it, v)]
        ks = {it['id']: set(key_tokens(it['name'])) for it in hit}
        best[v['id']] = {i for i in ks if not any(ks[i] < ks[j] for j in ks if j != i)}
    added = 0
    for it in data['items']:
        manual = {m.get('u') for m in it.get('media', []) or []} | ({it['video']} if it.get('video') else set())
        cur = links.get(it['id'], [])
        # re-check earlier auto links: drop ones that no longer match, refresh their type
        cur = [dict(l, t=kind(l.get('title', ''))) for l in cur
               if accessory_ok(it, l.get('title', '')) and not (l['u'].split('v=')[-1] in best and it['id'] not in best[l['u'].split('v=')[-1]])]
        have = {l['u'] for l in cur}
        for v in vids:
            if v['id'] in ig_v or (it['id'] + ':' + v['id']) in ig_p: continue
            if v['url'] in manual or v['url'] in have: continue
            if it['id'] in best.get(v['id'], ()):
                cur.append({'t': kind(v['title']), 'u': v['url'], 'title': v['title'], 'date': v['date'], 'auto': True}); added += 1
                print('  +', it['name'], '<-', v['title'])
        cur = [l for l in cur if l['u'].split('v=')[-1] not in ig_v and (it['id'] + ':' + l['u'].split('v=')[-1]) not in ig_p]
        if cur: links[it['id']] = sorted(cur, key=lambda l: l.get('date', ''), reverse=True)
        else: links.pop(it['id'], None)
    ids = {i['id'] for i in data['items']}
    links = {k: v for k, v in links.items() if k in ids}
    out = {'updated': datetime.date.today().isoformat(), 'channel': cid, 'links': links}
    json.dump(out, open('media.json', 'w'), indent=1, ensure_ascii=False)
    print(added, 'new links;', sum(len(v) for v in links.values()), 'total')

if __name__ == '__main__': main()
