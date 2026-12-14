"""TV guide fixer.

The provider's guide lists the same channel under several IDs and only some have
listings (e.g. "TNT SPORTS 1 RAW" -> TNTSport1.uk is empty while "TNT SPORTS 1 HD" ->
tntsports1.uk is full), and most playlist channels have no guide ID at all. This:

 1. downloads the provider's guide and live channel list,
 2. copies listings from a full ID onto every empty ID with the same channel name,
 3. for playlist channels with no guide ID, publishes an entry whose display-name is the
    exact channel name (TiviMate falls back to matching names) with the same listings,

and writes site/epg.xml.gz with ONLY those additions. TiviMate uses it as a second EPG
source next to the provider's own, so if this ever fails nothing else breaks.

Safety rules (the provider's labels are messy):
 - a name only counts for an ID if it is that ID's most common name (no ties),
 - catch-all IDs used for many different channels (e.g. "TS") are ignored,
 - listings never cross countries: an ID ending .uk only feeds UK channels.

Provider guide URL comes from the EPG_URL environment variable (a GitHub secret), or
--file guide.xml --live live.json to test with saved copies. Nothing about the provider
is written to the output: channel IDs, names and listings only.
"""
import gzip
import html
import json
import time
from datetime import datetime, timezone
import os
import re
import sys
import urllib.request
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
SUP = str.maketrans("ᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂʰᵉᵛᶜᵖʸ³⁸⁴⁰ᵏ", "ABDEGHIJKLMNOPRTUVWhevcpy3840K")
TAGS = r"\b(RAW|VIP|DOLBY|AUDIO|HEVC|UHD|FHD|HD|SD|4K|8K|3840P|2160P|1080P|720P|50FPS|60FPS|BACKUP|ALT|MULTI)\b"
PREFIX = re.compile(r"^\s*([A-Z]{2,4})\s*[:|;]\s*")
CATCH_ALL = 4  # an ID labelled with more distinct names than this is junk
COUNTRY = {"UK": "uk", "GB": "uk", "IE": "ie", "IRL": "ie", "US": "us", "CA": "ca", "AU": "au",
           "NZ": "nz", "DE": "de", "FR": "fr", "ES": "es", "IT": "it", "NL": "nl", "BE": "be",
           "PT": "pt", "PL": "pl", "SE": "se", "NO": "no", "DK": "dk", "FI": "fi", "GR": "gr",
           "AT": "at", "CH": "ch", "MX": "mx", "BR": "br", "AR": "ar", "TR": "tr", "IN": "in",
           "HR": "hr", "RS": "rs", "RO": "ro", "HU": "hu", "CZ": "cz", "SK": "sk", "BG": "bg"}


def norm(name):
    """'UK: TNT SPORTS 1 ᴿᴬᵂ', 'VIP: TNT SPORT 1 ᴴᴰ ◉' -> 'TNTSPORTS1'."""
    n = PREFIX.sub("", name.translate(SUP).upper(), count=1)
    n = PREFIX.sub("", n, count=1)  # 'UK: UK: SKY ONE'
    n = re.sub(TAGS, "", n.replace("◉", ""))
    n = re.sub(r"\s*&\s*$", "", n)  # '... 4K & 3840P' leaves a stray '&'
    n = re.sub(r"[^A-Z0-9+]", "", n.replace("&", "AND"))
    n = re.sub(r"SPORT(?!S)", "SPORTS", n)
    return ALIASES.get(n, n)


# Names the provider spells differently for the same channel
ALIASES = {"SKYSPORTSMAINEVENTS": "SKYSPORTSMAINEVENT", "SKYSPORTSPL": "SKYSPORTSPREMIERLEAGUE",
           "RACING": "RACINGTV", "RACINGUK": "RACINGTV",
           "SKYSPORTSDARTS": "SKYSPORTSF1",
           "SKYNEWSLIVE": "SKYNEWS",
           "PREMIERSPORTS1IRELAND": "PREMIERSPORTS1", "PREMIERSPORTS2IRELAND": "PREMIERSPORTS2",
           # regional versions: same programmes apart from local news
           "BBCONECAMBRIDGE": "BBCONEEAST", "BBCONECHANNELISLAND": "BBCONECI",
           "ITVLONDON": "ITV1", "ITVMERIDIAN": "ITV1", "ITVYORKSHIRE": "ITV1"}  # F1 is renamed Darts during the World Championship

# Channels the provider never lists, filled from a free UK guide (epgshare01, same data
# Virgin/Sky publish). Playlist name (normalised) -> that guide's channel ID.
EXTRA_URL = "https://epgshare01.online/epgshare01/epg_ripper_UK1.xml.gz"
# Irish feed: same Sky Cinema / UKTV / kids channels as the UK, used only after the UK one
EXTRA_IE_URL = "https://epgshare01.online/epgshare01/epg_ripper_IE1.xml.gz"
EXTRA = {"SKYSPORTS1": "Sky.Sports.Ultra.HD.1.uk",   # "UK: SKY SPORTS 1 UHD 3840P"
         "SKYSPORTS2": "Sky.Sports.Ultra.HD.2.uk",
         "TNTSPORTSULTIMATE": "TNT.Sports.Ultimate.HD.uk",
         "RACINGTV": "Racing.TV.HD.uk",              # "UK: RACING RAW" (was Racing UK)
         "LFCTV": "LFCTV.HD.uk"}


def loose(n):
    """Second-chance key for the free guide's short Virgin-style names:
    'U and Dave HD' -> DAVE, 'NickelodeonHD' -> NICK, 'Disc.History' -> DISCOVERYHISTORY."""
    n = re.sub(r"HD$", "", re.sub(r"^(UAND|THE)", "", n))
    for a, b in (("NICKELODEON", "NICK"), ("NICKJR", "NICKJUNIOR"), ("SKYHISTORY", "HISTORY"),
                 ("COMEDYCENT(?!RAL)", "COMEDYCENTRAL"), ("DISC(?!OVERY)", "DISCOVERY"),
                 ("DISNEYJR", "DISNEYJUNIOR"), ("SONYCHANNEL", "SONY")):
        n = re.sub("^" + a, b, n)
    return n


def loose_keys(n):
    """Keys to try in the free guides, best first. Sky Cinema channels appear there as
    'Sky Premiere', 'Sky Thriller', 'Sky SciFi'..."""
    k = loose(n)
    keys = [k]
    m = re.match(r"SKYCINEMA(.+)", k)
    if m:
        rest = {"PREMIER": "PREMIERE", "SCIFIHORROR": "SCIFI", "SELECTFEELGOOD": "SELECT"}.get(m.group(1), m.group(1))
        keys += ["SKYCINEMA" + rest, "SKY" + rest]
    return keys


def extra_listings():
    """The free guides (UK, then Irish): programme blocks keyed "x.<id>", and loose name ->
    that key (UK beats Irish; the fullest channel wins a shared name). Never fatal."""
    out, names = defaultdict(list), {}
    for url, country, local in ((EXTRA_URL, "uk", arg("--extra")), (EXTRA_IE_URL, "ie", arg("--extra-ie"))):
        try:
            if local:
                data = open(local, "rb").read()
            elif arg("--file"):
                continue
            else:
                req = urllib.request.Request(url, headers={"User-Agent": "tv-guide-fixer"})
                data = urllib.request.urlopen(req, timeout=300).read()
            text = (gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data).decode("utf-8", "replace")
        except Exception as e:
            print("free %s guide unavailable (%s), skipping it" % (country, type(e).__name__))
            continue
        for m in re.finditer(r'<programme\b[^>]*\bchannel="([^"]*)"[^>]*>.*?</programme>', text, re.S):
            out["x." + m.group(1)].append(m.group(0))
        mine = {}
        for m in re.finditer(r'<channel id="([^"]*)"[^>]*>(.*?)</channel>', text, re.S):
            key = "x." + m.group(1)
            if not out.get(key) or country_of_id(m.group(1)) != country:
                continue
            for dn in re.findall(r"<display-name[^>]*>([^<]*)", m.group(2)):
                k = loose(norm(html.unescape(dn)))
                if k and (k not in mine or len(out[key]) > len(out[mine[k]])):
                    mine[k] = key
        for k, v in mine.items():
            names.setdefault(k, v)
    return out, names


def prefix_of(name):
    m = PREFIX.match(name.translate(SUP).upper())
    return m.group(1) if m else ""


def prefix_countries(live):
    """Learn what each playlist prefix means from channels that do have guide IDs:
    e.g. 'VIP:' channels mostly use .uk IDs, so VIP -> uk. Needs a clear majority."""
    seen = defaultdict(Counter)
    for s in live:
        c = country_of_id(s.get("epg_channel_id") or "")
        if c:
            seen[prefix_of(s.get("name") or "")][c] += 1
    learned = {}  # prefix -> set of countries it's used for (ignoring stray one-offs)
    for p, counts in seen.items():
        total = sum(counts.values())
        cs = {c for c, n in counts.items() if n >= 5 and n >= 0.1 * total}
        if cs:
            learned[p] = cs
    return learned


def country_of_id(cid):
    """'tntsports1.uk' -> 'uk' ('' if the ID has no country ending)."""
    m = re.search(r"\.([a-z]{2})$", cid.lower())
    return m.group(1) if m else ""


def get(url, tries=4):
    """Download, retrying: the provider often throws a 502 for a minute."""
    req = urllib.request.Request(url, headers={"User-Agent": "TiviMate/5.3.3"})
    for attempt in range(tries):
        try:
            data = urllib.request.urlopen(req, timeout=600).read()
            return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data
        except Exception as e:  # message never includes the URL, so no password in logs
            if attempt == tries - 1:
                sys.exit("download failed after %d tries: %s" % (tries, type(e).__name__))
            print("download failed (%s), retrying in a minute" % type(e).__name__)
            time.sleep(60)


def arg(flag):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None


def load():
    """Provider guide XML, live channel list and group names (JSON from the Xtream API)."""
    if arg("--file"):
        xml, live = open(arg("--file"), "rb").read(), open(arg("--live"), "rb").read()
        cats = open(arg("--cats"), "rb").read() if arg("--cats") else b"[]"
    else:
        epg_url = os.environ["EPG_URL"]  # http://host/xmltv.php?username=..&password=..
        api = epg_url.replace("xmltv.php", "player_api.php")
        xml = get(epg_url)
        live = get(api + "&action=get_live_streams")
        cats = get(api + "&action=get_live_categories")
    xml, live, cats = (x.decode("utf-8", "replace") for x in (xml, live, cats))
    xml = xml[max(xml.find("<?xml"), 0):]  # tolerate saved raw HTTP responses
    js = lambda t: json.loads(t[max(t.find("["), 0):])
    return xml, js(live), {c["category_id"]: c["category_name"] for c in js(cats)}  # in TiviMate's order


WHATSON_GROUPS = re.compile(r"^UK\b")
# UK groups of one-off events, replays and on-demand loops: no guide exists for these
NO_GUIDE = re.compile(r"PPV|EVENT|24/7|REPLAY|SERIES|ORIGINAL|SKY STORE|SKY MIX|REALITY SHOW|MC VIDEO"
                      r"|PRIME ᴿᴬᵂ|CINE PRO|IPLAYER")  # groups listed in whatson.json.gz (for "put X on")


def when(t):
    """'20261213193000 +0000' -> unix time."""
    d = datetime.strptime(t[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    off = re.match(r"\s*([+-])(\d\d)(\d\d)", t[14:])
    secs = (int(off.group(2)) * 3600 + int(off.group(3)) * 60) * (1 if off.group(1) == "+" else -1) if off else 0
    return int(d.timestamp()) - secs


def whatson(live, cats, progs, listing_of):
    """Every channel in the UK groups, with its group, its number in that group (TiviMate
    numbers channels by position within the group) and what's on for the next two days.
    Lets "put the Napoli game on" find the channel; listings only, nothing private."""
    now, groups, out = time.time(), defaultdict(list), []
    for s in live:
        groups[s.get("category_id")].append(s)
    for cat, streams in groups.items():
        gname = cats.get(cat, str(cat))
        if not WHATSON_GROUPS.search(gname):
            continue
        for n, s in enumerate(streams, 1):
            src, items = listing_of(s), []
            for b in progs.get(src, []) if src else []:
                st, sp = re.search(r'start="([^"]+)"', b), re.search(r'stop="([^"]+)"', b)
                if not (st and sp):
                    continue
                a, z = when(st.group(1)), when(sp.group(1))
                if z < now - 3600 or a > now + 2 * 86400:
                    continue
                ti = re.search(r"<title[^>]*>(.*?)</title>", b, re.S)
                de = re.search(r"<desc[^>]*>(.*?)</desc>", b, re.S)
                items.append([a, z, html.unescape(ti.group(1)) if ti else "",
                              html.unescape(de.group(1))[:300] if de else ""])
            out.append({"g": gname, "n": n, "name": (s.get("name") or "").strip(), "p": items})
    order = list(cats.values()) or [cats.get(c, str(c)) for c in groups]
    return {"built": int(now), "groups": order, "channels": out}


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def main():
    text, live, cats = load()

    labels = defaultdict(Counter)  # id -> normalised name -> times used
    raw_names = {}                 # id -> one original display name (for the output)
    for m in re.finditer(r'<channel id="([^"]*)"[^>]*>(.*?)</channel>', text, re.S):
        for dn in re.findall(r"<display-name[^>]*>([^<]*)", m.group(2)):
            labels[m.group(1)][norm(dn)] += 1
            raw_names.setdefault(m.group(1), dn)
    progs = defaultdict(list)  # id -> programme blocks
    for m in re.finditer(r'<programme\b[^>]*\bchannel="([^"]*)"[^>]*>.*?</programme>', text, re.S):
        progs[m.group(1)].append(m.group(0))
    if not progs:
        sys.exit("provider guide has no listings - login wrong or provider down?")
    xprogs, xnames = extra_listings()
    progs.update(xprogs)  # keyed "x.<id>", so they can't clash with provider IDs

    def main_name(cid):
        top = labels[cid].most_common(2)
        if len(labels[cid]) > CATCH_ALL or (len(top) == 2 and top[0][1] == top[1][1]):
            return None
        return top[0][0]

    sources = defaultdict(list)  # normalised name -> ids with listings, fullest first
    for cid in labels:
        n = main_name(cid)
        if n and progs.get(cid):
            sources[n].append(cid)
    for ids in sources.values():
        ids.sort(key=lambda c: -len(progs[c]))
    # playlist names are evidence too: a channel whose own ID has listings, where that ID is
    # used by only one channel name, can feed other channels with the same name
    id_names = defaultdict(set)
    for s in live:
        if s.get("epg_channel_id"):
            id_names[s["epg_channel_id"]].add(norm(s.get("name") or ""))
    for cid, names in id_names.items():
        n = next(iter(names))
        if len(names) == 1 and n and progs.get(cid) and cid not in sources[n]:
            sources[n].append(cid)
    for n, xid in EXTRA.items():  # free guide last, so the provider's own UK listings win
        if progs.get("x." + xid):
            sources[n].append("x." + xid)

    def source_for(name_key, countries):
        """Fullest source from the allowed countries; if the name exists in more than one
        of them (e.g. a mixed 'VIP:' prefix), give up - a blank guide beats a wrong one."""
        cands = [c for c in sources.get(name_key, []) if country_of_id(c) in countries]
        if len({country_of_id(c) for c in cands}) == 1:
            return cands[0]
        if not cands and "uk" in countries:  # last resort: the free UK guide, by loose name
            return next((xnames[k] for k in loose_keys(name_key) if k in xnames), None)
        return None

    learned = prefix_countries(live)

    def countries_of_name(name):
        p = prefix_of(name)
        return {COUNTRY[p]} if p in COUNTRY else learned.get(p, set())

    out, fixed, named, still_empty = [], [], [], 0
    feed = {}  # guide ID or "fix.<stream_id>" -> ID whose listings it now shows

    def copy(cid, label, src):
        out.append('<channel id="%s"><display-name>%s</display-name></channel>' % (esc(cid), esc(label)))
        out.extend(re.sub(r'\bchannel="[^"]*"', 'channel="%s"' % esc(cid), b, count=1) for b in progs[src])
        feed[cid] = src

    # 1. guide IDs that exist but have no listings
    for cid in sorted(labels):
        n = main_name(cid)
        if progs.get(cid) or not n:
            continue
        src = source_for(n, {country_of_id(cid)} - {""})
        if src:
            copy(cid, raw_names[cid], src)
            fixed.append("%s <- %s" % (cid, src))
        else:
            still_empty += 1

    # 2. playlist channels with no guide ID: TiviMate falls back to matching the channel
    #    name, so publish an entry whose display-name is exactly that name
    seen = set()
    for s in live:
        name = (s.get("name") or "").strip()
        if s.get("epg_channel_id") or not name or name in seen or name.startswith("#"):
            continue
        seen.add(name)
        src = source_for(norm(name), countries_of_name(name))
        if src:
            copy("fix.%s" % s.get("stream_id"), name, src)
            named.append("%s <- %s" % (name, src))

    # 3. playlist channels whose guide ID has no listings and step 1 couldn't fix (the ID's
    #    guide labels are missing or mixed). If only one channel name in the playlist uses
    #    that ID, it's safe to fill the ID from that name.
    by_id = []
    for s in live:
        cid, name = s.get("epg_channel_id") or "", (s.get("name") or "").strip()
        if not cid or progs.get(cid) or cid in feed or len(id_names[cid]) != 1 or name.startswith("#"):
            continue
        src = source_for(norm(name), countries_of_name(name) or {country_of_id(cid)} - {""})
        if src:
            copy(cid, name, src)
            by_id.append("%s (%s) <- %s" % (cid, name, src))

    os.makedirs(os.path.join(HERE, "site"), exist_ok=True)

    def listing_of(s):
        cid = s.get("epg_channel_id") or ""
        if cid and progs.get(cid):
            return cid
        return feed.get(cid) or feed.get("fix.%s" % s.get("stream_id"))

    with gzip.open(os.path.join(HERE, "site", "whatson.json.gz"), "wt", encoding="utf-8") as f:
        json.dump(whatson(live, cats, progs, listing_of), f, ensure_ascii=False, separators=(",", ":"))
    doc = '<?xml version="1.0" encoding="utf-8"?>\n<tv generator-info-name="tv-guide-fixer">\n%s\n</tv>\n' % "\n".join(out)
    with gzip.open(os.path.join(HERE, "site", "epg.xml.gz"), "wb") as f:
        f.write(doc.encode("utf-8"))
    empty = []  # what's still blank in the UK sport groups, to see what to fix next
    for s in live:
        g = cats.get(s.get("category_id"), "")
        name = (s.get("name") or "").strip()
        if (g.startswith("UK|") and not NO_GUIDE.search(g) and not name.startswith("#")
                and not listing_of(s)):
            cid, n = s.get("epg_channel_id") or "", norm(name)
            near = sorted(k for k in sources if sources[k] and len(n) > 2 and (n in k or k in n))[:6]
            empty.append("%s | %s | id=%s %s | near: %s" % (
                g, name, cid or "-", "/".join(sorted(id_names.get(cid, []))) if cid else "",
                ", ".join("%s=%s" % (k, sources[k][0]) for k in near) or "-"))
    report = ("fixed %d empty channel IDs (%d have no listings under any name)\n"
              "named %d channels that had no guide ID\n"
              "filled %d empty IDs from the playlist name\n"
              "%d ordinary UK channels still have no listings\n\n%s\n\n%s\n\n%s\n\n"
              "STILL EMPTY\n%s\n") % (
        len(fixed), still_empty, len(named), len(by_id), len(empty),
        "\n".join(fixed), "\n".join(named), "\n".join(by_id), "\n".join(empty))
    with open(os.path.join(HERE, "site", "report.txt"), "w", encoding="utf-8") as f:
        f.write(report)
    print("\n".join(report.splitlines()[:4]))


if __name__ == "__main__":
    main()
