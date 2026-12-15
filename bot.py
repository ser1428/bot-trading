"""
Bot de trading: bolsa (España, Reino Unido, Alemania, EE. UU.) y cripto (Bitcoin, Ethereum),
aprovechando las aperturas y cierres de las bolsas.

Lo lanza GitHub Actions cada hora en días laborables. Cada ejecución se encarga de las
"ventanas" de config.json que empiezan pronto (apertura y cierre de cada bolsa), vigila
las acciones con velas de 1 minuto, entra en la mejor señal y cierra todo dentro de la
ventana. Nunca deja posiciones abiertas de un día para otro.

Solo SIMULACIÓN: dinero ficticio, precios reales de Yahoo Finance y comisiones parecidas
a las de Interactive Brokers. Para dinero real haría falta conectar una cuenta de IBKR.
"""
from __future__ import annotations

import copy
import csv
import json
import os
import sys
import time as _time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

import strategy as st
from filtros import Filtros

AQUI = Path(__file__).parent
ESTADO = AQUI / "estado.json"
OPERACIONES = AQUI / "operaciones.csv"
LOG = AQUI / "bot.log"
CADA_SEGUNDOS = 10                                  # vigilancia de la posición abierta
LIMITE_ENTRADAS = pd.Timedelta(hours=5, minutes=25)  # relevo antes del corte de GitHub (5 h 55 min)
GUARDAR_CADA = pd.Timedelta(minutes=30)              # sube estado y operaciones al repositorio
DURACION_MINIMA_RELEVO = pd.Timedelta(minutes=10)    # evita lanzar ejecuciones en bucle si algo falla
MADRID = "Europe/Madrid"


# ---------------------------------------------------------------- utilidades
def log(msg: str) -> None:
    linea = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC  {msg}"
    print(linea, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(linea + "\n")


def recortar_log(max_lineas: int = 10000) -> None:
    if LOG.exists():
        lineas = LOG.read_text(encoding="utf-8").splitlines()
        if len(lineas) > max_lineas:
            LOG.write_text("\n".join(lineas[-max_lineas:]) + "\n", encoding="utf-8")


def ahora_utc() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def hora_madrid(ts=None) -> str:
    t = ahora_utc() if ts is None else pd.Timestamp(ts)
    return t.tz_convert(MADRID).strftime("%H:%M")


# ---------------------------------------------------------------- avisos en directo
_ISSUE = {"num": None}
TITULO_ISSUE = "Operaciones en directo"


def _gh(metodo: str, ruta: str, datos: dict | None = None):
    import urllib.request
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return None
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{ruta}", method=metodo,
        data=json.dumps(datos).encode() if datos is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"null")


def avisar(msg: str) -> None:
    """Publica un comentario en la issue 'Operaciones en directo' (visible en la app de GitHub)."""
    try:
        if _ISSUE["num"] is None:
            abiertas = _gh("GET", "/issues?state=open&per_page=100") or []
            num = next((i["number"] for i in abiertas if i.get("title") == TITULO_ISSUE), None)
            if num is None:
                creada = _gh("POST", "/issues", {"title": TITULO_ISSUE, "body":
                              "Aquí el bot publica en directo cada compra, venta y el resumen de cada sesión."})
                num = creada["number"] if creada else None
            _ISSUE["num"] = num
        if _ISSUE["num"]:
            _gh("POST", f"/issues/{_ISSUE['num']}/comments", {"body": msg})
    except Exception as e:
        print(f"(no pude publicar el aviso: {e!r})", flush=True)


# ---------------------------------------------------------------- config y estado
def cargar_config() -> dict:
    return json.loads((AQUI / "config.json").read_text(encoding="utf-8"))


def cargar_estado(cfg: dict) -> dict:
    e = json.loads(ESTADO.read_text(encoding="utf-8")) if ESTADO.exists() else {}
    e.setdefault("saldo_simulacion", cfg["saldo_inicial_simulacion"])
    e.setdefault("racha_perdidas", 0)
    e.setdefault("posicion", None)
    e.setdefault("parado", False)
    e.setdefault("ventanas", {})
    e.setdefault("dia", {})
    return e


def guardar_estado(estado: dict) -> None:
    ESTADO.write_text(json.dumps(estado, indent=2, ensure_ascii=False), encoding="utf-8")


CAMPOS_CSV = ["modo", "ventana", "region", "simbolo", "nombre", "entrada", "salida", "precio_entrada",
              "precio_salida", "importe_eur", "riesgo_pct", "puntuacion", "motivo", "comisiones_eur",
              "resultado_eur", "saldo_eur"]


def anotar_operacion(op: dict) -> None:
    if OPERACIONES.exists():
        cabecera = OPERACIONES.read_text(encoding="utf-8").splitlines()[:1]
        if cabecera and cabecera[0].split(",") != CAMPOS_CSV:
            OPERACIONES.rename(AQUI / "operaciones_antiguas.csv")
    nuevo = not OPERACIONES.exists()
    with OPERACIONES.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_CSV, extrasaction="ignore")
        if nuevo:
            w.writeheader()
        w.writerow(op)


# ---------------------------------------------------------------- mercados y ventanas
class Accion:
    def __init__(self, d: dict, cfg: dict):
        self.simbolo, self.nombre, self.region = d["simbolo"], d.get("nombre", d["simbolo"]), d["region"]
        c = cfg["costes"][self.region]
        self.com_pct = c["comision_pct"] / 100
        self.com_min = c.get("comision_min_eur", 0.0)
        self.impuesto = c.get("impuesto_compra_pct", 0.0) / 100
        self.desl = c["deslizamiento_pct"] / 100
        self.es_cripto = "/" in self.simbolo                  # p. ej. BTC/EUR (Bitvavo)
        self.span = 1440 if self.es_cripto else (390 if self.region == "US" else 510)  # ~1 día/sesión
        self.cfg = copy.deepcopy(cfg)
        self.cfg["senal"].update(cfg.get("ajustes_senal", {}).get(self.region, {}))
        self.cfg["riesgo"].update(cfg.get("ajustes_riesgo", {}).get(self.region, {}))

    def comision(self, importe: float, compra: bool) -> float:
        return max(self.com_min, importe * self.com_pct) + (importe * self.impuesto if compra else 0.0)

    def comision_frac(self, importe: float) -> float:
        """Coste medio por lado, como fracción, para una operación de este importe."""
        if importe <= 0:
            return self.com_pct
        return (self.comision(importe, True) + self.comision(importe, False)) / 2 / importe


def ajustar_ops(estado: dict, region: str, suma: int = 0) -> int:
    """Operaciones de hoy en ese mercado (EE. UU., Europa o cripto)."""
    ops = estado["dia"].setdefault("ops_grupo", {})
    g = st.grupo(region)
    ops[g] = ops.get(g, 0) + suma
    return ops[g]


def importe_tope(a: "Accion", saldo: float) -> float:
    return saldo * a.cfg["riesgo"]["max_posicion_pct_saldo"] / 100


class Ventana:
    def __init__(self, v: dict, cfg: dict, acciones: list[Accion]):
        self.id, self.nombre = v["id"], v["nombre"]
        self.todos_los_dias = v.get("todos_los_dias", False)   # cripto: también fines de semana
        self.avisos = v.get("avisos", True)                     # anunciar inicio y fin en la issue
        self.hor = st.Horario.desde_ventana(v, v.get("minutos_rango", cfg["minutos_rango"]))
        self.base = [a for a in acciones if a.region in v["regiones"]]
        self.acciones = list(self.base)
        # "apertura_cierre": rango de apertura (técnica original). "continua": toda la sesión,
        # con el rango de los últimos minutos (consolidaciones) y el escáner de EE. UU.
        self.tipo = v.get("tipo", "apertura_cierre")
        # situaciones en velas de 5 min (strategy.situaciones): sesiones continuas y cripto 24/7
        self.usa_situaciones = self.tipo == "continua" or self.todos_los_dias
        self.minutos_movil = v.get("minutos_rango_movil", 30)
        self.escaner = v.get("escaner", False)
        # None = sin límite de operaciones en la ventana
        self.max_ops = v.get("max_operaciones", cfg["riesgo"].get("max_operaciones_ventana"))
        self.ultimo_escaneo = None

    def dia(self, ts=None):
        return self.hor.dia_de(ahora_utc() if ts is None else ts)

    def tiempos(self, dia):
        h = self.hor
        return (h.momento(dia, h.apertura), h.momento(dia, h.fin_rango),
                h.momento(dia, h.fin_entradas), h.momento(dia, h.cierre_forzoso))


# ---------------------------------------------------------------- datos (Yahoo Finance)
VELA_EN_CURSO = {"activa": True}


def _cortar_vela_abierta(df: pd.DataFrame) -> pd.DataFrame:
    """Con VELA_EN_CURSO activa se conserva la vela que se está formando (para entrar en
    cuanto el precio cruza el nivel, sin esperar al cierre del minuto). Su volumen se
    extrapola al minuto completo para poder compararlo con la media."""
    ahora = ahora_utc()
    cerradas = df[df.index + pd.Timedelta(minutes=1) <= ahora]
    if not VELA_EN_CURSO["activa"] or len(cerradas) == len(df):
        return cerradas
    df = df.copy()
    t = df.index[-1]
    if t > ahora or ahora - t >= pd.Timedelta(minutes=1):
        return cerradas
    frac = max(0.25, (ahora - t) / pd.Timedelta(minutes=1))
    df.iloc[-1, df.columns.get_loc("volume")] = df["volume"].iloc[-1] / frac
    return df


_EX = {"ex": None}


def exchange():
    if _EX["ex"] is None:
        import ccxt
        _EX["ex"] = ccxt.bitvavo({"enableRateLimit": True})
        _EX["ex"].load_markets()
    return _EX["ex"]


def velas(simbolos: list[str]) -> dict[str, pd.DataFrame]:
    res = {}
    for s in [x for x in simbolos if "/" in x]:          # cripto: Bitvavo
        try:
            filas = exchange().fetch_ohlcv(s, "1m", limit=1000)
            d = pd.DataFrame(filas, columns=["ts", "open", "high", "low", "close", "volume"])
            d["ts"] = pd.to_datetime(d["ts"], unit="ms", utc=True)
            res[s] = _cortar_vela_abierta(d.set_index("ts").astype(float))
        except Exception as e:
            log(f"Sin datos de {s}: {e!r}")
    simbolos = [x for x in simbolos if "/" not in x]       # acciones: Yahoo Finance
    if not simbolos:
        return res
    import yfinance as yf
    crudo = yf.download(" ".join(simbolos), period="5d", interval="1m", group_by="ticker",
                        progress=False, auto_adjust=False, prepost=False, threads=True)
    for s in simbolos:
        try:
            d = crudo[s] if isinstance(crudo.columns, pd.MultiIndex) else crudo
            d = d.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
            idx = pd.DatetimeIndex(d.index)
            d.index = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
            res[s] = _cortar_vela_abierta(d.astype(float))
        except Exception as e:
            log(f"Sin datos de {s}: {e!r}")
    return res


def precio(simbolo: str) -> float:
    if "/" in simbolo:
        return float(exchange().fetch_ticker(simbolo)["last"])
    import yfinance as yf
    d = yf.download(simbolo, period="1d", interval="1m", progress=False, auto_adjust=False, prepost=False)
    if isinstance(d.columns, pd.MultiIndex):
        d.columns = d.columns.get_level_values(0)
    return float(d["Close"].dropna().iloc[-1])


# ---------------------------------------------------------------- operaciones (simuladas)
def saldo_actual(estado: dict) -> float:
    s = float(estado["saldo_simulacion"])
    pos = estado.get("posicion")
    if pos:
        try:
            s += pos["importe_eur"] * (precio(pos["simbolo"]) / pos["precio_entrada"] - 1)
        except Exception:
            pass
    return s


def comprar(estado: dict, a: Accion, v: Ventana, senal, importe: float, rp: float, otras: list[str],
            notas: list[str] | None = None) -> None:
    p = senal.precio * (1 + a.desl)   # último precio visto: comprar sin otra descarga
    riesgo_unit = (senal.precio - senal.stop) / senal.precio * p
    estado["posicion"] = {
        "simbolo": a.simbolo, "nombre": a.nombre, "region": a.region, "ventana": v.id,
        "hora_entrada": ahora_utc().isoformat(), "precio_entrada": p, "importe_eur": importe,
        "comision_entrada": a.comision(importe, True),
        "stop": p - riesgo_unit, "objetivo": p + a.cfg["senal"]["beneficio_riesgo"] * riesgo_unit,
        "puntuacion": round(senal.puntuacion, 2), "riesgo_pct": round(rp, 2), "analisis": senal.detalle,
    }
    guardar_estado(estado)
    pos = estado["posicion"]
    log(f"COMPRA {a.nombre} [{v.nombre}] {importe:.2f}€ a {p:.4f} | stop {pos['stop']:.4f}"
        f" | objetivo {pos['objetivo']:.4f} | nota {senal.puntuacion:.2f} | riesgo {rp:.1f}%")
    extra = f"\n\nTambién daban señal: {', '.join(otras)}" if otras else ""
    if notas:
        extra += "\n\n" + "\n".join(f"• {n}" for n in notas)
    avisar(f"🔵 **COMPRA {a.nombre}** ({v.nombre}) {hora_madrid()}\n\n"
           f"Invertido {importe:.2f} € a {p:.2f}\n\n"
           f"Stop {pos['stop']:.2f} · objetivo {pos['objetivo']:.2f} · "
           f"nota de la señal {senal.puntuacion:.2f} · riesgo {rp:.1f}%\n\n"
           f"Tipo: {str(senal.detalle.get('tipo', '')).replace('_', ' ')} · "
           f"mercado {senal.detalle.get('mercado', 0.5):.1f}/1{extra}")


def cerrar(estado: dict, acciones: dict[str, Accion], cfg: dict, motivo: str,
           precio_actual: float | None = None) -> None:
    pos = estado["posicion"]
    a = acciones.get(pos["simbolo"]) or Accion({"simbolo": pos["simbolo"], "region": pos["region"]}, cfg)
    p = (precio_actual if precio_actual else precio(pos["simbolo"])) * (1 - a.desl)
    valor = pos["importe_eur"] * p / pos["precio_entrada"]
    com = pos["comision_entrada"] + a.comision(valor, False)
    resultado = valor - pos["importe_eur"] - com
    estado["saldo_simulacion"] = round(estado["saldo_simulacion"] + resultado, 4)
    estado["racha_perdidas"] = estado["racha_perdidas"] + 1 if resultado < 0 else 0
    saldo = estado["saldo_simulacion"]
    anotar_operacion({
        "modo": cfg["modo"], "ventana": pos["ventana"], "region": pos["region"], "simbolo": pos["simbolo"],
        "nombre": pos["nombre"], "entrada": pos["hora_entrada"],
        "salida": ahora_utc().isoformat(timespec="seconds"),
        "precio_entrada": round(pos["precio_entrada"], 4), "precio_salida": round(p, 4),
        "importe_eur": pos["importe_eur"], "riesgo_pct": pos["riesgo_pct"], "puntuacion": pos["puntuacion"],
        "motivo": motivo, "comisiones_eur": round(com, 2), "resultado_eur": round(resultado, 2),
        "saldo_eur": round(saldo, 2),
    })
    log(f"VENTA {pos['nombre']} ({motivo}) a {p:.4f}  resultado {resultado:+.2f}€  saldo {saldo:.2f}€")
    icono = "🟢" if resultado >= 0 else "🔴"
    avisar(f"{icono} **VENTA {pos['nombre']}** {hora_madrid()} · motivo: {motivo}\n\n"
           f"Precio {pos['precio_entrada']:.2f} → {p:.2f} · invertido {pos['importe_eur']:.2f} €"
           f" · comisiones {com:.2f} €\n\n**Resultado: {resultado:+.2f} €** · saldo: {saldo:.2f} €")
    estado["posicion"] = None
    guardar_estado(estado)


# ---------------------------------------------------------------- continuidad y rapidez
def siguiente_apertura(v: "Ventana", dia) -> tuple:
    """(inicio, cierre, ventana) de la próxima sesión de la ventana a partir del día siguiente."""
    from datetime import timedelta
    d = dia + timedelta(days=1)
    while d.weekday() >= 5 and not v.todos_los_dias:
        d += timedelta(days=1)
    ini, _, _, cierre = v.tiempos(d)
    return ini, cierre, v


def precargar(v: "Ventana", filtros: Filtros, ahora: pd.Timestamp) -> None:
    """Antes de que abra la ventana descarga los 60 días de velas del Time Machine y evalúa las
    noticias de todos sus valores, para que al llegar la señal la decisión sea inmediata."""
    t0 = _time.time()
    for a in v.acciones:
        try:
            filtros._velas_5m(a.simbolo, ahora.tz_convert(v.hor.tz).date())
            if not a.es_cripto:
                filtros.noticias(a.simbolo, a.region, ahora)
        except Exception as e:
            log(f"Precarga de {a.nombre}: {e!r}")
    log(f"Precarga de {v.nombre}: {len(v.acciones)} valores listos en {_time.time() - t0:.0f} s.")


def guardar_en_repo() -> None:
    """Sube estado.json, operaciones.csv y bot.log a GitHub sin esperar al final de la ejecución."""
    import subprocess
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    try:
        def git(*args):
            return subprocess.run(["git", *args], cwd=AQUI, capture_output=True, text=True, timeout=60)
        for f in ("estado.json", "operaciones.csv", "bot.log"):
            if (AQUI / f).exists():
                git("add", f)
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        git("-c", "user.name=bot-trading", "-c", "user.email=bot-trading@users.noreply.github.com",
            "commit", "-q", "-m", f"Estado {ahora_utc():%Y-%m-%d %H:%M} UTC")
        for _ in range(3):
            git("pull", "--rebase", "-q", "-X", "theirs")
            if git("push", "-q").returncode == 0:
                return
            _time.sleep(5)
        log("No pude subir el estado al repositorio (lo intentaré más tarde).")
    except Exception as e:
        log(f"No pude subir el estado al repositorio: {e!r}")


def lanzar_siguiente() -> None:
    """Pone en cola la siguiente ejecución del bot para que no haya huecos: GitHub la arranca en
    cuanto termina esta (el horario programado de GitHub llega con mucho retraso)."""
    try:
        wf = os.environ.get("WORKFLOW_FILE", "bot.yml")
        _gh("POST", f"/actions/workflows/{wf}/dispatches", {"ref": "main"})
        log("Siguiente ejecución en cola.")
    except Exception as e:
        log(f"No pude poner en cola la siguiente ejecución: {e!r}")


# ---------------------------------------------------------------- bucle principal
def ejecutar(cfg: dict) -> None:
    if cfg["modo"] != "simulacion":
        log("El modo real de bolsa necesita una cuenta de Interactive Brokers conectada. Sigo en simulación.")
        cfg["modo"] = "simulacion"
    estado = cargar_estado(cfg)
    acciones = [Accion(d, cfg) for d in cfg["acciones"]]
    por_simbolo = {a.simbolo: a for a in acciones}
    ventanas = [Ventana(v, cfg, acciones) for v in cfg["ventanas"]]
    por_id = {v.id: v for v in ventanas}
    inicio_ejecucion = ahora_utc()
    filtros = Filtros(cfg, log)

    # Una posición de una ejecución anterior que se cortó se cierra ya.
    if estado.get("posicion"):
        v = por_id.get(estado["posicion"].get("ventana"))
        if not v or ahora_utc() >= v.tiempos(v.dia(estado["posicion"]["hora_entrada"]))[3]:
            log("Había una posición abierta de una ejecución anterior fuera de su ventana: la cierro.")
            cerrar(estado, por_simbolo, cfg, "recuperacion")

    if estado.get("parado"):
        log("Bot parado por saldo mínimo. Pon \"parado\": false en estado.json para reactivarlo.")
        return

    vistas_en_esta_ejecucion: set[str] = set()
    ultimo_aviso_espera = None
    ultima_busqueda = None
    ultimo_sin_senal = None
    ultimo_guardado = ahora_utc()
    cada_busqueda = pd.Timedelta(seconds=cfg.get("segundos_entre_busquedas", 20))
    while True:
        ahora = ahora_utc()
        hoy_madrid = ahora.tz_convert(MADRID).date().isoformat()
        if estado["dia"].get("fecha") != hoy_madrid:
            estado["dia"] = {"fecha": hoy_madrid, "saldo_inicio": saldo_actual(estado)}
            guardar_estado(estado)

        # --- estado de cada ventana hoy (y la siguiente apertura de cada una)
        activas, proximas = [], []
        for v in ventanas:
            dia = v.dia(ahora)
            if dia.weekday() >= 5 and not v.todos_los_dias:
                proximas.append(siguiente_apertura(v, dia))
                continue
            ini, fin_rango, fin_ent, cierre = v.tiempos(dia)
            reg = estado["ventanas"].get(v.id, {})
            if reg.get("dia") != dia.isoformat():
                reg = {"dia": dia.isoformat(), "ops": 0, "anunciada": False, "terminada": False}
                estado["ventanas"][v.id] = reg
            if reg["terminada"] or ahora >= cierre:
                if not reg["terminada"] and ahora >= cierre:
                    reg["terminada"] = True
                    if v.id in vistas_en_esta_ejecucion:
                        saldo = saldo_actual(estado)
                        log(f"--- Fin de {v.nombre}. Operaciones: {reg['ops']}. Saldo {saldo:.2f}€")
                        if v.avisos: avisar(f"⏹️ **Fin de {v.nombre}** · operaciones: {reg['ops']} · saldo: {saldo:.2f} € "
                               f"({(saldo / cfg['saldo_inicial_simulacion'] - 1) * 100:+.2f} % acumulado)")
                    guardar_estado(estado)
                proximas.append(siguiente_apertura(v, dia))   # mañana (o el próximo día hábil)
                continue
            if ahora >= ini - pd.Timedelta(minutes=20):
                activas.append((v, reg, fin_rango, fin_ent, cierre))
                if not reg["anunciada"]:
                    reg["anunciada"] = True
                    vistas_en_esta_ejecucion.add(v.id)
                    guardar_estado(estado)
                    log(f"--- {v.nombre}: rango {hora_madrid(ini)}-{hora_madrid(fin_rango)}, "
                        f"entradas hasta {hora_madrid(fin_ent)}, cierre {hora_madrid(cierre)} (Madrid)")
                    if v.avisos: avisar(f"▶️ **{v.nombre}** · saldo {saldo_actual(estado):.2f} €\n\n"
                           f"Vigilo: {', '.join(a.nombre for a in v.acciones)}\n\n"
                           f"Entradas hasta las {hora_madrid(fin_ent)} · cierro todo a las {hora_madrid(cierre)}")
                if getattr(v, "precargada", None) != reg["dia"]:
                    v.precargada = reg["dia"]
                    precargar(v, filtros, ahora)     # deja listos Time Machine y noticias antes de abrir
                vistas_en_esta_ejecucion.add(v.id)
                if v.escaner and fin_rango <= ahora < fin_ent:
                    escanear(v, cfg, filtros, por_simbolo, ahora)
            else:
                proximas.append((ini, cierre, v))

        # --- guardar en el repositorio cada cierto tiempo (para los informes en directo)
        if ahora - ultimo_guardado >= GUARDAR_CADA:
            ultimo_guardado = ahora
            guardar_en_repo()

        # --- relevo: GitHub corta a las 6 h; antes de eso esta ejecución deja paso a la siguiente,
        # que ya está en cola. Si hay una posición abierta la retoma la siguiente ejecución.
        if ahora - inicio_ejecucion >= LIMITE_ENTRADAS:
            log("Relevo: me apago para que siga la siguiente ejecución"
                + (" (retomará la posición abierta)." if estado.get("posicion") else "."))
            break

        # --- sin ventanas activas: esperar a la siguiente (nunca apagarse por esperar)
        if not activas and not estado.get("posicion"):
            proximas.sort(key=lambda x: x[0])
            ini, cierre, v = proximas[0]
            if ultimo_aviso_espera is None or ahora.floor("30min") != ultimo_aviso_espera:
                ultimo_aviso_espera = ahora.floor("30min")
                log(f"Esperando a {v.nombre} ({ini.tz_convert(MADRID):%d-%m %H:%M} Madrid).")
            _time.sleep(30)
            continue

        try:
            # --- vigilar la posición abierta
            pos = estado.get("posicion")
            if pos:
                v = por_id.get(pos["ventana"])
                p = precio(pos["simbolo"])
                salida = st.motivo_salida(p, p, ahora, pos, v.hor, por_simbolo.get(pos["simbolo"], Accion(
                    {"simbolo": pos["simbolo"], "region": pos["region"]}, cfg)).cfg)
                if salida:
                    cerrar(estado, por_simbolo, cfg, salida[0], p)
                    guardar_en_repo()
                    ultimo_guardado = ahora_utc()

            # --- buscar entradas (una posición cada vez)
            if not estado.get("posicion"):
                saldo = saldo_actual(estado)
                if saldo < cfg["riesgo"]["saldo_minimo_para_parar"]:
                    estado["parado"] = True
                    guardar_estado(estado)
                    avisar(f"⛔ Saldo {saldo:.2f} € por debajo del mínimo. Bot parado.")
                    break
                ini_dia = estado["dia"]["saldo_inicio"]
                perdida_dia = (ini_dia - saldo) / ini_dia * 100 if ini_dia else 0
                if (perdida_dia < cfg["riesgo"]["perdida_max_dia_pct"]
                        and (ultima_busqueda is None or ahora - ultima_busqueda >= cada_busqueda)):
                    ultima_busqueda = ahora
                    candidatas = [(v, reg) for v, reg, fr, fe, ci in activas
                                  if fr <= ahora < fe and (v.max_ops is None or reg["ops"] < v.max_ops)]
                    ops_grupo = {g: ajustar_ops(estado, g) for g in ("US", "CRIPTO", "ES")}
                    ops_grupo["EUROPA"] = ops_grupo.pop("ES")
                    hallazgos, revisadas = buscar(candidatas, saldo, filtros, ahora, ops_grupo)
                    if candidatas and not hallazgos and (
                            ultimo_sin_senal is None or ahora - ultimo_sin_senal >= pd.Timedelta(minutes=5)):
                        ultimo_sin_senal = ahora
                        log(f"{hora_madrid()} Madrid: sin señal ({revisadas} valores revisados en "
                            f"{', '.join(v.nombre for v, _ in candidatas)}).")
                    ops_hoy = sum(r.get("ops", 0) for r in estado["ventanas"].values()
                                  if r.get("dia") == hoy_madrid)
                    for senal, a, v, reg in hallazgos:
                        importe, rp = st.tamano_posicion(saldo, senal, estado["racha_perdidas"], a.cfg,
                                                         a.comision_frac(importe_tope(a, saldo)))
                        if importe <= 0:
                            continue
                        aprobada, notas = revisar(senal, a, v, importe, saldo, ini_dia, ops_hoy,
                                                  ahora, filtros)
                        if not aprobada:
                            continue
                        importe, info = aprobada
                        senal.detalle.update(info)
                        # riesgo real: lo que se perdería si salta el stop, con comisiones, sobre el saldo
                        rp = importe * ((senal.precio - senal.stop) / senal.precio
                                        + 2 * a.comision_frac(importe)) / saldo * 100
                        otras = [x[1].nombre for x in hallazgos if x[1] is not a]
                        comprar(estado, a, v, senal, importe, rp, otras, notas)
                        reg["ops"] += 1
                        ajustar_ops(estado, a.region, 1)
                        guardar_estado(estado)
                        break
        except Exception as e:  # un fallo de red no debe tumbar el bot
            log(f"Error: {e!r}")
            _time.sleep(20)
        _time.sleep(CADA_SEGUNDOS)

    guardar_estado(estado)


def valorar_noticias(senal, a: Accion, filtros: Filtros, ahora: pd.Timestamp, minimo: float):
    """Corrige la nota técnica de la señal con las noticias. Devuelve None si no se compra."""
    c = a.cfg.get("filtros", {}).get("noticias", {})
    tecnica = senal.puntuacion
    ev = filtros.noticias(a.simbolo, a.region, ahora)
    if ev["bloquear"]:
        log(f"{hora_madrid()} Madrid: {a.nombre} da señal técnica ({tecnica:.2f}) pero no compro: {ev['texto']}")
        return None
    nota = max(0.0, min(1.0, tecnica + float(c.get("peso_en_nota", 0.3)) * ev["nota"]))
    if nota < minimo:
        if ev["nota"] != 0 and tecnica >= minimo:
            log(f"{hora_madrid()} Madrid: {a.nombre} da señal ({tecnica:.2f}) pero las noticias la bajan a "
                f"{nota:.2f}. {ev['texto']}")
        return None
    if ev["nota"] != 0:
        senal.detalle["noticias"] = f"{ev['texto']} → nota de la señal {tecnica:.2f} → {nota:.2f}"
        senal.detalle["nota_tecnica"] = round(tecnica, 3)
        senal.detalle["nota_noticias"] = ev["nota"]
        if tecnica < minimo:
            log(f"{hora_madrid()} Madrid: {a.nombre}: las buenas noticias suben la señal de {tecnica:.2f} a "
                f"{nota:.2f}. {ev['texto']}")
    senal.puntuacion = nota
    return senal


def revisar(senal, a: Accion, v: Ventana, importe: float, saldo: float, saldo_inicio_dia: float,
            ops_hoy: int, ahora: pd.Timestamp, filtros: Filtros):
    """Antes de comprar: gestor de riesgo, noticias y Time Machine (day-trader-skill).
    Devuelve ((importe, info), notas) si se aprueba, o (None, notas) si se bloquea."""
    com = a.comision_frac(importe)
    importe, bloqueos, ajustes = st.revisar_orden(senal, importe, saldo, saldo_inicio_dia, ops_hoy, a.cfg, com)
    if bloqueos:
        log(f"{hora_madrid()} Madrid: {a.nombre} da señal pero el gestor de riesgo la bloquea: "
            + "; ".join(bloqueos))
        return None, bloqueos
    fin = min(v.tiempos(v.dia(ahora))[3],
              ahora + pd.Timedelta(minutes=a.cfg["senal"]["minutos_maximos_operacion"]))
    ok, texto, info = filtros.time_machine(a.simbolo, senal, ahora, fin, v.hor.tz, a.comision_frac(importe))
    if not ok:
        log(f"{hora_madrid()} Madrid: {a.nombre} da señal pero no entro. {texto}")
        return None, [texto]
    notas = list(ajustes) + ([senal.detalle["noticias"]] if senal.detalle.get("noticias") else []) \
        + ([texto] if texto else [])
    for n in notas:
        log(f"  {a.nombre}: {n}")
    return (importe, info), notas


def escanear(v: Ventana, cfg: dict, filtros: Filtros, por_simbolo: dict, ahora: pd.Timestamp) -> None:
    """Escáner de EE. UU. (trader-scanner): añade a la ventana los valores grandes y líquidos
    que más se mueven hoy (normalmente por noticias). Se repite cada cierto tiempo."""
    cada = pd.Timedelta(minutes=cfg.get("filtros", {}).get("escaner_eeuu", {}).get("refrescar_minutos", 60))
    if v.ultimo_escaneo is not None and ahora - v.ultimo_escaneo < cada:
        return
    v.ultimo_escaneo = ahora
    extra = filtros.escanear_eeuu({a.simbolo for a in v.base})
    peso = cfg.get("filtros", {}).get("escaner_eeuu", {}).get("peso_noticias", 2.0)
    valorados = []
    for d in extra:
        ev = filtros.noticias(d["simbolo"], "US", ahora)
        if ev["bloquear"]:
            log(f"Escáner: descarto {d['simbolo']}: {ev['texto']}")
            continue
        d["nota_noticias"] = ev["nota"]
        d["_orden"] = d.get("_orden", 0) + peso * ev["nota"]
        valorados.append(d)
    extra = sorted(valorados, key=lambda d: d["_orden"], reverse=True)
    nuevas = []
    for d in extra:
        a = por_simbolo.get(d["simbolo"]) or Accion(d, cfg)
        por_simbolo[a.simbolo] = a
        nuevas.append(a)
    antes = {a.simbolo for a in v.acciones}
    v.acciones = v.base + nuevas
    if extra:
        log(f"Escáner EE. UU. [{v.nombre}]: " + ", ".join(
            f"{d['simbolo']} ({d['cambio_pct']:+.1f} %, vol. x{d['vol_rel']}, noticias {d['nota_noticias']:+.2f})"
            for d in extra))
        anadidas = [a.nombre for a in nuevas if a.simbolo not in antes]
        if anadidas and v.avisos:
            avisar(f"🔎 **Escáner EE. UU.** ({v.nombre}) {hora_madrid()}: añado a la vigilancia "
                   + ", ".join(anadidas))


_RETRASOS: set = set()
_CAIDAS: set = set()
_BAJAS: set = set()
_CRIPTO_5M: dict = {}


def velas_5m_cripto(simbolo: str) -> pd.DataFrame | None:
    """Bitvavo limita a 1000 velas: con las de 5 min hay historia para la tendencia larga."""
    ahora = ahora_utc()
    ts, d = _CRIPTO_5M.get(simbolo, (None, None))
    if ts == ahora.floor("5min"):
        return d
    filas = exchange().fetch_ohlcv(simbolo, "5m", limit=1000)
    d = pd.DataFrame(filas, columns=["ts", "open", "high", "low", "close", "volume"])
    d["ts"] = pd.to_datetime(d["ts"], unit="ms", utc=True)
    d = d.set_index("ts").sort_index().astype(float)
    d = d[d.index + pd.Timedelta(minutes=5) <= ahora]
    _CRIPTO_5M[simbolo] = (ahora.floor("5min"), d)
    return d


def preparar_velas_5m(candidatas, datos: dict) -> dict[str, pd.DataFrame]:
    """Velas de 5 min cerradas, con indicadores, de los valores que usan situaciones y de los índices."""
    res = {}
    valores = {a.simbolo: a for v, _ in candidatas for a in v.acciones
               if v.usa_situaciones or a.simbolo in a.cfg["ritmo"]["indice"].values()}
    for s, a in valores.items():
        try:
            if a.es_cripto:
                d = velas_5m_cripto(s)
            else:
                d = datos.get(s)
                if d is None or len(d) < 30:
                    continue
                ultima = d.index[-1]
                d = st.a_5m(d)
                d = d[d.index + pd.Timedelta(minutes=5) <= ultima]   # solo velas ya cerradas
            if d is not None and len(d) >= 50:
                res[s] = st.preparar_5m(d, a.region)
        except Exception as e:
            log(f"Velas de 5 min de {a.nombre}: {e!r}")
    return res


def fila_indice(a: Accion, cinco: dict, ahora: pd.Timestamp):
    d = cinco.get(a.cfg["ritmo"]["indice"].get(a.region))
    if d is None or ahora - d.index[-1] > pd.Timedelta(minutes=30):
        return None
    return d.iloc[-1]


def senal_situacion(a: Accion, v: Ventana, df: pd.DataFrame, d: pd.DataFrame | None, indice, com: float):
    """Señal de la última vela de 5 min cerrada, al precio actual. Solo si la vela es reciente."""
    if d is None:
        return None
    cierre_vela = d.index[-1] + pd.Timedelta(minutes=5)
    if df.index[-1] - cierre_vela >= pd.Timedelta(minutes=5) or d["dia"].iloc[-1] != \
            df.index[-1].tz_convert(st.zona_region(a.region)).date():
        return None
    ult = st.situaciones(d.iloc[-60:]).iloc[-1]
    return st.senal_5m(d.iloc[-1], [t for t in ult.index if ult[t]], indice, a.cfg, com, a.desl,
                       float(df["close"].iloc[-1]))


def buscar(candidatas, saldo: float, filtros: Filtros | None = None, ahora: pd.Timestamp | None = None,
           ops_grupo: dict | None = None):
    """Evalúa la última vela cerrada de las acciones de las ventanas activas.
    Las noticias forman parte de la evaluación: la nota técnica de la señal se corrige con
    la nota de las noticias (buenas la suben, malas la bajan) antes de compararla con el mínimo."""
    hallazgos, revisadas = [], 0
    simbolos = sorted({a.simbolo for v, _ in candidatas for a in v.acciones})
    try:
        datos = velas(simbolos)
    except Exception as e:
        log(f"Error descargando datos: {e!r}")
        if "rate" in repr(e).lower() or "429" in repr(e):
            _time.sleep(60)   # Yahoo pide bajar el ritmo
        return [], 0
    ahora_b = ahora or ahora_utc()
    cinco = preparar_velas_5m(candidatas, datos)
    for v, reg in candidatas:
        dia = v.dia()
        for a in v.acciones:
            df = datos.get(a.simbolo)
            if df is None or len(df) < 30:
                continue
            retraso = ahora_b - df.index[-1]
            clave = (a.simbolo, dia.isoformat())
            if retraso > pd.Timedelta(minutes=4) and clave not in _RETRASOS:
                _RETRASOS.add(clave)
                log(f"Aviso: los precios de {a.nombre} llegan con {retraso.total_seconds() / 60:.0f} min de "
                    f"retraso (Yahoo Finance). Las señales de este valor no son en directo.")
            try:
                com = a.comision_frac(importe_tope(a, saldo))
                indice = fila_indice(a, cinco, ahora_b)
                if st.mercado_en_caida(indice, a.cfg):
                    if (a.region, dia) not in _CAIDAS:
                        _CAIDAS.add((a.region, dia))
                        log(f"{hora_madrid()} Madrid: mercado en caída fuerte ({st.grupo(a.region)}). "
                            "No compro en este mercado hasta que se recupere.")
                    continue
                if v.usa_situaciones:
                    senal = senal_situacion(a, v, df, cinco.get(a.simbolo), indice, com)
                else:
                    dfp = st.preparar(df, a.span)
                    ses = st.datos_sesion(dfp, dia, v.hor, 1)
                    if ses is None:
                        continue
                    senal = st.evaluar_entrada(dfp, dfp.index[-1], ses, v.hor, a.cfg, com, puntuacion_minima=0.0)
                    if senal:
                        m = st.estado_mercado(indice)
                        senal.detalle.update(tipo="ruptura_apertura", tecnica=round(senal.puntuacion, 2), mercado=m)
                        senal.puntuacion = st.nota_global(senal.puntuacion, m, 2 * (com + a.desl),
                                                          senal.objetivo / senal.precio - 1, "ruptura_apertura", a.cfg)
                revisadas += 1
                if not senal:
                    continue
                minimo = st.nota_exigida(a.region, ahora_b, (ops_grupo or {}).get(st.grupo(a.region), 0), a.cfg)
                clave = (a.simbolo, senal.detalle["tipo"], ahora_b.floor("5min"))
                if senal.puntuacion < minimo and clave not in _BAJAS:
                    _BAJAS.add(clave)
                    log(f"{hora_madrid()} Madrid: {a.nombre} ({senal.detalle['tipo']}) tiene nota "
                        f"{senal.puntuacion:.2f} y ahora se exige {minimo:.2f}.")
                if filtros:
                    senal = valorar_noticias(senal, a, filtros, ahora_b, minimo)
                elif senal.puntuacion < minimo:
                    senal = None
                if senal:
                    hallazgos.append((senal, a, v, reg))
            except Exception as e:
                log(f"Error evaluando {a.nombre}: {e!r}")
    hallazgos.sort(key=lambda x: x[0].puntuacion, reverse=True)
    return hallazgos, revisadas


def main() -> None:
    cfg = cargar_config()
    VELA_EN_CURSO["activa"] = cfg.get("entrada_vela_en_curso", True)
    inicio = ahora_utc()
    try:
        ejecutar(cfg)
    except Exception:
        log("Fallo grave:\n" + traceback.format_exc())
        avisar("⚠️ El bot ha tenido un fallo. Lo revisaré.")
        estado = cargar_estado(cfg)
        if estado.get("posicion"):
            try:
                cerrar(estado, {a["simbolo"]: Accion(a, cfg) for a in cfg["acciones"]}, cfg, "emergencia")
            except Exception:
                log("No pude cerrar la posición simulada.\n" + traceback.format_exc())
        sys.exit(1)
    finally:
        recortar_log()
        if ahora_utc() - inicio >= DURACION_MINIMA_RELEVO:
            lanzar_siguiente()


if __name__ == "__main__":
    main()
