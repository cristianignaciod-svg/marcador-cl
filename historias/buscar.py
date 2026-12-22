#!/usr/bin/env python3
"""Busca partidos terminados y fechas completas, y deja la lista para render.py.

Lo ejecuta GitHub Actions cada 15 minutos (.github/workflows/historias.yml).
Consulta ESPN directamente (sin caché intermedia) y FotMob para la Primera B.

Escribe:
  historias/pendientes.json  -> lo que hay que dibujar ahora (entrada de render.py)
  historias/cola.json        -> lo listo para enviar a Metricool (lo consume la tarea de Claude)
  historias/publicados.json  -> claves ya procesadas (para no repetir)
  historias/resumenes.json   -> fechas completas ya procesadas
"""
import io, datetime as dt
import json
import os
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
from paises import iso_de, CONMEBOL  # noqa: E402
CL = ZoneInfo("America/Santiago")
ESPN = "https://site.web.api.espn.com/apis/site/v2/sports/soccer/"
LIGAS_PRINCIPALES = ["chi.1", "esp.1", "eng.1", "ger.1", "uefa.champions", "uefa.europa",
                     "conmebol.libertadores", "conmebol.sudamericana", "uefa.nations", "fifa.friendly"]
# Selecciones: Nations League completa; amistosos solo si juega una selección de CONMEBOL.
SELECCIONES = {"uefa.nations", "fifa.friendly"}
POR_DIA = {"uefa.champions", "uefa.europa", "uefa.nations", "fifa.friendly"}
# Solo historias por partido (sin resumen de fecha ni agenda de la mañana)
# Copas nacionales: historia por partido y "Hoy se juega" (sin resumen). Solo partidos donde juega al menos
# un equipo de primera división del país (en rondas tempranas hay cientos de partidos de clubes amateur).
COPAS = {  # código ESPN: ligas de primera del país (para reconocer a sus equipos)
    "chi.copa_chi": ["chi.1", "chi.pb"], "esp.copa_del_rey": ["esp.1"], "esp.super_cup": ["esp.1"],
    "eng.fa": ["eng.1"], "eng.league_cup": ["eng.1"], "ger.dfb_pokal": ["ger.1"], "ita.coppa_italia": ["ita.1"],
    "ita.super_cup": ["ita.1"], "fra.coupe_de_france": ["fra.1"], "arg.copa": ["arg.1"],
    "bra.copa_do_brazil": ["bra.1"],
}
SOLO_HISTORIAS = ["ita.1", "fra.1", "arg.1"] + list(COPAS)
LIGAS = LIGAS_PRINCIPALES + SOLO_HISTORIAS
UA = {"User-Agent": "Mozilla/5.0 (MarcadorCL)", "Accept": "application/json"}
DIAS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
         "septiembre", "octubre", "noviembre", "diciembre"]
CORTOS = {  # nombres cortos en español
    "Manchester City": "Man. City", "Manchester United": "Man. United",
    "Tottenham Hotspur": "Tottenham", "Nottingham Forest": "Nottingham F.",
    "Brighton & Hove Albion": "Brighton", "Wolverhampton Wanderers": "Wolves",
    "Atlético Madrid": "Atlético", "Atlético de Madrid": "Atlético", "Athletic Club": "Athletic",
    "Universidad de Chile": "U. de Chile", "Universidad Católica": "U. Católica",
    "Paris Saint-Germain": "PSG", "Bayern Munich": "Bayern", "Bayern Múnich": "Bayern",
    "Newcastle United": "Newcastle", "AFC Bournemouth": "Bournemouth", "Leeds United": "Leeds",
    "Ipswich Town": "Ipswich", "Coventry City": "Coventry", "West Ham United": "West Ham",
    "Celta Vigo": "Celta", "Deportivo La Coruña": "Deportivo", "Sevilla FC": "Sevilla",
    "Racing Santander": "Racing", "Rayo Vallecano": "Rayo", "Real Betis": "Betis",
    "Borussia Mönchengladbach": "M'gladbach", "Bayer Leverkusen": "Leverkusen", "Eintracht Frankfurt": "Eintracht",
    "Deportes Concepcion": "Deportes Concepción", "Everton CD": "Everton", "Colo Colo": "Colo-Colo",
    "Internazionale": "Inter", "AC Milan": "Milan", "Olympique de Marseille": "Marsella", "Olympique Lyonnais": "Lyon",
}
TERMINADO = {"STATUS_FULL_TIME", "STATUS_FINAL", "STATUS_FINAL_AET", "STATUS_FINAL_PEN",
             "STATUS_END_OF_EXTRATIME", "STATUS_FINAL_AGT"}
NO_SE_JUEGA = {"STATUS_POSTPONED": "Post.", "STATUS_CANCELED": "Canc.", "STATUS_SUSPENDED": "Susp.",
               "STATUS_ABANDONED": "Susp.", "STATUS_DELAYED": "Post."}


DIAG = {"errores": [], "eventos": {}}


def get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)


ESC_SEL = os.path.join(BASE, "escudos", "selecciones-escudos")


def asegurar_escudo_sel(nombre):
    """Baja el escudo oficial de la federación (TheSportsDB) si no está guardado. Devuelve True si existe."""
    from paises import PAISES
    iso = iso_de(nombre)
    if not iso:
        return False
    destino = os.path.join(ESC_SEL, f"{iso}.png")
    if os.path.exists(destino):
        return True
    reg = cargar("escudos_sel.json", {})
    if reg.get(iso, {}).get("intento", "") > (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12)).isoformat():
        return False  # no se encontró hace poco: no insistir en cada pasada
    import time
    fallo_red = False
    for n in PAISES[iso]:
        try:
            time.sleep(3)  # límite de la API gratuita
            q = urllib.parse.quote(n)
            data = get(f"https://www.thesportsdb.com/api/v1/json/123/searchteams.php?t={q}")
        except Exception:
            fallo_red = True  # p. ej. demasiadas consultas: se reintenta en la próxima pasada
            continue
        for t in data.get("teams") or []:
            if t.get("strSport") != "Soccer" or (t.get("strGender") or "Male") != "Male":
                continue
            nt = t.get("strTeam") or ""
            if iso_de(nt) != iso:  # nombre exacto del país (descarta Sub-21, femenino, clubes)
                continue
            liga = (t.get("strLeague") or "") + " " + (t.get("strLeague2") or "")
            if not re.search(r"International|World Cup|Nations|Friendl|Euro|Copa Am|Africa Cup|Asian Cup|Gold Cup|Qualif", liga, re.I):
                continue
            url = t.get("strBadge") or t.get("strTeamBadge")
            if not url:
                continue
            try:
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=12) as r:
                    img = r.read()
            except Exception:
                fallo_red = True
                continue
            if not img.startswith(b"\x89PNG") and not img[:3] == b"\xff\xd8\xff":
                continue
            os.makedirs(ESC_SEL, exist_ok=True)
            open(destino, "wb").write(img)
            reg[iso] = {"equipo": nt, "fuente": url, "liga": liga.strip()}
            guardar("escudos_sel.json", reg)
            return True
    if fallo_red:
        return False
    reg[iso] = {"intento": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes")}
    guardar("escudos_sel.json", reg)
    DIAG.setdefault("sin_escudo_sel", []).append(nombre)
    return False


def cargar(n, defecto):
    p = os.path.join(BASE, n)
    try:
        return json.load(open(p))
    except Exception:
        return defecto


def guardar(n, v):
    json.dump(v, open(os.path.join(BASE, n), "w"), ensure_ascii=False, indent=1)


def slug(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def _copa_relevante(liga, ev):
    """Partido de copa con al menos un equipo de primera división del país."""
    from render import escudo
    try:
        cs = ev["competitions"][0]["competitors"]
    except (KeyError, IndexError):
        return False
    return any(escudo(lp, nombre(c.get("team", {})), solo_propia=True) for c in cs for lp in COPAS[liga])


def escudo_copa(liga, team):
    """Equipos de ascenso o amateur en copas: si no hay escudo guardado, se usa el logo oficial que entrega ESPN."""
    from render import escudo
    n = nombre(team)
    if escudo(liga, n):
        return
    url = team.get("logo") or ((team.get("logos") or [{}])[0]).get("href")
    img = b""
    if url:
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=12) as r:
                img = r.read()
        except Exception:
            img = b""
    if img.startswith(b"\x89PNG"):
        d = os.path.join(BASE, "escudos", "copas-extra")
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, slug(n) + ".png"), "wb").write(img)
        return
    escudo_web(liga, n)  # ESPN no lo tiene: se busca en internet


# ---- búsqueda de escudos en internet (TheSportsDB y Wikipedia) cuando ESPN no tiene el del club ----
PAIS_LIGA = {"esp": ("Spain", "es"), "fra": ("France", "fr"), "eng": ("England", "en"), "ger": ("Germany", "de"),
             "ita": ("Italy", "it"), "arg": ("Argentina", "es"), "bra": ("Brazil", "pt"), "chi": ("Chile", "es")}
UA_WIKI = {"User-Agent": "MarcadorCL/1.0 (https://github.com/cristianignaciod-svg/marcador-cl)"}
FUTBOL = re.compile(r"f[uú]tbol|football|soccer|fu(ss|ß)ball|calcio|futebol|footballeur|club de foot", re.I)


def _nucleo_igual(a, b):
    """La palabra que identifica al club tiene que coincidir (misma regla que render.escudo)."""
    from render import GENERICOS, norm
    da = {t for t in norm(a).split() if t not in GENERICOS and len(t) > 1}
    db = {t for t in norm(b).split() if t not in GENERICOS and len(t) > 1}
    if not da or not db:
        return False
    def pref(x, y):  # "bayonne" ~ "bayonnais": raíz común larga
        k = len(os.path.commonprefix([x, y]))
        return k >= 6 and k >= 0.75 * min(len(x), len(y))
    return any(x == y or (min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x))) or pref(x, y)
               for x in da for y in db)


def _bajar_png(url, headers):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        img = r.read()
    if not (img.startswith(b"\x89PNG") and len(img) > 1500):
        return None
    try:  # descarta logos casi blancos (se pierden sobre el círculo claro de la historia)
        from PIL import Image
        im = Image.open(io.BytesIO(img)).convert("RGBA")
        im.thumbnail((128, 128))
        vis = [p[:3] for p in im.getdata() if p[3] > 128]
        if len(vis) < 300:
            return None
        lum = sum(0.3 * r + 0.59 * g + 0.11 * b for r, g, b in vis) / len(vis)
        if lum > 225:
            return None
    except ImportError:
        pass
    except Exception:
        return None
    return img


def _escudo_sportsdb(n, pais):
    import time
    time.sleep(3)  # límite de la API gratuita
    data = get(f"https://www.thesportsdb.com/api/v1/json/123/searchteams.php?t={urllib.parse.quote(n)}")
    for t in (data or {}).get("teams") or []:
        if t.get("strSport") != "Soccer" or (pais and t.get("strCountry") not in (pais, None, "")):
            continue
        nombres = [t.get("strTeam") or ""] + (t.get("strTeamAlternate") or "").split(",")
        if any(_nucleo_igual(n, x) for x in nombres if x.strip()):
            url = t.get("strBadge") or t.get("strTeamBadge")
            if url:
                img = _bajar_png(url, UA_WEB)
                if img:
                    return img, url, f"TheSportsDB: {t.get('strTeam')}"
    return None


def _escudo_wikipedia(n, lang):
    q = urllib.parse.quote(f"{n} club fútbol" if lang in ("es", "pt") else f"{n} football club")
    req = urllib.request.Request(f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&format=json"
                                 f"&srlimit=5&srsearch={q}", headers=UA_WIKI)
    with urllib.request.urlopen(req, timeout=20) as r:
        res = json.load(r).get("query", {}).get("search", [])
    for it in res:
        titulo = it.get("title", "")
        if not _nucleo_igual(n, titulo):
            continue
        req = urllib.request.Request(f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/"
                                     f"{urllib.parse.quote(titulo.replace(' ', '_'))}", headers=UA_WIKI)
        with urllib.request.urlopen(req, timeout=20) as r:
            sm = json.load(r)
        texto = f"{sm.get('description', '')} {sm.get('extract', '')}"
        orig = (sm.get("originalimage") or {}).get("source", "")
        thumb = (sm.get("thumbnail") or {}).get("source", "")
        # solo escudos: el club tiene que ser de fútbol y la imagen un dibujo (svg/png), no una foto (jpg)
        if not FUTBOL.search(texto) or not orig or orig.lower().endswith((".jpg", ".jpeg")):
            continue
        url = re.sub(r"/\d+px-", "/400px-", thumb) if thumb else orig
        img = _bajar_png(url, UA_WIKI)
        if img:
            return img, url, f"Wikipedia ({lang}): {titulo}"
    return None


def escudo_web(liga, n):
    """Navega por TheSportsDB y Wikipedia buscando el escudo del club. Guarda el hallazgo en escudos_web.json
    (con la fuente) para poder revisarlo. Si no hay coincidencia segura, no guarda nada (salen iniciales)."""
    reg = cargar("escudos_web.json", {})
    s = slug(n)
    if reg.get(s, {}).get("intento", "") > (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)).isoformat():
        return False  # se buscó hace poco y no se encontró
    pais, lang = PAIS_LIGA.get(liga.split(".")[0], (None, "en"))
    hallazgo = None
    for fn, arg in ((_escudo_sportsdb, pais), (_escudo_wikipedia, lang), (_escudo_wikipedia, "en")):
        try:
            hallazgo = fn(n, arg)
        except Exception as ex:
            DIAG.setdefault("escudo_web_error", []).append(f"{n}: {str(ex)[:80]}")
        if hallazgo:
            break
    ahora = dt.datetime.now(dt.timezone.utc).isoformat()
    if not hallazgo:
        reg[s] = {"nombre": n, "liga": liga, "intento": ahora}
        guardar("escudos_web.json", reg)
        DIAG.setdefault("sin_escudo_web", []).append(f"{liga}: {n}")
        return False
    img, url, fuente = hallazgo
    d = os.path.join(BASE, "escudos", "copas-extra")
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, s + ".png"), "wb").write(img)
    reg[s] = {"nombre": n, "liga": liga, "fuente": fuente, "url": url, "fecha": ahora}
    guardar("escudos_web.json", reg)
    DIAG.setdefault("escudo_web", []).append(f"{n} ← {fuente}")
    return True


def _amistoso_conmebol(ev):
    """Amistoso de selección mayor donde juega al menos una selección sudamericana."""
    try:
        cs = ev["competitions"][0]["competitors"]
    except (KeyError, IndexError):
        return False
    isos = [iso_de(c.get("team", {}).get("displayName", "")) or iso_de(c.get("team", {}).get("name", "")) for c in cs]
    return any(i in CONMEBOL for i in isos)


def nombre(team):
    n = team.get("displayName") or team.get("shortDisplayName") or team.get("name", "")
    return CORTOS.get(n, n)


def hora_cl(iso):
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(CL)


def scoreboard(liga, dia):
    try:
        return get(f"{ESPN}{liga}/scoreboard?dates={dia:%Y%m%d}&lang=es&region=cl")
    except Exception as ex:
        print("ESPN falla", liga, dia, ex, file=sys.stderr)
        DIAG["errores"].append(f"ESPN {liga} {dia}: {str(ex)[:120]}")
        return {}


def fase_de(data, ev):
    comp = ev["competitions"][0]
    for n in comp.get("notes", []) + ev.get("notes", []):
        if n.get("headline"):
            # "Juego de Vuelta - Empatados en el global - ..." -> "Vuelta" (el resto va aparte)
            h = n["headline"].split(" - ")[0].strip()
            h = re.sub(r"(?i)^juego de ", "", h)
            return h[:40]
    w = (data.get("week") or ev.get("week") or {}).get("number")
    return f"Fecha {w}" if w else ""


def serie(ev, loc, vis):
    """Penales de definición, marcador global y quién clasifica (solo si aplica)."""
    out = {}
    def num(c, k):
        v = c.get(k)
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None
    pl, pv = num(loc, "shootoutScore"), num(vis, "shootoutScore")
    al, av = num(loc, "aggregateScore"), num(vis, "aggregateScore")
    nl, nv = nombre(loc["team"]), nombre(vis["team"])
    if pl is not None and pv is not None and (pl or pv):
        out["penales"] = [pl, pv]
        out["clasifica"] = nl if pl > pv else nv
    if al is not None and av is not None:
        out["global"] = [al, av]
        if "clasifica" not in out and al != av:
            notas = " ".join(n.get("headline", "") for n in ev["competitions"][0].get("notes", [])).lower()
            if "vuelta" in notas or "2nd leg" in notas or "second leg" in notas:
                out["clasifica"] = nl if al > av else nv
    return out


def validar(p):
    """Revisa una historia antes de publicarla. Devuelve (problemas, historia_limpia).
    - goles por equipo deben coincidir con el marcador (sin contar la tanda de penales)
    - sin nombres vacíos, sin tarjetas repetidas, una doble amarilla no repite la amarilla
    - nadie con dos rojas; penales/global con sentido"""
    prob = []
    q = dict(p)
    for lado, total in (("local", p["gl"]), ("visita", p["gv"])):
        n = sum(1 for g in p.get("goles", []) if g["lado"] == lado)
        if p.get("goles") is not None and n != total and not (n == 0 and total == 0):
            prob.append(f"goles {lado}: {n} en la lista vs {total} en el marcador")
    if any(not g.get("jugador") for g in p.get("goles", [])):
        prob.append("gol sin nombre")
    vistos = set()
    tarj = []
    for t in p.get("tarjetas", []):
        k = (t["jugador"], t["tipo"])
        if not t.get("jugador") or k in vistos:
            prob.append(f"tarjeta repetida o sin nombre: {t}")
            continue
        vistos.add(k)
        tarj.append(t)
    expulsados = {t["jugador"] for t in tarj if t["tipo"] in ("roja", "doble")}
    tarj = [t for t in tarj if not (t["tipo"] == "amarilla" and t["jugador"] in
                                     {x["jugador"] for x in tarj if x["tipo"] == "doble"})]
    if len(expulsados) != len([t for t in tarj if t["tipo"] in ("roja", "doble")]):
        prob.append("jugador con dos expulsiones")
    q["tarjetas"] = tarj
    if p.get("penales") and p["gl"] != p["gv"] and not p.get("global"):
        prob.append("penales con partido no empatado y sin global")
    return prob, q


def detalle(liga, ev):
    comp = ev["competitions"][0]
    lados = {c["team"]["id"]: c["homeAway"] for c in comp["competitors"]}
    lado = lambda tid: "local" if lados.get(str(tid)) == "home" else "visita"
    goles, tarjetas, anulados = [], [], []
    for d in comp.get("details", []):
        quien = (d.get("athletesInvolved") or [{}])[0].get("displayName", "")
        minuto = re.sub(r"'\+", "+", (d.get("clock") or {}).get("displayValue", ""))
        tid = (d.get("team") or {}).get("id")
        if d.get("shootout"):
            continue  # tanda de penales: va aparte, no como goles del partido
        if d.get("scoringPlay"):
            goles.append({"min": minuto, "jugador": quien, "lado": lado(tid),
                          "penal": bool(d.get("penaltyKick")), "autogol": bool(d.get("ownGoal"))})
        elif d.get("redCard"):
            txt = ((d.get("type") or {}).get("text", "")).lower()
            doble = bool(re.search(r"segunda|second|doble|yellow.?red", txt))
            tarjetas.append({"min": minuto, "jugador": quien, "lado": lado(tid), "tipo": "doble" if doble else "roja",
                             "directa": bool(re.search(r"directa|straight", txt))})
        elif d.get("yellowCard"):
            tarjetas.append({"min": minuto, "jugador": quien, "lado": lado(tid), "tipo": "amarilla"})
    # roja de alguien que ya tenía amarilla = segunda amarilla (lo normal), salvo que ESPN diga "directa"
    for t in tarjetas:
        if t["tipo"] == "roja" and t["jugador"] and not t.get("directa"):
            if any(x["tipo"] == "amarilla" and x["jugador"] == t["jugador"] for x in tarjetas):
                t["tipo"] = "doble"
    # segunda amarilla: no repetir esa amarilla
    for t in tarjetas:
        if t["tipo"] == "doble":
            prev = [x for x in tarjetas if x["tipo"] == "amarilla" and x["jugador"] == t["jugador"]]
            if prev:
                t["tipo"] = "doble"
                for x in prev:
                    tarjetas.remove(x)
    # goles anulados por VAR (si ESPN los informa en los eventos clave)
    try:
        s = get(f"{ESPN}{liga}/summary?event={ev['id']}&lang=es&region=cl")
        for k in s.get("keyEvents", []):
            txt = ((k.get("type") or {}).get("text", "") + " " + k.get("text", "")).lower()
            if "var" in txt and re.search(r"anula|disallow|no gol|cancel", txt):
                part = (k.get("participants") or [{}])[0].get("athlete", {}).get("displayName", "")
                motivo = "fuera de juego" if re.search(r"fuera de juego|offside", txt) else (
                    "mano" if re.search(r"mano|handball", txt) else (
                        "falta" if re.search(r"falta|foul", txt) else ""))
                anulados.append({"min": (k.get("clock") or {}).get("displayValue", ""), "jugador": part,
                                 "lado": lado((k.get("team") or {}).get("id")), "motivo": motivo})
        # tarjetas sin nombre en el marcador: buscar el nombre en los eventos clave del resumen
        sin_nombre = [t for t in tarjetas if not t["jugador"]]
        if sin_nombre:
            claves = []
            for k in s.get("keyEvents", []):
                txt = ((k.get("type") or {}).get("text", "") + " " + (k.get("text") or ""))
                if not re.search(r"(?i)amarilla|roja|yellow|red card|tarjeta", txt):
                    continue
                mn = re.sub(r"'\+", "+", (k.get("clock") or {}).get("displayValue", ""))
                part = (k.get("participants") or [{}])[0].get("athlete", {}).get("displayName", "")
                if not part:
                    m = re.search(r"(?:para|a|to|booked:?)\s+([A-ZÁÉÍÓÚÑ][^()]{2,40}?)\s*\(", k.get("text") or "")
                    part = m.group(1).strip() if m else ""
                tecnico = bool(re.search(r"(?i)entrenador|t[eé]cnico|manager|coach|asistente|banco", txt))
                claves.append((mn, lado((k.get("team") or {}).get("id")), part, tecnico))
            usados = {(x["min"], x["lado"], x["jugador"]) for x in tarjetas if x["jugador"]}
            for t in sin_nombre:
                for mn, ld, part, tecnico in claves:
                    if mn != t["min"] or ld != t["lado"]:
                        continue
                    if part and (mn, ld, part) in usados:
                        continue  # ese nombre ya tiene su tarjeta: no repetirlo
                    if part or tecnico:
                        t["jugador"] = part or "Cuerpo técnico"
                        usados.add((mn, ld, t["jugador"]))
                        break
    except Exception as ex:
        print("summary falla", ev["id"], ex, file=sys.stderr)
    # si aun así no hay nombre (suele ser alguien del banco), no se muestra la tarjeta
    tarjetas = [t for t in tarjetas if t["jugador"]]
    vistos, unicas = set(), []
    for t in tarjetas:
        k = (t["min"], t["jugador"], t["lado"], t["tipo"])
        if k not in vistos:
            vistos.add(k)
            unicas.append({x: t[x] for x in ("min", "jugador", "lado", "tipo")})
    tarjetas = unicas
    return goles, tarjetas, [a for a in anulados if a["jugador"]]


# ---------------------------------------------------------------------------
# FotMob: desde el 30-11-2026 su API exige una firma; se leen sus páginas públicas, que traen los mismos datos
# embebidos (__NEXT_DATA__ → props.pageProps).
_FM_PAGINAS = {}
UA_WEB = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
          "Accept": "text/html,application/xhtml+xml", "Accept-Language": "es-CL,es;q=0.9"}


def fm_page(ruta):
    if ruta not in _FM_PAGINAS:
        req = urllib.request.Request("https://www.fotmob.com" + ruta, headers=UA_WEB)
        with urllib.request.urlopen(req, timeout=30) as r:
            h = r.read().decode("utf8", "replace")
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S)
        if not m:
            raise RuntimeError(f"FotMob {ruta}: página sin datos")
        _FM_PAGINAS[ruta] = json.loads(m.group(1)).get("props", {}).get("pageProps", {}) or {}
    return _FM_PAGINAS[ruta]


def fm_league(fm_id):
    """Equivalente a la antigua API leagues?id= (tabla, fixtures, details)."""
    return fm_page(f"/leagues/{fm_id}/overview/liga")


def fm_match(mid):
    """Equivalente a la antigua API matchDetails (general, header, content)."""
    return fm_page(f"/match/{str(mid).replace('fm', '')}")


# Ligas de FotMob que se usan para armar "los partidos del día" (antes salían de matches?date=)
FM_DIA = [273, 9126, 9091, 87, 47, 54, 55, 53, 112, 268, 42, 73, 45, 299, 9806, 114,
          138, 132, 133, 209, 141, 134, 9305]


def _score(m):
    st = m.get("status") or {}
    gl, gv = (m.get("home") or {}).get("score"), (m.get("away") or {}).get("score")
    if gl is None and isinstance(st.get("scoreStr"), str) and "-" in st["scoreStr"]:
        try:
            gl, gv = [int(x) for x in st["scoreStr"].replace(" ", "").split("-")[:2]]
        except ValueError:
            pass
    return gl, gv


def fm_partidos_dia(d):
    """Partidos de FotMob de un día (hora de Chile) en el formato de la antigua API matches?date=."""
    ligas = []
    for lid in FM_DIA:
        try:
            pg = fm_league(lid)
        except Exception as ex:
            DIAG["errores"].append(f"FotMob liga {lid}: {str(ex)[:80]}")
            continue
        det = pg.get("details") or {}
        fx = pg.get("fixtures") or {}
        todos = fx.get("allMatches") if isinstance(fx, dict) else None
        ms = []
        for m in todos or []:
            st = m.get("status") or {}
            try:
                ini = dt.datetime.fromisoformat((st.get("utcTime") or "").replace("Z", "+00:00"))
            except ValueError:
                continue
            if ini.astimezone(CL).date() != d:
                continue
            m2 = json.loads(json.dumps(m))
            gl, gv = _score(m2)
            if gl is not None and (st.get("started") or st.get("finished")):
                m2["home"]["score"], m2["away"]["score"] = gl, gv
            try:
                m2["id"] = int(m2["id"])
                for k in ("home", "away"):
                    m2[k]["id"] = int(m2[k]["id"])
            except (ValueError, KeyError, TypeError):
                pass
            m2["leagueId"] = lid
            ms.append(m2)
        if ms:
            ligas.append({"primaryId": lid, "id": lid, "name": det.get("name"), "ccode": det.get("country"), "matches": ms})
    return {"leagues": ligas}


# Canales en Chile según la guía de TV de FotMob (segunda fuente automática de canales)
CANALES_CL = re.compile(r"TNT|HBO|ESPN|Disney|DSports|DGO|DirecTV|Chilevisi|CHV|TVN|Mega|Canal 13|13C|Fanatiz|Zapping|TV\+|Max\b", re.I)


def tv_fotmob(d):
    """[{local, visita, inicio_utc, canales:[...]}] del día d según fotmob.com/es/tv-guide/cl, solo canales chilenos."""
    try:
        g = (fm_page("/es/tv-guide/cl").get("fallback") or {}).get("tvguide-groups:cl") or {}
    except Exception as ex:
        DIAG["errores"].append(f"guía TV FotMob: {str(ex)[:80]}")
        return []
    out = []
    for grupo in g.get(d.strftime("%Y%m%d")) or []:
        for m in grupo.get("matches") or []:
            can = []
            for c in m.get("channels") or []:
                n = (c.get("name") or "").strip()
                if n and CANALES_CL.search(n):
                    n = {"HBO MAX": "HBO Max", "ChileVisión": "Chilevisión"}.get(n, n)
                    if n not in can:
                        can.append(n)
            if can:
                out.append({"local": (m.get("home") or {}).get("name", ""), "visita": (m.get("away") or {}).get("name", ""),
                            "inicio_utc": m.get("utcTime"), "canales": can, "liga": grupo.get("leagueId")})
    return out


def fotmob_detalle(mid):
    """Goles, tarjetas y anulados por VAR desde FotMob (matchDetails)."""
    data = fm_match(mid)
    evs = (((data.get("content") or {}).get("matchFacts") or {}).get("events") or {}).get("events") or []
    goles, tarjetas, anulados = [], [], []
    for e in evs:
        t = e.get("type")
        lado = "local" if e.get("isHome") else "visita"
        quien = (e.get("player") or {}).get("name") or e.get("nameStr") or e.get("fullName") or ""
        base = e.get("time")
        extra = e.get("overloadTime")
        minuto = f"{base}+{extra}'" if extra else f"{base}'"
        if e.get("isPenaltyShootoutEvent"):
            continue
        txt = json.dumps(e, ensure_ascii=False).lower()
        if t == "Goal":
            if re.search(r"cancel|disallow|anulad", txt):
                anulados.append({"min": minuto, "jugador": quien, "lado": lado, "motivo": ""})
                continue
            desc = str(e.get("goalDescription") or "").lower()
            goles.append({"min": minuto, "jugador": quien, "lado": lado,
                          "penal": "penal" in desc or "penalty" in desc, "autogol": bool(e.get("ownGoal"))})
        elif t == "Card":
            c = str(e.get("card") or "").lower()
            tipo = "doble" if "yellowred" in c else ("roja" if "red" in c else "amarilla")
            tarjetas.append({"min": minuto, "jugador": quien, "lado": lado, "tipo": tipo})
        elif t == "VAR" and re.search(r"goal.?cancel|disallow|anulad|no.?goal", txt):
            anulados.append({"min": minuto, "jugador": quien, "lado": lado, "motivo": ""})
    for t in [x for x in tarjetas if x["tipo"] == "doble"]:
        for x in [y for y in tarjetas if y["tipo"] == "amarilla" and y["jugador"] == t["jugador"]]:
            tarjetas.remove(x)
    return goles, tarjetas, anulados, data


FM_LIGA = {"esp.1": 87, "eng.1": 47, "ger.1": 54, "chi.1": 273, "chi.pb": 9126, "uefa.champions": 42, "uefa.europa": 73}
CON_TABLA = set(FM_LIGA)


def _stat(entry, *nombres):
    """Lee una estadística de ESPN por su nombre exacto (p. ej. "points"), sin confundir abreviaturas."""
    stats = entry.get("stats", [])
    for st in stats:
        if st.get("name") in nombres:
            try:
                return int(float(st.get("value")))
            except (TypeError, ValueError):
                pass
    for st in stats:
        if st.get("type") in nombres:
            try:
                return int(float(st.get("value")))
            except (TypeError, ValueError):
                pass
    return None


def tabla_espn(liga):
    data = get(f"https://site.web.api.espn.com/apis/v2/sports/soccer/{liga}/standings?lang=es&region=cl")
    grupos = data.get("children") or [data]
    entradas = []
    for g in grupos:
        entradas += (g.get("standings") or {}).get("entries", [])
    filas = []
    for e in entradas:
        filas.append({"equipo": nombre(e.get("team", {})), "pj": _stat(e, "gamesPlayed", "gamesplayed"),
                      "dg": _stat(e, "pointDifferential", "pointdifferential"), "pts": _stat(e, "points"),
                      "pos": _stat(e, "rank")})
    filas = [f for f in filas if f["pts"] is not None]
    filas.sort(key=lambda f: (f["pos"] if f["pos"] else 99, -f["pts"]))
    for i, f in enumerate(filas):
        f["pos"] = f["pos"] or i + 1
    return filas


def _buscar_tabla(obj):
    """Encuentra en el JSON de FotMob la lista de filas de la tabla general."""
    if isinstance(obj, list) and obj and isinstance(obj[0], dict) and "pts" in obj[0] and "name" in obj[0]:
        return obj
    if isinstance(obj, dict):
        if "all" in obj and isinstance(obj["all"], list) and obj["all"] and "pts" in obj["all"][0]:
            return obj["all"]
        for v in obj.values():
            r = _buscar_tabla(v)
            if r:
                return r
    if isinstance(obj, list):
        for v in obj:
            r = _buscar_tabla(v)
            if r:
                return r
    return None


def tabla_fotmob(liga):
    data = fm_league(FM_LIGA[liga])
    filas = _buscar_tabla(data.get("table", data)) or []
    out = []
    for i, f in enumerate(filas):
        dg = f.get("goalConDiff")
        if dg is None and isinstance(f.get("scoresStr"), str) and "-" in f["scoresStr"]:
            a, b = f["scoresStr"].split("-")[:2]
            dg = int(a) - int(b)
        out.append({"equipo": f.get("shortName") or f.get("name"), "largo": f.get("name") or "",
                    "pj": f.get("played"), "dg": dg,
                    "pts": f.get("pts"), "pos": f.get("idx") or i + 1})
    return out


def tabla_verificada(liga):
    """Tabla de posiciones comparada entre ESPN y FotMob. Devuelve (filas, problema).
    Primera B: solo FotMob (ESPN no la cubre)."""
    try:
        fm = tabla_fotmob(liga)
    except Exception as ex:
        fm, DIAG["errores"] = [], DIAG["errores"] + [f"tabla FotMob {liga}: {str(ex)[:100]}"]
    if liga == "chi.pb":
        return (fm, None) if fm else (None, "FotMob sin tabla")
    try:
        es = tabla_espn(liga)
    except Exception as ex:
        es, DIAG["errores"] = [], DIAG["errores"] + [f"tabla ESPN {liga}: {str(ex)[:100]}"]
    if not es or not fm:
        return None, "falta una de las dos tablas"
    if len(es) != len(fm):
        return None, f"cantidad de equipos distinta ESPN {len(es)} / FotMob {len(fm)}"
    libres = list(fm)
    for f in es:
        puntos = [(max(_parecido(x["equipo"] or "", f["equipo"]), _parecido(x.get("largo", ""), f["equipo"])), i)
                  for i, x in enumerate(libres)]
        mejor = max(puntos, default=(0, None))
        if mejor[0] < 0.6:
            return None, f"{f['equipo']} no está en FotMob"
        g = libres.pop(mejor[1])
        if (g["pts"], g["pj"]) != (f["pts"], f["pj"]):
            return None, f"{f['equipo']}: ESPN {f['pts']} pts/{f['pj']} PJ, FotMob {g['pts']} pts/{g['pj']} PJ"
    return es, None


# ---------------------------------------------------------------------------
# Tablas de posiciones para la página web (historias/tablas.json)
# Solo se guarda una tabla cuando ESPN y FotMob coinciden en puntos y partidos jugados de todos los equipos.
# Si no coinciden, la página sigue mostrando la última tabla verificada y avisa que se está confirmando.
WEB_TABLAS = [  # (liga ESPN, id FotMob, nombre)
    ("chi.1", 273, "Liga de Primera"), ("chi.pb", 9126, "Primera B"),
    ("esp.1", 87, "LaLiga"), ("eng.1", 47, "Premier League"), ("ger.1", 54, "Bundesliga"), ("ita.1", 55, "Serie A"),
    ("fra.1", 53, "Ligue 1"), ("arg.1", 112, "Liga Profesional"), ("bra.1", 268, "Brasileirão"),
    ("uefa.champions", 42, "Champions League"), ("uefa.europa", 73, "Europa League"),
]


def _web_espn(liga):
    data = get(f"https://site.web.api.espn.com/apis/v2/sports/soccer/{liga}/standings?lang=es&region=cl")
    grupos = []
    for g in (data.get("children") or [data]):
        filas = []
        for e in (g.get("standings") or {}).get("entries", []):
            t = e.get("team", {})
            nota = e.get("note") or {}
            logo = (t.get("logos") or [{}])[0].get("href")
            filas.append({"equipo": nombre(t), "largo": t.get("displayName") or "", "logo": logo,
                          "pos": _stat(e, "rank"), "pj": _stat(e, "gamesPlayed"), "g": _stat(e, "wins"),
                          "e": _stat(e, "ties"), "p": _stat(e, "losses"), "gf": _stat(e, "pointsFor"),
                          "gc": _stat(e, "pointsAgainst"), "dg": _stat(e, "pointDifferential"),
                          "pts": _stat(e, "points"), "zona": nota.get("description"), "color": nota.get("color")})
        filas = [f for f in filas if f["pts"] is not None]
        if not filas:
            continue
        filas.sort(key=lambda f: (f["pos"] or 99, -f["pts"]))
        for i, f in enumerate(filas):
            f["pos"] = f["pos"] or i + 1
            if f["color"] and not f["color"].startswith("#"):
                f["color"] = "#" + f["color"]
        grupos.append({"nombre": g.get("name") or "", "filas": filas})
    return grupos


def _web_fotmob(fm_id):
    data = fm_league(fm_id)
    grupos = []

    def fila(f, i):
        gf = gc = None
        if isinstance(f.get("scoresStr"), str) and "-" in f["scoresStr"]:
            try:
                gf, gc = [int(x) for x in f["scoresStr"].split("-")[:2]]
            except ValueError:
                pass
        dg = f.get("goalConDiff")
        if dg is None and gf is not None:
            dg = gf - gc
        return {"equipo": f.get("shortName") or f.get("name"), "largo": f.get("name") or "",
                "logo": f"https://images.fotmob.com/image_resources/logo/teamlogo/{f.get('id')}_small.png" if f.get("id") else None,
                "pos": f.get("idx") or i + 1, "pj": f.get("played"), "g": f.get("wins"), "e": f.get("draws"),
                "p": f.get("losses"), "gf": gf, "gc": gc, "dg": dg, "pts": f.get("pts"),
                "zona": None, "color": f.get("qualColor")}

    def recorrer(obj, nombre_g=""):
        if isinstance(obj, dict):
            nm = obj.get("leagueName") or obj.get("name") or nombre_g
            t = obj.get("table")
            if isinstance(t, dict) and isinstance(t.get("all"), list) and t["all"] and "pts" in t["all"][0]:
                grupos.append({"nombre": nm if isinstance(nm, str) else "", "filas": [fila(f, i) for i, f in enumerate(t["all"])]})
                return
            for k, v in obj.items():
                if k in ("legend", "teamForm", "form", "xg", "home", "away"):
                    continue
                recorrer(v, nm if isinstance(nm, str) else nombre_g)
        elif isinstance(obj, list):
            for v in obj:
                recorrer(v, nombre_g)

    recorrer(data.get("table", data))
    if not grupos:
        filas = _buscar_tabla(data.get("table", data)) or []
        if filas:
            grupos = [{"nombre": "", "filas": [fila(f, i) for i, f in enumerate(filas)]}]
    return grupos


def _web_cruzar(es, fm):
    """Cada equipo de ESPN tiene que aparecer en FotMob con los mismos puntos y partidos jugados."""
    pool = [f for g in fm for f in g["filas"]]
    n_es = sum(len(g["filas"]) for g in es)
    if not n_es:
        return "ESPN sin tabla"
    for g in es:
        for f in g["filas"]:
            cands = [x for x in pool
                     if max(_parecido(x["equipo"] or "", f["equipo"]), _parecido(x["largo"], f["equipo"]),
                            _parecido(x["largo"], f["largo"])) >= 0.6]
            if not cands:
                # nombre muy distinto entre fuentes (ej. "FC Cologne" / "1. FC Köln"): se acepta si en FotMob
                # existe la misma fila (posición, puntos, partidos y diferencia de gol idénticos)
                cands = [x for x in pool if (x["pos"], x["pts"], x["pj"], x["dg"]) == (f["pos"], f["pts"], f["pj"], f["dg"])]
            if not cands:
                return f"{f['equipo']} no aparece en FotMob"
            if not any((x["pts"], x["pj"]) == (f["pts"], f["pj"]) for x in cands):
                x = cands[0]
                return f"{f['equipo']}: ESPN {f['pts']} pts/{f['pj']} PJ, FotMob {x['pts']} pts/{x['pj']} PJ"
    return None


def actualizar_tablas_web(ahora):
    actual = cargar("tablas.json", {})
    ligas = actual.get("ligas", {})
    cambio = False
    for liga, fm_id, nom in WEB_TABLAS:
        prev = ligas.get(liga, {})
        es = fm = None
        try:
            fm = _web_fotmob(fm_id)
        except Exception as ex:
            DIAG["errores"].append(f"tabla web FotMob {liga}: {str(ex)[:100]}")
        if liga != "chi.pb":
            try:
                es = _web_espn(liga)
            except Exception as ex:
                DIAG["errores"].append(f"tabla web ESPN {liga}: {str(ex)[:100]}")
        if liga == "chi.pb":  # ESPN no cubre la Primera B: solo FotMob (igual que en los resúmenes)
            grupos, prob, fuentes = (fm, None, ["FotMob"]) if fm else (None, "FotMob sin tabla", [])
        elif es and fm:
            grupos, prob, fuentes = es, _web_cruzar(es, fm), ["ESPN", "FotMob"]
        else:
            grupos, prob, fuentes = None, "falta una de las dos fuentes", []
        nuevo = dict(prev)
        nuevo["nombre"] = nom
        if grupos and not prob:
            # colores/zonas: si ESPN no los trae, se toman de FotMob
            if fm and liga != "chi.pb":
                pool = [x for g in fm for x in g["filas"]]
                for g in grupos:
                    for f in g["filas"]:
                        if not f["color"]:
                            m = max(pool, key=lambda x: max(_parecido(x["largo"], f["largo"]), _parecido(x["equipo"] or "", f["equipo"])), default=None)
                            if m:
                                f["color"] = m["color"]
            if grupos != prev.get("grupos"):
                nuevo["grupos"] = grupos
                nuevo["actualizado"] = ahora.isoformat(timespec="minutes")
            nuevo["fuentes"] = fuentes
            nuevo.pop("pendiente", None)
        else:
            if prob:
                nuevo["pendiente"] = prob
            DIAG.setdefault("tablas_web", {})[liga] = prob
        if nuevo != prev:
            ligas[liga] = nuevo
            cambio = True
    if cambio or "ligas" not in actual:
        guardar("tablas.json", {"ligas": ligas, "orden": [l for l, _, _ in WEB_TABLAS]})


def paginas_tabla(n):
    return 1 if n <= 20 else -(-n // 18)


def tabla_para_resumen(liga, clave, ahora, espera, max_espera=24 * 60):
    """Devuelve (tabla|None, esperar). Todo resumen sale con tabla: espera a que ESPN y FotMob coincidan
    (hasta 24 h; pasado eso, el resumen va igual a aprobación pero marcado "sin tabla")."""
    if liga not in CON_TABLA:
        return None, False
    k = "tabla:" + clave
    # desempate manual: si una tercera fuente confirmó a ESPN, se usa la tabla de ESPN
    if espera.get("usar_espn:" + clave):
        try:
            filas = tabla_espn(liga)
            if filas:
                espera.pop("usar_espn:" + clave, None)
                espera.pop(k, None)
                return filas, False
        except Exception:
            pass
    filas, prob = tabla_verificada(liga)
    if filas:
        espera.pop(k, None)
        return filas, False
    DIAG.setdefault("tablas", {})[clave] = prob
    desde = dt.datetime.fromisoformat(espera.setdefault(k, ahora.isoformat(timespec="seconds")))
    if ahora - desde < dt.timedelta(minutes=max_espera):
        return None, True
    espera.pop(k, None)
    DIAG.setdefault("sin_tabla", []).append(f"{clave}: {prob}")
    return None, False  # 24 h sin coincidencia: va a aprobación sin tabla (el aviso lo indica)


def fase_pb(rnd):
    """Nombre de la ronda de FotMob en español ("Promotion Play-offs - 1st Round" → "Liguilla · Cuartos de final")."""
    rnd = str(rnd or "").strip()
    if not rnd:
        return ""
    if rnd.isdigit():
        return f"Fecha {rnd}"
    r = rnd.lower()
    if "play" in r or "promotion" in r or "liguilla" in r:
        if re.search(r"1st|quarter|cuartos", r):
            return "Liguilla · Cuartos de final"
        if re.search(r"2nd|semi", r):
            return "Liguilla · Semifinal"
        if re.search(r"3rd|final", r):
            return "Liguilla · Final"
        return "Liguilla de Ascenso"
    if "final" in r:
        return "Final"
    return rnd


def primera_b_resumen(hoy, ahora, resumenes, pendientes, cola, espera):
    """Resumen de fecha de la Primera B (FotMob): bloque de días seguidos con todos los partidos terminados."""
    partidos = []
    for k in range(-5, 4):
        d = hoy + dt.timedelta(days=k)
        try:
            data = fm_data(d)
        except Exception as ex:
            print("FotMob falla", d, ex, file=sys.stderr)
            return
        for lg in data.get("leagues", []):
            if lg.get("primaryId") != 9126:
                continue
            for m in lg.get("matches", []):
                st = m.get("status", {})
                partidos.append({"id": m["id"], "inicio": hora_cl(st.get("utcTime") or m.get("time")),
                                 "local": m["home"]["name"], "visita": m["away"]["name"],
                                 "gl": m["home"].get("score"), "gv": m["away"].get("score"),
                                 "fin": bool(st.get("finished")), "canc": bool(st.get("cancelled"))})
    partidos.sort(key=lambda m: m["inicio"])
    bloques, actual, ult = [], [], None
    for m in partidos:
        d = m["inicio"].date()
        if ult and (d - ult).days >= 2:
            bloques.append(actual)
            actual = []
        actual.append(m)
        ult = d
    if actual:
        bloques.append(actual)
    for b in bloques:
        jugados = [m for m in b if m["fin"] and not m["canc"]]
        if len(jugados) < 2 or not all(m["fin"] or m["canc"] for m in b):
            continue
        ini, fin = b[0]["inicio"].date(), max(m["inicio"].date() for m in jugados)
        if (hoy - fin).days > 1:
            continue
        clave = f"chi.pb:{ini.isoformat()}"
        if clave in resumenes:
            continue
        fase = ""
        try:
            raw = fm_match(jugados[-1]['id'])
            rnd = (raw.get("general") or {}).get("matchRound")
            fase = fase_pb(rnd)
        except Exception:
            pass
        if fase and f"chi.pb:{fase.lower().replace(' ', '-')}" in resumenes:
            resumenes.add(clave)
            continue
        filas = []
        for m in b:
            f = {"dia": f"{DIAS[m['inicio'].weekday()]} {m['inicio'].day}", "local": m["local"], "visita": m["visita"]}
            if m["canc"] or not m["fin"]:
                f["estado"] = "Susp."
            else:
                f["gl"], f["gv"] = int(m["gl"]), int(m["gv"])
            filas.append(f)
        rango = (f"{ini.day} al {fin.day} de {MESES[fin.month - 1]}" if ini.month == fin.month
                 else f"{ini.day} de {MESES[ini.month - 1]} al {fin.day} de {MESES[fin.month - 1]}")
        rid = f"chipb-{ini:%Y%m%d}"
        tabla, esperar = tabla_para_resumen("chi.pb", clave, ahora, espera)
        if esperar:
            continue
        r = {"tipo": "resumen", "id": rid, "liga": "chi.pb", "fase": fase, "fecha": fin.isoformat(),
             "rango": rango, "partidos": filas}
        if tabla:
            r["tabla"] = tabla
        pendientes.append(r)
        resumenes.add(clave)
        cola.append({"tipo": "resumen", "clave": clave, "creado": ahora.isoformat(timespec="seconds"),
                     "archivos": [f"historias/img/{fin.isoformat()}/{rid}-{i + 1}.png" for i in range(1 + (paginas_tabla(len(tabla)) if tabla else 0))],
                     "titulo": f"Primera B {fase or rango}", "liga": "chi.pb", "fase": fase, "rango": rango,
                     "partidos": filas, "enviado": False})


def primera_b(dias):
    """Primera B desde FotMob (solo marcador). Devuelve lista de partidos terminados."""
    out = []
    for d in dias:
        try:
            data = fm_data(d)
        except Exception as ex:
            print("FotMob falla", d, ex, file=sys.stderr)
            continue
        for lg in data.get("leagues", []):
            if lg.get("primaryId") != 9126:
                continue
            for m in lg.get("matches", []):
                st = m.get("status", {})
                if not st.get("finished") or st.get("cancelled"):
                    continue
                gl, gv = m["home"].get("score"), m["away"].get("score")
                if gl is None or gv is None:
                    continue
                inicio = hora_cl(st.get("utcTime") or m.get("time"))
                out.append({"id": f"fm{m['id']}", "local": m["home"]["name"], "visita": m["away"]["name"],
                            "gl": int(gl), "gv": int(gv), "inicio": inicio, "fase": ""})
    return out


TV_DEFECTO = {"chi.1": "TNT Sports Premium · HBO Max", "chi.pb": "TNT Sports · HBO Max",
              "esp.1": "DSports o ESPN", "eng.1": "ESPN · Disney+ Premium",
              "uefa.champions": "ESPN · Disney+ Premium", "uefa.europa": "ESPN · Disney+ Premium",
              "conmebol.libertadores": "ESPN · Disney+ Premium", "conmebol.sudamericana": "ESPN · Disney+ Premium · DSports",
              "uefa.nations": "ESPN · Disney+ Premium", "fifa.friendly": "",
              "ger.1": "Disney+ Premium", "ita.1": "ESPN · Disney+ Premium", "fra.1": "Disney+ Premium",
              "arg.1": "ESPN · Disney+ Premium"}
# Solo el fútbol chileno tiene un canal seguro sin confirmar (TNT Sports tiene los derechos hasta 2033).
# En el resto, si ninguna fuente lo confirma, se muestra "Por confirmar" en vez de adivinar.
TV_DEFECTO = {k: (v if k in ("chi.1", "chi.pb") else "Por confirmar") for k, v in TV_DEFECTO.items()}
TV_DEFECTO["chi.copa_chi"] = "TNT Sports Premium · HBO Max"
CHILENOS_AG = {"chi.1", "chi.pb", "chi.copa_chi"}
# "Hoy se juega" muestra las mismas ligas que tienen historia por partido
ORDEN_AGENDA = ["chi.1", "chi.pb", "chi.copa_chi", "fifa.friendly", "conmebol.libertadores", "conmebol.sudamericana",
                "uefa.champions", "uefa.europa", "esp.1", "esp.copa_del_rey", "esp.super_cup", "eng.1", "eng.fa",
                "eng.league_cup", "ita.1", "ita.coppa_italia", "ita.super_cup", "ger.1", "ger.dfb_pokal", "fra.1",
                "fra.coupe_de_france", "arg.1", "arg.copa", "bra.copa_do_brazil", "uefa.nations"]


def _parecido(a, b):
    a, b = slug(a), slug(b)
    return bool(a and b) and (a in b or b in a or a.split("-")[0] == b.split("-")[0])


def _familias(tv):
    t = (tv or "").upper()
    return {f for f, pat in (("TNT", "TNT"), ("HBO", "HBO"), ("ESPN", "ESPN"), ("DISNEY", "DISNEY"), ("DSPORTS", "DSPORTS"),
                             ("DGO", "DGO"), ("DIRECTV", "DIRECTV"), ("CHV", "CHILEVISI"), ("CHV", "CHV"), ("TVN", "TVN"),
                             ("MEGA", "MEGA"), ("13", "CANAL 13"), ("FANATIZ", "FANATIZ")) if pat in t}


def canales_combinados(d, canales=None):
    """Canales del día cruzando dos fuentes independientes:
    RedGol + segunda fuente (canales_hoy.json, revisión diaria) y la guía de TV de Chile de FotMob (cada pasada).
    Si coinciden o solo una informa → se usa; si se contradicen → queda fuera (se muestra "Por confirmar")."""
    canales = canales if canales is not None else cargar("canales_hoy.json", {})
    rg = canales.get("partidos", []) if canales.get("fecha") == d.isoformat() else []
    fm = tv_fotmob(d)
    usados, out, conflictos = set(), [], []

    def par(a, b):
        return min(max(_parecido(a.get("local", ""), b.get("local", "")), 1.0 if _mismo_equipo(a.get("local", ""), b.get("local", "")) else 0),
                   max(_parecido(a.get("visita", ""), b.get("visita", "")), 1.0 if _mismo_equipo(a.get("visita", ""), b.get("visita", "")) else 0))
    for r in rg:
        mejor, j = 0.0, None
        for i, f in enumerate(fm):
            if i in usados:
                continue
            pp = max(par(r, f), par(r, {"local": f["visita"], "visita": f["local"]}))
            if pp >= 0.6 and pp > mejor:
                mejor, j = pp, i
        if j is None:
            out.append({**r, "fuentes": "redgol"})
            continue
        usados.add(j)
        f = fm[j]
        if _familias(r.get("tv")) & _familias(" ".join(f["canales"])):
            out.append({**r, "fuentes": "redgol+fotmob"})
        else:
            conflictos.append(f"{r.get('local')}-{r.get('visita')}: RedGol {r.get('tv')} / FotMob {', '.join(f['canales'])}")
    for i, f in enumerate(fm):
        if i not in usados:
            out.append({"local": f["local"], "visita": f["visita"], "tv": " · ".join(f["canales"]), "fuentes": "fotmob"})
    DIAG["canales"] = {"redgol": len(rg), "fotmob": len(fm), "conflictos": conflictos + [
        f"{c.get('local')}-{c.get('visita')}: {c.get('detalle')}" for c in canales.get("conflictos", [])]}
    return out


def guardar_canales_auto(ahora):
    """Canales combinados de hoy y mañana para la página (historias/canales_auto.json)."""
    dias = {}
    for k in (0, 1):
        d = ahora.date() + dt.timedelta(days=k)
        dias[d.isoformat()] = [{"local": c["local"], "visita": c["visita"], "tv": c["tv"], "fuentes": c["fuentes"]}
                               for c in canales_combinados(d) if c.get("tv")]
    nuevo = {"dias": dias}
    if cargar("canales_auto.json", {}) != nuevo:
        guardar("canales_auto.json", nuevo)


def agenda_del_dia(ahora, publicados, pendientes, cola):
    """Historia de la mañana 'Hoy se juega' con hora de Chile y canal.
    Sale entre 09:20 y 12:00; espera hasta las 10:15 a que exista canales_hoy.json de hoy."""
    hoy = ahora.date()
    clave = f"agenda:{hoy.isoformat()}"
    if clave in publicados or not (dt.time(9, 20) <= ahora.time() <= dt.time(12, 0)):
        return
    canales = cargar("canales_hoy.json", {})
    if canales.get("fecha") != hoy.isoformat() and ahora.time() < dt.time(10, 15):
        return
    tv_hoy = canales_combinados(hoy, canales)

    def canal(liga, loc, vis):
        # _parecido devuelve un puntaje 0..1: se exige parecido real en ambos equipos y se toma el mejor
        mejor, tv = 0.0, None
        for c in tv_hoy:
            pl, pv = _parecido(c.get("local", ""), loc), _parecido(c.get("visita", ""), vis)
            if min(pl, pv) >= 0.6 and pl + pv > mejor:
                mejor, tv = pl + pv, c.get("tv")
        return tv or TV_DEFECTO.get(liga, "Por confirmar")

    def entrada(loc, vis):
        mejor, idx = 0.0, None
        for i, c in enumerate(tv_hoy):
            pl, pv = _parecido(c.get("local", ""), loc), _parecido(c.get("visita", ""), vis)
            if min(pl, pv) >= 0.6 and pl + pv > mejor:
                mejor, idx = pl + pv, i
        return idx

    grupos = {}
    for liga in LIGAS:  # mismas ligas que las historias (principales + solo historias)
        vistos = set()
        for k in (0, 1):
            for ev in scoreboard(liga, hoy + dt.timedelta(days=k)).get("events", []):
                h = hora_cl(ev["date"])
                if h.date() != hoy or ev["id"] in vistos:
                    continue
                if ev["status"]["type"].get("name") in NO_SE_JUEGA:
                    continue
                if liga == "fifa.friendly" and not _amistoso_conmebol(ev):
                    continue
                if liga in COPAS and not _copa_relevante(liga, ev):
                    continue
                if liga in COPAS:
                    for x in ev["competitions"][0]["competitors"]:
                        escudo_copa(liga, x.get("team", {}))
                vistos.add(ev["id"])
                c = ev["competitions"][0]
                lo = nombre(next(x for x in c["competitors"] if x["homeAway"] == "home")["team"])
                vi = nombre(next(x for x in c["competitors"] if x["homeAway"] == "away")["team"])
                grupos.setdefault(liga, []).append({"h": h, "hora": f"{h:%H:%M}", "local": lo, "visita": vi,
                                                    "tv": canal(liga, lo, vi)})
    try:
        data = fm_data(hoy)
        for lg in data.get("leagues", []):
            if lg.get("primaryId") != 9126:
                continue
            for m in lg.get("matches", []):
                st = m.get("status", {})
                if st.get("cancelled"):
                    continue
                h = hora_cl(st.get("utcTime") or m.get("time"))
                if h.date() != hoy:
                    continue
                lo, vi = m["home"]["name"], m["away"]["name"]
                grupos.setdefault("chi.pb", []).append({"h": h, "hora": f"{h:%H:%M}", "local": lo, "visita": vi,
                                                        "tv": canal("chi.pb", lo, vi)})
    except Exception as ex:
        print("FotMob agenda falla", ex, file=sys.stderr)
    if not grupos:
        publicados.add(clave)
        return
    # doble chequeo de canales antes de publicar:
    # 1) cada canal verificado se asigna a un solo partido (si dos partidos toman el mismo, ambos vuelven al canal habitual)
    # 2) TNT/HBO Max solo transmiten fútbol chileno: si aparecen en otra liga, se descarta
    # 3) el canal final de cada partido tiene que ser el de su fila en canales_hoy.json (o el habitual de la liga)
    usos = {}
    for liga, ps in grupos.items():
        for m in ps:
            i = entrada(m["local"], m["visita"])
            m["_i"] = i
            if i is not None:
                usos.setdefault(i, []).append(f"{m['local']}-{m['visita']}")
    chequeo = []
    for liga, ps in grupos.items():
        for m in ps:
            i = m.pop("_i")
            if i is not None and len(usos[i]) > 1:
                chequeo.append(f"canal de {tv_hoy[i]['local']}-{tv_hoy[i]['visita']} calzaba con {usos[i]}")
                m["tv"] = TV_DEFECTO.get(liga, "Por confirmar")
            elif i is not None and m["tv"] != (tv_hoy[i].get("tv") or TV_DEFECTO.get(liga, "Por confirmar")):
                chequeo.append(f"{m['local']}-{m['visita']}: canal no coincide con la fuente")
                m["tv"] = tv_hoy[i].get("tv") or TV_DEFECTO.get(liga, "Por confirmar")
            if liga not in CHILENOS_AG and re.search(r"TNT|HBO", m["tv"] or "", re.I):
                chequeo.append(f"{m['local']}-{m['visita']} ({liga}) salía por {m['tv']}")
                m["tv"] = TV_DEFECTO.get(liga, "Por confirmar")
    sin_usar = [f"{c.get('local')}-{c.get('visita')}" for i, c in enumerate(tv_hoy) if i not in usos]
    DIAG["agenda"] = {"corregidos": chequeo, "canales_sin_partido": sin_usar}
    gr = []
    for liga in ORDEN_AGENDA:
        if liga in grupos:
            ps = sorted(grupos[liga], key=lambda m: m["h"])
            for m in ps:
                del m["h"]
            gr.append({"liga": liga, "partidos": ps})
    aid = f"agenda-{hoy.isoformat()}"
    pendientes.append({"tipo": "agenda", "id": aid, "fecha": hoy.isoformat(), "grupos": gr})
    publicados.add(clave)
    sys.path.insert(0, BASE)
    from render import paginas_agenda
    n = len(paginas_agenda(gr))
    total = sum(len(g["partidos"]) for g in gr)
    cola.append({"tipo": "historia", "clave": clave, "creado": ahora.isoformat(timespec="seconds"),
                 "archivos": [f"historias/img/{hoy.isoformat()}/{aid}-{i + 1}.png" for i in range(n)],
                 "titulo": f"Hoy se juega ({total} partidos)", "liga": "agenda", "enviado": False})


_FM_CACHE = {}


def _correcciones():
    try:
        c = json.load(open(os.path.join(BASE, "correcciones.json"))).get("partidos", [])
    except Exception:
        return []
    hoy = dt.datetime.now(CL).date().isoformat()
    return [x for x in c if x.get("hasta", "9999") >= hoy]


def _es_corregido(m, c):
    lo, vi = (m.get("home") or {}).get("name", ""), (m.get("away") or {}).get("name", "")
    ok = lambda a, b: _parecido(a, b) >= 0.8
    return (ok(lo, c["local"]) and ok(vi, c["visita"])) or (ok(lo, c["visita"]) and ok(vi, c["local"]))


_FM_RAW = {}


def fm_data(d):
    """Partidos de FotMob de un día, con las correcciones manuales aplicadas (historias/correcciones.json):
    un partido con fecha mal cargada se saca del día equivocado y se agrega al día correcto con la hora oficial."""
    def bajar(f):
        if f not in _FM_RAW:
            _FM_RAW[f] = fm_partidos_dia(f)
        return _FM_RAW[f]
    data = json.loads(json.dumps(bajar(d)))
    for c in _correcciones():
        inicio = dt.datetime.fromisoformat(c["inicio_utc"].replace("Z", "+00:00"))
        dia_ok = inicio.astimezone(CL).date()
        nuevo = inicio.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for lg in data.get("leagues", []):  # sacar del día equivocado
            lg["matches"] = [m for m in lg.get("matches", []) if not (_es_corregido(m, c) and dia_ok != d)]
        if dia_ok == d:
            ya = False
            for lg in data.get("leagues", []):
                for m in lg.get("matches", []):
                    if _es_corregido(m, c):
                        m.setdefault("status", {})["utcTime"] = nuevo
                        ya = True
            if not ya and c.get("fm_fecha"):
                try:
                    otro = bajar(dt.date.fromisoformat(c["fm_fecha"]))
                except Exception:
                    otro = {}
                for lg in otro.get("leagues", []):
                    for m in lg.get("matches", []):
                        if _es_corregido(m, c):
                            m2 = json.loads(json.dumps(m))
                            m2.setdefault("status", {})["utcTime"] = nuevo
                            m2["time"] = inicio.astimezone(CL).strftime("%d.%m.%Y %H:%M")
                            dest = next((x for x in data.setdefault("leagues", []) if x.get("primaryId") == lg.get("primaryId")), None)
                            if dest is None:
                                dest = {k: v for k, v in lg.items() if k != "matches"}
                                dest["matches"] = []
                                data["leagues"].append(dest)
                            dest["matches"].append(m2)
    return data


# ---------------------------------------------------------------------------
# Formaciones para la página (historias/formaciones/<idFotMob>.json). El navegador no puede pedir el detalle
# del partido a FotMob directamente, así que se baja aquí y la página lo lee desde GitHub.
FM_WEB = {87, 47, 54, 53, 55, 112, 268, 42, 73, 273, 9126, 45, 299, 9806, 114}
DIR_FORM = os.path.join(BASE, "formaciones")


def _lineup(raw):
    lu = (raw.get("content") or {}).get("lineup") or {}

    def equipo(t):
        if not t:
            return None
        tit = []
        for x in t.get("starters") or []:
            vl = x.get("verticalLayout")
            if not vl:
                continue
            perf = x.get("performance") or {}
            ev = [e.get("type") for e in perf.get("events") or []]
            so = next((e for e in perf.get("substitutionEvents") or [] if e.get("type") == "subOut"), None)
            tit.append({"n": x.get("lastName") or x.get("name"), "num": x.get("shirtNumber") or "", "x": vl.get("x"), "y": vl.get("y"),
                        "goles": ev.count("goal"), "ec": ev.count("ownGoal"), "am": "yellowCard" in ev,
                        "roja": "redCard" in ev or "yellowRedCard" in ev, "sale": so.get("time") if so else None})
        sup = []
        for x in t.get("subs") or []:
            si = next((e for e in (x.get("performance") or {}).get("substitutionEvents") or [] if e.get("type") == "subIn"), None)
            sup.append({"n": x.get("name"), "num": x.get("shirtNumber") or "", "entra": si.get("time") if si else None})
        return {"nombre": t.get("name"), "formacion": t.get("formation") or "", "dt": (t.get("coach") or {}).get("name") or "",
                "tit": tit, "sup": sup}

    h, a = equipo(lu.get("homeTeam")), equipo(lu.get("awayTeam"))
    if not h or not a or len(h["tit"]) < 11 or len(a["tit"]) < 11:
        return None
    return {"h": h, "a": a}


def formaciones_web(ahora):
    import time
    os.makedirs(DIR_FORM, exist_ok=True)
    t0 = time.time()
    ahora_utc = ahora.astimezone(dt.timezone.utc)
    for d in (ahora.date() - dt.timedelta(days=1), ahora.date()):
        try:
            data = fm_data(d)
        except Exception:
            continue
        for lg in data.get("leagues", []):
            if lg.get("primaryId") not in FM_WEB and lg.get("id") not in FM_WEB:
                continue
            for m in lg.get("matches", []):
                if time.time() - t0 > 75:
                    return
                st = m.get("status") or {}
                try:
                    ini = dt.datetime.fromisoformat((st.get("utcTime") or "").replace("Z", "+00:00"))
                except ValueError:
                    continue
                if st.get("cancelled") or not (ini - dt.timedelta(hours=2) <= ahora_utc <= ini + dt.timedelta(hours=4)):
                    continue
                f = os.path.join(DIR_FORM, f"{m['id']}.json")
                if os.path.exists(f):
                    previo = cargar(f"formaciones/{m['id']}.json", {})
                    try:
                        edad = (ahora - dt.datetime.fromisoformat(previo["revisado"])).total_seconds()
                    except Exception:
                        edad = 1e9
                    if previo.get("final") or (not st.get("started") and edad < 1800) or edad < 540:
                        continue
                try:
                    raw = fm_match(m['id'])
                except Exception as ex:
                    DIAG["errores"].append(f"formación {m['id']}: {str(ex)[:80]}")
                    continue
                lu = _lineup(raw)
                if lu:
                    lu["final"] = bool(st.get("finished"))
                    lu["revisado"] = ahora.isoformat(timespec="minutes")
                    open(f, "w").write(json.dumps(lu, ensure_ascii=False))
    # limpieza: formaciones de hace más de 3 días
    for n in os.listdir(DIR_FORM):
        try:
            rev = dt.datetime.fromisoformat(cargar(f"formaciones/{n}", {}).get("revisado"))
            if (ahora - rev).days >= 3:
                os.remove(os.path.join(DIR_FORM, n))
        except Exception:
            pass


def fotmob_dia(fecha):
    """Todos los partidos de FotMob de un día (hora de Chile)."""
    if fecha not in _FM_CACHE:
        try:
            data = fm_data(fecha)
            _FM_CACHE[fecha] = [m for lg in data.get("leagues", []) for m in lg.get("matches", [])]
        except Exception as ex:
            DIAG["errores"].append(f"FotMob {fecha}: {str(ex)[:100]}")
            _FM_CACHE[fecha] = None
    return _FM_CACHE[fecha]


_RELLENO = {"de", "del", "la", "el", "fc", "cf", "cd", "sc", "afc", "club", "ca", "sd", "ud"}


EXONIMOS = [("cologne", "koln"), ("munich", "munchen"), ("nuremberg", "nurnberg"),
            ("hanover", "hannover"), ("mainz-05", "mainz")]


def _parecido(a, b):
    """0 a 1: qué tan seguro es que a y b son el mismo club."""
    import difflib
    a, b = slug(a), slug(b)
    for en, local in EXONIMOS:  # nombres en inglés de ESPN ("FC Cologne") vs. nombre local de FotMob ("1. FC Köln")
        a, b = a.replace(en, local), b.replace(en, local)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta = [t for t in a.split("-") if t not in _RELLENO]
    tb = [t for t in b.split("-") if t not in _RELLENO]
    if ta and len(ta) == len(tb) and all(x.startswith(y) or y.startswith(x) for x, y in zip(ta, tb)):
        return 0.95
    if a in b or b in a:
        return 0.9
    return difflib.SequenceMatcher(None, a, b).ratio() * 0.85


def _mismo_equipo(a, b):
    """Compara nombres de equipo tolerando abreviaturas ("U. de Chile" = "Universidad de Chile",
    "Nottingham F." = "Nottingham Forest", "Man. City" = "Manchester City")."""
    import difflib
    ia, ib = iso_de(a), iso_de(b)
    if ia or ib:  # selecciones: mismo país por código ("Alemania" = "Germany"; "Irlanda" ≠ "Irlanda del Norte")
        return ia == ib
    a, b = slug(a), slug(b)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    ta = [t for t in a.split("-") if t not in _RELLENO]
    tb = [t for t in b.split("-") if t not in _RELLENO]
    if ta and len(ta) == len(tb) and all(x.startswith(y) or y.startswith(x) for x, y in zip(ta, tb)):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.7


def gemelo_fotmob(p):
    """Busca el mismo partido en FotMob (por fecha y nombres). None si FotMob no responde."""
    d0 = dt.date.fromisoformat(p["fecha"])
    alguno = False
    for d in (d0, d0 - dt.timedelta(days=1), d0 + dt.timedelta(days=1)):
        lista = fotmob_dia(d)
        if lista is None:
            continue
        alguno = True
        for m in lista:
            h, a = m.get("home", {}).get("name", ""), m.get("away", {}).get("name", "")
            if _mismo_equipo(h, p["local"]) and _mismo_equipo(a, p["visita"]):
                return m
    return {} if alguno else None


def cruzar_fuentes(p):
    """Compara ESPN con FotMob. Devuelve (problemas_graves, avisos, historia)."""
    graves, avisos, q = [], [], dict(p)
    if p["liga"] == "chi.pb":
        return graves, avisos, q  # la Primera B ya viene de FotMob (ESPN no la cubre)
    m = gemelo_fotmob(p)
    if m is None:
        avisos.append("FotMob no respondió: sin segunda fuente")
        return graves, avisos, q
    if not m:
        avisos.append("partido no encontrado en FotMob: sin segunda fuente")
        return graves, avisos, q
    st = m.get("status", {})
    if not st.get("finished"):
        graves.append("FotMob aún no lo da por terminado")
        return graves, avisos, q
    fl, fv = m["home"].get("score"), m["away"].get("score")
    if fl is not None and fv is not None and (int(fl), int(fv)) != (p["gl"], p["gv"]):
        graves.append(f"marcador distinto: ESPN {p['gl']}-{p['gv']} / FotMob {fl}-{fv}")
        return graves, avisos, q
    # goleadores: si ESPN no cuadra con el marcador y FotMob sí, usar los de FotMob
    try:
        fg, ft, fa, _ = fotmob_detalle(m["id"])
    except Exception:
        fg = None
    if fg is not None:
        cuenta = lambda gs, ld: sum(1 for g in gs if g["lado"] == ld)
        espn_ok = cuenta(p.get("goles", []), "local") == p["gl"] and cuenta(p.get("goles", []), "visita") == p["gv"]
        fm_ok = cuenta(fg, "local") == p["gl"] and cuenta(fg, "visita") == p["gv"]
        if not espn_ok and fm_ok:
            q["goles"] = fg
            avisos.append("goleadores tomados de FotMob (ESPN incompleto)")
        elif espn_ok and fm_ok and p["gl"] + p["gv"] > 0:
            # mismos minutos: confirma; si los minutos no calzan, solo se anota
            me = sorted(int(re.match(r"\d+", g["min"]).group()) for g in p["goles"] if re.match(r"\d+", g["min"]))
            mf = sorted(int(re.match(r"\d+", g["min"]).group()) for g in fg if re.match(r"\d+", g["min"]))
            if me and mf and any(abs(x - y) > 2 for x, y in zip(me, mf)):
                avisos.append(f"minutos de gol distintos ESPN {me} / FotMob {mf}")
    q["verificado"] = "ESPN+FotMob"
    return graves, avisos, q


def revisar_antes(p, clave, ahora, espera, max_espera=45):
    """Si la historia tiene inconsistencias, espera hasta max_espera minutos a que la fuente se complete.
    Pasado ese plazo publica solo lo verificado: si los goles no cuadran, sin lista de goles."""
    if espera.get(clave) == "descartado":
        return None
    # 1) comparar con una segunda fuente (FotMob). Si el marcador no coincide, no se publica.
    graves_x, avisos_x, p = cruzar_fuentes(p)
    if avisos_x or graves_x:
        DIAG.setdefault("cruce", {})[clave] = graves_x + avisos_x
    if graves_x:
        desde = dt.datetime.fromisoformat(espera.setdefault(clave, ahora.isoformat(timespec="seconds")))
        if ahora - desde < dt.timedelta(minutes=90):
            return None  # se reintenta en la próxima pasada
        espera.pop(clave, None)
        if any(x.startswith("marcador distinto") for x in graves_x):
            DIAG.setdefault("no_publicados", []).append(f"{clave}: {graves_x[0]}")
            espera[clave] = "descartado"
            return None  # marcador en duda: mejor no publicar
    # 2) revisión interna (goles vs marcador, tarjetas)
    prob, q = validar(p)
    try:  # aviso en diag.json si algún equipo quedó sin escudo (sale con iniciales)
        sys.path.insert(0, BASE)
        from render import escudo
        for n in (p["local"], p["visita"]):
            if not escudo(p["liga"], n):
                DIAG.setdefault("sin_escudo", []).append(f'{p["liga"]}: {n}')
    except Exception:
        pass
    # tarjetas repetidas o sin nombre ya quedan limpias en q: solo los goles justifican esperar
    graves = [x for x in prob if x.startswith("goles") or x.startswith("gol sin") or "dos expulsiones" in x]
    if prob:
        DIAG.setdefault("validacion", {})[clave] = prob
    if not graves:
        espera.pop(clave, None)
        return q
    prob = graves
    desde = dt.datetime.fromisoformat(espera.setdefault(clave, ahora.isoformat(timespec="seconds")))
    if ahora - desde < dt.timedelta(minutes=max_espera):
        return None
    espera.pop(clave, None)
    if any(x.startswith("goles") or x.startswith("gol sin") for x in prob):
        q["goles"], q["anulados"] = [], []
    return q


def main():
    if os.environ.get("DEBUG_TABLA") or os.path.exists(os.path.join(BASE, "probar_tablas")):
        out = {}
        for lg in CON_TABLA:
            try:
                fm = tabla_fotmob(lg)
            except Exception as ex:
                fm = str(ex)
            try:
                es = tabla_espn(lg) if lg != "chi.pb" else None
            except Exception as ex:
                es = str(ex)
            out[lg] = {"verificada": tabla_verificada(lg)[1] or "OK", "espn": es, "fotmob": fm}
        os.makedirs(os.path.join(BASE, "debug"), exist_ok=True)
        guardar("debug/tablas.json", out)
        return
    if os.path.exists(os.path.join(BASE, "probar_next2")):
        out = {}
        def pp(url):
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                h = r.read().decode("utf8", "replace")
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S)
            return json.loads(m.group(1))["props"]["pageProps"]
        try:
            lg = pp("https://www.fotmob.com/leagues/9091/overview/x")
            fx = lg.get("fixtures") or {}
            out["fixtures_keys"] = list(fx.keys()) if isinstance(fx, dict) else type(fx).__name__
            am = fx.get("allMatches") if isinstance(fx, dict) else None
            out["n_all"] = len(am or [])
            out["muestra_match"] = (am or [None])[-1]
            out["overview_keys"] = list((lg.get("overview") or {}).keys())
            out["details"] = lg.get("details", {}).get("name")
        except Exception as ex:
            out["error_liga"] = repr(ex)[:200]
        try:
            tv = pp("https://www.fotmob.com/es/tv-guide/cl")
            g = tv["fallback"]["tvguide-groups:cl"]
            k = sorted(g)[0]
            out["tv_muestra"] = g[k][0]
        except Exception as ex:
            out["error_tv"] = repr(ex)[:200]
        for lid in (138, 132, 133, 209, 141, 134, 9097, 9305, 45, 299, 9806, 114):
            try:
                d_ = pp(f"https://www.fotmob.com/leagues/{lid}/overview/x").get("details", {})
                out[f"liga_{lid}"] = [d_.get("name"), d_.get("country")]
            except Exception as ex:
                out[f"liga_{lid}"] = repr(ex)[:80]
        guardar("debug/next2.json", out)
        os.remove(os.path.join(BASE, "probar_next2"))
    if os.path.exists(os.path.join(BASE, "probar_next")):
        # estructura de __NEXT_DATA__ de las páginas públicas de FotMob (la API ahora exige una firma)
        out = {}
        def arbol(o, prof=0, maxp=5):
            if prof >= maxp:
                return type(o).__name__
            if isinstance(o, dict):
                return {k: arbol(v, prof + 1, maxp) for k, v in list(o.items())[:40]}
            if isinstance(o, list):
                return [len(o), arbol(o[0], prof + 1, maxp)] if o else [0]
            return o if isinstance(o, (int, float, bool)) or o is None else str(o)[:60]
        hoy_s = dt.datetime.now(CL).strftime("%Y%m%d")
        for nombre_p, url in [("hoy", f"https://www.fotmob.com/?date={hoy_s}"), ("liga_fix", "https://www.fotmob.com/leagues/9126/fixtures/primera-b"),
                              ("liga", "https://www.fotmob.com/leagues/273/table/liga-de-primera"),
                              ("partido", "https://www.fotmob.com/match/5749761"),
                              ("tv", "https://www.fotmob.com/es/tv-guide/cl")]:
            try:
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=30) as r:
                    html_ = r.read().decode("utf8", "replace")
                m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_, re.S)
                data = json.loads(m.group(1)) if m else None
                out[nombre_p] = {"props_keys": list(((data or {}).get("props") or {}).keys()), "top": list((data or {}).keys()),
                                 "fallback_keys": list((((data or {}).get("props") or {}).get("pageProps") or {}).get("fallback", {}).keys())[:30],
                                 "pp_keys": list((((data or {}).get("props") or {}).get("pageProps") or {}).keys())[:30],
                                 "arbol": arbol((data or {}).get("props", {}).get("pageProps", {}), 0, 6),
                                 "tamano_next": len(m.group(1)) if m else 0,
                                 "marcas": {k: html_.count(k) for k in ('"lineup"', '"homeTeam"', '"matches"', '"table"', 'tvListings', '__next_f', '"starters"', '"utcTime"')},
                                 "muestra": html_[html_.find('"utcTime"') - 300: html_.find('"utcTime"') + 300] if '"utcTime"' in html_ else ""}
            except Exception as ex:
                out[nombre_p] = {"error": str(ex)[:200]}
        os.makedirs(os.path.join(BASE, "debug"), exist_ok=True)
        guardar("debug/next.json", out)
        os.remove(os.path.join(BASE, "probar_next"))
    if os.path.exists(os.path.join(BASE, "probar_fuentes")):
        # diagnóstico: qué responde FotMob (API y páginas) y qué canales de TV entrega ESPN para Chile
        out = {}
        def prueba(nombre_p, url, headers=None, cuerpo=False):
            try:
                req = urllib.request.Request(url, headers={**UA, **(headers or {})})
                with urllib.request.urlopen(req, timeout=25) as r:
                    b = r.read()
                    out[nombre_p] = {"status": r.status, "bytes": len(b), "inicio": b[:300].decode("utf8", "replace") if cuerpo else None,
                                     "next_data": b'__NEXT_DATA__' in b}
            except urllib.error.HTTPError as ex:
                out[nombre_p] = {"status": ex.code, "headers": dict(ex.headers or {}), "cuerpo": ex.read()[:300].decode("utf8", "replace")}
            except Exception as ex:
                out[nombre_p] = {"error": str(ex)[:200]}
        hoy_s = dt.datetime.now(CL).strftime("%Y%m%d")
        prueba("fm_matches", f"https://www.fotmob.com/api/data/matches?date={hoy_s}&timezone=America/Santiago&ccode3=CHL")
        prueba("fm_matches_viejo", f"https://www.fotmob.com/api/matches?date={hoy_s}&timezone=America/Santiago&ccode3=CHL")
        prueba("fm_league", "https://www.fotmob.com/api/data/leagues?id=273&ccode3=CHL")
        prueba("fm_league_viejo", "https://www.fotmob.com/api/leagues?id=273&ccode3=CHL")
        prueba("fm_html_liga", "https://www.fotmob.com/leagues/273/table/liga-de-primera")
        prueba("fm_html_hoy", f"https://www.fotmob.com/?date={hoy_s}")
        prueba("fm_html_match", "https://www.fotmob.com/match/5749761")
        try:
            sb = scoreboard("chi.copa_chi", dt.datetime.now(CL).date())
            evs = sb.get("events") or []
            if evs:
                c = evs[0]["competitions"][0]
                out["espn_tv_scoreboard"] = {"partido": evs[0].get("name"), "broadcasts": c.get("broadcasts"), "geoBroadcasts": c.get("geoBroadcasts")}
                sm = get(f"https://site.web.api.espn.com/apis/site/v2/sports/soccer/chi.copa_chi/summary?event={evs[0]['id']}&lang=es&region=cl")
                out["espn_tv_summary"] = {"broadcasts": sm.get("broadcasts"), "geo": (sm.get("header", {}).get("competitions") or [{}])[0].get("geoBroadcasts")}
            sb2 = scoreboard("esp.1", dt.datetime.now(CL).date() + dt.timedelta(days=3))
            for e in (sb2.get("events") or [])[:2]:
                c = e["competitions"][0]
                out.setdefault("espn_tv_laliga", []).append({"partido": e.get("name"), "geo": c.get("geoBroadcasts"), "b": c.get("broadcasts")})
        except Exception as ex:
            out["espn_tv_error"] = str(ex)[:200]
        os.makedirs(os.path.join(BASE, "debug"), exist_ok=True)
        guardar("debug/fuentes.json", out)
        os.remove(os.path.join(BASE, "probar_fuentes"))
    if os.path.exists(os.path.join(BASE, "probar_slugs")):
        # qué códigos de ESPN existen para copas y supercopas (eventos de 2026)
        out = {}
        for sl in ["ita.coppa_italia", "ita.super_cup", "chi.super_cup", "chi.supercopa", "chi.copa_chi", "chi.copa_liga",
                   "arg.supercopa", "arg.super_cup", "arg.trofeo_de_la_liga", "arg.trofeo", "arg.copa_lpf", "arg.copa",
                   "bra.copa_do_brazil", "bra.super_cup", "esp.copa_del_rey", "esp.super_cup", "eng.fa", "eng.league_cup",
                   "ger.dfb_pokal", "fra.coupe_de_france"]:
            try:
                j = get(f"https://site.api.espn.com/apis/site/v2/sports/soccer/{sl}/scoreboard?dates=20260101-20261231&limit=400&lang=es&region=cl")
                ev = j.get("events") or []
                out[sl] = {"liga": ((j.get("leagues") or [{}])[0]).get("name"), "eventos": len(ev),
                           "ejemplos": [e.get("name") + " " + e.get("date", "")[:10] for e in ev[-4:]],
                           "logo_ej": (((ev[-1]["competitions"][0]["competitors"][0].get("team") or {}).get("logo")) if ev else None)}
            except Exception as ex:
                out[sl] = {"error": str(ex)[:120]}
        os.makedirs(os.path.join(BASE, "debug"), exist_ok=True)
        guardar("debug/slugs.json", out)
        os.remove(os.path.join(BASE, "probar_slugs"))
    if os.path.exists(os.path.join(BASE, "buscar_escudos.json")):
        # búsqueda puntual de escudos faltantes: [[liga, nombre], ...]
        for liga_, n_ in cargar("buscar_escudos.json", []):
            from render import escudo as _esc
            if not _esc(liga_, n_):
                escudo_web(liga_, n_)
        os.remove(os.path.join(BASE, "buscar_escudos.json"))
    if os.path.exists(os.path.join(BASE, "probar_formaciones")):
        # muestra cruda de alineaciones (ESPN summary + FotMob matchDetails) para diseñar la vista de formaciones
        out = {}
        try:
            ayer = dt.datetime.now(CL).date() - dt.timedelta(days=1)
            evs = [e for d in (ayer, ayer - dt.timedelta(days=1)) for e in scoreboard("esp.1", d).get("events", [])
                   if e["status"]["type"].get("completed")]
            ev = evs[0]
            sm = get(f"https://site.web.api.espn.com/apis/site/v2/sports/soccer/esp.1/summary?event={ev['id']}&lang=es&region=cl")
            ro = sm.get("rosters") or []
            for r in ro:
                r["roster"] = (r.get("roster") or [])[:14]
            out["espn"] = {"evento": ev.get("name"), "rosters": ro}
            cs = ev["competitions"][0]["competitors"]
            loc = next(c for c in cs if c["homeAway"] == "home")["team"]["displayName"]
            fms = fotmob_dia(dt.date.fromisoformat(ev["date"][:10])) or []
            fm = next((m for m in fms if _parecido(m.get("home", {}).get("name", ""), loc) >= 0.6), None)
            if fm:
                raw = fm_match(fm['id'])
                lu = (raw.get("content") or {}).get("lineup") or {}
                for lado in ("homeTeam", "awayTeam"):
                    t = lu.get(lado) or {}
                    for k in ("starters", "subs"):
                        if isinstance(t.get(k), list):
                            t[k] = t[k][:12]
                out["fotmob"] = {"id": fm["id"], "lineup": lu}
        except Exception as ex:
            out["error"] = repr(ex)[:300]
        os.makedirs(os.path.join(BASE, "debug"), exist_ok=True)
        guardar("debug/formaciones.json", out)
        os.remove(os.path.join(BASE, "probar_formaciones"))
    if os.environ.get("DEBUG_FM_ID"):
        mid = os.environ["DEBUG_FM_ID"]
        g, t, a, raw = fotmob_detalle(mid)
        os.makedirs(os.path.join(BASE, "debug"), exist_ok=True)
        evs = (((raw.get("content") or {}).get("matchFacts") or {}).get("events") or {}).get("events") or []
        guardar(f"debug/fotmob_{mid}.json", {"goles": g, "tarjetas": t, "anulados": a, "eventos_crudos": evs[:40]})
        print("Detalle FotMob guardado", len(g), len(t), len(a))
        return
    ahora = dt.datetime.now(CL)
    hoy = ahora.date()
    publicados = set(cargar("publicados.json", []))
    resumenes = set(cargar("resumenes.json", []))
    cola = cargar("cola.json", [])
    pendientes = []
    espera = cargar("espera.json", {})

    # resumen pedido a mano para una liga que normalmente va solo con historias (forzar_resumen.json: ["ger.1"])
    forzar = set(cargar("forzar_resumen.json", []))
    for liga in LIGAS:
        # ventana para detectar fechas completas: 5 días atrás a 3 adelante
        eventos, datas = {}, {}
        solo = liga in SOLO_HISTORIAS and liga not in forzar
        for k in ((-1, 0) if solo else range(-5, 4)):
            data = scoreboard(liga, hoy + dt.timedelta(days=k))
            for ev in data.get("events", []):
                eventos[ev["id"]] = ev
                datas[ev["id"]] = data
        if liga == "fifa.friendly":
            eventos = {k: e for k, e in eventos.items() if _amistoso_conmebol(e)}
        if liga in COPAS:
            eventos = {k: e for k, e in eventos.items() if _copa_relevante(liga, e)}
        if not eventos:
            continue
        lista = sorted(eventos.values(), key=lambda e: e["date"])
        DIAG["eventos"][liga] = [f'{e["id"]} {e["status"]["type"].get("name")} {e["date"]}' for e in lista
                                 if abs((hora_cl(e["date"]).date() - hoy).days) <= 1]

        # A) historias: terminados de hoy o ayer (hora Chile)
        for ev in lista:
            st = ev["status"]["type"]
            if st.get("name") not in TERMINADO and not (st.get("completed") and st.get("state") == "post"):
                continue
            inicio = hora_cl(ev["date"])
            if ahora - inicio > dt.timedelta(hours=14):
                continue  # solo partidos recientes (14 h: alcanza a recuperar una caída de unas horas)
            clave = f"{liga}:{ev['id']}"
            if clave in publicados:
                continue
            comp = ev["competitions"][0]
            loc = next(c for c in comp["competitors"] if c["homeAway"] == "home")
            vis = next(c for c in comp["competitors"] if c["homeAway"] == "away")
            if liga in COPAS:
                for c in (loc, vis):
                    escudo_copa(liga, c.get("team", {}))
            goles, tarjetas, anulados = detalle(liga, ev)
            p = {"id": f"{liga.replace('.', '')}-{slug(nombre(loc['team']))}-{slug(nombre(vis['team']))}",
                 "liga": liga, "fase": fase_de(datas[ev["id"]], ev), "fecha": inicio.date().isoformat(),
                 "local": nombre(loc["team"]), "visita": nombre(vis["team"]),
                 "gl": int(loc.get("score", 0)), "gv": int(vis.get("score", 0)), **serie(ev, loc, vis),
                 "goles": goles, "tarjetas": tarjetas, "anulados": anulados}
            p = revisar_antes(p, clave, ahora, espera)
            if p is None:
                continue  # datos aún incompletos: se reintenta en la próxima pasada
            pendientes.append(p)
            publicados.add(clave)
            cola.append({"tipo": "historia", "clave": clave, "creado": ahora.isoformat(timespec="seconds"),
                         "archivos": [f"historias/img/{p['fecha']}/{p['id']}.png"],
                         "titulo": f"{p['local']} {p['gl']}–{p['gv']} {p['visita']}", "liga": liga, "enviado": False})

        if solo:
            continue
        # B) resumen: agrupar en fechas (bloques de días seguidos, cortando con 2+ días sin partidos).
        #    Champions y Europa League: un resumen por cada día de la jornada.
        por_dia = liga in POR_DIA
        bloques, actual, ult = [], [], None
        for ev in lista:
            d = hora_cl(ev["date"]).date()
            if ult and ((d - ult).days >= 2 or (por_dia and d != ult)):
                bloques.append(actual)
                actual = []
            actual.append(ev)
            ult = d
        if actual:
            bloques.append(actual)
        for b in bloques:
            estados = [e["status"]["type"].get("name") for e in b]
            jugados = [e for e, s in zip(b, estados) if s in TERMINADO or e["status"]["type"].get("completed")]
            if not jugados or len(jugados) < 2:
                continue
            if not all(s in TERMINADO or s in NO_SE_JUEGA or e["status"]["type"].get("completed")
                       for e, s in zip(b, estados)):
                continue
            fin = max(hora_cl(e["date"]).date() for e in jugados)
            if (hoy - fin).days > 1:
                continue  # fecha vieja: no publicar tarde
            ini = min(hora_cl(e["date"]).date() for e in b)
            clave = f"{liga}:{ini.isoformat()}"
            if clave in resumenes:
                continue
            filas = []
            for e in b:
                c = e["competitions"][0]
                lo = next(x for x in c["competitors"] if x["homeAway"] == "home")
                vi = next(x for x in c["competitors"] if x["homeAway"] == "away")
                h = hora_cl(e["date"])
                f = {"dia": f"{DIAS[h.weekday()]} {h.day}", "local": nombre(lo["team"]), "visita": nombre(vi["team"])}
                s = e["status"]["type"].get("name")
                if s in NO_SE_JUEGA and not e["status"]["type"].get("completed"):
                    f["estado"] = NO_SE_JUEGA[s]
                else:
                    f["gl"], f["gv"] = int(lo.get("score", 0)), int(vi.get("score", 0))
                    sr = serie(e, lo, vi)
                    if sr.get("penales"):
                        f["pen"] = sr["penales"]
                filas.append(f)
            fase = fase_de(datas[b[0]["id"]], b[0])
            rango = (f"{ini.day} al {fin.day} de {MESES[fin.month - 1]}" if ini.month == fin.month
                     else f"{ini.day} de {MESES[ini.month - 1]} al {fin.day} de {MESES[fin.month - 1]}")
            if ini == fin:
                rango = f"{fin.day} de {MESES[fin.month - 1]}"
            rid = f"{liga.replace('.', '')}-{ini:%Y%m%d}"
            tabla, esperar = tabla_para_resumen(liga, clave, ahora, espera)
            if esperar:
                continue  # la tabla aún no coincide entre fuentes: se reintenta en la próxima pasada
            r = {"tipo": "resumen", "id": rid, "liga": liga, "fase": fase, "fecha": fin.isoformat(),
                 "rango": rango, "partidos": filas}
            if tabla:
                r["tabla"] = tabla
            pendientes.append(r)
            resumenes.add(clave)
            forzar.discard(liga)
            n = (len(filas) + 9) // 10 + (paginas_tabla(len(tabla)) if tabla else 0)
            cola.append({"tipo": "resumen", "clave": clave, "creado": ahora.isoformat(timespec="seconds"),
                         "archivos": [f"historias/img/{fin.isoformat()}/{rid}-{i + 1}.png" for i in range(n)],
                         "titulo": f"{liga} {fase or rango}".strip(), "liga": liga, "fase": fase, "rango": rango,
                         "partidos": filas, "sin_tabla": liga in CON_TABLA and not tabla, "enviado": False})

    # Primera B (FotMob): historias solo con marcador; resumen cuando no queden partidos del fin de semana
    pb = primera_b([hoy - dt.timedelta(days=1), hoy])
    for m in pb:
        clave = f"chi.pb:{m['id']}"
        if clave in publicados or ahora - m["inicio"] > dt.timedelta(hours=14):
            continue
        goles, tarjetas, anulados = [], [], []
        try:
            goles, tarjetas, anulados, _ = fotmob_detalle(m["id"][2:])
        except Exception as ex:
            print("FotMob detalle falla", m["id"], ex, file=sys.stderr)
        # si hubo goles pero el detalle aún no llega, esperar (hasta ~3 h desde el inicio)
        if m["gl"] + m["gv"] > 0 and len(goles) < m["gl"] + m["gv"] and ahora - m["inicio"] < dt.timedelta(hours=3):
            print("Detalle incompleto, se reintenta:", m["local"], m["visita"], file=sys.stderr)
            continue
        p = {"id": f"chipb-{slug(m['local'])}-{slug(m['visita'])}", "liga": "chi.pb", "fase": "",
             "fecha": m["inicio"].date().isoformat(), "local": m["local"], "visita": m["visita"],
             "gl": m["gl"], "gv": m["gv"], "goles": goles, "tarjetas": tarjetas, "anulados": anulados}
        p = revisar_antes(p, clave, ahora, espera)
        if p is None:
            continue
        pendientes.append(p)
        publicados.add(clave)
        cola.append({"tipo": "historia", "clave": clave, "creado": ahora.isoformat(timespec="seconds"),
                     "archivos": [f"historias/img/{p['fecha']}/{p['id']}.png"],
                     "titulo": f"{p['local']} {p['gl']}–{p['gv']} {p['visita']}", "liga": "chi.pb",
                     "sin_goleadores": not goles and p["gl"] + p["gv"] > 0, "enviado": False})

    primera_b_resumen(hoy, ahora, resumenes, pendientes, cola, espera)
    agenda_del_dia(ahora, publicados, pendientes, cola)
    try:
        # copia de FotMob por día para la página (el navegador ya no puede consultar la API de FotMob)
        os.makedirs(os.path.join(BASE, "fm"), exist_ok=True)
        for k in range(-3, 8):
            d = ahora.date() + dt.timedelta(days=k)
            data = fm_data(d)
            for lg in data.get("leagues", []):
                for m in lg.get("matches", []):
                    for x in ("tournament", "opponent", "pageUrl", "eliminatedTeamId"):
                        m.pop(x, None)
            ruta = f"fm/{d.isoformat()}.json"
            if cargar(ruta, None) != data:
                guardar(ruta, data)
        for n in os.listdir(os.path.join(BASE, "fm")):
            if n[:10] < (ahora.date() - dt.timedelta(days=4)).isoformat():
                os.remove(os.path.join(BASE, "fm", n))
    except Exception as ex:
        DIAG["errores"].append(f"copia FotMob: {str(ex)[:150]}")
    try:
        guardar_canales_auto(ahora)
    except Exception as ex:
        DIAG["errores"].append(f"canales auto: {str(ex)[:150]}")
    try:
        formaciones_web(ahora)
    except Exception as ex:
        DIAG["errores"].append(f"formaciones: {str(ex)[:150]}")
    try:
        actualizar_tablas_web(ahora)
    except Exception as ex:
        DIAG["errores"].append(f"tablas web: {str(ex)[:150]}")

    guardar("espera.json", espera)
    try:
        guardar("diag.json", DIAG)
    except Exception:
        pass
    cola = cola[-300:]
    # escudos oficiales de selecciones: se bajan antes de generar las imágenes
    try:
        if os.path.exists(os.path.join(BASE, "bajar_escudos_sel")):
            # descarga inicial repartida en varias pasadas (la API gratuita limita las consultas por minuto)
            from paises import PAISES
            faltan = [ns[0] for iso, ns in PAISES.items()
                      if not os.path.exists(os.path.join(ESC_SEL, f"{iso}.png"))
                      and "intento" not in cargar("escudos_sel.json", {}).get(iso, {})]
            t0 = dt.datetime.now()
            for n in faltan[:12]:
                if (dt.datetime.now() - t0).total_seconds() > 90:  # no atrasar la pasada
                    break
                asegurar_escudo_sel(n)
            if len(faltan) <= 12:
                os.remove(os.path.join(BASE, "bajar_escudos_sel"))
        nombres = set()
        for x in pendientes:
            if x.get("liga") in SELECCIONES:
                nombres |= {x.get("local"), x.get("visita")}
            for pp in x.get("partidos", []) if x.get("liga") in SELECCIONES else []:
                nombres |= {pp.get("local"), pp.get("visita")}
            for g in x.get("grupos", []) if x.get("tipo") == "agenda" else []:
                if isinstance(g, dict) and g.get("liga") in SELECCIONES:
                    for pp in g.get("partidos", []):
                        nombres |= {pp.get("local"), pp.get("visita")}
        for n in nombres - {None}:
            asegurar_escudo_sel(n)
    except Exception as ex:
        DIAG["errores"].append(f"escudos selecciones: {str(ex)[:150]}")
    guardar("pendientes.json", pendientes)
    guardar("cola.json", cola)
    guardar("publicados.json", sorted(publicados)[-3000:])
    guardar("resumenes.json", sorted(resumenes)[-500:])
    if os.path.exists(os.path.join(BASE, "forzar_resumen.json")):
        if forzar:
            guardar("forzar_resumen.json", sorted(forzar))
        else:
            os.remove(os.path.join(BASE, "forzar_resumen.json"))
    print(f"{len(pendientes)} imágenes por generar")


if __name__ == "__main__":
    main()
