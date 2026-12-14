"""
Bot de trading: ruptura de la apertura de Wall Street en BTC/EUR.

Se ejecuta una vez por día laborable (lo lanza GitHub Actions) y opera durante
la primera parte de la sesión de Nueva York. Después cierra todo y se apaga.

Modo "simulacion" (por defecto): no necesita claves ni dinero, usa precios reales.
Modo "real": necesita BITVAVO_API_KEY y BITVAVO_API_SECRET como variables de entorno.
"""
from __future__ import annotations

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


def recortar_log(max_lineas: int = 5000) -> None:
    if LOG.exists():
        lineas = LOG.read_text(encoding="utf-8").splitlines()
        if len(lineas) > max_lineas:
            LOG.write_text("\n".join(lineas[-max_lineas:]) + "\n", encoding="utf-8")


def cargar_config() -> dict:
    return json.loads((AQUI / "config.json").read_text(encoding="utf-8"))


def cargar_estado(cfg: dict) -> dict:
    if ESTADO.exists():
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    return {"saldo_simulacion": cfg["saldo_inicial_simulacion"], "racha_perdidas": 0,
            "ultima_sesion": None, "posicion": None, "parado": False}


def guardar_estado(estado: dict) -> None:
    ESTADO.write_text(json.dumps(estado, indent=2, ensure_ascii=False), encoding="utf-8")


def anotar_operacion(op: dict) -> None:
    nuevo = not OPERACIONES.exists()
    with OPERACIONES.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(op.keys()))
        if nuevo:
            w.writeheader()
        w.writerow(op)


# ---------------------------------------------------------------- exchange
class Mercado:
    """Envuelve ccxt. En simulación las órdenes se simulan con el precio real."""

    def __init__(self, cfg: dict, estado: dict):
        import ccxt
        self.cfg, self.estado = cfg, estado
        self.real = cfg["modo"] == "real"
        self.par = cfg["par"]
        self.base, self.cotiza = self.par.split("/")
        opciones = {"enableRateLimit": True}
        if self.real:
            clave = os.environ.get("BITVAVO_API_KEY")
            secreto = os.environ.get("BITVAVO_API_SECRET")
            if not clave or not secreto:
                raise SystemExit("Modo real sin BITVAVO_API_KEY / BITVAVO_API_SECRET. Paro.")
            opciones.update(apiKey=clave, secret=secreto)
        self.ex = getattr(ccxt, cfg["exchange"])(opciones)
        self.ex.load_markets()
        self.com = cfg["costes"]["comision_pct"] / 100
        self.desl = cfg["costes"]["deslizamiento_pct"] / 100

    def velas(self, n: int = 400) -> pd.DataFrame:
        """Últimas velas de 5 min YA CERRADAS."""
        filas = self.ex.fetch_ohlcv(self.par, "5m", limit=n)
        df = pd.DataFrame(filas, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
        df = df.set_index("ts").astype(float)
        ahora = pd.Timestamp.now(tz="UTC")
        return df[df.index + pd.Timedelta(minutes=5) <= ahora]

    def precio(self) -> float:
        return float(self.ex.fetch_ticker(self.par)["last"])

    def saldo_total(self) -> float:
        """Euros + valor de la cripto, en euros."""
        if not self.real:
            return float(self.estado["saldo_simulacion"])
        b = self.ex.fetch_balance()
        eur = float(b["total"].get(self.cotiza, 0) or 0)
        cripto = float(b["total"].get(self.base, 0) or 0)
        return eur + cripto * self.precio()

    def comprar(self, euros: float) -> tuple[float, float]:
        """Devuelve (cantidad comprada, precio medio)."""
        p = self.precio()
        if not self.real:
            precio = p * (1 + self.desl)
            return euros * (1 - self.com) / precio, precio
        cantidad = float(self.ex.amount_to_precision(self.par, euros / p))
        orden = self.ex.create_market_buy_order(self.par, cantidad)
        orden = self._esperar(orden)
        return float(orden.get("filled") or cantidad), float(orden.get("average") or p)

    def vender(self, cantidad: float) -> tuple[float, float]:
        """Devuelve (euros recibidos netos, precio medio)."""
        p = self.precio()
        if not self.real:
            precio = p * (1 - self.desl)
            return cantidad * precio * (1 - self.com), precio
        libre = float(self.ex.fetch_balance()["free"].get(self.base, 0) or 0)
        cantidad = float(self.ex.amount_to_precision(self.par, min(cantidad, libre)))
        orden = self._esperar(self.ex.create_market_sell_order(self.par, cantidad))
        precio = float(orden.get("average") or p)
        coste = float(orden.get("cost") or cantidad * precio)
        comision = (orden.get("fee") or {}).get("cost")
        neto = coste - float(comision) if comision is not None else coste * (1 - self.com)
        return neto, precio

    def _esperar(self, orden: dict) -> dict:
        for _ in range(10):
            if orden.get("status") == "closed":
                return orden
            _time.sleep(1)
            orden = self.ex.fetch_order(orden["id"], self.par)
        return orden


# ---------------------------------------------------------------- lógica
def cerrar(mercado: Mercado, estado: dict, motivo: str) -> None:
    pos = estado["posicion"]
    neto, precio = mercado.vender(pos["cantidad"])
    resultado = neto - pos["importe_eur"]
    if not mercado.real:
        estado["saldo_simulacion"] = round(estado["saldo_simulacion"] + resultado, 4)
    estado["racha_perdidas"] = estado["racha_perdidas"] + 1 if resultado < 0 else 0
    saldo = mercado.saldo_total()
    anotar_operacion({
        "modo": mercado.cfg["modo"], "entrada": pos["hora_entrada"],
        "salida": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds"),
        "precio_entrada": round(pos["precio_entrada"], 2), "precio_salida": round(precio, 2),
        "importe_eur": pos["importe_eur"], "riesgo_pct": pos["riesgo_pct"],
        "puntuacion": pos["puntuacion"], "motivo": motivo,
        "resultado_eur": round(resultado, 2), "saldo_eur": round(saldo, 2),
    })
    log(f"VENTA ({motivo}) a {precio:.2f}  resultado {resultado:+.2f}€  saldo {saldo:.2f}€")
    estado["posicion"] = None
    guardar_estado(estado)


def sesion(cfg: dict) -> None:
    hor = st.Horario.desde_config(cfg)
    estado = cargar_estado(cfg)
    ahora = pd.Timestamp.now(tz="UTC")
    hoy = ahora.tz_convert(st.NY).date()
    mercado = Mercado(cfg, estado)

    # Si quedó una posición abierta de una ejecución anterior que se cortó, se cierra ya.
    if estado.get("posicion"):
        log("Había una posición abierta de una ejecución anterior: la cierro.")
        cerrar(mercado, estado, "recuperacion")

    if not st.es_dia_operable(hoy, cfg):
        log(f"{hoy}: día sin mercado en EE. UU. No opero.")
        return
    if estado.get("ultima_sesion") == hoy.isoformat():
        log("La sesión de hoy ya se hizo. Salgo.")
        return
    apertura = hor.momento(hoy, hor.apertura)
    fin = hor.momento(hoy, hor.cierre_forzoso)
    if not (apertura - pd.Timedelta(minutes=40) <= ahora <= apertura + pd.Timedelta(minutes=40)):
        log(f"Fuera de la ventana de arranque (apertura {apertura}). Salgo.")
        return
    if estado.get("parado"):
        log("Bot parado por saldo mínimo. Revisa la estrategia y pon \"parado\": false en estado.json.")
        return

    estado["ultima_sesion"] = hoy.isoformat()
    guardar_estado(estado)
    saldo_inicio = mercado.saldo_total()
    log(f"=== Sesión {hoy} | modo {cfg['modo']} | saldo {saldo_inicio:.2f}€ ===")

    if ahora < apertura:
        espera = (apertura - ahora).total_seconds()
        log(f"Espero {espera/60:.0f} min a la apertura de Nueva York.")
        _time.sleep(max(0, espera))

    ops_hoy, ultima_vela = 0, None
    while True:
        ahora = pd.Timestamp.now(tz="UTC")
        try:
            pos = estado.get("posicion")
            if pos:
                p = mercado.precio()
                salida = st.motivo_salida(p, p, ahora, pos, hor, cfg)
                if salida:
                    cerrar(mercado, estado, salida[0])
            if ahora >= fin:
                break

            if not estado.get("posicion"):
                saldo = mercado.saldo_total()
                ok, motivo = st.puede_operar_hoy(saldo, saldo_inicio, ops_hoy, cfg)
                if not ok:
                    log(f"No abro más operaciones hoy: {motivo}")
                    if saldo < cfg["riesgo"]["saldo_minimo_para_parar"]:
                        estado["parado"] = True
                        guardar_estado(estado)
                    break
                if ahora >= hor.momento(hoy, hor.fin_entradas):
                    log("Se acabó el horario de entradas sin más señales.")
                    break

                df = mercado.velas()
                if len(df) and df.index[-1] != ultima_vela:
                    ultima_vela = df.index[-1]
                    dfp = st.preparar(df)
                    datos = st.datos_sesion(dfp, hoy, hor)
                    if datos is not None:
                        senal = st.evaluar_entrada(dfp, ultima_vela, datos, hor, cfg)
                        if senal:
                            importe, rp = st.tamano_posicion(saldo, senal, estado["racha_perdidas"], cfg)
                            if importe > 0:
                                cantidad, precio = mercado.comprar(importe)
                                # se recalculan stop y objetivo sobre el precio real de compra
                                riesgo_unit = senal.precio - senal.stop
                                estado["posicion"] = {
                                    "dia": hoy.isoformat(),
                                    "hora_entrada": pd.Timestamp.now(tz="UTC").isoformat(),
                                    "precio_entrada": precio, "cantidad": cantidad,
                                    "importe_eur": importe, "stop": precio - riesgo_unit,
                                    "objetivo": precio + cfg["senal"]["beneficio_riesgo"] * riesgo_unit,
                                    "puntuacion": round(senal.puntuacion, 2), "riesgo_pct": round(rp, 2),
                                    "analisis": senal.detalle,
                                }
                                guardar_estado(estado)
                                ops_hoy += 1
                                log(f"COMPRA {importe:.2f}€ a {precio:.2f} | stop {estado['posicion']['stop']:.2f}"
                                    f" | objetivo {estado['posicion']['objetivo']:.2f}"
                                    f" | puntuación {senal.puntuacion:.2f} | riesgo {rp:.1f}%")
                        else:
                            log(f"Vela {ultima_vela.tz_convert(st.NY):%H:%M} NY: sin señal.")
        except Exception as e:  # un fallo de red no debe tumbar el bot
            log(f"Error: {e!r}")
            _time.sleep(30)
        _time.sleep(CADA_SEGUNDOS)

    # Seguir vigilando una posición abierta hasta que salga o llegue el cierre forzoso
    while estado.get("posicion"):
        ahora = pd.Timestamp.now(tz="UTC")
        try:
            p = mercado.precio()
            salida = st.motivo_salida(p, p, ahora, estado["posicion"], hor, cfg)
            if salida or ahora >= fin:
                cerrar(mercado, estado, salida[0] if salida else "cierre_sesion")
        except Exception as e:
            log(f"Error vigilando posición: {e!r}")
        _time.sleep(CADA_SEGUNDOS)

    log(f"=== Fin de sesión. Saldo {mercado.saldo_total():.2f}€ ===")


def main() -> None:
    cfg = cargar_config()
    try:
        sesion(cfg)
    except SystemExit:
        raise
    except Exception:
        log("Fallo grave:\n" + traceback.format_exc())
        estado = cargar_estado(cfg)
        if estado.get("posicion"):
            try:
                cerrar(Mercado(cfg, estado), estado, "emergencia")
            except Exception:
                log("¡No pude cerrar la posición! Revísala a mano en el exchange.\n" + traceback.format_exc())
        sys.exit(1)
    finally:
        recortar_log()


if __name__ == "__main__":
    main()
