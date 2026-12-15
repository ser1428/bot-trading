"""Una pasada del buscador con precios reales, sin comprar ni tocar el estado."""
import time

import pandas as pd

import bot
import strategy as st
from filtros import Filtros

cfg = bot.cargar_config()
acciones = [bot.Accion(d, cfg) for d in cfg["acciones"]]
ventanas = [bot.Ventana(v, cfg, acciones) for v in cfg["ventanas"]]
fallos = []
bot.log = lambda m: (print(m), fallos.append(m) if "Error" in m or "Velas de" in m else None)
filtros = Filtros(cfg, bot.log)
ahora = bot.ahora_utc()
cripto = next(v for v in ventanas if v.todos_los_dias)
cand = [(v, {"ops": 0}) for v in ventanas if v.tipo == "continua"] + [(cripto, {"ops": 0})]
t0 = time.time()
h, n = bot.buscar(cand, 994.5, filtros, ahora, {"US": 0, "CRIPTO": 0, "EUROPA": 0})
print(f"{n} valores revisados en {time.time() - t0:.1f} s; señales: {[(a.nombre, round(s.puntuacion, 2)) for s, a, _, _ in h]}")
for s, p in (("SPY", 0.008), ("TSLA", 0.01), ("BTC/EUR", 0.01)):
    tz = st.zona_region("CRIPTO" if "/" in s else "US")
    cuando = ahora if "/" in s else pd.Timestamp("2026-12-15 11:00", tz=tz)
    senal = st.Senal(100.0, 100 * (1 - p), 100 * (1 + 2 * p), 0.6, {})
    if "/" not in s:
        d = filtros._velas_5m(s, cuando.date())
        print(s, "velas", None if d is None else len(d))
    print(s, filtros.time_machine(s, senal, cuando, cuando + pd.Timedelta(hours=3), tz, 0.002)[:2])
for hora in ("15:45", "17:30", "19:30", "21:00"):
    t = pd.Timestamp(f"2026-12-16 {hora}", tz="Europe/Madrid")
    print(hora, "nota exigida", {g: [round(st.nota_exigida(g, t, k, cfg), 2) for k in range(4)] for g in ("US", "CRIPTO", "ES")})
assert not fallos, fallos
