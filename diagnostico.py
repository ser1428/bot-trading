"""Revisa, con datos reales de hoy, qué filtro impidió entrar en cada ventana ya pasada."""
import collections, json
import numpy as np, pandas as pd
import bot, strategy as st

cfg = bot.cargar_config()
acciones = [bot.Accion(d, cfg) for d in cfg["acciones"]]
ventanas = [bot.Ventana(v, cfg, acciones) for v in cfg["ventanas"]]
ahora = bot.ahora_utc()
datos = bot.velas(sorted({a.simbolo for a in acciones}))
print("Velas descargadas:", {s: len(d) for s, d in datos.items()})
for v in ventanas:
    dia = v.dia(ahora)
    ini, fr, fe, ci = v.tiempos(dia)
    if fr > ahora:
        continue
    print(f"\n=== {v.nombre} ({bot.hora_madrid(ini)}-{bot.hora_madrid(fe)} Madrid) ===")
    for a in v.acciones:
        df = datos.get(a.simbolo)
        if df is None or len(df) < 30:
            print(f"{a.nombre:18} SIN DATOS"); continue
        dfp = st.preparar(df, a.span)
        ses = st.datos_sesion(dfp, dia, v.hor, 1)
        if ses is None:
            print(f"{a.nombre:18} sin velas en el rango de apertura (¿retraso/cierre?) últimas: {df.index[-1]}"); continue
        s = a.cfg["senal"]; com = a.comision_frac(1000)
        c = collections.Counter(); mejor = None
        for ts in dfp[(dfp.index >= fr) & (dfp.index < min(fe, ahora))].index:
            r = dfp.loc[ts]; p = r.close; vw = ses["vwap"].get(ts, np.nan)
            vr = r.volume / r.vol_media if r.vol_media > 0 else 0
            if p <= ses["rango_max"]: c["no rompe el máximo"] += 1; continue
            if p <= vw: c["bajo VWAP"] += 1; continue
            if vr < s["volumen_minimo_vs_media"]: c["poco volumen"] += 1; continue
            if (p - ses["rango_max"]) / r.atr > s["max_extension_atr"]: c["demasiado estirado"] += 1; continue
            stop = ses["rango_min"] - s["colchon_atr_stop"] * r.atr; d = (p - stop) / p
            if d < s["stop_minimo_pct"] / 100: c["rango demasiado estrecho"] += 1; continue
            if d > s["stop_maximo_pct"] / 100: c["rango demasiado ancho"] += 1; continue
            if 2 * d < s["objetivo_minimo_pct"] / 100 or 2 * d <= 4 * com: c["no compensa comisiones"] += 1; continue
            sen = st.evaluar_entrada(dfp, ts, ses, v.hor, a.cfg, com)
            c["SEÑAL" if sen else "nota baja"] += 1
            if sen:
                c[f"señal {bot.hora_madrid(ts + pd.Timedelta(minutes=1))}"] += 1
        rango = (ses["rango_max"] - ses["rango_min"]) / ses["rango_min"] * 100
        print(f"{a.nombre:18} rango apertura {rango:.2f}% | " + ", ".join(f"{k}: {n}" for k, n in c.most_common()))
