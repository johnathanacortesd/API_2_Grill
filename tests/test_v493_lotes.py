"""v4.93: dossieres grandes por lotes ordenados, sin partir noticias y con el
mismo tono, subtema y tema para noticias iguales o casi iguales entre lotes."""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_s = types.ModuleType('openai'); _s.OpenAI = object; sys.modules.setdefault('openai', _s)

import lotes_dossier as ld  # noqa: E402
import pipeline  # noqa: E402

KM = pipeline.KEY_MAP


def _fila(i, titulo, resumen, **kw):
    r = {"ID Noticia": str(i), "Título": titulo, "Resumen - Aclaracion": resumen,
         "original_index": i, "is_duplicate": False}
    r.update(kw)
    return r


def _relleno(i):
    return _fila(i, "Nota distinta número %d sobre asunto %d" % (i, i * 7),
                 "Texto propio de la nota %d con detalles %d." % (i, i * 13))


class NoticiasYLotesTest(unittest.TestCase):
    def test_no_parte_noticias(self):
        rows = [_relleno(i) for i in range(10)]
        rows[7] = _fila(7, "Universidad Nacional abre doctorado en inteligencia artificial", "x")
        rows[2] = _fila(2, "Universidad Nacional abre doctorado en inteligencia artificial", "y")
        rows[9]["ID duplicada"] = "0"
        not_ = ld.noticias_globales(rows, KM)
        self.assertEqual(not_[2], not_[7])
        self.assertEqual(not_[0], not_[9])
        lotes = ld.armar_lotes(not_, tam=4)
        for l in lotes:
            for a, b in ((2, 7), (0, 9)):
                self.assertEqual(a in l, b in l)
        self.assertEqual(sorted(i for l in lotes for i in l), list(range(10)))


class CoherenciaEntreLotesTest(unittest.TestCase):
    def test_misma_noticia_mismo_tono_subtema_tema(self):
        rows = []
        variantes = ["Universidad Nacional abre doctorado en inteligencia artificial en Bogotá",
                     "Universidad Nacional abre nuevo doctorado en inteligencia artificial en Bogotá",
                     "Universidad Nacional abre el doctorado en inteligencia artificial en Bogotá"]
        for k in range(30):
            if k % 10 == 0:
                v = variantes[k // 10]
                rows.append(_fila(k, v, "Resumen %d distinto sobre el programa académico %d." % (k, k)))
            else:
                rows.append(_relleno(k))
        llamadas = []

        def correr(sub, extra, prog):
            n = len(llamadas)
            llamadas.append(extra.get("taxonomia"))
            for r in sub:  # el "modelo" cambia de opinión en cada lote
                r["Tono_IA"] = ["Positivo", "Neutro", "Negativo"][n % 3]
                r["Subtema_IA"] = "Subtema lote %d" % n
                r["Tema_IA"] = "Tema lote %d" % n
            return [dict(r) for r in reversed(sub)], {"costo_aprox_usd": 0.5, "tiempos": {"x": 1}}

        out, an = ld.enrich_por_lotes(rows, KM, {}, {"incluir_tema": True}, correr, tam=10)
        self.assertEqual(an["lotes"]["lotes"], 3)
        self.assertEqual(an["costo_aprox_usd"], 1.5)
        self.assertEqual([r["ID Noticia"] for r in out], [str(i) for i in range(30)])  # orden original
        doc = [out[0], out[10], out[20]]
        self.assertEqual({(r["Tono_IA"], r["Subtema_IA"], r["Tema_IA"]) for r in doc},
                         {("Positivo", "Subtema lote 0", "Tema lote 0")})
        # Notas distintas conservan lo de su lote.
        self.assertEqual(out[15]["Subtema_IA"], "Subtema lote 1")
        # Lotes posteriores reciben los temas ya creados como candidatos.
        self.assertIsNone(llamadas[0])
        self.assertEqual(llamadas[2]["temas"], ["Tema lote 0", "Tema lote 1"])
        self.assertNotIn("_pos_lote", out[0])

    def test_otra_marca_no_se_ancla(self):
        rows = [_fila(0, "Universidad Nacional abre doctorado en inteligencia artificial en Bogotá", "a",
                      **{"Marca analizada": "UNAL"}),
                _fila(1, "Universidad Nacional abre nuevo doctorado en inteligencia artificial en Bogotá", "b",
                      **{"Marca analizada": "Uniandes"})]

        def correr(sub, extra, prog):
            for r in sub:
                r["Tono_IA"] = "Positivo" if r["ID Noticia"] == "0" else "Negativo"
                r["Subtema_IA"] = "S" + r["ID Noticia"]
            return sub, {}

        out, _ = ld.enrich_por_lotes(rows, KM, {}, {}, correr, col_marca="Marca analizada", tam=1)
        self.assertEqual(out[1]["Tono_IA"], "Negativo")


class LimiteTest(unittest.TestCase):
    def test_limite_y_lote(self):
        self.assertEqual(pipeline.MAX_FILAS_POR_DOSSIER, 10000)
        self.assertEqual(ld.TAM_LOTE_FILAS, 800)


if __name__ == "__main__":
    unittest.main()
