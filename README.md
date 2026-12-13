# TV guide fixer

Fills gaps in an IPTV provider's TV guide for TiviMate. The provider labels the same
channel with several guide IDs and only some have listings; most channels have no ID at
all. Every night GitHub runs `build.py`, which copies listings onto the empty IDs and
names, and publishes **only those additions** to GitHub Pages as `epg.xml.gz`.

TiviMate uses it as a **second** EPG source alongside the provider's own guide, so if a
build ever fails, the normal guide carries on as before.

- `site/report.txt` (published next to the guide) lists every fix made.
- Matching rules and safety checks are described at the top of `build.py`.
- The provider login lives only in the repository secret `EPG_URL`
  (`http://<host>/xmltv.php?username=...&password=...`); nothing about the provider is
  committed or published.

Rebuild by hand: **Actions → Build guide → Run workflow**.

Test locally with saved copies:
`python build.py --file guide.xml --live live.json`
