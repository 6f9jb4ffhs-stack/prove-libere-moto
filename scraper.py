"""Scarica i calendari degli organizzatori, li fa leggere a un'AI e salva data/events.json."""
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter
from datetime import date, datetime, timezone
from urllib.parse import urldefrag, urljoin

import anthropic
import requests
from bs4 import BeautifulSoup

MODEL = os.environ.get("MODEL", "claude-haiku-5-5")
MAX_CHARS = 60000
OUT = "data/events.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; PisteLibereBot/1.0)"}

# Per aggiungere un organizzatore basta aggiungere una riga qui.
SITES = [
    {"organizer": "Rossocorsa", "url": "https://www.rossocorsaonline.com/prove", "keep_repeats": True,
     "traffic_light": True, "booked_levels": True,
     "hint": "Dopo ogni evento c'è una riga 'SEMAFORO: ...' che indica i posti di quell'evento: appartiene all'evento che la precede. Nel campo booked scrivi: 'posti_disponibili' (verde), 'posti_in_esaurimento' (giallo), 'posti_esauriti' (rosso), oppure 'posti_esauriti_lista_attesa' se il rosso è accompagnato dalla scritta Lista d'attesa al posto di PRENOTA!. Se il semaforo non è indicato, booked è null."},
    {"organizer": "Gully Racing", "url": "https://www.gullyracing.it/calendario", "keep_repeats": True,
     "traffic_light": "gully", "row_status": True, "booked_levels": True,
     "hint": "Ogni riga di prezzo è fatta così: descrizione, una riga 'SEMAFORO: ...' e l'importo. Per ogni voce di prices aggiungi il campo status: 'posti_disponibili' (verde), 'posti_in_esaurimento' (giallo), 'posti_esauriti' (rosso), oppure null se il semaforo non è indicato. Non scrivere il campo booked."},
    {"organizer": "Rehm Race Days", "url": "https://www.rehmracedays.com/it/rehm-race-calendario/"},
    {"organizer": "Promoracing", "url": "https://www.promoracing.it/it/calendario/moto", "details": True,
     "box_url": "https://www.promoracing.it/inc/php/box-item.php?lng=it&box={id}",
     "hint": "In notes scrivi sempre null."},
    {"organizer": "Actionbike", "url": "https://www.actionbike.de/en/booking"},
    {"organizer": "CR Moto", "url": "https://www.crmoto.eu/", "keep_repeats": True, "booked_levels": True,
     "hint": "Questa è la home di CR Moto (in inglese) con tutti i mesi. Regole per questo sito:\n- circuit: il nome del circuito dell'evento (es. 'Aragón', 'Slovakia Ring').\n- Le date sono scritte come 'April 2-4, 2027' o 'May 31 – June 2, 2027': usa il primo e l'ultimo giorno.\n- prices: un solo prezzo, quello in grassetto (es. €550.00), con label vuota. Il prezzo barrato non va in prices. Se il prezzo manca, lista vuota.\n- notes: se la pagina indica una scadenza del prezzo ('valid till 2027-02-08') e un prezzo barrato, scrivi la nota in italiano, per esempio: 'Prezzo valido fino all'8 febbraio 2027; prezzo barrato 810 €'. Non scrivere che il prezzo barrato tornerà in vigore. Non inserire il limite di rumore (dB) né altre informazioni. Senza scadenza o prezzo barrato, notes è null.\n- booked: stato di prenotazione dell'evento, uno tra: 'meno_30' (Less than 30% booked), '30_piu' (30% or more booked), '50_piu' (50% or more booked), '80_piu' (80% or more booked), 'sold_out' (Sold out senza pulsante Join Waitlist), 'sold_out_lista_attesa' (Sold out con pulsante Join Waitlist); null se non indicato.\n- url: il link del pulsante 'Register' o 'Join Waitlist' di quell'evento; se manca, il link del circuito.\n- event_type: null."},
]

PROMPT = """Oggi è {today}. Ti passo il testo estratto dalla pagina calendario di un organizzatore di giornate in pista per moto ({organizer}).
Estrai TUTTI gli eventi (prove libere, prove cronometrate, race weekend, ecc.) in un array JSON.
Rispondi SOLO con JSON valido, senza testo prima o dopo e senza backtick.

Ogni evento ha questi campi:
- "circuit": solo il nome del circuito, SENZA numerazioni o numeri di edizione dell'evento (es. "Aragon I" e "Aragon II" diventano entrambi "Aragon")
- "date_start": data di inizio, formato YYYY-MM-DD
- "date_end": data di fine, formato YYYY-MM-DD (uguale a date_start se è un solo giorno)
- "event_type": breve etichetta come nella pagina (es. "Prove cronometrate", "Race weekend")
- "prices": lista di {{"label": testo, "amount_eur": numero}} con i prezzi indicati; lista vuota se non ce ne sono
- "availability": "disponibile", "lista_attesa", "esaurito" oppure "non_indicata"
- "url": link specifico dell'evento se presente nel testo (tra parentesi quadre), altrimenti null
- "notes": info utili non coperte dagli altri campi (max 150 caratteri), oppure null

Regole:
- Non inventare nulla. Se un dato non è nella pagina usa null (lista vuota per prices, "non_indicata" per availability).
- Se l'anno non è scritto nel testo, deducilo dalla data di oggi: scegli il primo anno in cui quel giorno e mese cadono oggi o in futuro; se l'elenco passa da dicembre a gennaio, incrementa l'anno.
- Se un prezzo ha un secondo valore tra parentesi e il significato non è spiegato, inseriscilo con label "prezzo alternativo (significato non indicato)".
- Se ci sono più tariffe per lo stesso evento (es. 1, 2 o 3 giorni), inserisci una voce di prezzo per ciascuna con label chiara.
- Se il sito elenca ogni giorno come riga separata, mantieni un evento per riga.
- Includi solo vere giornate in pista, con una data e un circuito. Ignora buoni regalo, abbonamenti, servizi, assicurazioni, merchandising e qualsiasi altra cosa che non sia una giornata in pista.
- Non riportare in notes il limite di rumore (dB): non serve.
{hint}

TESTO DELLA PAGINA:
{text}
"""

DETAIL_PROMPT = """Oggi è {today}. Ti passo il testo della pagina di dettaglio di un evento di {organizer} (giornate in pista per moto).
Le date dell'evento sono: {dates}.
Rispondi SOLO con un oggetto JSON valido, senza testo prima o dopo e senza backtick, fatto così:
{{"prices": [{{"label": testo, "amount_eur": numero, "days": numero, "date": "YYYY-MM-DD" oppure null}}], "notes": testo oppure null}}

Regole:
- In prices inserisci SOLO il prezzo del pacchetto base della giornata (o delle giornate) in pista, come scritto nella pagina. Escludi box, trasporto moto, assicurazioni, noleggio, foto, supplementi e qualsiasi altro servizio o variante con servizi aggiunti.
- Se la pagina riporta più formule base (per esempio 1 giorno e 3 giorni, o pacchetti con un numero diverso di turni), inserisci ciascuna.
- days: quanti giorni copre quel prezzo (1 per una giornata singola, 3 per un pacchetto di tre giorni).
- date: se il prezzo vale per una data precisa (per esempio nel blocco di quel giorno), scrivila in formato YYYY-MM-DD usando l'anno delle date dell'evento; altrimenti null.
- Se lo stesso pacchetto ha prezzi diversi in base alla data (per esempio "fino al 30 novembre" e "dal 1° dicembre"), inserisci solo il prezzo in vigore oggi.
- notes: se la pagina indica che i prezzi sono "Early Booking", scrivi per esempio "Prezzo Early Booking, valido fino al 2 maggio 2027" (con la data indicata nella pagina); altrimenti null. Non scrivere altro.
- Il testo può contenere in fondo una sezione "TABELLE DEI PREZZI PER GIORNATA" con la tabella di ogni giornata: usala.
- Non inventare nulla. Se non trovi prezzi, prices è una lista vuota.

TESTO DELLA PAGINA:
{text}
"""

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
AVAILABILITY = {"disponibile", "lista_attesa", "esaurito", "non_indicata"}
# Solo per CR Moto: la percentuale prenotata decide testo e colore della barra (ok=verde, warn=giallo, bad=rosso)
BOOKED = {
    "meno_30": ("Meno del 30% prenotato", "ok", "disponibile"),
    "30_piu": ("30% o più prenotato", "warn", "disponibile"),
    "50_piu": ("50% o più prenotato", "warn", "disponibile"),
    "80_piu": ("80% o più prenotato", "bad", "disponibile"),
    "sold_out": ("Sold out", "bad", "esaurito"),
    "sold_out_lista_attesa": ("Sold out / lista d'attesa", "bad", "esaurito"),
    # Rossocorsa: semaforo dei posti
    "posti_disponibili": ("Posti disponibili", "ok", "disponibile"),
    "posti_in_esaurimento": ("Posti in esaurimento", "warn", "disponibile"),
    "posti_esauriti": ("Posti esauriti", "bad", "esaurito"),
    "posti_esauriti_lista_attesa": ("Posti esauriti / lista d'attesa", "bad", "esaurito"),
}
# dal migliore al peggiore: l'evento mostra lo stato migliore tra le sue righe di prezzo (Gully)
STATUS_RANK = ["posti_disponibili", "posti_in_esaurimento", "posti_esauriti"]


# Nomi dei circuiti: ogni variante viene ricondotta al nome mostrato nell'app.
# Maiuscole e accenti non contano ("Aragón" e "aragon" sono la stessa voce).
# Per aggiungere una variante basta aggiungere una riga: "variante": "nome da mostrare".
CIRCUIT_NAMES = {
    "Aragon": "Aragon",
    "Autodrom Most": "Most",
    "Brno Circuit": "Brno",
    "Brünn": "Brno",
    "Autódromo Internacional do Algarve - Portimao": "Portimao",
    "Grobnik Circuit": "Rijeka",
    "Circuito di Jerez": "Jerez",
    "Pannonia Ring": "Pannoniaring",
    "Slovakiaring": "Slovakia Ring",
    "Redbull Ring": "Red Bull Ring",
    "Misano World Circuit": "Misano",
    "Mugello Circuit": "Mugello",
    "Barcelona": "Barcellona",
    "Cremona Circuit": "Cremona",
}


def _circuit_key(name):
    plain = unicodedata.normalize("NFKD", name.replace("\u2013", "-"))
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", plain).strip().lower()


# anche i nomi finali contano come varianti, così "pannoniaring" o "RIJEKA" vengono riscritti nella forma giusta
CIRCUIT_LOOKUP = {_circuit_key(shown): shown for shown in CIRCUIT_NAMES.values()}
CIRCUIT_LOOKUP.update({_circuit_key(variant): shown for variant, shown in CIRCUIT_NAMES.items()})


def canonical_circuit(name):
    return CIRCUIT_LOOKUP.get(_circuit_key(name), name)


NOISE_RE = re.compile(
    r"(?:limite(?: di)? rumor\w+|rumorosit\w+|rumore|livello sonoro|noise(?: limit)?)?\s*:?\s*"
    r"(?:max(?:imo)?\.?\s+)?\d{2,3}\s*db\b(?:\s*\(a\))?(?:\s*(?:[,;]|\be\b|\band\b))?\s*",
    re.IGNORECASE,
)


def remove_noise_info(text):
    """Toglie il limite di rumore (dB) dalle note e tiene il resto."""
    if not text:
        return text
    cleaned = NOISE_RE.sub(" ", text)
    cleaned = re.sub(r"\s+([,;.])", r"\1", cleaned)
    cleaned = re.sub(r"([,;]\s*){2,}", ", ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"^[\s,;:.\-]+", "", cleaned)   # via la punteggiatura rimasta all'inizio
    cleaned = re.sub(r"[\s,;:\-]+$", "", cleaned)    # e alla fine (il punto finale resta)
    if not re.search(r"\w", cleaned):
        return None
    return cleaned[0].upper() + cleaned[1:]


def page_to_text(html, base_url, keep_repeats=False, traffic_light=False):
    """Toglie il codice, tiene il testo e i link, scarta le righe ripetute (rumore)."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer"]):
        tag.decompose()
    if traffic_light is True:
        # Rossocorsa: tre lucine, quella accesa ha la classe "active-color" (1 verde, 2 giallo, 3 rosso)
        states = {"1": "posti disponibili (verde)", "2": "posti in esaurimento (giallo)", "3": "posti esauriti (rosso)"}
        for tl in soup.find_all(id="traffic-light"):
            state = "non indicato"
            for sp in tl.find_all("span"):
                classes = sp.get("class") or []
                num = next((c[5:] for c in classes if c in ("color1", "color2", "color3")), None)
                if "active-color" in classes and num:
                    state = states[num]
            tl.replace_with(f"SEMAFORO: {state}")
    elif traffic_light == "gully":
        # Gully: ogni riga di prezzo ha il suo semaforo, tre <div class="light"> dove quello acceso ha anche green, yellow o red
        by_color = {"green": "posti disponibili (verde)", "yellow": "posti in esaurimento (giallo)", "red": "posti esauriti (rosso)"}
        by_position = {1: by_color["green"], 2: by_color["yellow"], 3: by_color["red"]}
        for tl in soup.find_all(class_="traffic-light"):
            state = "non indicato"
            for pos, light in enumerate(tl.find_all("div", class_="light"), 1):
                classes = light.get("class") or []
                color = next((c for c in classes if c in by_color), None)
                if color:
                    state = by_color[color]
                elif len(classes) > 1:            # colore con un nome che non conosciamo: vale la posizione
                    state = by_position.get(pos, state)
            tl.replace_with(f"SEMAFORO: {state}")
    # Alcuni siti (Gully) mettono il link dell'evento in un attributo onclick invece che in un <a>.
    for tag in soup.find_all(onclick=True):
        m = re.search(r"['\"](/[^'\"]+|https?://[^'\"]+)['\"]", tag["onclick"])
        if m and "print" not in m.group(1):
            tag.append(f" [{urljoin(base_url, m.group(1))}] ")
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        a.replace_with(f"{a.get_text(' ', strip=True)} [{urljoin(base_url, href)}]")
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in soup.get_text("\n").splitlines()]
    lines = [ln for ln in lines if ln]
    if not keep_repeats:
        counts = Counter(lines)
        lines = [ln for ln in lines if counts[ln] <= 5]
    return "\n".join(lines)[:MAX_CHARS]


def extract(client, organizer, text, today, hint=""):
    hint = f"Indicazioni specifiche per questo sito:\n{hint}" if hint else ""
    prompt = PROMPT.format(today=today.isoformat(), organizer=organizer, text=text, hint=hint)
    msg = client.messages.create(
        model=MODEL, max_tokens=20000, messages=[{"role": "user", "content": prompt}]
    )
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("risposta dell'AI troncata")
    raw = "".join(b.text for b in msg.content if b.type == "text").strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    data = json.loads(raw)
    if not isinstance(data, list):
        raise RuntimeError("l'AI non ha restituito una lista")
    return data


def clean_event(ev, site, today):
    """Controlla un evento estratto dall'AI. Restituisce None se non è valido o è già passato."""
    try:
        start = ev["date_start"]
        end = ev.get("date_end") or start
        if not (DATE_RE.match(start) and DATE_RE.match(end)):
            return None
        d_start, d_end = date.fromisoformat(start), date.fromisoformat(end)
        if d_end < d_start or d_end < today:
            return None
        circuit = (ev.get("circuit") or "").strip()
        circuit = re.sub(r"\s+(?:[IVX]{1,4}|\d{1,2})$", "", circuit).strip()  # toglie "II", "2" finali
        if not circuit:
            return None
        raw_prices = ev.get("prices") or []
        if site.get("row_status"):                       # Gully: le righe esaurite (rosso) non sono più acquistabili
            purchasable = [p for p in raw_prices if isinstance(p, dict) and p.get("status") != "posti_esauriti"]
            if purchasable:                              # se tutte le righe sono esaurite restano tutte: l'evento è "esaurito"
                raw_prices = purchasable
        prices = []
        for p in raw_prices:
            amount = p.get("amount_eur")
            if isinstance(amount, (int, float)) and amount > 0:
                prices.append({"label": str(p.get("label") or "").strip(), "amount_eur": amount})
        url = ev.get("url")
        if not (isinstance(url, str) and url.startswith("http")):
            url = site["url"]
        availability = ev.get("availability")
        event = {
            "organizer": site["organizer"],
            "circuit": circuit,
            "date_start": start,
            "date_end": end,
            "event_type": (ev.get("event_type") or "").strip() or None,
            "prices": prices,
            "availability": availability if availability in AVAILABILITY else "non_indicata",
            "url": url,
            "notes": (ev.get("notes") or None),
        }
        booked_key = ev.get("booked")
        if site.get("row_status"):                       # Gully: stato migliore tra le righe di prezzo
            row_states = [p.get("status") for p in (ev.get("prices") or []) if isinstance(p, dict) and p.get("status") in STATUS_RANK]
            booked_key = min(row_states, key=STATUS_RANK.index) if row_states else None
        booked = BOOKED.get(booked_key) if site.get("booked_levels") else None
        if booked:
            event["status_label"], event["status_level"], event["availability"] = booked
        return event
    except (KeyError, ValueError, TypeError, AttributeError):
        return None


def ask_json(client, prompt, max_tokens=8000):
    msg = client.messages.create(
        model=MODEL, max_tokens=max_tokens, messages=[{"role": "user", "content": prompt}]
    )
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("risposta dell'AI troncata")
    raw = "".join(b.text for b in msg.content if b.type == "text").strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    return json.loads(raw)


def fetch_html(url):
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    if resp.encoding and resp.encoding.lower() == "iso-8859-1":
        resp.encoding = resp.apparent_encoding
    return resp.text


def get_page(url, keep_repeats=False):
    html = fetch_html(url)
    text = page_to_text(html, url, keep_repeats)
    if len(text) < 600 and "request is being verified" in text:
        raise RuntimeError("pagina di verifica anti-robot")  # non cerchiamo di aggirarla
    return html, text


def consecutive_runs(rows):
    """Divide le giornate in gruppi di giorni consecutivi."""
    rows = sorted(rows, key=lambda e: e["date_start"])
    runs, current = [], []
    for e in rows:
        gap = (date.fromisoformat(e["date_start"]) - date.fromisoformat(current[-1]["date_end"])).days if current else None
        if current and gap == 1:
            current.append(e)
        else:
            if current:
                runs.append(current)
            current = [e]
    if current:
        runs.append(current)
    return runs


def clean_detail_prices(raw):
    out = []
    for p in raw or []:
        if not isinstance(p, dict):
            continue
        amount = p.get("amount_eur")
        if not (isinstance(amount, (int, float)) and amount > 0):
            continue
        try:
            days = int(p.get("days") or 1)
        except (TypeError, ValueError):
            days = 1
        d = p.get("date")
        d = d if isinstance(d, str) and DATE_RE.match(d) else None
        out.append({"label": str(p.get("label") or "").strip(), "amount_eur": amount, "days": days, "date": d})
    return out


def apply_detail_prices(client, events, site, today):
    """Legge la pagina di ogni evento (e le tabelle prezzi che il sito carica dopo) e assegna il prezzo
    della giornata o del pacchetto di giorni. Giorni consecutivi con solo il prezzo del pacchetto diventano
    un unico evento dal - al. Restituisce (eventi, problemi, numero di pagine)."""
    pages, order, result, problems = {}, [], [], []
    for e in events:
        if e["url"] == site["url"]:
            result.append(e)
            continue
        key = (urldefrag(e["url"])[0], e["circuit"].lower())
        if key not in pages:
            pages[key] = []
            order.append(key)
        pages[key].append(e)

    for key in order:
        rows, page_url = pages[key], key[0]
        first = date.fromisoformat(rows[0]["date_start"]).strftime("%d/%m/%Y")
        label = f"{rows[0]['circuit']} del {first}"
        prices, notes, page_problem = [], None, None
        try:
            time.sleep(1)
            html, text = get_page(page_url, keep_repeats=True)
            box_url = site.get("box_url")
            if box_url:
                tables = []
                for box_id in dict.fromkeys(re.findall(r'data-box="(\d+)"', html)):  # una volta sola, in ordine
                    try:
                        time.sleep(1)
                        tables.append(page_to_text(fetch_html(box_url.format(id=box_id)), page_url, True))
                    except Exception as exc:
                        page_problem = f"tabella prezzi di una giornata non letta ({str(exc)[:60]})"
                if tables:
                    text += "\n\nTABELLE DEI PREZZI PER GIORNATA:\n" + "\n\n".join(tables)
            dates = ", ".join(sorted({e["date_start"] for e in rows} | {e["date_end"] for e in rows}))
            data = ask_json(client, DETAIL_PROMPT.format(today=today.isoformat(), organizer=site["organizer"], dates=dates, text=text))
            if not isinstance(data, dict):
                raise RuntimeError("risposta non valida")
            prices = clean_detail_prices(data.get("prices"))
            notes = data.get("notes") if isinstance(data.get("notes"), str) and data["notes"].strip() else None
            if not prices:
                page_problem = "nessun prezzo trovato"
        except Exception as exc:
            page_problem = str(exc)[:80]
        if page_problem:
            problems.append(f"{label}: {page_problem}")

        for run in consecutive_runs(rows):
            n_days = (date.fromisoformat(run[-1]["date_end"]) - date.fromisoformat(run[0]["date_start"])).days + 1
            daily = [p for p in prices if p["days"] <= 1]
            package = [p for p in prices if n_days > 1 and p["days"] == n_days]
            if n_days > 1 and not daily and package:
                ev = dict(run[0])                                   # solo il pacchetto: un unico evento dal - al
                ev["date_end"] = run[-1]["date_end"]
                ev["url"] = page_url
                states = {x["availability"] for x in run}
                ev["availability"] = states.pop() if len(states) == 1 else "non_indicata"
                ev["prices"] = [{"label": p["label"], "amount_eur": p["amount_eur"]} for p in package]
                ev["notes"] = notes[:200] if notes else None        # la nota dell'elenco viene scartata
                result.append(ev)
                continue
            for ev in run:                                          # prezzo della singola giornata
                ev = dict(ev)
                ev["prices"] = [{"label": p["label"], "amount_eur": p["amount_eur"]} for p in daily
                                if p["date"] in (None, ev["date_start"])]
                ev["notes"] = notes[:200] if (notes and ev["prices"]) else None
                result.append(ev)
    return result, problems, len(order)


def load_previous():
    try:
        with open(OUT, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("events", []), data.get("sources", {})
    except (OSError, ValueError):
        return [], {}


def main():
    today = date.today()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    old_events, old_sources = load_previous()
    client = anthropic.Anthropic()
    events, sources, failures = [], {}, 0

    for site in SITES:
        org = site["organizer"]
        try:
            resp = requests.get(site["url"], headers=HEADERS, timeout=30)
            resp.raise_for_status()
            if resp.encoding and resp.encoding.lower() == "iso-8859-1":
                resp.encoding = resp.apparent_encoding
            text = page_to_text(resp.text, site["url"], site.get("keep_repeats", False), site.get("traffic_light", False))
            raw = extract(client, org, text, today, site.get("hint", ""))
            found = [e for e in (clean_event(x, site, today) for x in raw) if e]
            if not found:
                raise RuntimeError("0 eventi trovati: controlla la pagina o il testo estratto")
            problems, total_pages = [], 0
            if site.get("details"):
                found, problems, total_pages = apply_detail_prices(client, found, site, today)
            events += found
            sources[org] = {"ok": True, "count": len(found), "last_success": now}
            if problems:
                word = "pagina" if len(problems) == 1 else "pagine"
                sources[org]["warning"] = f"Prezzi non letti per {len(problems)} {word} su {total_pages} (ad esempio {problems[0]})."[:300]
                for p in problems:
                    print(f"[ATTENZIONE] {org}: {p}")
            print(f"[OK] {org}: {len(found)} eventi")
        except Exception as exc:  # un sito che fallisce non deve bloccare gli altri
            failures += 1
            kept = []
            for e in old_events:
                if e["organizer"] == org and e["date_end"] >= today.isoformat():
                    kept.append(e)
            events += kept
            sources[org] = {
                "ok": False,
                "error": str(exc)[:200],
                "count": len(kept),
                "last_success": old_sources.get(org, {}).get("last_success"),
            }
            print(f"[ERRORE] {org}: {exc}")

    for e in events:
        e["circuit"] = canonical_circuit(e["circuit"])
        e["notes"] = remove_noise_info(e.get("notes"))
    unique = {}
    for e in events:
        key = (e["organizer"], e["date_start"], e["date_end"], e["circuit"].lower(), (e["event_type"] or "").lower())
        unique[key] = e
    events = sorted(unique.values(), key=lambda e: (e["date_start"], e["organizer"]))

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"updated": now, "sources": sources, "events": events}, f, ensure_ascii=False, indent=1)
    print(f"Salvati {len(events)} eventi in {OUT}")
    if failures == len(SITES):
        sys.exit(1)


if __name__ == "__main__":
    main()
