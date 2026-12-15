"""
Estrategia: ruptura del rango de apertura de Wall Street + VWAP, en BTC/EUR.

Toda la lógica de decisión está aquí, para que el backtest y el bot en vivo
usen exactamente las mismas reglas.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

NY = ZoneInfo("America/New_York")


def _hora(txt: str) -> time:
    h, m = txt.split(":")
    return time(int(h), int(m))


# ---------------------------------------------------------------- horario
@dataclass
class Horario:
    apertura: time
    fin_rango: time
    fin_entradas: time
    cierre_forzoso: time
    tz: ZoneInfo = NY

    @classmethod
    def desde_config(cls, cfg: dict) -> "Horario":
        h = cfg["horario_nueva_york"]
        ap = _hora(h["apertura"])
        fin_rango = (datetime.combine(date.today(), ap)
                     + timedelta(minutes=h["minutos_rango_apertura"])).time()
        return cls(ap, fin_rango, _hora(h["fin_entradas"]), _hora(h["cierre_forzoso"]))

    @classmethod
    def desde_ventana(cls, v: dict, minutos_rango: int) -> "Horario":
        ap = _hora(v["inicio"])
        fin_rango = (datetime.combine(date.today(), ap) + timedelta(minutes=minutos_rango)).time()
        return cls(ap, fin_rango, _hora(v["fin_entradas"]), _hora(v["cierre"]), ZoneInfo(v["zona"]))

    def momento(self, dia: date, t: time) -> pd.Timestamp:
        """Hora local de la bolsa de ese día, convertida a UTC."""
        return pd.Timestamp(datetime.combine(dia, t, tzinfo=self.tz)).tz_convert("UTC")

    def dia_de(self, ts: pd.Timestamp) -> date:
        return pd.Timestamp(ts).tz_convert(self.tz).date()


def es_dia_operable(dia: date, cfg: dict) -> bool:
    return dia.weekday() < 5 and dia.isoformat() not in cfg.get("dias_sin_operar", [])


# ---------------------------------------------------------------- indicadores
def preparar(velas: pd.DataFrame, span_tendencia: int = 288) -> pd.DataFrame:
    """velas: índice UTC y columnas open, high, low, close, volume.
    span_tendencia: nº de velas de la media de tendencia (más o menos un día)."""
    df = velas.copy()
    prev_close = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - prev_close).abs(),
                    (df["low"] - prev_close).abs()], axis=1).max(axis=1)
    df["atr"] = tr.rolling(14, min_periods=5).mean()
    df["vol_media"] = df["volume"].shift(1).rolling(20, min_periods=5).mean()
    df["ema_tendencia"] = df["close"].ewm(span=span_tendencia, adjust=False).mean()
    return df


def datos_sesion(df: pd.DataFrame, dia: date, hor: Horario, vela_min: int = 5) -> dict | None:
    """Rango de apertura y VWAP de la sesión de ese día. None si faltan datos."""
    ini = hor.momento(dia, hor.apertura)
    fin_rango = hor.momento(dia, hor.fin_rango)
    rango = df[(df.index >= ini) & (df.index < fin_rango)]
    esperadas = int((fin_rango - ini) / pd.Timedelta(minutes=vela_min))
    if len(rango) < max(1, int(esperadas * 0.8)):  # tolera alguna vela sin operaciones
        return None
    sesion = df[df.index >= ini]
    tipico = (sesion["high"] + sesion["low"] + sesion["close"]) / 3
    vol_acum = sesion["volume"].cumsum().replace(0, np.nan)
    vwap = (tipico * sesion["volume"]).cumsum() / vol_acum
    return {
        "rango_max": float(rango["high"].max()),
        "rango_min": float(rango["low"].min()),
        "vwap": vwap,
    }


def datos_sesion_movil(df: pd.DataFrame, dia: date, hor: Horario, minutos: int,
                       vela_min: int = 1) -> dict | None:
    """Para las ventanas de sesión continua: en vez del rango de apertura usa el rango de
    los últimos `minutos` antes de la vela actual (una consolidación, como las «banderas»
    del escáner de day-trader-skill). La VWAP sigue siendo la de toda la sesión."""
    ini = hor.momento(dia, hor.apertura)
    sesion = df[df.index >= ini]
    if len(sesion) < 2:
        return None
    ultima = sesion.index[-1]
    rango = sesion[(sesion.index >= ultima - pd.Timedelta(minutes=minutos)) & (sesion.index < ultima)]
    if len(rango) < max(1, int(minutos / vela_min * 0.8)):
        return None
    tipico = (sesion["high"] + sesion["low"] + sesion["close"]) / 3
    vol_acum = sesion["volume"].cumsum().replace(0, np.nan)
    vwap = (tipico * sesion["volume"]).cumsum() / vol_acum
    return {
        "rango_max": float(rango["high"].max()),
        "rango_min": float(rango["low"].min()),
        "vwap": vwap,
    }


# ---------------------------------------------------------------- señal
@dataclass
class Senal:
    precio: float
    stop: float
    objetivo: float
    puntuacion: float
    detalle: dict


def evaluar_entrada(df: pd.DataFrame, ts: pd.Timestamp, sesion: dict,
                    hor: Horario, cfg: dict, comision: float | None = None,
                    puntuacion_minima: float | None = None) -> Senal | None:
    """Mira la vela que empieza en `ts` (ya cerrada) y decide si comprar.
    comision: fracción por lado (0.0025 = 0,25 %)."""
    s = cfg["senal"]
    if comision is None:
        comision = cfg["costes"]["comision_pct"] / 100
    dia = hor.dia_de(ts)
    if not (hor.momento(dia, hor.fin_rango) <= ts < hor.momento(dia, hor.fin_entradas)):
        return None

    v = df.loc[ts]
    precio, atr = float(v["close"]), float(v["atr"])
    vwap = float(sesion["vwap"].get(ts, np.nan))
    if any(np.isnan(x) for x in (atr, vwap)) or atr <= 0:
        return None

    rmax, rmin = sesion["rango_max"], sesion["rango_min"]
    vol_ratio = float(v["volume"] / v["vol_media"]) if v["vol_media"] > 0 else 0.0
    extension = (precio - rmax) / atr

    # Reglas obligatorias (punto 7 del texto)
    if precio <= rmax:                                  # tiene que romper el máximo del rango
        return None
    if precio <= vwap:                                  # por encima de la VWAP
        return None
    if vol_ratio < s["volumen_minimo_vs_media"]:        # con volumen creciente
        return None
    if extension > s["max_extension_atr"]:              # sin perseguir el precio
        return None

    # Stop bajo el nivel que invalida la operación (mínimo del rango con un pequeño
    # colchón), objetivo a 2x el riesgo. Un stop muy pegado hace que las comisiones
    # se coman el beneficio, por eso se usa la estructura y no un stop estrecho.
    stop = rmin - s["colchon_atr_stop"] * atr
    dist_stop = (precio - stop) / precio
    if dist_stop > s["stop_maximo_pct"] / 100:
        return None  # el nivel que invalida la operación queda demasiado lejos
    if dist_stop < s["stop_minimo_pct"] / 100:
        # Stop demasiado pegado: con las comisiones no compensaría. Se aleja hasta el mínimo
        # (más margen al ruido) y el tamaño de la posición se reduce en proporción.
        stop = precio * (1 - s["stop_minimo_pct"] / 100)
        dist_stop = s["stop_minimo_pct"] / 100
    objetivo = precio + s["beneficio_riesgo"] * (precio - stop)
    mov_objetivo = (objetivo - precio) / precio
    if mov_objetivo < s["objetivo_minimo_pct"] / 100 or mov_objetivo <= 4 * comision:
        return None  # el movimiento esperado no compensa las comisiones

    # "Análisis": calidad de la señal, de 0 a 1
    rango_vela = float(v["high"] - v["low"])
    componentes = {
        "volumen": float(np.clip((vol_ratio - 1) / 2, 0, 1)),
        "fuerza_sobre_vwap": float(np.clip((precio - vwap) / atr / 2, 0, 1)),
        "tendencia_diaria": 1.0 if precio > float(v["ema_tendencia"]) else 0.0,
        "cierre_en_maximos": float((precio - v["low"]) / rango_vela) if rango_vela > 0 else 0.5,
    }
    puntuacion = float(np.mean(list(componentes.values())))
    if puntuacion < (s["puntuacion_minima"] if puntuacion_minima is None else puntuacion_minima):
        return None

    componentes.update(vol_ratio=round(vol_ratio, 2), extension_atr=round(extension, 2),
                       rango_max=rmax, rango_min=rmin, vwap=round(vwap, 2))
    return Senal(precio, stop, objetivo, puntuacion, componentes)


# ---------------------------------------------------------------- riesgo
def riesgo_pct(puntuacion: float, racha_perdidas: int, cfg: dict) -> float:
    """El bot decide cuánto arriesgar: más con señales buenas, menos tras pérdidas."""
    r = cfg["riesgo"]
    base = r["riesgo_min_pct"] + puntuacion * (r["riesgo_max_pct"] - r["riesgo_min_pct"])
    if racha_perdidas >= 4:
        base *= 0.25
    elif racha_perdidas >= 2:
        base *= 0.5
    return base


def tamano_posicion(saldo: float, senal: Senal, racha_perdidas: int, cfg: dict,
                    comision: float | None = None) -> tuple[float, float]:
    """Devuelve (euros a invertir, % de riesgo usado). 0 si no llega al mínimo."""
    r = cfg["riesgo"]
    if comision is None:
        comision = cfg["costes"]["comision_pct"] / 100
    rp = riesgo_pct(senal.puntuacion, racha_perdidas, cfg)
    dist_stop = (senal.precio - senal.stop) / senal.precio
    # pérdida si salta el stop = importe * (distancia al stop + 2 comisiones)
    importe = saldo * rp / 100 / (dist_stop + 2 * comision)
    importe = min(importe, saldo * r["max_posicion_pct_saldo"] / 100)
    if importe < r["orden_minima_eur"]:
        return 0.0, rp
    return round(importe, 2), rp


def puede_operar_hoy(saldo: float, saldo_inicio_dia: float, operaciones_hoy: int,
                     cfg: dict) -> tuple[bool, str]:
    r = cfg["riesgo"]
    if saldo < r["saldo_minimo_para_parar"]:
        return False, f"saldo {saldo:.2f}€ por debajo del mínimo ({r['saldo_minimo_para_parar']}€): bot parado"
    if r.get("max_operaciones_dia") is not None and operaciones_hoy >= r["max_operaciones_dia"]:
        return False, "máximo de operaciones del día alcanzado"
    if saldo_inicio_dia > 0 and (saldo_inicio_dia - saldo) / saldo_inicio_dia * 100 >= r["perdida_max_dia_pct"]:
        return False, "pérdida máxima diaria alcanzada"
    return True, ""


def revisar_orden(senal: Senal, importe: float, saldo: float, saldo_inicio_dia: float,
                  operaciones_hoy: int, cfg: dict, comision: float) -> tuple[float, list[str], list[str]]:
    """Gestor de riesgo al estilo de trader-risk / trader-budget de day-trader-skill:
    revisa la orden antes de enviarla. Devuelve (importe ajustado, bloqueos, ajustes).
    Si hay algún bloqueo, la orden no se hace."""
    r = cfg["riesgo"]
    bloqueos, ajustes = [], []
    p, stop, obj = senal.precio, senal.stop, senal.objetivo
    if not stop or stop >= p:
        return 0.0, ["sin stop válido por debajo de la entrada"], ajustes
    if r.get("max_operaciones_dia") is not None and operaciones_hoy >= r["max_operaciones_dia"]:
        bloqueos.append(f"ya hay {operaciones_hoy} operaciones hoy (máximo {r['max_operaciones_dia']})")
    # beneficio/riesgo después de pagar comisiones de entrada y salida
    rr = (obj - p - 2 * comision * p) / (p - stop + 2 * comision * p)
    minimo = r.get("beneficio_riesgo_neto_minimo", 1.0)
    if rr < minimo - 1e-9:
        bloqueos.append(f"beneficio/riesgo neto {rr:.2f} por debajo del mínimo {minimo}")
    perdida_unit = (p - stop) / p + 2 * comision          # pérdida por € invertido si salta el stop
    # tope de pérdida por operación (presupuesto)
    tope = saldo * r.get("max_perdida_operacion_pct", 100) / 100
    if importe * perdida_unit > tope:
        importe = tope / perdida_unit
        ajustes.append(f"importe recortado para no perder más de {tope:.2f} € en la operación")
    # margen que queda hasta la pérdida máxima del día
    if saldo_inicio_dia > 0:
        margen = saldo_inicio_dia * r["perdida_max_dia_pct"] / 100 - max(0.0, saldo_inicio_dia - saldo)
        if margen <= 0:
            bloqueos.append("pérdida máxima del día alcanzada")
        elif importe * perdida_unit > margen:
            importe = margen / perdida_unit
            ajustes.append(f"importe recortado al margen de pérdida del día ({margen:.2f} €)")
    if importe < r["orden_minima_eur"]:
        bloqueos.append(f"importe {importe:.2f} € por debajo de la orden mínima")
    return round(importe, 2), bloqueos, ajustes


def motivo_salida(precio_min: float, precio_max: float, ahora: pd.Timestamp,
                  pos: dict, hor: Horario, cfg: dict) -> tuple[str, float] | None:
    """Comprueba stop, objetivo, tiempo máximo y cierre forzoso.
    Si en el mismo intervalo se tocan stop y objetivo, se asume lo peor (stop)."""
    if precio_min <= pos["stop"]:
        return "stop", pos["stop"]
    if precio_max >= pos["objetivo"]:
        return "objetivo", pos["objetivo"]
    entrada = pd.Timestamp(pos["hora_entrada"])
    if ahora - entrada >= pd.Timedelta(minutes=cfg["senal"]["minutos_maximos_operacion"]):
        return "tiempo", None
    dia = hor.dia_de(entrada)
    if ahora >= hor.momento(dia, hor.cierre_forzoso):
        return "cierre_sesion", None
    return None


# ---------------------------------------------------------------- situaciones en velas de 5 min
# Las usan igual el bot y backtest.py. Solo miran velas ya cerradas.
ZONA_SITUACIONES = {"US": ZoneInfo("America/New_York"), "CRIPTO": ZoneInfo("UTC")}


def zona_region(region: str) -> ZoneInfo:
    return ZONA_SITUACIONES.get(region, ZoneInfo("Europe/Madrid"))


def a_5m(velas_1m: pd.DataFrame) -> pd.DataFrame:
    return velas_1m.resample("5min").agg({"open": "first", "high": "max", "low": "min",
                                          "close": "last", "volume": "sum"}).dropna(subset=["close"])


def preparar_5m(velas: pd.DataFrame, region: str) -> pd.DataFrame:
    d = velas[["open", "high", "low", "close", "volume"]].copy()
    loc = d.index.tz_convert(zona_region(region))
    d["dia"], d["minuto"] = loc.date, loc.hour * 60 + loc.minute
    pc = d["close"].shift()
    tr = pd.concat([d["high"] - d["low"], (d["high"] - pc).abs(), (d["low"] - pc).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(span=40, adjust=False).mean()
    g = d.groupby("dia")
    tipico = (d["high"] + d["low"] + d["close"]) / 3
    d["vwap"] = ((tipico * d["volume"]).groupby(d["dia"]).cumsum()
                 / d["volume"].groupby(d["dia"]).cumsum().replace(0, np.nan))
    d["n"] = g.cumcount()
    d["apertura_dia"] = g["open"].transform("first")
    d["max_dia"] = g["high"].cummax().groupby(d["dia"]).shift()
    d["ema_larga"] = d["close"].ewm(span=1440 if region == "CRIPTO" else 390, adjust=False).mean()
    d["vol_ratio"] = d["volume"] / d["volume"].shift().rolling(20, min_periods=5).mean()
    return d


def situaciones(d: pd.DataFrame) -> pd.DataFrame:
    """Tipos de entrada: rebote en la VWAP con tendencia alcista, nuevo máximo del día con
    volumen y ruptura de los últimos 30 minutos."""
    c, verde = d["close"], d["close"] > d["open"]
    return pd.DataFrame({
        "rebote_vwap": (c > d["ema_larga"]) & (d["low"].rolling(3).min() <= d["vwap"] * 1.0005)
                       & (c > d["vwap"]) & (c > d["high"].shift()) & verde & (d["n"] >= 12),
        "maximo_dia": (c > d["max_dia"]) & (c > d["vwap"]) & (d["vol_ratio"] > 1.2) & (d["n"] >= 6),
        "ruptura_30m": (c > d["high"].shift().rolling(6).max()) & (c > d["vwap"])
                       & (d["vol_ratio"] > 1.2) & (d["n"] >= 6),
    }, index=d.index)


def estado_mercado(indice: pd.Series | None) -> float:
    """De 0 (índice de referencia débil) a 1 (fuerte). Sin datos: neutro."""
    if indice is None or pd.isna(indice["vwap"]):
        return 0.5
    return 0.5 * float(indice["close"] > indice["vwap"]) + 0.5 * float(indice["close"] > indice["ema_larga"])


def mercado_en_caida(indice: pd.Series | None, cfg: dict) -> bool:
    if indice is None or pd.isna(indice["vwap"]):
        return False
    cambio = (indice["close"] / indice["apertura_dia"] - 1) * 100
    return bool(cambio <= -cfg["ritmo"]["caida_mercado_bloqueo_pct"] and indice["close"] < indice["vwap"])


def nota_global(tecnica: float, mercado: float, coste_total: float, objetivo_frac: float,
                tipo: str, cfg: dict) -> float:
    """Nota 0-1: calidad técnica, mercado, peso de los costes e historial del tipo de entrada."""
    coste = float(np.clip(1 - 2 * coste_total / max(objetivo_frac, 1e-9), 0, 1))
    hist = cfg["ritmo"]["historial_tipo"].get(tipo, 0.3)
    return 0.35 * tecnica + 0.2 * mercado + 0.3 * coste + 0.15 * hist


def senal_5m(fila: pd.Series, tipos: list[str], indice: pd.Series | None, cfg: dict,
             comision: float, deslizamiento: float, precio: float | None = None) -> Senal | None:
    """Convierte la última vela cerrada en una señal con stop según la volatilidad."""
    if not tipos or not fila["atr"] > 0 or pd.isna(fila["vwap"]):
        return None
    s, r = cfg["senal"], cfg["ritmo"]
    p = float(precio if precio else fila["close"])
    if abs(p - fila["close"]) > 0.75 * fila["atr"]:
        return None                                   # el precio ya se ha ido
    dist = max(r["stop_atr_5m"] * fila["atr"] / p, s["stop_minimo_pct"] / 100)
    if dist > s["stop_maximo_pct"] / 100:
        return None
    rango = fila["high"] - fila["low"]
    tecnica = float(np.mean([
        np.clip((fila["vol_ratio"] - 0.5) / 2, 0, 1) if not pd.isna(fila["vol_ratio"]) else 0,
        1.0 if fila["close"] > fila["ema_larga"] else 0.0,
        (fila["close"] - fila["low"]) / rango if rango > 0 else 0.5,
        np.clip((fila["close"] - fila["vwap"]) / fila["atr"] / 3, 0, 1)]))
    tipo = max(tipos, key=lambda t: r["historial_tipo"].get(t, 0.3))
    m = estado_mercado(indice)
    obj = s["beneficio_riesgo"] * dist
    nota = nota_global(tecnica, m, 2 * (comision + deslizamiento), obj, tipo, cfg)
    return Senal(p, p * (1 - dist), p * (1 + obj), nota,
                 {"tipo": tipo, "tecnica": round(tecnica, 2), "mercado": m})


def grupo(region: str) -> str:
    return region if region in ("US", "CRIPTO") else "EUROPA"


def nota_exigida(region: str, ahora: pd.Timestamp, ops_grupo: int, cfg: dict) -> float:
    """Ritmo: si el bot va por detrás de las operaciones previstas a esta hora baja la nota
    exigida; si va por delante, la sube. Nunca sale de [nota_minima, nota_maxima]."""
    r = cfg["ritmo"]
    g = r["grupos"][grupo(region)]
    loc = pd.Timestamp(ahora).tz_convert(zona_region(region))
    ini, fin = _hora(g["desde"]), _hora(g["hasta"])
    a, b = ini.hour * 60 + ini.minute, fin.hour * 60 + fin.minute
    avance = float(np.clip((loc.hour * 60 + loc.minute - a) / (b - a), 0, 1))
    objetivo = g.get("objetivo_finde", g["objetivo"]) if loc.weekday() >= 5 else g["objetivo"]
    prevista = 1 + avance * (objetivo - 1) if objetivo >= 1 else 0.0
    nota = g["nota_base"] + r["paso_nota"] * (ops_grupo + 1 - prevista)
    return float(np.clip(nota, g["nota_minima"], g["nota_maxima"]))
