"""This site's own words for the shared privacy page, statusui's privacy.html."""

PRIVACY_WORDS = {
    "SITE-NAME": "Irish Electricity Outages",
    "UPDATED": "16 December 2026",
    "SUMMARY": """The outages it shows come
  from ESB Networks' public outage map, and name places, not people.""",
    "VISIT": """  <li>Search runs in your browser. The list of places comes from this site, and what you type stays
  on your device.</li>
  <li>Everything else comes from this site too: the outage lists, the county files and the CSV
  downloads. Nothing loads from another site except the visit counter.</li>
  <li>Links out. The links to ESB Networks' and the regulator's published reports, and to the source
  code on GitHub, are plain links. If you follow one, that site's own privacy policy applies.</li>""",
    "DATA": """<h2>The outage data</h2>
<p>Every half hour we copy ESB Networks' public outage map. It holds no names, addresses or account
numbers: each outage has a point on the map, a place name, a start time, an estimated restore time
and a count of customers affected. The point is where the fault is, not whose power is off. We place
each outage in its nearest Census small area to work out its county and town.</p>""",
    "CHANGES": """  <li>16 December 2026. First version.</li>""",
}
