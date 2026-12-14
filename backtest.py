"""
Prueba la estrategia con datos históricos, con comisiones y deslizamiento incluidos.

Uso:
    python backtest.py --dias 180              # descarga velas de 5 min del exchange
    python backtest.py --csv velas.csv         # o usa un CSV propio
         (columnas: timestamp en ms o fecha UTC, open, high, low, close, volume)
"""
from __future__ import annotations

import argparse
import json
import time as _time
from pathlib import Path

import pandas as pd

import strategy as st

AQUI = Path(__file__).parent


def cargar_config() -> dict:
    return json.loads((AQUI / "config.json").read_text(encoding="utf-8"))


def cripto(cfg: dict) -> dict:
    return next((m for m in cfg.get("mercados", []) if m["tipo"] == "cripto"), {"simbolo": "BTC/EUR"})


def descargar_velas(cfg: dict, dias: int) -> pd.DataFrame:
    import ccxt
    ex = getattr(ccxt, cfg.get("exchange", "bitvavo"))({"enableRateLimit": True})
    desde = ex.milliseconds() - dias * 86_400_000
    filas = []
    while True:
        lote = ex.fetch_ohlcv(cripto(cfg)["simbolo"], f"{cfg.get('vela_minutos', 1)}m", since=desde, limit=1000)
        if not lote:
            break
        filas += lote
        nuevo = lote[-1][0] + 1
        if nuevo <= desde or len(lote) < 2:
            break
        desde = nuevo
        print(f"  descargadas {len(filas)} velas...", end="\r")
        _time.sleep(ex.rateLimit / 1000)
    print()
    return a_dataframe(filas)


def a_dataframe(filas) -> pd.DataFrame:
    df = pd.DataFrame(filas, columns=["ts", "open", "high", "low", "close", "volume"])
    df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    return df.drop_duplicates("ts").set_index("ts").sort_index().astype(float)


def leer_csv(ruta: str) -> pd.DataFrame:
    df = pd.read_csv(ruta)
    col = df.columns[0]
    if pd.api.types.is_numeric_dtype(df[col]):
        df[col] = pd.to_datetime(df[col], unit="ms", utc=True)
    else:
        df[col] = pd.to_datetime(df[col], utc=True)
    df = df.rename(columns={col: "ts"}).set_index("ts").sort_index()
    return df[["open", "high", "low", "close", "volume"]].astype(float)


def simular(velas: pd.DataFrame, cfg: dict, verbose: bool = True) -> dict:
    hor = st.Horario.desde_config(cfg)
    vmin = cfg.get("vela_minutos", 1)
    com = cfg["costes"]["cripto"]["comision_pct"] / 100
    desl = cfg["costes"]["cripto"]["deslizamiento_pct"] / 100
    df = st.preparar(velas, 1440 // vmin)

    saldo = cfg["saldo_inicial_simulacion"]
    racha = 0
    operaciones = []
    curva = [(df.index[0], saldo)]
    parado = False

    dias = sorted({ts.tz_convert(st.NY).date() for ts in df.index})
    for dia in dias:
        if parado or not st.es_dia_operable(dia, cfg):
            continue
        sesion = st.datos_sesion(df, dia, hor, vmin)
        if sesion is None:
            continue
        ini = hor.momento(dia, hor.fin_rango)
        fin = hor.momento(dia, hor.cierre_forzoso)
        velas_dia = df[(df.index >= ini) & (df.index < fin)]
        saldo_inicio, ops_hoy, pos = saldo, 0, None

        for ts, v in velas_dia.iterrows():
            cierre_vela = ts + pd.Timedelta(minutes=vmin)
            if pos is not None:
                salida = st.motivo_salida(v["low"], v["high"], cierre_vela, pos, hor, cfg)
                if salida:
                    motivo, precio = salida
                    if precio is None:
                        precio = v["close"]
                    if motivo == "stop":
                        precio = min(precio, v["open"])  # hueco por debajo del stop
                    precio_ej = precio * (1 - desl)
                    bruto = pos["cantidad"] * precio_ej
                    neto = bruto * (1 - com)
                    resultado = neto - pos["coste"]
                    saldo += resultado
                    racha = racha + 1 if resultado < 0 else 0
                    operaciones.append({**pos, "hora_salida": str(cierre_vela), "motivo": motivo,
                                        "precio_salida": round(precio_ej, 2),
                                        "resultado_eur": round(resultado, 2),
                                        "saldo": round(saldo, 2)})
                    curva.append((cierre_vela, saldo))
                    if verbose:
                        print(f"{dia}  {motivo:<13} {resultado:+7.2f}€  saldo {saldo:8.2f}€")
                    pos = None
                continue

            ok, _ = st.puede_operar_hoy(saldo, saldo_inicio, ops_hoy, cfg)
            if not ok:
                if saldo < cfg["riesgo"]["saldo_minimo_para_parar"]:
                    parado = True
                break
            senal = st.evaluar_entrada(df, ts, sesion, hor, cfg, com)
            if senal is None:
                continue
            importe, rp = st.tamano_posicion(saldo, senal, racha, cfg, com)
            if importe <= 0:
                continue
            precio_ej = senal.precio * (1 + desl)
            pos = {"dia": str(dia), "hora_entrada": str(cierre_vela),
                   "precio_entrada": round(precio_ej, 2), "stop": senal.stop,
                   "objetivo": senal.objetivo, "puntuacion": round(senal.puntuacion, 2),
                   "riesgo_pct": round(rp, 2), "importe_eur": importe,
                   "cantidad": importe * (1 - com) / precio_ej, "coste": importe}
            ops_hoy += 1

    return resumen(operaciones, curva, cfg)


def resumen(ops: list, curva: list, cfg: dict) -> dict:
    inicial = cfg["saldo_inicial_simulacion"]
    final = curva[-1][1]
    serie = pd.Series([c[1] for c in curva])
    max_dd = float(((serie.cummax() - serie) / serie.cummax()).max() * 100) if len(serie) else 0.0
    ganadoras = [o for o in ops if o["resultado_eur"] > 0]
    perdedoras = [o for o in ops if o["resultado_eur"] <= 0]
    g = sum(o["resultado_eur"] for o in ganadoras)
    p = -sum(o["resultado_eur"] for o in perdedoras)
    return {
        "saldo_inicial": inicial,
        "saldo_final": round(final, 2),
        "rentabilidad_pct": round((final / inicial - 1) * 100, 2),
        "operaciones": len(ops),
        "acierto_pct": round(len(ganadoras) / len(ops) * 100, 1) if ops else 0,
        "factor_beneficio": round(g / p, 2) if p > 0 else None,
        "caida_maxima_pct": round(max_dd, 1),
        "comisiones_aprox_eur": round(sum(o["importe_eur"] for o in ops)
                                      * 2 * cfg["costes"]["cripto"]["comision_pct"] / 100, 2),
        "detalle": ops,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dias", type=int, default=180)
    ap.add_argument("--csv")
    ap.add_argument("--silencio", action="store_true")
    a = ap.parse_args()
    cfg = cargar_config()
    velas = leer_csv(a.csv) if a.csv else descargar_velas(cfg, a.dias)
    print(f"Velas: {len(velas)}  ({velas.index[0]} -> {velas.index[-1]})")
    r = simular(velas, cfg, verbose=not a.silencio)
    pd.DataFrame(r.pop("detalle")).to_csv(AQUI / "backtest_operaciones.csv", index=False)
    print("\n===== RESULTADO =====")
    for k, v in r.items():
        print(f"{k:>22}: {v}")
    print("\nDetalle guardado en backtest_operaciones.csv")
    if r["operaciones"] < 30:
        print("Aviso: menos de 30 operaciones, el resultado no es fiable. Prueba con más días.")


if __name__ == "__main__":
    main()
