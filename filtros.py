"""
Filtros extra antes de comprar, adaptados de «day-trader-skill»
(https://github.com/Jakeschincariol/day-trader-skill, de Jake Schincariol, licencia MIT).

La skill original es un conjunto de herramientas para que Claude ayude a operar a mano.
Aquí se han convertido en filtros automáticos para el bot:

- Time Machine (trader-timemachine): antes de comprar, repite miles de veces la sesión
  usando velas de 5 minutos de los últimos ~60 días a esa misma hora, y mide si el
  objetivo se toca antes que el stop con la frecuencia necesaria para ganar dinero.
- Noticias (trader-news / trader-analyst): no entra en un valor que presenta resultados
  hoy (o los presentó ayer), ni en uno de EE. UU. con un hecho relevante (8-K importante)
  en las últimas horas.
- Escáner de EE. UU. (trader-scanner): en cada ventana de EE. UU. añade a la lista fija
  las acciones grandes y líquidas que más se mueven ese día.

Todo falla «abierto»: si una fuente de datos no responde, el filtro se salta (y se anota
en bot.log) en lugar de bloquear el bot.
"""
from __future__ import annotations

import json
import random
import urllib.request
from datetime import date, timedelta

import pandas as pd

# Puntos del formulario 8-K que mueven el precio (los mismos que usa trader-news)
ITEMS_8K_IMPORTANTES = {"1.03", "1.05", "2.02", "2.04", "2.06", "3.01", "4.02", "5.01", "5.02"}
UA_DEFECTO = "bot-trading-simulacion ser1428@users.noreply.github.com"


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
        self._resultados: dict[tuple[str, date], tuple[bool, str]] = {}
        self._sec: dict[tuple[str, str], tuple[bool, str]] = {}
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

    # ---------------- Noticias y resultados
    def noticias(self, simbolo: str, region: str, ahora: pd.Timestamp) -> tuple[bool, str]:
        """(se puede operar, motivo si no)."""
        c = self.cfg.get("noticias", {})
        if not c.get("activo", True) or "/" in simbolo:
            return True, ""
        hoy = ahora.date()
        clave = (simbolo, hoy)
        if c.get("bloquear_resultados", True):
            if clave not in self._resultados:
                self._resultados[clave] = self._resultados_cerca(simbolo, hoy)
            ok, motivo = self._resultados[clave]
            if not ok:
                return False, motivo
        if region == "US" and c.get("bloquear_8k", True):
            clave_sec = (simbolo, ahora.floor("30min").isoformat())
            if clave_sec not in self._sec:
                self._sec[clave_sec] = self._hecho_relevante(simbolo, ahora, float(c.get("horas_8k", 24)))
            ok, motivo = self._sec[clave_sec]
            if not ok:
                return False, motivo
        return True, ""

    def _resultados_cerca(self, simbolo: str, hoy: date) -> tuple[bool, str]:
        try:
            import yfinance as yf
            cal = yf.Ticker(simbolo).calendar or {}
            fechas = cal.get("Earnings Date") or []
            if not isinstance(fechas, (list, tuple)):
                fechas = [fechas]
            ayer = hoy - timedelta(days=3 if hoy.weekday() == 0 else 1)
            for f in fechas:
                f = pd.Timestamp(f).date()
                if f == hoy:
                    return False, f"presenta resultados hoy ({f})"
                if f == ayer:
                    return False, f"presentó resultados el día anterior ({f})"
        except Exception as e:
            self._aviso_unico(f"cal:{simbolo}", f"Noticias: no pude leer el calendario de resultados de "
                                                f"{simbolo} ({e!r}). No filtro por resultados.")
        return True, ""

    def _get_json(self, url: str):
        ua = self.cfg.get("noticias", {}).get("sec_user_agent") or UA_DEFECTO
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Encoding": "identity"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))

    def _hecho_relevante(self, simbolo: str, ahora: pd.Timestamp, horas: float) -> tuple[bool, str]:
        try:
            if self._cik is None:
                datos = self._get_json("https://www.sec.gov/files/company_tickers.json")
                self._cik = {v["ticker"].upper(): str(v["cik_str"]).zfill(10) for v in datos.values()}
            cik = self._cik.get(simbolo.upper().replace(".", "-"))
            if not cik:
                return True, ""  # ETF (SPY, QQQ) u otro sin ficha en la SEC
            rec = self._get_json(f"https://data.sec.gov/submissions/CIK{cik}.json")["filings"]["recent"]
            limite = ahora - pd.Timedelta(hours=horas)
            for form, acept, items in zip(rec.get("form", []), rec.get("acceptanceDateTime", []),
                                          rec.get("items", [])):
                if form not in ("8-K", "8-K/A") or not acept:
                    continue
                t = pd.Timestamp(acept)
                t = t.tz_localize("UTC") if t.tz is None else t.tz_convert("UTC")
                if t < limite:
                    break  # vienen ordenadas de la más reciente a la más antigua
                puntos = {x.strip() for x in str(items).split(",") if x.strip()}
                importantes = puntos & ITEMS_8K_IMPORTANTES
                if importantes:
                    return False, (f"hecho relevante 8-K (puntos {', '.join(sorted(importantes))}) "
                                   f"publicado {t.strftime('%d-%m %H:%M')} UTC")
        except Exception as e:
            self._aviso_unico(f"sec:{simbolo}", f"Noticias: no pude consultar la SEC para {simbolo} ({e!r}). "
                                                f"No filtro por 8-K.")
        return True, ""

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
