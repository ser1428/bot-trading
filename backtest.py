"""Repite los últimos 60 días (velas de 5 min) con las mismas reglas, costes y gestor de riesgo
que el bot: un solo saldo, una posición a la vez. No incluye noticias, escáner ni la
ruptura del rango de apertura en velas de 1 minuto."""
from __future__ import annotations

import sys
import numpy as np
import pandas as pd

import bot
import strategy as st

FIN = {"US": 15 * 60 + 50, "EUROPA": 17 * 60 + 20, "CRIPTO": 10 ** 6}
ULTIMA = {"US": 15 * 60 + 25, "EUROPA": 16 * 60 + 55, "CRIPTO": 10 ** 6}


def descargar(cfg: dict, dias: int = 60) -> dict[str, pd.DataFrame]:
    import yfinance as yf
    r, acc = {}, [a["simbolo"] for a in cfg["acciones"]]
    bolsa = [s for s in acc if "/" not in s]
    crudo = yf.download(" ".join(bolsa), period=f"{dias}d", interval="5m", group_by="ticker",
                        progress=False, auto_adjust=False, prepost=False)
    for s in bolsa:
        d = crudo[s].rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
        d.index = d.index.tz_convert("UTC")
        r[s] = d.astype(float)
    ex = bot.exchange()
    for s in [x for x in acc if "/" in x]:
        t, filas = ex.milliseconds() - dias * 86_400_000, []
        while t < ex.milliseconds() - 300_000:
            filas += ex.fetch_ohlcv(s, "5m", since=t, limit=1000, params={"end": t + 300_000_000})
            t += 300_000_000
        d = pd.DataFrame(filas, columns=["ts", "open", "high", "low", "close", "volume"])
        d["ts"] = pd.to_datetime(d["ts"], unit="ms", utc=True)
        r[s] = d.drop_duplicates("ts").set_index("ts").sort_index().astype(float)
    return r


def preparar(datos: dict, cfg: dict) -> list:
    """Lista de (hora de decisión, símbolo, posición de la vela, tipos) de todas las situaciones."""
    reg = {a["simbolo"]: a["region"] for a in cfg["acciones"]}
    prep = {s: st.preparar_5m(d, reg[s]) for s, d in datos.items()}
    ev = []
    for s, d in prep.items():
        m = st.situaciones(d)
        g = st.grupo(reg[s])
        for i in np.flatnonzero(m.any(axis=1).values):
            mi = d["minuto"].iloc[i] + 5
            if g == "CRIPTO" and not 15 <= mi % 240 < 120:
                continue                              # mismas horas de entrada que las ventanas cripto
            if mi <= ULTIMA[g]:
                ev.append((d.index[i] + pd.Timedelta(minutes=5), s, i, [t for t in m if m[t].iloc[i]]))
    ev.sort(key=lambda x: (x[0], x[1]))
    return prep, ev


def tope(a, saldo: float) -> float:
    return saldo * a.cfg["riesgo"]["max_posicion_pct_saldo"] / 100


def simular(prep: dict, ev: list, cfg: dict) -> pd.DataFrame:
    acc = {a["simbolo"]: bot.Accion(a, cfg) for a in cfg["acciones"]}
    saldo, racha, libre, ops = cfg["saldo_inicial_simulacion"], 0, pd.Timestamp(0, tz="UTC"), []
    cuenta, inicio_dia = {}, {}
    i = 0
    while i < len(ev):
        j = i
        while j < len(ev) and ev[j][0] == ev[i][0]:
            j += 1
        ts, lote, i = ev[i][0], ev[i:j], j
        if ts < libre:
            continue
        dia = ts.tz_convert("Europe/Madrid").date()
        s0 = inicio_dia.setdefault(dia, saldo)
        cand = []
        for _, s, k, tipos in lote:
            a, d = acc[s], prep[s]
            if k + 1 >= len(d) or d.index[k + 1] != ts:
                continue
            idx = cfg["ritmo"]["indice"].get(a.region)
            m = prep[idx].iloc[prep[idx].index.searchsorted(ts) - 1] if idx else None
            if st.mercado_en_caida(m, cfg):
                continue
            x = st.senal_5m(d.iloc[k], tipos, m, a.cfg, a.comision_frac(tope(a, saldo)), a.desl, float(d["open"].iloc[k + 1]))
            if x and x.puntuacion >= st.nota_exigida(a.region, ts, cuenta.get((dia, st.grupo(a.region)), 0), cfg):
                cand.append((x.puntuacion, s, k, x))
        for _, s, k, x in sorted(cand, key=lambda c: -c[0]):
            a, d = acc[s], prep[s]
            imp, _ = st.tamano_posicion(saldo, x, racha, a.cfg, a.comision_frac(tope(a, saldo)))
            imp, bloq, _ = st.revisar_orden(x, imp, saldo, s0, 0, a.cfg, a.comision_frac(imp))
            if bloq or imp <= 0:
                continue
            g, n = st.grupo(a.region), int(a.cfg["senal"]["minutos_maximos_operacion"] // 5)
            q, motivo = None, "tiempo"
            for t in range(k + 1, min(k + 1 + n, len(d))):
                v = d.iloc[t]
                if g != "CRIPTO" and v["dia"] != d["dia"].iloc[k]:
                    t -= 1
                    break
                if v["low"] <= x.stop:
                    q, motivo = min(x.stop, v["open"]), "stop"
                    break
                if v["high"] >= x.objetivo:
                    q, motivo = x.objetivo, "objetivo"
                    break
                if v["minuto"] >= FIN[g] or (g == "CRIPTO" and v["minuto"] % 240 >= 225):
                    motivo = "cierre_sesion"
                    break
            q = d["close"].iloc[t] if q is None else q
            bruto = imp * (q / x.precio - 1)
            valor = imp * q * (1 - a.desl) / (x.precio * (1 + a.desl))
            res = valor - imp - a.comision(imp, True) - a.comision(valor, False)
            saldo += res
            racha = racha + 1 if res < 0 else 0
            libre = d.index[t] + pd.Timedelta(minutes=5)
            cuenta[(dia, g)] = cuenta.get((dia, g), 0) + 1
            ops.append((dia, ts, g, s, x.detalle["tipo"], round(x.puntuacion, 3), imp, motivo, bruto, res, saldo))
            break
    return pd.DataFrame(ops, columns="dia hora grupo simbolo tipo nota importe motivo bruto neto saldo".split())


def resumen(o: pd.DataFrame, dias: list, nombre: str) -> None:
    lab = [d for d in dias if d.weekday() < 5]
    fin = [d for d in dias if d.weekday() >= 5]
    por = o.groupby("dia").size()
    n = pd.Series({d: por.get(d, 0) for d in dias})
    curva = pd.concat([pd.Series([1000.0]), o["saldo"]])
    print(f"{nombre:32} ops {len(o):4d} | laborable {n[lab].mean():.1f}/día (días sin operar {(n[lab] == 0).sum()}/{len(lab)}) "
          f"finde {n[fin].mean():.1f} | neto {o.neto.sum():+.1f} € bruto {o.bruto.sum():+.1f} | "
          f"€/op {o.neto.mean():+.2f} | acierto {100 * (o.neto > 0).mean():.0f}% | "
          f"caída máx {100 * (1 - curva / curva.cummax()).max():.1f}% | saldo {curva.iloc[-1]:.0f}")


def main() -> None:
    cfg = bot.cargar_config()
    prep, ev = preparar(descargar(cfg), cfg)
    dias = sorted({d for s in prep if "/" in s for d in prep[s]["dia"].unique()})[1:]
    corte = dias[int(len(dias) * 0.6)]
    print("Días", dias[0], dias[-1], "corte", corte, "situaciones", len(ev))
    o = simular(prep, ev, cfg)
    resumen(o, dias, "configuración actual")
    for r, g in o.groupby("grupo"):
        print("  ", r, len(g), f"neto {g.neto.sum():+.1f} bruto {g.bruto.sum():+.1f} acierto {100 * (g.neto > 0).mean():.0f}%")
    print(o.groupby(["grupo", "tipo"]).agg(n=("neto", "size"), neto=("neto", "sum"), bruto=("bruto", "sum")).round(1))
    print(o.groupby(["grupo", "motivo"]).agg(n=("neto", "size"), neto=("neto", "sum")).round(1))
    print("notas", o.groupby("grupo").nota.describe().round(2).to_string())
    if "--variantes" in sys.argv:
        import copy
        import itertools
        for pu, pc, us, cr, (k, mm, smin) in itertools.product(
                (98, 50, 25), (25, 15), (1, 2), (1, 2), ((3, 240, .8), (5, 240, .8))):
            c = copy.deepcopy(cfg)
            G = c["ritmo"]["grupos"]
            G["US"]["objetivo"], G["CRIPTO"]["objetivo"], G["CRIPTO"]["objetivo_finde"] = us, cr, cr + 1
            c["ajustes_riesgo"] = {"US": {"max_posicion_pct_saldo": pu}, "CRIPTO": {"max_posicion_pct_saldo": pc}}
            c["ritmo"]["stop_atr_5m"] = k
            c["ajustes_senal"]["US"].update(minutos_maximos_operacion=mm, stop_minimo_pct=smin)
            x = simular(prep, ev, c)
            a, b = x[x.dia < corte], x[x.dia >= corte]
            resumen(x, dias, f"US {pu}% x{us} CR {pc}% x{cr} k{k}")
            print(f"{'':10} partes {a.neto.sum():+.1f}/{b.neto.sum():+.1f} " + " ".join(
                f"{g}: {len(z)} {z.neto.sum():+.0f}" for g, z in x.groupby("grupo")))


if __name__ == "__main__":
    main()
