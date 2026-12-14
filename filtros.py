"""
Filtros extra antes de comprar, adaptados de «day-trader-skill»
(https://github.com/Jakeschincariol/day-trader-skill, de Jake Schincariol, licencia MIT).

La skill original es un conjunto de herramientas para que Claude ayude a operar a mano.
Aquí se han convertido en filtros automáticos para el bot:

- Time Machine (trader-timemachine): antes de comprar, repite miles de veces la sesión
  usando velas de 5 minutos de los últimos ~60 días a esa misma hora, y mide si el
  objetivo se toca antes que el stop con la frecuencia necesaria para ganar dinero.
- Noticias (trader-news / trader-analyst): valora si las noticias del valor son buenas o
  malas para comprar (tono de los titulares recientes, sorpresa en los resultados
  trimestrales y hechos relevantes 8-K en la SEC). Las buenas suben la nota de la señal
  (y con ella lo que se arriesga), las malas la bajan, y las muy malas bloquean la compra.
- Escáner de EE. UU. (trader-scanner): en cada ventana de EE. UU. añade a la lista fija
  las acciones grandes y líquidas que más se mueven ese día.

Todo falla «abierto»: si una fuente de datos no responde, el filtro se salta (y se anota
en bot.log) en lugar de bloquear el bot.
"""
from __future__ import annotations

import json
import math
import random
import re
import urllib.request
from datetime import date, timedelta

import pandas as pd

# Puntos del formulario 8-K que mueven el precio (los mismos que usa trader-news)
ITEMS_8K_IMPORTANTES = {"1.03", "1.05", "2.02", "2.04", "2.06", "3.01", "4.02", "5.01", "5.02"}
UA_DEFECTO = "bot-trading-simulacion ser1428@users.noreply.github.com"

# Puntos 8-K tan graves que no se compra pase lo que pase: quiebra, deja de cotizar,
# las cuentas anteriores no son fiables
ITEMS_8K_GRAVES = {"1.03", "3.01", "4.02"}

# Vocabulario para valorar titulares (inglés y español). Peso positivo = bueno para comprar.
# Inspirado en los KEYWORDS de trader-news, ampliado con tono a favor o en contra.
VOCABULARIO = {
    # --- a favor
    r"beats?( (analyst |wall street |consensus )?(estimates|expectations|forecasts))?": 1.5,
    r"tops? (estimates|expectations|forecasts)": 1.5, r"better[- ]than[- ]expected": 1.5,
    r"raises? (its |full[- ]year |annual )?(guidance|outlook|forecast)": 2.0,
    r"(record|all[- ]time high) (revenue|sales|profit|earnings|quarter)": 1.2,
    r"upgrades?|upgraded": 1.5, r"price target (raised|hike)|raises? price target": 1.0,
    r"(buy|outperform|overweight) rating": 0.8,
    r"(share )?buyback|share repurchase": 1.0, r"(raises?|hikes?|boosts?) (its )?dividend": 1.0,
    r"fda approv\w*|approval|approved": 1.0, r"wins? (a |the )?(contract|deal|order)|awarded": 1.0,
    r"partnership|strategic (deal|agreement)|teams up": 0.6,
    r"to be acquired|takeover (bid|offer)|buyout offer|agrees to be bought": 1.5,
    r"surges?|soars?|jumps?|rall(y|ies)|skyrockets?|spikes?": 0.8,
    r"strong (demand|growth|results|quarter)|profit (rises|jumps|grows)": 1.0,
    r"supera (las )?(previsiones|estimaciones|expectativas)": 1.5,
    r"(eleva|mejora) (sus |las )?(previsiones|perspectivas|objetivos)": 2.0,
    r"beneficio récord|récord de (ventas|beneficio)": 1.2,
    r"recompra de acciones|aumenta el dividendo": 1.0, r"se adjudica|adjudicación|nuevo contrato": 1.0,
    r"se dispara|sube con fuerza|lidera las subidas": 0.8, r"mejora (la )?recomendación": 1.5,
    # --- en contra
    r"miss(es|ed)? (analyst |wall street |consensus )?(estimates|expectations|forecasts)": -1.5,
    r"worse[- ]than[- ]expected|falls? short": -1.5,
    r"(cuts?|lowers?|slashes?|trims?) (its |full[- ]year |annual )?(guidance|outlook|forecast)": -2.0,
    r"profit warning|warns?": -1.5, r"downgrades?|downgraded": -1.5,
    r"price target (cut|lowered)|cuts? price target": -1.0, r"(sell|underperform|underweight) rating": -0.8,
    r"lawsuit|sued|class action": -1.0, r"probe|investigation|subpoena|sec charges": -1.5,
    r"recall": -1.0, r"fraud|accounting (issues|irregularities)": -2.5,
    r"bankruptcy|chapter 11|insolvency|default": -3.0,
    r"(ceo|cfo|chief executive) (resigns?|steps down|departs|exits|ousted)": -1.2,
    r"(stock|share|equity|secondary) offering|dilut\w*": -1.2, r"data breach|cyberattack|hack": -1.0,
    r"antitrust|fined?|penalty": -0.8, r"layoffs?|job cuts": -0.4,
    r"plunges?|plummets?|tumbles?|sinks?|slumps?|crashes?|sell[- ]off": -0.8,
    r"halts?|suspends?|delay(s|ed)?": -0.6,
    r"no alcanza (las )?(previsiones|estimaciones)|por debajo de lo esperado": -1.5,
    r"(rebaja|recorta) (sus |las )?(previsiones|perspectivas|objetivos)": -2.0,
    r"rebaja (la )?recomendación": -1.5, r"pérdidas|números rojos": -1.0,
    r"investigación|multa|sanción|demanda": -1.0, r"ampliación de capital": -1.2,
    r"despidos|ere\b": -0.4, r"dimite|dimisión|cese del consejero delegado": -1.2,
    r"se desploma|se hunde|cae con fuerza|lidera las caídas": -0.8, r"concurso de acreedores|quiebra": -3.0,
}
_VOCAB = [(re.compile(r"\b(?:" + k + r")\b", re.IGNORECASE), v) for k, v in VOCABULARIO.items()]


def puntuar_titular(texto: str) -> float:
    """Suma los pesos de las expresiones que aparecen. 0 = sin tono claro."""
    return float(sum(v for rx, v in _VOCAB if rx.search(texto or "")))


def nota_titulares(titulares: list, ahora: pd.Timestamp, vida_media_h: float = 12.0):
    """(nota -1..1, nº de titulares con tono, ejemplos). Los recientes pesan más."""
    total, n, ejemplos = 0.0, 0, []
    for t, txt in sorted(titulares, key=lambda x: x[0], reverse=True):
        p = puntuar_titular(txt)
        if p == 0:
            continue
        edad = max(0.0, (ahora - t) / pd.Timedelta(hours=1))
        total += p * 0.5 ** (edad / vida_media_h)
        n += 1
        if len(ejemplos) < 2:
            ejemplos.append(txt[:90])
    return math.tanh(total / 3), n, ejemplos


def leer_noticia(it: dict):
    """(hora UTC, titular + resumen) de una noticia de yfinance (formato nuevo o antiguo)."""
    c = it.get("content") if isinstance(it.get("content"), dict) else it
    titulo = c.get("title") or ""
    resumen = c.get("summary") or ""
    t = c.get("pubDate") or c.get("displayTime") or it.get("providerPublishTime")
    try:
        t = pd.Timestamp(t, unit="s", tz="UTC") if isinstance(t, (int, float)) else pd.Timestamp(t)
        t = t.tz_localize("UTC") if t.tz is None else t.tz_convert("UTC")
    except Exception:
        return None, ""
    return t, (titulo + ". " + resumen).strip(". ")


def simbolo_yahoo(simbolo: str) -> str:
    """BTC/EUR (Bitvavo) -> BTC-EUR (Yahoo)."""
    return simbolo.replace("/", "-")


# ---------------------------------------------------------------- Time Machine
def construir_pool(df5: pd.DataFrame, tz, hasta: date) -> dict[int, list[tuple[float, float, float]]]:
    """Agrupa las velas de 5 min de días anteriores a `hasta` por franja horaria local
    (minuto del día // 5). Cada elemento es (máximo, mínimo, cierre) relativos al cierre
    de la vela anterior del mismo día, como hace build_pool en la skill."""
    if df5 is None or df5.empty:
        return {}
    loc = df5.tz_convert(tz)
    pool: dict[int, list] = {}
    for dia, d in loc.groupby(loc.index.date):
        if dia >= hasta or len(d) < 2:
            continue
        prev = d["close"].shift(1)
        for ts, h, l, c, pc in zip(d.index[1:], d["high"].iloc[1:], d["low"].iloc[1:],
                                   d["close"].iloc[1:], prev.iloc[1:]):
            if pc and pc > 0:
                pool.setdefault((ts.hour * 60 + ts.minute) // 5, []).append((h / pc, l / pc, c / pc))
    return pool


def dias_en_pool(df5: pd.DataFrame, tz, hasta: date) -> int:
    if df5 is None or df5.empty:
        return 0
    return len({d for d in df5.tz_convert(tz).index.date if d < hasta})


def simular(pool: dict, entrada: float, stop: float, objetivo: float, franja_inicio: int,
            n_velas: int, repeticiones: int = 5000, semilla: int = 19, ventana: int = 2) -> dict:
    """Monte Carlo de las próximas `n_velas` velas de 5 min (solo compras).
    Si en la misma vela se tocan stop y objetivo, cuenta como stop (lo prudente)."""
    franjas = sorted(pool)
    if not franjas or n_velas <= 0:
        return {"p_objetivo": 0.0, "p_stop": 0.0, "p_ninguno": 1.0, "repeticiones": 0}
    # posición de la franja de inicio dentro de las franjas con datos
    pos0 = min(range(len(franjas)), key=lambda i: abs(franjas[i] - franja_inicio))
    rng = random.Random(semilla)
    cuenta = {"objetivo": 0, "stop": 0, "ninguno": 0}
    ultimo = len(franjas) - 1
    for _ in range(repeticiones):
        p, res = entrada, "ninguno"
        for i in range(1, n_velas + 1):
            j = pos0 + i + (rng.randint(-ventana, ventana) if ventana else 0)
            h, l, c = rng.choice(pool[franjas[min(ultimo, max(0, j))]])
            if p * l <= stop:
                res = "stop"
                break
            if p * h >= objetivo:
                res = "objetivo"
                break
            p *= c
        cuenta[res] += 1
    n = float(repeticiones)
    return {"p_objetivo": cuenta["objetivo"] / n, "p_stop": cuenta["stop"] / n,
            "p_ninguno": cuenta["ninguno"] / n, "repeticiones": repeticiones}


def ventaja(mc: dict, r_neto: float) -> tuple[float | None, float, float]:
    """(ventaja, cuota, cuota_necesaria). La cuota es la parte de las simulaciones que tocan
    un lado en las que el objetivo llega primero; para no perder dinero tiene que superar
    1 / (1 + R). La ventaja es la diferencia (como lean() en la skill)."""
    pt, ps = mc["p_objetivo"], mc["p_stop"]
    necesaria = 1.0 / (1.0 + max(r_neto, 1e-6))
    if pt + ps <= 0:
        return None, 0.0, necesaria
    cuota = pt / (pt + ps)
    return cuota - necesaria, cuota, necesaria


# ---------------------------------------------------------------- clase principal
class Filtros:
    def __init__(self, cfg: dict, log):
        self.cfg = cfg.get("filtros", {})
        self.log = log
        self._velas5: dict[tuple[str, date], pd.DataFrame | None] = {}
        self._resultados_cache: dict[tuple[str, date], dict] = {}
        self._eval_noticias: dict[tuple[str, str], dict] = {}
        self._cik: dict[str, str] | None = None
        self._avisados: set[str] = set()

    def _aviso_unico(self, clave: str, msg: str) -> None:
        if clave not in self._avisados:
            self._avisados.add(clave)
            self.log(msg)

    # ---------------- Time Machine
    def _velas_5m(self, simbolo: str, hoy: date) -> pd.DataFrame | None:
        clave = (simbolo, hoy)
        if clave not in self._velas5:
            dias = int(self.cfg.get("time_machine", {}).get("dias", 60))
            try:
                import yfinance as yf
                d = yf.download(simbolo_yahoo(simbolo), period=f"{min(dias, 60)}d", interval="5m",
                                progress=False, auto_adjust=False, prepost=False)
                if isinstance(d.columns, pd.MultiIndex):
                    d.columns = d.columns.get_level_values(0)
                d = d.rename(columns=str.lower)[["open", "high", "low", "close"]].dropna()
                idx = pd.DatetimeIndex(d.index)
                d.index = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
                self._velas5[clave] = d.astype(float)
            except Exception as e:
                self.log(f"Time Machine: sin velas de 5 min de {simbolo} ({e!r}). Salto el filtro.")
                self._velas5[clave] = None
        return self._velas5[clave]

    def time_machine(self, simbolo: str, senal, ahora: pd.Timestamp, fin: pd.Timestamp,
                     tz, comision: float) -> tuple[bool, str, dict]:
        c = self.cfg.get("time_machine", {})
        if not c.get("activo", True):
            return True, "", {}
        hoy = ahora.tz_convert(tz).date()
        df5 = self._velas_5m(simbolo, hoy)
        if df5 is None:
            return True, "Time Machine sin datos", {}
        n_dias = dias_en_pool(df5, tz, hoy)
        if n_dias < int(c.get("dias_minimos", 15)):
            return True, f"Time Machine con pocos datos ({n_dias} días): no filtra", {}
        pool = construir_pool(df5, tz, hoy)
        loc = ahora.tz_convert(tz)
        franja = (loc.hour * 60 + loc.minute) // 5
        n_velas = max(1, int((fin - ahora) / pd.Timedelta(minutes=5)))
        p, stop, obj = senal.precio, senal.stop, senal.objetivo
        mc = simular(pool, p, stop, obj, franja, n_velas, int(c.get("simulaciones", 5000)))
        # beneficio/riesgo después de comisiones (entrada y salida)
        r_neto = (obj - p - 2 * comision * p) / (p - stop + 2 * comision * p)
        v, cuota, necesaria = ventaja(mc, r_neto)
        info = {"tm_objetivo_pct": round(100 * mc["p_objetivo"], 1), "tm_stop_pct": round(100 * mc["p_stop"], 1),
                "tm_ninguno_pct": round(100 * mc["p_ninguno"], 1),
                "tm_ventaja": None if v is None else round(v, 3), "tm_dias": n_dias}
        texto = (f"Time Machine ({n_dias} días, {mc['repeticiones']} simulaciones): objetivo antes "
                 f"{100 * mc['p_objetivo']:.0f} % · stop antes {100 * mc['p_stop']:.0f} % · "
                 f"ninguno {100 * mc['p_ninguno']:.0f} %")
        if v is None:
            return True, texto + " (ningún lado alcanzado: no filtra)", info
        texto += f" · necesita {100 * necesaria:.0f} % y tiene {100 * cuota:.0f} %"
        return v >= float(c.get("ventaja_minima", 0.0)), texto, info

    # ---------------- Noticias: evaluar si son buenas o malas para comprar
    def noticias(self, simbolo: str, region: str, ahora: pd.Timestamp) -> dict:
        """Evalúa las noticias del valor y devuelve
        {"bloquear": bool, "nota": -1..1, "texto": resumen}.
        La nota sube o baja la nota de la señal: buenas noticias empujan a comprar,
        malas noticias frenan, y las muy malas o un resultado aún por publicar bloquean."""
        c = self.cfg.get("noticias", {})
        neutro = {"bloquear": False, "nota": 0.0, "texto": ""}
        if not c.get("activo", True) or "/" in simbolo:
            return neutro
        clave = (simbolo, ahora.floor("30min").isoformat())
        if clave in self._eval_noticias:
            return self._eval_noticias[clave]
        partes, notas, pesos, bloqueo = [], [], [], None

        # 1) Titulares recientes (Yahoo Finance, también para valores europeos)
        horas = float(c.get("horas_titulares", 36))
        tit = self._titulares(simbolo, ahora, horas)
        nt, n_tit, ejemplos = nota_titulares(tit, ahora, float(c.get("vida_media_horas", 12)))
        if n_tit:
            notas.append(nt)
            pesos.append(1.0)
            partes.append(f"titulares {nt:+.2f} ({n_tit} con tono)" + (f": «{ejemplos[0]}»" if ejemplos else ""))

        # 2) Resultados trimestrales: si toca hoy y aún no se conocen, no se apuesta
        res = self._resultados(simbolo, ahora.date())
        if res["estado"] == "pendiente" and c.get("bloquear_resultados_pendientes", True):
            bloqueo = f"presenta resultados {res['fecha']} y aún no se conocen"
        elif res["estado"] == "publicado":
            maximo = float(c.get("sorpresa_nota_maxima_pct", 20))
            nr = max(-1.0, min(1.0, res["sorpresa"] / maximo))
            notas.append(nr)
            pesos.append(1.0)
            partes.append(f"resultados {res['fecha']}: sorpresa {res['sorpresa']:+.1f} % sobre lo esperado")

        # 3) Hechos relevantes en la SEC (solo EE. UU.)
        if region == "US" and c.get("bloquear_8k", True):
            graves, otros = self._hecho_relevante(simbolo, ahora, float(c.get("horas_8k", 24)))
            if graves:
                bloqueo = bloqueo or f"hecho relevante grave en la SEC ({graves})"
            elif otros:
                partes.append(f"8-K reciente ({otros}): se valora por los titulares")

        nota = sum(n * p for n, p in zip(notas, pesos)) / sum(pesos) if pesos else 0.0
        umbral = float(c.get("nota_bloqueo", -0.3))
        if bloqueo is None and nota <= umbral:
            bloqueo = f"noticias negativas (nota {nota:+.2f})"
        r = {"bloquear": bloqueo is not None, "nota": round(nota, 3),
             "texto": bloqueo or ("Noticias " + f"{nota:+.2f}: " + "; ".join(partes) if partes else "")}
        self._eval_noticias[clave] = r
        return r

    def _titulares(self, simbolo: str, ahora: pd.Timestamp, horas: float) -> list[tuple[pd.Timestamp, str]]:
        try:
            import yfinance as yf
            crudo = yf.Ticker(simbolo).get_news(count=30) or []
        except Exception as e:
            self._aviso_unico(f"news:{simbolo}", f"Noticias: no pude leer titulares de {simbolo} ({e!r}).")
            return []
        res = []
        for it in crudo:
            t, txt = leer_noticia(it)
            if t is not None and txt and ahora - pd.Timedelta(hours=horas) <= t <= ahora + pd.Timedelta(minutes=5):
                res.append((t, txt))
        return res

    def _resultados(self, simbolo: str, hoy: date) -> dict:
        """{"estado": "ninguno" | "pendiente" | "publicado", "fecha", "sorpresa"}"""
        clave = (simbolo, hoy)
        if clave in self._resultados_cache:
            return self._resultados_cache[clave]
        r = {"estado": "ninguno", "fecha": None, "sorpresa": 0.0}
        try:
            import yfinance as yf
            ed = yf.Ticker(simbolo).get_earnings_dates(limit=8)
            anterior = hoy - timedelta(days=3 if hoy.weekday() == 0 else 1)
            if ed is not None and not ed.empty:
                for ts, fila in ed.iterrows():
                    f = pd.Timestamp(ts).date()
                    if f not in (hoy, anterior):
                        continue
                    real = fila.get("Reported EPS")
                    sorpresa = fila.get("Surprise(%)")
                    if pd.isna(real):
                        r = {"estado": "pendiente", "fecha": f.strftime("%d-%m"), "sorpresa": 0.0}
                    else:
                        if pd.isna(sorpresa):
                            est = fila.get("EPS Estimate")
                            sorpresa = (real - est) / abs(est) * 100 if est and not pd.isna(est) else 0.0
                        r = {"estado": "publicado", "fecha": f.strftime("%d-%m"), "sorpresa": float(sorpresa)}
                    break
        except Exception as e:
            self._aviso_unico(f"cal:{simbolo}", f"Noticias: no pude leer los resultados de {simbolo} ({e!r}).")
        self._resultados_cache[clave] = r
        return r

    def _get_json(self, url: str):
        ua = self.cfg.get("noticias", {}).get("sec_user_agent") or UA_DEFECTO
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Encoding": "identity"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))

    def _hecho_relevante(self, simbolo: str, ahora: pd.Timestamp, horas: float) -> tuple[str, str]:
        """(puntos graves, otros puntos importantes) de los 8-K recientes."""
        graves, otros = set(), set()
        try:
            if self._cik is None:
                datos = self._get_json("https://www.sec.gov/files/company_tickers.json")
                self._cik = {v["ticker"].upper(): str(v["cik_str"]).zfill(10) for v in datos.values()}
            cik = self._cik.get(simbolo.upper().replace(".", "-"))
            if cik:
                rec = self._get_json(f"https://data.sec.gov/submissions/CIK{cik}.json")["filings"]["recent"]
                limite = ahora - pd.Timedelta(hours=horas)
                for form, acept, items in zip(rec.get("form", []), rec.get("acceptanceDateTime", []),
                                              rec.get("items", [])):
                    if form not in ("8-K", "8-K/A") or not acept:
                        continue
                    t = pd.Timestamp(acept)
                    t = t.tz_localize("UTC") if t.tz is None else t.tz_convert("UTC")
                    if t < limite:
                        break  # vienen de la más reciente a la más antigua
                    puntos = {x.strip() for x in str(items).split(",") if x.strip()}
                    graves |= puntos & ITEMS_8K_GRAVES
                    otros |= (puntos & ITEMS_8K_IMPORTANTES) - ITEMS_8K_GRAVES
        except Exception as e:
            self._aviso_unico(f"sec:{simbolo}", f"Noticias: no pude consultar la SEC para {simbolo} ({e!r}).")
        return ", ".join(sorted(graves)), ", ".join(sorted(otros))

    # ---------------- Escáner de EE. UU.
    def escanear_eeuu(self, excluir: set[str]) -> list[dict]:
        c = self.cfg.get("escaner_eeuu", {})
        if not c.get("activo", True):
            return []
        try:
            import yfinance as yf
            cotizaciones = []
            for lista in c.get("listas", ["most_actives", "day_gainers"]):
                try:
                    cotizaciones += (yf.screen(lista, count=int(c.get("por_lista", 50))) or {}).get("quotes", [])
                except Exception as e:
                    self.log(f"Escáner: la lista {lista} no respondió ({e!r}).")
            return elegir_candidatas(cotizaciones, excluir, c)
        except Exception as e:
            self.log(f"Escáner: fallo ({e!r}). Sigo con la lista fija.")
            return []


def elegir_candidatas(cotizaciones: list[dict], excluir: set[str], c: dict) -> list[dict]:
    """Filtra y ordena el resultado del escáner. Se queda con acciones grandes, caras y
    líquidas (evita los «chicharros») y prioriza volumen relativo alto y movimiento."""
    vistos, elegidas = set(), []
    for q in cotizaciones:
        s = str(q.get("symbol", "")).upper()
        if not s or s in vistos or s in excluir or "." in s or "^" in s:
            continue
        vistos.add(s)
        if q.get("quoteType", "EQUITY") != "EQUITY":
            continue
        precio = float(q.get("regularMarketPrice") or 0)
        cap = float(q.get("marketCap") or 0)
        vol_medio = float(q.get("averageDailyVolume3Month") or 0)
        vol_hoy = float(q.get("regularMarketVolume") or 0)
        cambio = float(q.get("regularMarketChangePercent") or 0)
        if precio < c.get("precio_minimo", 10) or cap < c.get("capitalizacion_minima", 2e9):
            continue
        if vol_medio < c.get("volumen_medio_minimo", 1e6):
            continue
        if abs(cambio) > c.get("cambio_maximo_pct", 25):
            continue  # ya ha pegado el salto (opa, resultados): demasiado tarde
        vol_rel = vol_hoy / vol_medio if vol_medio else 0
        elegidas.append({"simbolo": s, "nombre": q.get("shortName") or s, "region": "US",
                         "_orden": vol_rel + abs(cambio) / 5, "vol_rel": round(vol_rel, 2),
                         "cambio_pct": round(cambio, 2)})
    elegidas.sort(key=lambda x: x["_orden"], reverse=True)
    return elegidas[: int(c.get("max_extra", 8))]
