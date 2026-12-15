"""Pruebas sin conexión de los filtros de day-trader-skill. Ejecutar: python -m unittest discover -s tests -v"""
import sys
import unittest
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import filtros as fl  # noqa: E402
import strategy as st  # noqa: E402

NY = ZoneInfo("America/New_York")


def velas_5m(dias=30, deriva=0.0, semilla=1):
    rng = np.random.default_rng(semilla)
    filas = []
    for d in pd.bdate_range("2026-10-01", periods=dias):
        idx = pd.date_range(pd.Timestamp(d.date().isoformat() + " 09:30", tz=NY), periods=78, freq="5min")
        c = 100 * np.cumprod(1 + deriva + rng.normal(0, 0.002, 78))
        filas.append(pd.DataFrame({"open": c, "high": c * 1.001, "low": c * 0.999, "close": c}, index=idx))
    return pd.concat(filas).tz_convert("UTC")


class TestTimeMachine(unittest.TestCase):
    def test_deriva_cambia_probabilidades(self):
        hoy = date(2026, 12, 14)
        sube = fl.construir_pool(velas_5m(deriva=0.001), NY, hoy)
        baja = fl.construir_pool(velas_5m(deriva=-0.001), NY, hoy)
        a = fl.simular(sube, 100, 99, 102, 600 // 5, 18, 2000)
        b = fl.simular(baja, 100, 99, 102, 600 // 5, 18, 2000)
        self.assertGreater(a["p_objetivo"], b["p_objetivo"])
        self.assertGreater(b["p_stop"], a["p_stop"])
        self.assertAlmostEqual(a["p_objetivo"] + a["p_stop"] + a["p_ninguno"], 1.0)

    def test_no_bloquea_un_mercado_sin_tendencia(self):
        # con la regla anterior un precio sin deriva nunca podía pasar el filtro
        hoy = date(2026, 12, 14)
        for deriva, pasa in ((0.0, True), (-0.001, False)):
            f = fl.Filtros({"filtros": {"time_machine": {"media_minima_pct": -0.25, "simulaciones": 1500}}},
                           lambda m: None)
            f._velas_5m = lambda s, h, d=deriva: velas_5m(dias=40, deriva=d)
            ahora = pd.Timestamp("2026-12-14 11:00", tz=NY)
            ok, texto, _ = f.time_machine("X", st.Senal(100, 99, 102, .6, {}), ahora,
                                          ahora + pd.Timedelta(hours=2), NY, 0.001)
            self.assertEqual(ok, pasa, texto)

    def test_dias_en_pool(self):
        self.assertEqual(fl.dias_en_pool(velas_5m(dias=20), NY, date(2026, 12, 14)), 20)


class TestRiesgo(unittest.TestCase):
    cfg = {"riesgo": {"max_operaciones_dia": None, "beneficio_riesgo_neto_minimo": 1.0,
                      "max_perdida_operacion_pct": 3.0, "perdida_max_dia_pct": 10.0, "orden_minima_eur": 5.0}}

    def test_bloquea_si_comisiones_comen_el_beneficio(self):
        # caso parecido a Meta del 14-12: stop a 0,32 %, objetivo a 0,65 %, 0,1 % por lado
        s = st.Senal(662.70, 660.55, 666.99, 0.41, {})
        _, bloq, _ = st.revisar_orden(s, 980, 1000, 1000, 0, self.cfg, 0.001)
        self.assertTrue(any("beneficio/riesgo" in b for b in bloq))

    def test_recorta_importe(self):
        s = st.Senal(100, 96, 110, 0.8, {})
        imp, bloq, aj = st.revisar_orden(s, 980, 1000, 1000, 0, self.cfg, 0.0005)
        self.assertFalse(bloq)
        self.assertLess(imp, 980)
        self.assertAlmostEqual(imp * (0.04 + 0.001), 30, places=1)

    def test_sin_limite_de_operaciones(self):
        s = st.Senal(100, 99, 103, 0.8, {})
        _, bloq, _ = st.revisar_orden(s, 500, 1000, 1000, 50, self.cfg, 0.0005)
        self.assertFalse(bloq)


class TestNoticias(unittest.TestCase):
    ahora = pd.Timestamp("2026-12-14 16:00", tz="UTC")

    def test_tono_titulares(self):
        self.assertGreater(fl.puntuar_titular("Nvidia beats estimates and raises guidance"), 0)
        self.assertLess(fl.puntuar_titular("Tesla cuts outlook after deliveries miss expectations"), 0)
        self.assertGreater(fl.puntuar_titular("Iberdrola se adjudica un nuevo contrato"), 0)
        self.assertLess(fl.puntuar_titular("Telefónica rebaja sus previsiones"), 0)
        self.assertEqual(fl.puntuar_titular("Apple to hold annual meeting"), 0)

    def test_recientes_pesan_mas(self):
        t = [(self.ahora - pd.Timedelta(hours=1), "Company beats estimates"),
             (self.ahora - pd.Timedelta(hours=30), "Company downgraded to sell rating")]
        nota, n, _ = fl.nota_titulares(t, self.ahora)
        self.assertEqual(n, 2)
        self.assertGreater(nota, 0)

    def test_evaluacion_completa(self):
        f = fl.Filtros({"filtros": {"noticias": {"bloquear_8k": False}}}, lambda m: None)
        f._titulares = lambda s, a, h: [(self.ahora, "Shares jump after company raises guidance")]
        f._resultados = lambda s, h: {"estado": "publicado", "fecha": "14-12", "sorpresa": 10.0}
        r = f.noticias("XYZ", "US", self.ahora)
        self.assertFalse(r["bloquear"])
        self.assertGreater(r["nota"], 0.4)
        f2 = fl.Filtros({"filtros": {"noticias": {"bloquear_8k": False}}}, lambda m: None)
        f2._titulares = lambda s, a, h: [(self.ahora, "Shares plunge as company warns, SEC probe")]
        f2._resultados = lambda s, h: {"estado": "ninguno", "fecha": None, "sorpresa": 0.0}
        self.assertTrue(f2.noticias("XYZ", "US", self.ahora)["bloquear"])
        f3 = fl.Filtros({"filtros": {"noticias": {"bloquear_8k": False}}}, lambda m: None)
        f3._titulares = lambda s, a, h: []
        f3._resultados = lambda s, h: {"estado": "pendiente", "fecha": "14-12", "sorpresa": 0.0}
        self.assertTrue(f3.noticias("XYZ", "US", self.ahora)["bloquear"])

    def test_formatos_yfinance(self):
        t, txt = fl.leer_noticia({"content": {"title": "A beats", "summary": "x", "pubDate": "2026-12-14T15:00:00Z"}})
        self.assertEqual(t, pd.Timestamp("2026-12-14 15:00", tz="UTC"))
        t, txt = fl.leer_noticia({"title": "B", "providerPublishTime": 1797260400})
        self.assertIsNotNone(t)


class TestEscaner(unittest.TestCase):
    def test_filtra_y_ordena(self):
        q = [
            {"symbol": "AAA", "quoteType": "EQUITY", "regularMarketPrice": 50, "marketCap": 5e9,
             "averageDailyVolume3Month": 2e6, "regularMarketVolume": 6e6, "regularMarketChangePercent": 4},
            {"symbol": "PENNY", "quoteType": "EQUITY", "regularMarketPrice": 2, "marketCap": 5e9,
             "averageDailyVolume3Month": 2e7, "regularMarketVolume": 6e7, "regularMarketChangePercent": 9},
            {"symbol": "BBB", "quoteType": "EQUITY", "regularMarketPrice": 80, "marketCap": 9e10,
             "averageDailyVolume3Month": 5e6, "regularMarketVolume": 5e6, "regularMarketChangePercent": 1},
            {"symbol": "META", "quoteType": "EQUITY", "regularMarketPrice": 660, "marketCap": 1e12,
             "averageDailyVolume3Month": 1e7, "regularMarketVolume": 3e7, "regularMarketChangePercent": 2},
            {"symbol": "OPA", "quoteType": "EQUITY", "regularMarketPrice": 30, "marketCap": 3e9,
             "averageDailyVolume3Month": 2e6, "regularMarketVolume": 9e7, "regularMarketChangePercent": 60},
        ]
        r = fl.elegir_candidatas(q, {"META"}, {"max_extra": 8})
        self.assertEqual([x["simbolo"] for x in r], ["AAA", "BBB"])


class TestSesionContinua(unittest.TestCase):
    def test_rango_movil(self):
        idx = pd.date_range("2026-12-14 14:30", periods=120, freq="1min", tz="UTC")
        c = np.r_[np.linspace(100, 101, 60), np.full(59, 101.0), [101.6]]
        df = pd.DataFrame({"open": c, "high": c + 0.05, "low": c - 0.05, "close": c, "volume": 1000.0}, index=idx)
        hor = st.Horario.desde_ventana({"inicio": "09:30", "fin_entradas": "15:30", "cierre": "15:55",
                                        "zona": "America/New_York"}, 15)
        ses = st.datos_sesion_movil(df, date(2026, 12, 14), hor, 30)
        self.assertAlmostEqual(ses["rango_max"], 101.05)
        self.assertAlmostEqual(ses["rango_min"], 100.95)


class TestContinuidad(unittest.TestCase):
    def test_siguiente_apertura_salta_fin_de_semana(self):
        import bot
        cfg = bot.cargar_config()
        acc = [bot.Accion(d, cfg) for d in cfg["acciones"]]
        vs = {v["id"]: bot.Ventana(v, cfg, acc) for v in cfg["ventanas"]}
        ini, _, _ = bot.siguiente_apertura(vs["europa_apertura"], date(2026, 12, 18))   # viernes
        self.assertEqual(ini.tz_convert("Europe/Madrid").date(), date(2026, 12, 21))
        ini, _, _ = bot.siguiente_apertura(vs["cripto_00"], date(2026, 12, 18))
        self.assertEqual(ini, pd.Timestamp("2026-12-19 00:00", tz="UTC"))


class TestSituaciones(unittest.TestCase):
    def setUp(self):
        import bot
        self.bot, self.cfg = bot, bot.cargar_config()

    def test_nota_exigida_sigue_el_ritmo(self):
        pronto = pd.Timestamp("2026-12-16 09:35", tz=NY)
        tarde = pd.Timestamp("2026-12-16 14:55", tz=NY)
        for reg in ("US", "CRIPTO"):
            self.assertGreater(st.nota_exigida(reg, tarde, 4, self.cfg), st.nota_exigida(reg, tarde, 0, self.cfg))
            g = self.cfg["ritmo"]["grupos"][reg]
            for n in range(10):
                self.assertTrue(g["nota_minima"] <= st.nota_exigida(reg, pronto, n, self.cfg) <= g["nota_maxima"])

    def test_costes_bajan_la_nota(self):
        barata = st.nota_global(.6, 1, .002, .016, "maximo_dia", self.cfg)
        cara = st.nota_global(.6, 1, .012, .016, "maximo_dia", self.cfg)
        self.assertGreater(barata, cara)

    def test_bloqueo_por_caida(self):
        f = pd.Series({"close": 98.0, "apertura_dia": 100.0, "vwap": 99.0})
        self.assertTrue(st.mercado_en_caida(f, self.cfg))
        self.assertFalse(st.mercado_en_caida(None, self.cfg))

    def test_buscar_completo_sin_red(self):
        """Recorre el camino real del bot con datos inventados: máximo del día con volumen."""
        bot = self.bot
        idx = pd.DatetimeIndex([])
        for d in ("2026-12-11", "2026-12-14", "2026-12-15"):
            idx = idx.append(pd.date_range(d + " 14:30", periods=390, freq="1min", tz="UTC"))
        idx = idx.append(pd.date_range("2026-12-16 14:30", periods=121, freq="1min", tz="UTC"))
        rng = np.random.default_rng(3)
        c = 100 * np.exp(np.cumsum(rng.normal(0.00001, 0.0008, len(idx))))
        c[-6:] = c[-121:].max() * np.linspace(1.001, 1.004, 6)
        vol = np.full(len(idx), 1000.0)
        vol[-6:] = 6000
        df = pd.DataFrame({"open": np.r_[c[0], c[:-1]], "high": np.maximum(c, np.r_[c[0], c[:-1]]) * 1.0002,
                           "low": np.minimum(c, np.r_[c[0], c[:-1]]) * 0.9998, "close": c, "volume": vol}, index=idx)
        acc = [bot.Accion({"simbolo": s, "nombre": s, "region": "US"}, self.cfg) for s in ("SPY", "AAPL")]
        v = next(x for x in (bot.Ventana(w, self.cfg, acc) for w in self.cfg["ventanas"]) if x.id == "eeuu_sesion")
        viejo = bot.velas, bot.log, v.dia
        logs = []
        try:
            bot.velas, bot.log = (lambda s: {x: df for x in s}), logs.append
            v.dia = lambda ts=None: date(2026, 12, 16)
            h, n = bot.buscar([(v, {"ops": 0})], 994.5, None, idx[-1], {"US": 0})
        finally:
            bot.velas, bot.log, v.dia = viejo
        self.assertFalse([x for x in logs if "Error" in x or "Velas" in x], logs)
        self.assertEqual(n, 2)
        self.assertTrue(h, logs)
        s, a = h[0][0], h[0][1]
        imp, _ = st.tamano_posicion(994.5, s, 1, a.cfg, a.comision_frac(497))
        imp, bloq, _ = st.revisar_orden(s, imp, 994.5, 994.5, 0, a.cfg, a.comision_frac(imp))
        self.assertFalse(bloq)
        self.assertLessEqual(imp, 994.5 * 0.5 + 0.01)


if __name__ == "__main__":
    unittest.main()
