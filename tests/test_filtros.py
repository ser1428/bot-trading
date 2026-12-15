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

    def test_ventaja(self):
        v, cuota, nec = fl.ventaja({"p_objetivo": 0.4, "p_stop": 0.4}, 2.0)
        self.assertAlmostEqual(nec, 1 / 3)
        self.assertAlmostEqual(cuota, 0.5)
        self.assertGreater(v, 0)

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


if __name__ == "__main__":
    unittest.main()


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
