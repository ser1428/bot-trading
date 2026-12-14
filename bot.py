"""
Bot de trading: ruptura de la apertura de Wall Street, en cripto y en acciones de EE. UU.

Se ejecuta una vez por día laborable (lo lanza GitHub Actions). Durante la primera
parte de la sesión de Nueva York vigila todos los mercados de config.json con velas
de 1 minuto, entra en el que dé la mejor señal y cierra todo antes de apagarse.

Modo "simulacion" (por defecto): dinero ficticio, precios reales
  - cripto: Bitvavo (vía ccxt)
  - acciones: Yahoo Finance (vía yfinance), con comisiones tipo Interactive Brokers
Modo "real": solo cripto, con BITVAVO_API_KEY y BITVAVO_API_SECRET. Las acciones siguen
en simulación hasta conectar una cuenta de Interactive Brokers.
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

AQUI = Path(__file__).parent
ESTADO = AQUI / "estado.json"
OPERACIONES = AQUI / "operaciones.csv"
LOG = AQUI / "bot.log"
CADA_SEGUNDOS = 15


# ---------------------------------------------------------------- utilidades
def log(msg: str) -> None:
    linea = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC  {msg}"
    print(linea, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(linea + "\n")


def recortar_log(max_lineas: int = 8000) -> None:
    if LOG.exists():
        lineas = LOG.read_text(encoding="utf-8").splitlines()
        if len(lineas) > max_lineas:
            LOG.write_text("\n".join(lineas[-max_lineas:]) + "\n", encoding="utf-8")


def hora_madrid(ts=None) -> str:
    t = pd.Timestamp.now(tz="UTC") if ts is None else pd.Timestamp(ts)
    return t.tz_convert("Europe/Madrid").strftime("%H:%M")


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
    if ESTADO.exists():
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    return {"saldo_simulacion": cfg["saldo_inicial_simulacion"], "racha_perdidas": 0,
            "ultima_sesion": None, "posicion": None, "parado": False}


def guardar_estado(estado: dict) -> None:
    ESTADO.write_text(json.dumps(estado, indent=2, ensure_ascii=False), encoding="utf-8")


CAMPOS_CSV = ["modo", "mercado", "simbolo", "entrada", "salida", "precio_entrada", "precio_salida",
              "importe_eur", "riesgo_pct", "puntuacion", "motivo", "comisiones_eur",
              "resultado_eur", "saldo_eur"]


def anotar_operacion(op: dict) -> None:
    if OPERACIONES.exists():
        cabecera = OPERACIONES.read_text(encoding="utf-8").splitlines()[:1]
        if cabecera and cabecera[0].split(",") != CAMPOS_CSV:
            # formato antiguo: se renombra para empezar uno nuevo sin mezclar columnas
            OPERACIONES.rename(AQUI / "operaciones_antiguas.csv")
    nuevo = not OPERACIONES.exists()
    with OPERACIONES.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_CSV, extrasaction="ignore")
        if nuevo:
            w.writeheader()
        w.writerow(op)


# ---------------------------------------------------------------- mercados
def _cortar_vela_abierta(df: pd.DataFrame, vela_min: int) -> pd.DataFrame:
    ahora = pd.Timestamp.now(tz="UTC")
    return df[df.index + pd.Timedelta(minutes=vela_min) <= ahora]


class Mercado:
    """Un instrumento (cripto o acción) con sus costes y ajustes propios."""

    def __init__(self, def_mercado: dict, cfg: dict):
        self.tipo = def_mercado["tipo"]                 # "cripto" | "accion"
        self.simbolo = def_mercado["simbolo"]
        self.nombre = def_mercado.get("nombre", self.simbolo)
        c = cfg["costes"][self.tipo]
        self.com_pct = c["comision_pct"] / 100
        self.com_min = c.get("comision_min_eur", 0.0)
        self.desl = c["deslizamiento_pct"] / 100
        self.span = 1440 if self.tipo == "cripto" else 390   # ~1 día de velas de 1 min
        # cfg con los ajustes de señal propios de este mercado
        self.cfg = copy.deepcopy(cfg)
        self.cfg["senal"].update(cfg.get("ajustes_senal", {}).get(self.tipo, {}))

    def comision(self, importe: float) -> float:
        return max(self.com_min, importe * self.com_pct)

    def comision_frac(self, importe: float) -> float:
        return self.comision(importe) / importe if importe > 0 else self.com_pct


class Datos:
    """Descarga velas y precios de todos los mercados (cripto vía ccxt, acciones vía yfinance)."""

    def __init__(self, cfg: dict, real: bool):
        self.cfg, self.real = cfg, real
        self.vela_min = cfg.get("vela_minutos", 1)
        self.tf = f"{self.vela_min}m"
        self._ex = None

    @property
    def ex(self):
        if self._ex is None:
            import ccxt
            opciones = {"enableRateLimit": True}
            if self.real:
                clave = os.environ.get("BITVAVO_API_KEY")
                secreto = os.environ.get("BITVAVO_API_SECRET")
                if not clave or not secreto:
                    raise SystemExit("Modo real sin BITVAVO_API_KEY / BITVAVO_API_SECRET. Paro.")
                opciones.update(apiKey=clave, secret=secreto)
            self._ex = getattr(ccxt, self.cfg["exchange"])(opciones)
            self._ex.load_markets()
        return self._ex

    # --- velas
    def velas_cripto(self, simbolo: str) -> pd.DataFrame:
        filas = self.ex.fetch_ohlcv(simbolo, self.tf, limit=1000)
        df = pd.DataFrame(filas, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
        return _cortar_vela_abierta(df.set_index("ts").astype(float), self.vela_min)

    def velas_acciones(self, simbolos: list[str]) -> dict[str, pd.DataFrame]:
        if not simbolos:
            return {}
        import yfinance as yf
        crudo = yf.download(" ".join(simbolos), period="5d", interval=self.tf, group_by="ticker",
                            progress=False, auto_adjust=False, prepost=False, threads=True)
        res = {}
        for s in simbolos:
            try:
                d = crudo[s] if isinstance(crudo.columns, pd.MultiIndex) else crudo
                d = d.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
                idx = pd.DatetimeIndex(d.index)
                d.index = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
                res[s] = _cortar_vela_abierta(d.astype(float), self.vela_min)
            except Exception as e:
                log(f"Sin datos de {s}: {e!r}")
        return res

    # --- precio actual
    def precio(self, m: Mercado) -> float:
        if m.tipo == "cripto":
            return float(self.ex.fetch_ticker(m.simbolo)["last"])
        import yfinance as yf
        d = yf.download(m.simbolo, period="1d", interval="1m", progress=False,
                        auto_adjust=False, prepost=False)
        if isinstance(d.columns, pd.MultiIndex):
            d.columns = d.columns.get_level_values(0)
        return float(d["Close"].dropna().iloc[-1])


# ---------------------------------------------------------------- cartera
class Cartera:
    """Saldo y operaciones. En simulación todo es ficticio; en real solo la cripto va al exchange."""

    def __init__(self, cfg: dict, estado: dict, datos: Datos):
        self.cfg, self.estado, self.datos = cfg, estado, datos
        self.real = cfg["modo"] == "real"

    def saldo(self) -> float:
        if not self.real:
            pos = self.estado.get("posicion")
            extra = 0.0
            if pos:  # valor de mercado de la posición abierta
                try:
                    p = self.datos.precio(self._mercado(pos))
                    extra = pos["importe_eur"] * (p / pos["precio_entrada"] - 1)
                except Exception:
                    pass
            return float(self.estado["saldo_simulacion"]) + extra
        ex, par = self.datos.ex, self.cfg["mercados"][0]["simbolo"]
        base, cotiza = par.split("/")
        b = ex.fetch_balance()
        return float(b["total"].get(cotiza, 0) or 0) + float(b["total"].get(base, 0) or 0) * \
            float(ex.fetch_ticker(par)["last"])

    def _mercado(self, pos: dict) -> Mercado:
        d = next((x for x in self.cfg["mercados"] if x["simbolo"] == pos["simbolo"]),
                 {"tipo": pos["tipo"], "simbolo": pos["simbolo"]})
        return Mercado(d, self.cfg)

    def comprar(self, m: Mercado, importe: float) -> tuple[float, float, float]:
        """Devuelve (precio de compra, cantidad, comisión en €)."""
        p = self.datos.precio(m)
        if self.real and m.tipo == "cripto":
            ex = self.datos.ex
            cantidad = float(ex.amount_to_precision(m.simbolo, importe / p))
            orden = self._esperar(ex.create_market_buy_order(m.simbolo, cantidad), m.simbolo)
            precio = float(orden.get("average") or p)
            fee = (orden.get("fee") or {}).get("cost")
            return precio, float(orden.get("filled") or cantidad), float(fee) if fee is not None else m.comision(importe)
        precio = p * (1 + m.desl)
        return precio, importe / precio, m.comision(importe)

    def vender(self, pos: dict) -> tuple[float, float]:
        """Devuelve (precio de venta, comisión en €). En simulación ajusta el saldo."""
        m = self._mercado(pos)
        p = self.datos.precio(m)
        if self.real and m.tipo == "cripto":
            ex = self.datos.ex
            base = m.simbolo.split("/")[0]
            libre = float(ex.fetch_balance()["free"].get(base, 0) or 0)
            cantidad = float(ex.amount_to_precision(m.simbolo, min(pos["cantidad"], libre)))
            orden = self._esperar(ex.create_market_sell_order(m.simbolo, cantidad), m.simbolo)
            precio = float(orden.get("average") or p)
            fee = (orden.get("fee") or {}).get("cost")
            return precio, float(fee) if fee is not None else m.comision(cantidad * precio)
        precio = p * (1 - m.desl)
        valor = pos["importe_eur"] * precio / pos["precio_entrada"]
        com = m.comision(valor)
        self.estado["saldo_simulacion"] = round(
            self.estado["saldo_simulacion"] + valor - pos["importe_eur"] - pos["comision_entrada"] - com, 4)
        return precio, com

    def _esperar(self, orden: dict, simbolo: str) -> dict:
        for _ in range(10):
            if orden.get("status") == "closed":
                return orden
            _time.sleep(1)
            orden = self.datos.ex.fetch_order(orden["id"], simbolo)
        return orden


# ---------------------------------------------------------------- lógica de sesión
def cerrar(cartera: Cartera, estado: dict, motivo: str) -> None:
    pos = estado["posicion"]
    saldo_antes = cartera.saldo() if cartera.real else estado["saldo_simulacion"]
    precio, com = cartera.vender(pos)
    if cartera.real:
        saldo = cartera.saldo()
        resultado = saldo - pos.get("saldo_antes_entrada", saldo_antes)
    else:
        saldo = estado["saldo_simulacion"]
        resultado = saldo - saldo_antes
    estado["racha_perdidas"] = estado["racha_perdidas"] + 1 if resultado < 0 else 0
    anotar_operacion({
        "modo": cartera.cfg["modo"], "mercado": pos["tipo"], "simbolo": pos["simbolo"],
        "entrada": pos["hora_entrada"], "salida": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds"),
        "precio_entrada": round(pos["precio_entrada"], 4), "precio_salida": round(precio, 4),
        "importe_eur": pos["importe_eur"], "riesgo_pct": pos["riesgo_pct"], "puntuacion": pos["puntuacion"],
        "motivo": motivo, "comisiones_eur": round(pos["comision_entrada"] + com, 2),
        "resultado_eur": round(resultado, 2), "saldo_eur": round(saldo, 2),
    })
    log(f"VENTA {pos['nombre']} ({motivo}) a {precio:.4f}  resultado {resultado:+.2f}€  saldo {saldo:.2f}€")
    icono = "🟢" if resultado >= 0 else "🔴"
    avisar(f"{icono} **VENTA {pos['nombre']}** {hora_madrid()} · motivo: {motivo}\n\n"
           f"Precio {pos['precio_entrada']:.2f} → {precio:.2f} · invertido {pos['importe_eur']:.2f} €"
           f" · comisiones {pos['comision_entrada'] + com:.2f} €\n\n"
           f"**Resultado: {resultado:+.2f} €** · saldo: {saldo:.2f} €")
    estado["posicion"] = None
    guardar_estado(estado)


def buscar_senales(datos: Datos, mercados: list[Mercado], hoy, hor, saldo: float, cartera_real: bool):
    """Evalúa la última vela cerrada de cada mercado. Devuelve [(senal, mercado, ts)] y un resumen."""
    hallazgos, vistos = [], 0
    acciones = [m for m in mercados if m.tipo == "accion" and not cartera_real]
    velas = {}
    try:
        velas.update(datos.velas_acciones([m.simbolo for m in acciones]))
    except Exception as e:
        log(f"Error descargando acciones: {e!r}")
    for m in mercados:
        try:
            if m.tipo == "cripto":
                df = datos.velas_cripto(m.simbolo)
            elif m.simbolo in velas:
                df = velas[m.simbolo]
            else:
                continue
            if len(df) < 30:
                continue
            dfp = st.preparar(df, m.span)
            ses = st.datos_sesion(dfp, hoy, hor, datos.vela_min)
            if ses is None:
                continue
            vistos += 1
            ts = dfp.index[-1]
            senal = st.evaluar_entrada(dfp, ts, ses, hor, m.cfg, m.comision_frac(saldo))
            if senal:
                hallazgos.append((senal, m, ts))
        except Exception as e:
            log(f"Error evaluando {m.nombre}: {e!r}")
    hallazgos.sort(key=lambda x: x[0].puntuacion, reverse=True)
    return hallazgos, vistos


def sesion(cfg: dict) -> None:
    hor = st.Horario.desde_config(cfg)
    estado = cargar_estado(cfg)
    real = cfg["modo"] == "real"
    datos = Datos(cfg, real)
    cartera = Cartera(cfg, estado, datos)
    mercados = [Mercado(d, cfg) for d in cfg["mercados"]]
    if real and any(m.tipo == "accion" for m in mercados):
        log("Modo real: las acciones se ignoran hasta conectar Interactive Brokers.")
        mercados = [m for m in mercados if m.tipo == "cripto"]
    ahora = pd.Timestamp.now(tz="UTC")
    hoy = ahora.tz_convert(st.NY).date()

    # Posición que quedó abierta de una ejecución anterior cortada: se cierra ya.
    if estado.get("posicion"):
        log("Había una posición abierta de una ejecución anterior: la cierro.")
        cerrar(cartera, estado, "recuperacion")

    if not st.es_dia_operable(hoy, cfg):
        log(f"{hoy}: día sin mercado en EE. UU. No opero.")
        return
    if estado.get("ultima_sesion") == hoy.isoformat():
        log("La sesión de hoy ya se hizo. Salgo.")
        return
    apertura = hor.momento(hoy, hor.apertura)
    fin = hor.momento(hoy, hor.cierre_forzoso)
    fin_entradas = hor.momento(hoy, hor.fin_entradas)
    if not (apertura - pd.Timedelta(minutes=40) <= ahora <= apertura + pd.Timedelta(minutes=40)):
        log(f"Fuera de la ventana de arranque (apertura {apertura}). Salgo.")
        return
    if estado.get("parado"):
        log("Bot parado por saldo mínimo. Revisa la estrategia y pon \"parado\": false en estado.json.")
        avisar("⛔ El bot está parado por saldo mínimo. Hay que revisarlo antes de que vuelva a operar.")
        return

    estado["ultima_sesion"] = hoy.isoformat()
    guardar_estado(estado)
    saldo_inicio = cartera.saldo()
    nombres = ", ".join(m.nombre for m in mercados)
    log(f"=== Sesión {hoy} | modo {cfg['modo']} | saldo {saldo_inicio:.2f}€ | velas de {datos.vela_min} min ===")
    log(f"Mercados: {nombres}")
    avisar(f"▶️ **Sesión {hoy}** ({cfg['modo']}) · saldo {saldo_inicio:.2f} €\n\n"
           f"Vigilo con velas de {datos.vela_min} min: {nombres}\n\n"
           f"Busco entradas hasta las {hora_madrid(fin_entradas)} y cierro todo a las {hora_madrid(fin)}")

    if ahora < apertura:
        espera = (apertura - ahora).total_seconds()
        log(f"Espero {espera/60:.0f} min a la apertura de Nueva York.")
        _time.sleep(max(0, espera))

    ops_hoy, ultimo_min = 0, None
    while True:
        ahora = pd.Timestamp.now(tz="UTC")
        try:
            pos = estado.get("posicion")
            if pos:
                p = datos.precio(cartera._mercado(pos))
                salida = st.motivo_salida(p, p, ahora, pos, hor, cfg)
                if salida:
                    cerrar(cartera, estado, salida[0])
            if ahora >= fin:
                break

            if not estado.get("posicion"):
                saldo = cartera.saldo()
                ok, motivo = st.puede_operar_hoy(saldo, saldo_inicio, ops_hoy, cfg)
                if not ok:
                    log(f"No abro más operaciones hoy: {motivo}")
                    avisar(f"⏸️ {hora_madrid()} · no abro más operaciones hoy: {motivo}")
                    if saldo < cfg["riesgo"]["saldo_minimo_para_parar"]:
                        estado["parado"] = True
                        guardar_estado(estado)
                    break
                if ahora >= fin_entradas:
                    log("Se acabó el horario de entradas.")
                    break

                minuto = ahora.floor(f"{datos.vela_min}min")
                # se espera ~10 s tras el cierre de la vela para que los datos estén completos
                if minuto != ultimo_min and ahora - minuto >= pd.Timedelta(seconds=10):
                    ultimo_min = minuto
                    hallazgos, vistos = buscar_senales(datos, mercados, hoy, hor, saldo, real)
                    if not hallazgos:
                        log(f"{hora_madrid()} Madrid: sin señal ({vistos} mercados revisados).")
                    for senal, m, ts in hallazgos:
                        importe, rp = st.tamano_posicion(saldo, senal, estado["racha_perdidas"], m.cfg,
                                                         m.comision_frac(saldo))
                        if importe <= 0:
                            continue
                        precio, cantidad, com = cartera.comprar(m, importe)
                        riesgo_unit = (senal.precio - senal.stop) / senal.precio * precio
                        estado["posicion"] = {
                            "tipo": m.tipo, "simbolo": m.simbolo, "nombre": m.nombre,
                            "dia": hoy.isoformat(), "hora_entrada": pd.Timestamp.now(tz="UTC").isoformat(),
                            "precio_entrada": precio, "cantidad": cantidad, "importe_eur": importe,
                            "comision_entrada": com, "saldo_antes_entrada": saldo,
                            "stop": precio - riesgo_unit,
                            "objetivo": precio + m.cfg["senal"]["beneficio_riesgo"] * riesgo_unit,
                            "puntuacion": round(senal.puntuacion, 2), "riesgo_pct": round(rp, 2),
                            "analisis": senal.detalle,
                            "otras_senales": [x[1].nombre for x in hallazgos if x[1] is not m],
                        }
                        guardar_estado(estado)
                        ops_hoy += 1
                        p_ = estado["posicion"]
                        log(f"COMPRA {m.nombre} {importe:.2f}€ a {precio:.4f} | stop {p_['stop']:.4f}"
                            f" | objetivo {p_['objetivo']:.4f} | nota {senal.puntuacion:.2f} | riesgo {rp:.1f}%")
                        otras = f" · también daban señal: {', '.join(p_['otras_senales'])}" if p_["otras_senales"] else ""
                        avisar(f"🔵 **COMPRA {m.nombre}** {hora_madrid()}\n\n"
                               f"Invertido {importe:.2f} € a {precio:.2f}\n\n"
                               f"Stop {p_['stop']:.2f} · objetivo {p_['objetivo']:.2f} · "
                               f"nota de la señal {senal.puntuacion:.2f} · riesgo {rp:.1f}%{otras}")
                        break
        except SystemExit:
            raise
        except Exception as e:  # un fallo de red no debe tumbar el bot
            log(f"Error: {e!r}")
            _time.sleep(20)
        _time.sleep(CADA_SEGUNDOS)

    # Vigilar una posición abierta hasta que salga o llegue el cierre forzoso
    while estado.get("posicion"):
        ahora = pd.Timestamp.now(tz="UTC")
        try:
            p = datos.precio(cartera._mercado(estado["posicion"]))
            salida = st.motivo_salida(p, p, ahora, estado["posicion"], hor, cfg)
            if salida or ahora >= fin:
                cerrar(cartera, estado, salida[0] if salida else "cierre_sesion")
        except Exception as e:
            log(f"Error vigilando posición: {e!r}")
        _time.sleep(CADA_SEGUNDOS)

    saldo_fin = cartera.saldo()
    log(f"=== Fin de sesión. Saldo {saldo_fin:.2f}€ ===")
    inicial = cfg["saldo_inicial_simulacion"]
    avisar(f"⏹️ **Fin de sesión {hoy}** · operaciones hoy: {ops_hoy}\n\n"
           f"Resultado del día: {saldo_fin - saldo_inicio:+.2f} € · saldo: {saldo_fin:.2f} €"
           + (f" · acumulado: {(saldo_fin / inicial - 1) * 100:+.2f} %" if not real else ""))


def main() -> None:
    cfg = cargar_config()
    try:
        sesion(cfg)
    except SystemExit:
        raise
    except Exception:
        log("Fallo grave:\n" + traceback.format_exc())
        avisar("⚠️ El bot ha tenido un fallo grave. Lo revisaré.")
        estado = cargar_estado(cfg)
        if estado.get("posicion"):
            try:
                cerrar(Cartera(cfg, estado, Datos(cfg, cfg["modo"] == "real")), estado, "emergencia")
            except Exception:
                log("¡No pude cerrar la posición! Revísala a mano.\n" + traceback.format_exc())
        sys.exit(1)
    finally:
        recortar_log()


if __name__ == "__main__":
    main()
