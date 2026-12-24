"""Build an entire release before replacing the last successful snapshot."""
from __future__ import annotations

import html
import json
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

from .calendar import (OSLO, InvalidEventDates, backstage_deadline, is_test_county, make_calendar, normalize,
                       revisions, short_name)
from .registrations import public_entries, snapshot as registration_snapshot
from .source import Client, Document, NotFoundError, SourceError, WEB, event_page, search_all, search_credentials


def read_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def load(client, now, workers=4, progress=print):
    progress("Henter fylker, arrangementsoversikt og offentlig søk …")
    counties = client.api("alle_fylker")
    if not isinstance(counties, list) or not counties:
        raise SourceError("Fylkeslisten er tom eller ugyldig")
    counties = [c for c in counties if c.get("active") is True and c.get("fake") is False]
    if not counties or any(not re.fullmatch(r"[a-z0-9-]+", c.get("link", "")) for c in counties):
        raise SourceError("Ugyldige fylkeslenker")
    if len({c["link"] for c in counties}) != len(counties):
        raise SourceError("Dupliserte fylker")
    overview = client.text(WEB + "/arrangement")
    app, key = search_credentials(client, overview)
    hits, search_meta = search_all(client, app, key)
    upcoming = client.api("alle_kommende_arrangementer")
    if not isinstance(upcoming, list):
        raise SourceError("Ugyldig liste over kommende arrangementer")
    raw_by_path = {}
    for raw in upcoming:
        if not isinstance(raw, dict) or not raw.get("path"):
            raise SourceError("Ufullstendig arrangement i API-listen")
        raw_by_path[raw["path"]] = raw
    hit_by_path, paths = {}, set(raw_by_path)
    midnight = datetime.combine(now.astimezone(OSLO).date(), time(), OSLO)
    for hit in hits:
        path = hit.get("path")
        if not path:
            raise SourceError("Søkeresultat mangler path")
        hit_by_path[path] = hit
        timestamp = hit.get("endDate") or hit.get("startDate") or 0
        if timestamp:
            wall_time = datetime.fromtimestamp(timestamp / 1000, UTC).replace(tzinfo=None).replace(tzinfo=OSLO)
            if wall_time >= midnight:
                paths.add(path)
    # The national festival can be absent from Algolia. Follow explicit links
    # in the overview as well as the API list, without guessing event names/years.
    for node in Document(overview).nodes("a"):
        target = urlparse(urljoin(WEB, node.attrs.get("href", "")))
        match = re.fullmatch(r"/arrangement/([\w.-]+)/?", target.path)
        if target.netloc in ("www.ukm.no", "ukm.no") and match:
            path = match.group(1)
            if path not in hit_by_path:
                paths.add(path)
    progress(f"Komplett søkeliste: {len(hits)} arrangementer over {search_meta['pages']} sider. Kontrollerer {len(paths)} detaljsider …")

    def get(path):
        if not re.fullmatch(r"[\w.-]+", path):
            raise SourceError("Ugyldig arrangementspath")
        raw = raw_by_path.get(path)
        if raw is None:
            try:
                raw = client.api("single_arrangement", path=path)
            except NotFoundError as error:
                return None, {"path": path, "reason": str(error)}
        if not isinstance(raw, dict) or raw.get("path") != path or not raw.get("id"):
            raise SourceError("Detalj-API-et returnerte feil arrangement: " + path)
        if is_test_county(raw, counties):
            return None, {"id": raw["id"], "reason": "UKM markerer fylket som fake"}
        # Fetch all candidate pages, including extended festival layouts.
        try:
            page = event_page(client.text(WEB + "/arrangement/" + quote(path)), WEB + "/arrangement/" + path)
        except NotFoundError as error:
            return None, {"id": raw["id"], "path": path, "reason": str(error)}
        try:
            normalized = normalize(raw, page, counties, hit_by_path.get(path))
        except InvalidEventDates as error:
            return None, {"id": raw["id"], "reason": str(error)}
        if datetime.fromisoformat(normalized["expires"]) <= now:
            return None, {"id": raw["id"], "reason": "avsluttet"}
        entries = public_entries(client.api("arrangement_innslag", arrangement_id=raw["id"]), normalized["url"])
        return {"raw": raw, "page": page, "event": normalized, "registrations": entries}, None

    records, skipped = [], []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for record, skip in pool.map(get, sorted(paths)):
            if record:
                records.append(record)
            if skip:
                skipped.append(skip)
                if skip["reason"] != "UKM markerer fylket som fake":
                    progress(f"Advarsel: arrangement {skip.get('id') or skip.get('path')} utelates: {skip['reason']}")
    ids = [r["event"]["id"] for r in records]
    if len(ids) != len(set(ids)):
        raise SourceError("Samme arrangements-ID har flere aktive sider")
    records.sort(key=lambda r: (r["event"]["start"], r["event"]["id"]))
    checked = len(paths) - sum(s["reason"] == "UKM markerer fylket som fake" for s in skipped)
    return counties, records, {"search": search_meta, "upcoming_api_count": len(upcoming),
                               "checked_detail_pages": checked, "skipped": skipped}


STYLE = """
:root{color-scheme:dark;--ink:#edf5ef;--muted:#b1c4ba;--paper:#101b1a;--green:#a8dfbe;--card:#182725;--border:#344b43;--national:#22382b;--button-ink:#102c20;--accent-border:#6d9d7c;--preview:#3b321d}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:17px/1.55 system-ui,-apple-system,sans-serif}
main{max-width:1080px;margin:auto;padding:56px 24px}a{color:var(--green)}.eyebrow{font-size:13px;font-weight:750;letter-spacing:.15em;text-transform:uppercase}
h1{font-size:clamp(36px,6vw,64px);line-height:1.08;letter-spacing:-.045em;margin:16px 0 24px;max-width:800px}h2{font-size:24px;margin:0 0 10px}
.intro{max-width:750px;font-size:20px}.muted,small{color:var(--muted)}.status{margin:24px 0 40px;font-size:14px}.dot{color:var(--green)}
.how{border-left:4px solid var(--accent-border);padding:4px 22px;margin:32px 0 42px;max-width:820px}.how p{margin:8px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(290px,100%),1fr));gap:16px}.card{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:24px;display:flex;flex-direction:column;min-width:0}
.card.national{grid-column:1/-1;background:var(--national)}.count{margin:0 0 20px;color:var(--muted)}.actions{margin-top:auto;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.google{display:inline-block;background:var(--green);color:var(--button-ink);border:0;border-radius:9px;padding:10px 14px;text-decoration:none;font-family:inherit;font-size:14px;font-weight:650;line-height:inherit;cursor:pointer}
.copy{border:1px solid var(--accent-border);background:transparent;border-radius:9px;color:var(--ink);padding:9px 12px;font:inherit;font-size:14px;cursor:pointer}
.file{font-size:14px}.url{margin-top:16px;font-size:12px;overflow-wrap:anywhere;color:var(--muted)}footer{margin-top:44px;border-top:1px solid var(--border);padding-top:24px;font-size:14px}
a:focus-visible,button:focus-visible{outline:3px solid #e09f24;outline-offset:4px}.preview{padding:12px;background:var(--preview);border-radius:8px}
.calendar-section{margin:56px 0}.calendar-section>p{max-width:760px}.calendar-layout{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(240px,.8fr);gap:20px;margin-top:22px}
.calendar-panel,.filter-panel,.agenda{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:20px;min-width:0}
.calendar-toolbar{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:16px}.calendar-toolbar h3{margin:0;text-transform:capitalize;font-size:20px}
.calendar-toolbar button,.filter-actions button{border:1px solid var(--accent-border);background:transparent;border-radius:8px;color:var(--ink);padding:8px 11px;font:inherit;cursor:pointer}
.calendar-grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px}.weekday{text-align:center;color:var(--muted);font-size:12px;padding:6px 0}
.day{min-height:74px;border:1px solid transparent;border-radius:8px;background:var(--paper);color:var(--ink);padding:7px;text-align:left;font:inherit;cursor:pointer}
.day.outside{color:var(--muted);opacity:.65}.day.today{border-color:var(--accent-border)}.day.selected{background:var(--national);border-color:var(--green)}.day-number{font-size:13px}.event-dots{display:flex;gap:3px;flex-wrap:wrap;margin-top:8px}.event-dot{width:7px;height:7px;border-radius:50%;background:var(--green)}.day-count{font-size:11px;color:var(--muted)}
.filter-panel h3,.agenda h3{margin:0 0 12px;font-size:18px}.filter-actions{display:flex;gap:8px;margin-bottom:12px}.calendar-filters{display:grid;gap:7px;max-height:330px;overflow:auto}
.calendar-filter{display:flex;gap:9px;align-items:center;font-size:14px;cursor:pointer}.calendar-filter input{accent-color:var(--green);width:17px;height:17px}.filter-count{color:var(--muted);font-size:13px;margin:12px 0 0}
.agenda{margin-top:20px}.agenda-list{display:grid;gap:10px}.agenda-event{border-left:3px solid var(--accent-border);padding:8px 12px;background:var(--paper);border-radius:0 8px 8px 0}.agenda-event.deadline{border-color:#e0b35b}.agenda-event.cancelled{border-color:#d98989}.agenda-event.cancelled a{text-decoration:line-through}.agenda-event a{font-weight:650}.agenda-event p{margin:3px 0 0;color:var(--muted);font-size:14px}.empty-agenda,.calendar-error{color:var(--muted)}
.view-tabs{display:flex;gap:8px;margin-top:22px;border-bottom:1px solid var(--border)}.view-tab{border:1px solid var(--border);border-bottom:0;border-radius:8px 8px 0 0;background:transparent;color:var(--ink);padding:9px 16px;font:inherit;cursor:pointer}.view-tab[aria-selected="true"]{background:var(--card);color:var(--green);border-color:var(--accent-border)}.view-panel{min-width:0}.map-panel{background:var(--card);border:1px solid var(--border);border-radius:0 0 18px 18px;padding:20px;min-width:0}.map-panel>p{color:var(--muted);font-size:14px}.event-map{height:520px;border-radius:12px;background:var(--paper);overflow:hidden}.map-events{display:grid;gap:8px;margin-top:18px}.map-event{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 12px;background:var(--paper);border-radius:8px}.map-event p{margin:2px 0 0;color:var(--muted);font-size:14px}.map-event button{flex:none;border:1px solid var(--accent-border);border-radius:8px;background:transparent;color:var(--ink);padding:7px 10px;font:inherit;cursor:pointer}.map-event button:disabled{opacity:.55;cursor:default}.map-popup{color:#17211d}.map-popup a{color:#17643e;font-weight:650}.leaflet-container{font:14px system-ui,-apple-system,sans-serif}
@media(max-width:760px){.calendar-layout{grid-template-columns:1fr}.calendar-filters{grid-template-columns:repeat(auto-fit,minmax(150px,1fr));max-height:240px}.day{min-height:58px;padding:5px}.calendar-panel,.filter-panel,.agenda{padding:14px}}
dialog{width:560px;max-width:calc(100% - 32px);max-height:calc(100% - 32px);overflow:auto;border:1px solid var(--border);border-radius:18px;padding:28px;background:var(--card);color:var(--ink)}dialog::backdrop{background:rgb(0 0 0 / .75)}.dialog-close{float:right;border:0;background:transparent;color:var(--ink);font:28px/1 system-ui;cursor:pointer;padding:0 0 12px 16px}.steps{padding-left:22px}.steps li{padding-left:4px;margin:18px 0}.feed-input{width:100%;margin:10px 0;padding:12px;border:1px solid var(--border);border-radius:8px;background:var(--paper);color:var(--ink);font:14px/1.5 ui-monospace,monospace}.dialog-note{font-size:14px;color:var(--muted)}
"""


def browser_calendar(counties, events):
    calendars = [{"slug": "nasjonalt", "name": "Nasjonale arrangementer"}]
    calendars.extend({"slug": c["link"], "name": short_name(c["navn"])} for c in counties)
    public_fields = ("id", "title", "url", "location", "start", "end", "all_day", "calendars", "kind", "status")
    return {"version": 1, "calendars": calendars,
            "events": [{key: event[key] for key in public_fields if key in event} for event in events]}


def index_html(counties, events, generated_at, base_url):
    calendars = [("nasjonalt", "Nasjonale arrangementer")] + [(c["link"], short_name(c["navn"])) for c in counties]
    cards = []
    for slug, title in calendars:
        count = sum(slug in e["calendars"] and e.get("kind") != "backstage_deadline" for e in events)
        deadline_count = sum(slug in e["calendars"] and e.get("kind") == "backstage_deadline" for e in events)
        event_label = "arrangement" if count == 1 else "arrangementer"
        deadline_label = "påmeldingsfrist" if deadline_count == 1 else "påmeldingsfrister"
        file = f"kalendere/{slug}.ics"
        url = base_url.rstrip("/") + "/" + file if base_url else ""
        esc = html.escape
        cards.append(f'''<article class="card{' national' if slug == 'nasjonalt' else ''}">
<h2>{esc(title)}</h2><p class="count">{count} kommende og pågående {event_label}<br>{deadline_count} {deadline_label} bak scenen</p>
<div class="actions"><button class="google" type="button" data-google="{file}" data-calendar="{esc(title, quote=True)}">Legg til i Google Kalender</button>
<button class="copy" type="button" data-copy="{file}">Kopier lenke</button>
<a class="file" href="{file}">iCal-fil</a></div>
<div class="url" data-url="{file}">{esc(url) if url else 'Abonnementslenken blir tilgjengelig ved publisering.'}</div></article>''')
    local = datetime.fromisoformat(generated_at).astimezone(OSLO).strftime("%d.%m.%Y kl. %H:%M")
    return f'''<!doctype html><html lang="nb" data-theme="dark"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="Abonner på UKM-arrangementer i ditt fylke eller på landsnivå. Daglig oppdaterte iCalendar-filer med full beskrivelse.">
<title>UKM i kalenderen din</title><style>{STYLE}</style></head><body><main>
<div class="eyebrow">Uavhengig kalenderoversikt · Data fra UKM</div>
<h1>Få UKM rett i kalenderen.</h1>
<p class="intro">Velg fylket ditt eller følg nasjonale arrangementer. Hver oppføring har tid, sted, hele arrangementsbeskrivelsen og relevante lenker. Påmeldingsfristen bak scenen vises også som en egen kalenderhendelse når en gyldig frist er oppgitt.</p>
<p class="status"><span class="dot" aria-hidden="true">●</span> Kalenderfilene oppdateres daglig · Sist oppdatert {local} (norsk tid)</p>
<div class="how"><h2>Slik abonnerer du</h2><p>Velg «Legg til i Google Kalender» under ønsket kalender. Du får riktig lenke og trinnene for å legge den til via <strong>Fra nettadresse</strong>.</p>
<p class="muted">Google bestemmer når nye opplysninger hentes, så endringer kan vises senere enn tidspunktet ovenfor. Bruk abonnement for løpende oppdateringer; import av en nedlastet fil gir en engangskopi.</p>
<p class="muted">Fylkeskalenderne inneholder lokale og regionale arrangementer. Den nasjonale kalenderen inneholder bare arrangementer UKM har klassifisert på landsnivå.</p></div>
<p id="preview" class="preview" hidden>Dette er en lokal forhåndsvisning. Kalenderne må publiseres på en offentlig HTTPS-adresse før Google kan abonnere.</p>
<section class="calendar-section" aria-labelledby="calendar-heading">
<h2 id="calendar-heading">Utforsk arrangementskalenderen</h2>
<p class="muted">Velg hvilke fylker og nasjonale arrangementer som skal vises. Et arrangement som gjelder flere fylker vises bare én gang. Velg en dag for å lese mer.</p>
<p id="calendar-loading" class="muted" role="status">Laster arrangementer …</p>
<p id="calendar-error" class="calendar-error" role="alert" hidden>Kalenderen kunne ikke lastes. Prøv å oppdatere siden.</p>
<div id="calendar-app" hidden>
<div class="view-tabs" role="tablist" aria-label="Arrangementvisning">
<button id="calendar-tab" class="view-tab" type="button" role="tab" aria-selected="true" aria-controls="calendar-view">Kalender</button>
<button id="map-tab" class="view-tab" type="button" role="tab" aria-selected="false" aria-controls="map-view" tabindex="-1">Kart</button>
</div>
<div class="calendar-layout">
<div class="view-panel">
<section id="calendar-view" role="tabpanel" aria-labelledby="calendar-tab">
<section class="calendar-panel" aria-label="Månedskalender">
<div class="calendar-toolbar"><button id="month-prev" type="button" aria-label="Forrige måned">←</button><h3 id="month-label"></h3><button id="month-next" type="button" aria-label="Neste måned">→</button></div>
<div id="calendar-grid" class="calendar-grid" role="grid" aria-label="Arrangementer per dag"></div>
</section>
<section class="agenda" aria-labelledby="agenda-heading"><h3 id="agenda-heading"></h3><div id="agenda-list" class="agenda-list"></div></section>
</section>
<section id="map-view" role="tabpanel" aria-labelledby="map-tab" hidden>
<section class="map-panel" aria-label="Kart over arrangementer">
<p id="map-status" role="status" aria-live="polite">Kartet henter posisjoner når visningen åpnes.</p>
<div id="event-map" class="event-map" aria-label="Kart med arrangementer" role="application"></div>
<div id="map-events" class="map-events"></div>
</section>
</section>
</div>
<aside class="filter-panel" aria-labelledby="filter-heading">
<h3 id="filter-heading">Vis kalendere</h3>
<div class="filter-actions"><button id="filter-all" type="button">Alle</button><button id="filter-none" type="button">Ingen</button></div>
<div id="calendar-filters" class="calendar-filters"></div>
<p id="filter-count" class="filter-count" aria-live="polite"></p>
</aside>
</div>
</div>
</section>
<div class="grid">{''.join(cards)}</div><p id="feedback" role="status" aria-live="polite"></p>
<footer><p>Kilde: <a href="https://www.ukm.no/arrangement">UKMs offentlige arrangementssider</a>. Oversikten er en uavhengig tjeneste. Kontakt arrangøren via UKM for spørsmål om innholdet.</p>
<p>Bare kommende og pågående arrangementer tas med. En passert påmeldingsfrist beholdes frem til arrangementet er avsluttet. Et tomt abonnement fylles automatisk når UKM publiserer aktuelle arrangementer. <a href="status.json">Oppdateringsstatus</a>.</p></footer>
</main>
<dialog id="subscribe-dialog" aria-labelledby="subscribe-title">
<form method="dialog"><button class="dialog-close" aria-label="Lukk" type="submit">×</button></form>
<h2 id="subscribe-title">Legg til kalender</h2>
<p>Bruk «Fra nettadresse» i Google Kalender for å abonnere på denne kalenderen.</p>
<ol class="steps">
<li><label for="subscribe-url">Kopier denne kalenderlenken:</label>
<input class="feed-input" id="subscribe-url" type="url" readonly spellcheck="false">
<button id="copy-subscription" class="copy" type="button">Kopier kalenderlenken</button>
<span id="subscribe-feedback" role="status" aria-live="polite"></span></li>
<li><a class="google" href="https://calendar.google.com/calendar/u/0/r/settings/addbyurl" target="_blank" rel="noopener">Åpne «Fra nettadresse» i Google Kalender</a></li>
<li>Lim inn lenken i feltet <strong>Nettadressen til kalenderen</strong>, og velg <strong>Legg til kalender</strong>.</li>
</ol>
<p class="dialog-note">Legg til abonnementet i en nettleser på en datamaskin. Deretter vises det også i Google Kalender-appen. <a href="https://support.google.com/calendar/answer/37100?hl=no" target="_blank" rel="noopener">Googles veiledning</a></p>
</dialog>
<script>
const base = new URL('./', location.href);
const local = !['http:', 'https:'].includes(base.protocol) || ['localhost', '127.0.0.1', '[::1]'].includes(base.hostname);
const publicBase = {json.dumps(base_url.rstrip('/') + '/' if base_url else '')};
function feed(path) {{ return new URL(path, publicBase || base).href; }}
document.querySelectorAll('[data-url]').forEach(el => {{ if (!local || publicBase) el.textContent = feed(el.dataset.url); }});
const subscribeDialog = document.querySelector('#subscribe-dialog');
const subscribeUrl = document.querySelector('#subscribe-url');
document.querySelectorAll('[data-google]').forEach(el => {{
  if (local && !publicBase) {{ el.disabled = true; return; }}
  el.addEventListener('click', () => {{
    document.querySelector('#subscribe-title').textContent = 'Legg til ' + el.dataset.calendar;
    subscribeUrl.value = feed(el.dataset.google);
    document.querySelector('#subscribe-feedback').textContent = '';
    subscribeDialog.showModal();
  }});
}});
document.querySelector('#copy-subscription').addEventListener('click', async () => {{
  const feedback = document.querySelector('#subscribe-feedback');
  try {{ await navigator.clipboard.writeText(subscribeUrl.value); feedback.textContent = ' Lenken er kopiert.'; }}
  catch {{ subscribeUrl.focus(); subscribeUrl.select(); feedback.textContent = ' Kopier den markerte lenken.'; }}
}});
document.querySelectorAll('[data-copy]').forEach(el => el.addEventListener('click', async () => {{
  const out = document.querySelector('#feedback');
  if (local && !publicBase) {{ out.textContent = 'Publiser kalenderne først for å få abonnementslenker.'; return; }}
  try {{ await navigator.clipboard.writeText(feed(el.dataset.copy)); out.textContent = 'Kalenderlenken er kopiert.'; }}
  catch {{ out.textContent = 'Kopier denne lenken: ' + feed(el.dataset.copy); }}
}}));
document.querySelector('#preview').hidden = !local || !!publicBase;
const monthNames = new Intl.DateTimeFormat('nb-NO', {{month:'long',year:'numeric',timeZone:'Europe/Oslo'}});
const osloParts = new Intl.DateTimeFormat('en-GB', {{timeZone:'Europe/Oslo',year:'numeric',month:'2-digit',day:'2-digit'}});
const osloTimeParts = new Intl.DateTimeFormat('en-GB', {{timeZone:'Europe/Oslo',hourCycle:'h23',hour:'2-digit',minute:'2-digit'}});
const dayFormat = new Intl.DateTimeFormat('nb-NO', {{day:'numeric',month:'long',year:'numeric',timeZone:'Europe/Oslo'}});
const timeFormat = new Intl.DateTimeFormat('nb-NO', {{hour:'2-digit',minute:'2-digit',timeZone:'Europe/Oslo'}});
const pad = value => String(value).padStart(2,'0');
const keyOf = date => date.getUTCFullYear() + '-' + pad(date.getUTCMonth()+1) + '-' + pad(date.getUTCDate());
const dateFromKey = key => {{ const [y,m,d] = key.split('-').map(Number); return new Date(Date.UTC(y,m-1,d,12)); }};
const keyForEvent = value => {{
  if (value.length === 10) return value;
  const parts = Object.fromEntries(osloParts.formatToParts(new Date(value)).map(part => [part.type,part.value]));
  return parts.year+'-'+parts.month+'-'+parts.day;
}};
const eventDates = event => {{
  const first = keyForEvent(event.start);
  let last = event.end ? keyForEvent(event.end) : first;
  if (event.all_day && event.end) last = keyOf(new Date(dateFromKey(event.end).getTime()-86400000));
  else if (event.end && last !== first) {{
    const endParts = Object.fromEntries(osloTimeParts.formatToParts(new Date(event.end)).map(part => [part.type,part.value]));
    if (endParts.hour === '00' && endParts.minute === '00') last = keyOf(new Date(dateFromKey(last).getTime()-86400000));
  }}
  const days = [];
  for (let cursor = dateFromKey(first); keyOf(cursor) <= last; cursor = new Date(cursor.getTime()+86400000)) days.push(keyOf(cursor));
  return days;
}};
const dateCaption = key => dayFormat.format(dateFromKey(key));
const calendarGrid = document.querySelector('#calendar-grid');
const filterWrap = document.querySelector('#calendar-filters');
const storageKey = 'ukm-calendar-enabled-v1';
let records = [], enabled = new Set(), month = null, selectedDay = null, calendarCount = 0;
const mapElement = document.querySelector('#event-map');
const mapStatus = document.querySelector('#map-status');
const mapEventsList = document.querySelector('#map-events');
const mapCacheKey = 'ukm-event-map-locations-v1';
let mapView = null, leafletPromise = null, mapRecords = [], geocodeCache = new Map(), geocodeQueue = Promise.resolve(), lastGeocodeAt = 0;
const queuedLocations = new Set(), failedLocations = new Set(), eventMarkers = new Map();
try {{
  const cached = JSON.parse(localStorage.getItem(mapCacheKey) || '{{}}');
  for (const [location, point] of Object.entries(cached)) {{
    if (point === null || (Array.isArray(point) && point.length === 2 && point.every(Number.isFinite)
        && Math.abs(point[0]) <= 90 && Math.abs(point[1]) <= 180)) geocodeCache.set(location, point);
  }}
}} catch {{ /* The map cache is optional. */ }}
function eventTime(event) {{
  if (event.all_day) return 'Hele dagen';
  return timeFormat.format(new Date(event.start));
}}
function renderAgenda(events) {{
  const list = document.querySelector('#agenda-list');
  document.querySelector('#agenda-heading').textContent = 'Arrangementer ' + dateCaption(selectedDay);
  list.replaceChildren();
  if (!events.length) {{
    const empty = document.createElement('p'); empty.className = 'empty-agenda';
    empty.textContent = enabled.size ? 'Ingen arrangementer denne dagen.' : 'Velg minst én kalender for å vise arrangementer.';
    list.append(empty); return;
  }}
  for (const event of [...events].sort((a,b) => a.start.localeCompare(b.start))) {{
    const item = document.createElement('article');
    item.className = 'agenda-event' + (event.kind === 'backstage_deadline' ? ' deadline' : '');
    if (event.status === 'CANCELLED') item.classList.add('cancelled');
    const link = document.createElement('a'); link.href = event.url; link.target = '_blank'; link.rel = 'noopener'; link.textContent = event.title;
    const detail = document.createElement('p');
    detail.textContent = [eventTime(event), event.location, event.kind === 'backstage_deadline' ? 'Påmeldingsfrist bak scenen' : '', event.status === 'CANCELLED' ? 'Avlyst' : ''].filter(Boolean).join(' · ');
    item.append(link, detail); list.append(item);
  }}
}}
function visibleEvents() {{ return records.filter(event => event.calendars.some(slug => enabled.has(slug))); }}
function loadLeaflet() {{
  if (window.L) return Promise.resolve();
  if (!leafletPromise) leafletPromise = new Promise((resolve, reject) => {{
    const stylesheet = document.createElement('link'); stylesheet.rel = 'stylesheet';
    stylesheet.href = 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.css'; document.head.append(stylesheet);
    const script = document.createElement('script'); script.src = 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.js';
    script.onload = resolve; script.onerror = () => reject(new Error('Leaflet could not be loaded')); document.head.append(script);
  }});
  return leafletPromise;
}}
function saveGeocodeCache() {{
  try {{
    const entries = [...geocodeCache].slice(-500);
    localStorage.setItem(mapCacheKey, JSON.stringify(Object.fromEntries(entries)));
  }} catch {{ /* The map cache is optional. */ }}
}}
function mapDate(event) {{
  const date = event.all_day ? dateFromKey(event.start) : new Date(event.start);
  return dayFormat.format(date) + (event.all_day ? '' : ' kl. ' + eventTime(event));
}}
function mapSearchLink(location) {{
  return 'https://www.openstreetmap.org/search?query=' + encodeURIComponent(location + ', Norge');
}}
function renderMapMarkers() {{
  if (!mapView || !window.L) return;
  for (const layer of mapView._ukmMarkers || []) mapView.removeLayer(layer);
  mapView._ukmMarkers = [];
  eventMarkers.clear();
  const groups = new Map();
  for (const event of mapRecords) {{
    const point = geocodeCache.get(event.location);
    if (!Array.isArray(point)) continue;
    const key = point.join(',');
    if (!groups.has(key)) groups.set(key, {{point, events: []}});
    groups.get(key).events.push(event);
  }}
  for (const {{point, events}} of groups.values()) {{
    const marker = window.L.marker(point).addTo(mapView);
    const popup = document.createElement('div'); popup.className = 'map-popup';
    for (let index = 0; index < events.length; index++) {{
      const event = events[index];
      const link = document.createElement('a'); link.href = event.url; link.target = '_blank';
      link.rel = 'noopener'; link.textContent = event.title;
      const detail = document.createElement('div'); detail.textContent = mapDate(event) + ' · ' + (event.location || 'Sted ikke oppgitt');
      popup.append(link, detail);
      if (index !== events.length - 1) popup.append(document.createElement('hr'));
      eventMarkers.set(event.id, marker);
    }}
    marker.bindPopup(popup);
    mapView._ukmMarkers.push(marker);
  }}
  for (const button of mapEventsList.querySelectorAll('[data-event-id]')) {{
    button.disabled = !eventMarkers.has(button.dataset.eventId);
  }}
}}
function renderMapEvents() {{
  mapEventsList.replaceChildren();
  for (const event of mapRecords) {{
    const item = document.createElement('article'); item.className = 'map-event';
    const text = document.createElement('div');
    const link = document.createElement('a'); link.href = event.url; link.target = '_blank';
    link.rel = 'noopener'; link.textContent = event.title;
    const detail = document.createElement('p'); detail.textContent = mapDate(event) + ' · ' + (event.location || 'Sted ikke oppgitt');
    text.append(link, detail);
    const actions = document.createElement('div');
    const locate = document.createElement('button'); locate.type = 'button'; locate.textContent = 'Vis på kart';
    locate.dataset.eventId = event.id; locate.disabled = !eventMarkers.has(event.id);
    locate.addEventListener('click', () => {{
      const marker = eventMarkers.get(event.id);
      if (marker) {{ mapView.setView(marker.getLatLng(), 12); marker.openPopup(); }}
    }});
    const search = document.createElement('a'); search.href = mapSearchLink(event.location || event.title);
    search.target = '_blank'; search.rel = 'noopener'; search.textContent = 'OpenStreetMap';
    actions.append(locate, document.createTextNode(' '), search);
    item.append(text, actions); mapEventsList.append(item);
  }}
}}
function updateMapStatus() {{
  const found = mapRecords.filter(event => Array.isArray(geocodeCache.get(event.location))).length;
  const pending = new Set(mapRecords.map(event => event.location).filter(location => location && !geocodeCache.has(location) && !failedLocations.has(location))).size;
  const missed = new Set(mapRecords.map(event => event.location).filter(location => !location || geocodeCache.get(location) === null || failedLocations.has(location))).size;
  mapStatus.textContent = `${{found}} av ${{mapRecords.length}} arrangementer har kartposisjon`
    + (pending ? ` · Finner ${{pending}} steder…` : '')
    + (missed ? ` · ${{missed}} steder kunne ikke plasseres; bruk OpenStreetMap-lenken i listen.` : '');
}}
function queueMapLocation(location) {{
  if (!location || geocodeCache.has(location) || queuedLocations.has(location) || failedLocations.has(location)) return;
  queuedLocations.add(location);
  geocodeQueue = geocodeQueue.then(async () => {{
    const wait = Math.max(0, 1100 - (Date.now() - lastGeocodeAt));
    if (wait) await new Promise(resolve => setTimeout(resolve, wait));
    lastGeocodeAt = Date.now();
    const url = new URL('https://photon.komoot.io/api/');
    url.searchParams.set('q', location + ', Norway'); url.searchParams.set('limit', '1'); url.searchParams.set('lang', 'en');
    const response = await fetch(url);
    if (!response.ok) throw new Error('Geocoding request failed: HTTP ' + response.status);
    const data = await response.json();
    const feature = data.features?.[0], coordinates = feature?.geometry?.coordinates;
    const country = feature?.properties?.country;
    if (Array.isArray(coordinates) && coordinates.length === 2 && coordinates.every(Number.isFinite)
        && Math.abs(coordinates[1]) <= 90 && Math.abs(coordinates[0]) <= 180
        && (!country || country.toLowerCase() === 'norway')) {{
      geocodeCache.set(location, [coordinates[1], coordinates[0]]);
    }} else {{
      geocodeCache.set(location, null);
    }}
    saveGeocodeCache();
  }}).catch(() => {{ failedLocations.add(location); }}).finally(() => {{
    queuedLocations.delete(location);
    renderMapMarkers();
    updateMapStatus();
  }});
  updateMapStatus();
}}
function updateMap() {{
  mapRecords = visibleEvents().filter(event => event.kind !== 'backstage_deadline');
  renderMapMarkers();
  renderMapEvents();
  updateMapStatus();
  for (const location of new Set(mapRecords.map(event => event.location))) queueMapLocation(location);
}}
async function showMap() {{
  mapStatus.textContent = 'Laster kart…';
  try {{
    await loadLeaflet();
    if (!mapView) {{
      mapView = window.L.map(mapElement).setView([64.5, 11], 4);
      window.L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png', {{
        maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
      }}).addTo(mapView);
    }}
    window.setTimeout(() => mapView.invalidateSize(), 0);
    updateMap();
  }} catch {{
    mapStatus.textContent = 'Kartet kunne ikke lastes. Bruk OpenStreetMap-lenkene ved arrangementene nedenfor.';
    mapRecords = visibleEvents().filter(event => event.kind !== 'backstage_deadline');
    renderMapEvents();
  }}
}}
function setView(view) {{
  const isMap = view === 'map';
  document.querySelector('#calendar-tab').setAttribute('aria-selected', String(!isMap));
  document.querySelector('#calendar-tab').tabIndex = isMap ? -1 : 0;
  document.querySelector('#map-tab').setAttribute('aria-selected', String(isMap));
  document.querySelector('#map-tab').tabIndex = isMap ? 0 : -1;
  document.querySelector('#calendar-view').hidden = isMap;
  document.querySelector('#map-view').hidden = !isMap;
  if (isMap) showMap();
}}
function renderCalendar() {{
  const year = month.getUTCFullYear(), monthIndex = month.getUTCMonth();
  document.querySelector('#month-label').textContent = monthNames.format(new Date(Date.UTC(year,monthIndex,1)));
  calendarGrid.replaceChildren();
  for (const label of ['ma','ti','on','to','fr','lø','sø']) {{
    const weekday = document.createElement('div'); weekday.className = 'weekday'; weekday.textContent = label; calendarGrid.append(weekday);
  }}
  const filtered = visibleEvents(), byDay = new Map();
  for (const event of filtered) for (const key of eventDates(event)) {{
    if (!byDay.has(key)) byDay.set(key,[]);
    byDay.get(key).push(event);
  }}
  const first = new Date(Date.UTC(year,monthIndex,1));
  const mondayOffset = (first.getUTCDay()+6)%7;
  const start = new Date(first.getTime()-mondayOffset*86400000);
  const today = osloParts.format(new Date()).replaceAll('/','-');
  for (let index=0; index<42; index++) {{
    const day = new Date(start.getTime()+index*86400000), key = keyOf(day), dayEvents = byDay.get(key) || [];
    const button = document.createElement('button'); button.type = 'button'; button.className = 'day';
    button.setAttribute('aria-label',dateCaption(key) + (dayEvents.length ? ', ' + dayEvents.length + ' arrangementer' : ''));
    if (day.getUTCMonth() !== monthIndex) button.classList.add('outside');
    if (key === today) button.classList.add('today');
    if (key === selectedDay) button.classList.add('selected');
    const number = document.createElement('span'); number.className = 'day-number'; number.textContent = day.getUTCDate(); button.append(number);
    if (dayEvents.length) {{
      const dots = document.createElement('span'); dots.className = 'event-dots'; dots.setAttribute('aria-hidden','true');
      for (let i=0; i<Math.min(dayEvents.length,3); i++) {{ const dot = document.createElement('i'); dot.className = 'event-dot'; dots.append(dot); }}
      button.append(dots);
      if (dayEvents.length > 3) {{ const count = document.createElement('span'); count.className = 'day-count'; count.textContent = '+'+(dayEvents.length-3); button.append(count); }}
    }}
    button.addEventListener('click', () => {{ selectedDay = key; renderCalendar(); renderAgenda(byDay.get(key)||[]); }});
    calendarGrid.append(button);
  }}
  const selectedEvents = byDay.get(selectedDay) || [];
  renderAgenda(selectedEvents);
  document.querySelector('#filter-count').textContent = enabled.size + ' av ' + calendarCount + ' kalendere valgt';
}}
function applyFilters() {{
  enabled = new Set([...filterWrap.querySelectorAll('input:checked')].map(input => input.value));
  try {{ localStorage.setItem(storageKey, JSON.stringify([...enabled])); }} catch {{ /* Storage is optional. */ }}
  renderCalendar();
  if (!document.querySelector('#map-view').hidden) updateMap();
}}
function renderFilters(calendars) {{
  let saved = null;
  try {{ const stored = localStorage.getItem(storageKey); saved = stored === null ? null : JSON.parse(stored); }} catch {{ saved = null; }}
  const slugs = new Set(calendars.map(calendar => calendar.slug));
  const initial = new Set(Array.isArray(saved) ? saved.filter(slug => slugs.has(slug)) : []);
  const chosen = saved === null ? slugs : initial;
  for (const calendar of calendars) {{
    const label = document.createElement('label'); label.className = 'calendar-filter';
    const input = document.createElement('input'); input.type = 'checkbox'; input.value = calendar.slug; input.checked = chosen.has(calendar.slug);
    input.addEventListener('change', applyFilters);
    const name = document.createElement('span'); name.textContent = calendar.name;
    label.append(input,name); filterWrap.append(label);
  }}
  document.querySelector('#filter-all').addEventListener('click', () => {{ filterWrap.querySelectorAll('input').forEach(input => input.checked = true); applyFilters(); }});
  document.querySelector('#filter-none').addEventListener('click', () => {{ filterWrap.querySelectorAll('input').forEach(input => input.checked = false); applyFilters(); }});
}}
document.querySelector('#month-prev').addEventListener('click', () => {{ month = new Date(Date.UTC(month.getUTCFullYear(),month.getUTCMonth()-1,1,12)); selectedDay = keyOf(month); renderCalendar(); }});
document.querySelector('#month-next').addEventListener('click', () => {{ month = new Date(Date.UTC(month.getUTCFullYear(),month.getUTCMonth()+1,1,12)); selectedDay = keyOf(month); renderCalendar(); }});
document.querySelector('#calendar-tab').addEventListener('click', () => setView('calendar'));
document.querySelector('#map-tab').addEventListener('click', () => setView('map'));
for (const [button, view] of [[document.querySelector('#calendar-tab'),'calendar'], [document.querySelector('#map-tab'),'map']]) {{
  button.addEventListener('keydown', event => {{
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {{
      event.preventDefault(); const next = view === 'calendar' ? 'map' : 'calendar';
      document.querySelector('#' + next + '-tab').focus(); setView(next);
    }}
  }});
}}
fetch(new URL('calendar.json',base)).then(response => {{ if (!response.ok) throw new Error('HTTP '+response.status); return response.json(); }}).then(data => {{
  if (data.version !== 1 || !Array.isArray(data.calendars) || !Array.isArray(data.events)) throw new Error('Invalid calendar data');
  records = data.events;
  calendarCount = data.calendars.length;
  const today = keyForEvent(new Date().toISOString());
  selectedDay = today;   const current = dateFromKey(today); month = new Date(Date.UTC(current.getUTCFullYear(),current.getUTCMonth(),1,12));
  renderFilters(data.calendars);
  enabled = new Set([...filterWrap.querySelectorAll('input:checked')].map(input => input.value));
  document.querySelector('#calendar-loading').hidden = true; document.querySelector('#calendar-app').hidden = false; renderCalendar();
}}).catch(() => {{ document.querySelector('#calendar-loading').hidden = true; document.querySelector('#calendar-error').hidden = false; }});
</script></body></html>'''


def build(output, counties, records, metadata, now, base_url="", allow_empty=False):
    output = Path(output).absolute()
    if output.is_symlink() or output == output.parent or output.name in (".", ".."):
        raise SourceError("Ugyldig utmappe")
    if output.exists() and any(output.iterdir()) and not (output / "data/status.json").is_file():
        raise SourceError("Utmappe inneholder andre filer; velg en egen generert mappe")
    if base_url and (urlparse(base_url).scheme != "https" or not urlparse(base_url).netloc or urlparse(base_url).query or urlparse(base_url).fragment):
        raise SourceError("Publiseringsadressen må være en HTTPS-adresse uten query/fragment")
    arrangements = [record["event"] for record in records]
    deadlines = [deadline for record in records
                 if (deadline := backstage_deadline(record["raw"], record["event"])) is not None]
    events = arrangements + deadlines
    previous_snapshot = read_json(output / "data/latest.json", {"events": []})
    old_active = [e for e in previous_snapshot["events"] if datetime.fromisoformat(e["event"]["expires"]) > now]
    if not allow_empty and (not metadata["search"]["hits"] or (old_active and not events)):
        raise SourceError("Uventet tom kilde/kalender. Forrige versjon beholdes; kontroller UKM før --allow-empty brukes.")
    if not metadata["search"].get("complete"):
        raise SourceError("Ufullstendig kilde skal aldri publiseres")
    previous_state = read_json(output / "data/events-state.json", {})
    state = revisions(events, previous_state, now)
    stamp = now.astimezone(UTC).isoformat()
    registrations = registration_snapshot(records, stamp)
    if registrations is None and (output / "data/paameldte.json").exists():
        raise SourceError("Påmeldingsdata mangler. Forrige lagrede uttrekk beholdes.")
    names = {c["link"]: "UKM – " + short_name(c["navn"]) for c in counties}
    names["nasjonalt"] = "UKM – Nasjonale arrangementer"
    status = {"last_success": stamp, "event_count": len(arrangements),
              "deadline_count": len(deadlines), "entry_count": len(events), "calendar_count": len(names),
              "calendars": {slug: sum(slug in e["calendars"] for e in events) for slug in names},
              "deadline_calendars": {slug: sum(slug in e["calendars"] for e in deadlines) for slug in names},
              "sources": metadata, "base_url": base_url or None}
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ukm-release-", dir=output.parent) as temp:
        stage = Path(temp) / "release"
        site = stage / "site"
        (site / "kalendere").mkdir(parents=True)
        for slug, name in names.items():
            content = make_calendar(name, [e for e in events if slug in e["calendars"]], state)
            if not content.endswith(b"END:VCALENDAR\r\n") or any(len(line) > 75 for line in content.split(b"\r\n")):
                raise SourceError("Kalenderfilen besto ikke validering")
            (site / "kalendere" / (slug + ".ics")).write_bytes(content)
        write_json(site / "calendar.json", browser_calendar(counties, events))
        (site / "index.html").write_text(index_html(counties, events, stamp, base_url))
        (site / ".nojekyll").touch()
        write_json(site / "status.json", status)
        write_json(stage / "data/status.json", status)
        write_json(stage / "data/events-state.json", state)
        # Keep participant names in their one requested export, rather than
        # duplicating them throughout the calendar's source snapshot.
        calendar_records = [{key: value for key, value in record.items() if key != "registrations"}
                            for record in records]
        write_json(stage / "data/latest.json", {"generated_at": stamp, "counties": counties,
                                                "events": calendar_records, "deadline_events": deadlines})
        if registrations is not None:
            # Repository data only. GitHub Pages uploads generated/site, never data/.
            write_json(stage / "data/paameldte.json", registrations)
        # Only this final replacement mutates the last successful release.
        backup = Path(temp) / "previous"
        if output.exists():
            os.replace(output, backup)
        try:
            os.replace(stage, output)
        except BaseException:
            if backup.exists():
                os.replace(backup, output)
            raise
    return status


def update(output, base_url="", now=None, client=None, workers=4, allow_empty=False):
    now = now or datetime.now(UTC)
    counties, records, metadata = load(client or Client(), now, workers)
    return build(output, counties, records, metadata, now, base_url, allow_empty)
