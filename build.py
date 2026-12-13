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
import json
import os
import re
import sys
import urllib.request
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
SUP = str.maketrans("ᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂʰᵉᵛᶜᵖʸ³⁸⁴⁰", "ABDEGHIJKLMNOPRTUVWhevcpy3840")
TAGS = r"\b(RAW|VIP|DOLBY|AUDIO|HEVC|UHD|FHD|HD|SD|4K|8K|3840P|2160P|1080P|720P|50FPS|60FPS|BACKUP|ALT|MULTI)\b"
PREFIX = re.compile(r"^\s*([A-Z]{2,4})\s*[:|]\s*")
CATCH_ALL = 4  # an ID labelled with more distinct names than this is junk
COUNTRY = {"UK": "uk", "GB": "uk", "IE": "ie", "IRL": "ie", "US": "us", "CA": "ca", "AU": "au",
           "NZ": "nz", "DE": "de", "FR": "fr", "ES": "es", "IT": "it", "NL": "nl", "BE": "be",
           "PT": "pt", "PL": "pl", "SE": "se", "NO": "no", "DK": "dk", "FI": "fi", "GR": "gr",
           "AT": "at", "CH": "ch", "MX": "mx", "BR": "br", "AR": "ar", "TR": "tr", "IN": "in",
           "HR": "hr", "RS": "rs", "RO": "ro", "HU": "hu", "CZ": "cz", "SK": "sk", "BG": "bg"}


def norm(name):
    """'UK: TNT SPORTS 1 ᴿᴬᵂ', 'VIP: TNT SPORT 1 ᴴᴰ ◉' -> 'TNTSPORTS1'."""
    n = PREFIX.sub("", name.translate(SUP).upper(), count=1)
    n = re.sub(TAGS, "", n.replace("◉", ""))
    n = re.sub(r"[^A-Z0-9+]", "", n.replace("&", "AND"))
    return re.sub(r"SPORT(?!S)", "SPORTS", n)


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


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "TiviMate/5.3.3"})
    data = urllib.request.urlopen(req, timeout=600).read()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def arg(flag):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None


def load():
    """Provider guide XML and live channel list (JSON from the Xtream API)."""
    if arg("--file"):
        xml, live = open(arg("--file"), "rb").read(), open(arg("--live"), "rb").read()
    else:
        epg_url = os.environ["EPG_URL"]  # http://host/xmltv.php?username=..&password=..
        xml = get(epg_url)
        live = get(epg_url.replace("xmltv.php", "player_api.php") + "&action=get_live_streams")
    xml, live = xml.decode("utf-8", "replace"), live.decode("utf-8", "replace")
    xml = xml[max(xml.find("<?xml"), 0):]  # tolerate saved raw HTTP responses
    return xml, json.loads(live[max(live.find("["), 0):])


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def main():
    text, live = load()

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

    def source_for(name_key, countries):
        """Fullest source from the allowed countries; if the name exists in more than one
        of them (e.g. a mixed 'VIP:' prefix), give up - a blank guide beats a wrong one."""
        cands = [c for c in sources.get(name_key, []) if country_of_id(c) in countries]
        return cands[0] if len({country_of_id(c) for c in cands}) == 1 else None

    learned = prefix_countries(live)

    def countries_of_name(name):
        p = prefix_of(name)
        return {COUNTRY[p]} if p in COUNTRY else learned.get(p, set())

    out, fixed, named, still_empty = [], [], [], 0

    def copy(cid, label, src):
        out.append('<channel id="%s"><display-name>%s</display-name></channel>' % (esc(cid), esc(label)))
        out.extend(re.sub(r'\bchannel="[^"]*"', 'channel="%s"' % esc(cid), b, count=1) for b in progs[src])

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

    os.makedirs(os.path.join(HERE, "site"), exist_ok=True)
    doc = '<?xml version="1.0" encoding="utf-8"?>\n<tv generator-info-name="tv-guide-fixer">\n%s\n</tv>\n' % "\n".join(out)
    with gzip.open(os.path.join(HERE, "site", "epg.xml.gz"), "wb") as f:
        f.write(doc.encode("utf-8"))
    report = ("fixed %d empty channel IDs (%d have no listings under any name)\n"
              "named %d channels that had no guide ID\n\n%s\n\n%s\n") % (
        len(fixed), still_empty, len(named), "\n".join(fixed), "\n".join(named))
    with open(os.path.join(HERE, "site", "report.txt"), "w", encoding="utf-8") as f:
        f.write(report)
    print("\n".join(report.splitlines()[:2]))


if __name__ == "__main__":
    main()
