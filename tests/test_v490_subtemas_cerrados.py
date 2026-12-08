"""v4.90: pestaña "Columnas personalizadas" — opción "Solo mi lista de subtemas".

Es una adición: sin la opción el ai_config y el resultado son los de siempre.
Con ella, Subtema_IA sale SOLO de la lista del usuario, leyendo las columnas
que él elija."""
import io
import json
import os
import sys
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_s = types.ModuleType('openai'); _s.OpenAI = object; sys.modules.setdefault('openai', _s)

from openpyxl import Workbook, load_workbook  # noqa: E402

import analyzer_tono_tema as az  # noqa: E402
import pipeline  # noqa: E402
import subtemas_cerrados as subc  # noqa: E402


def _cfg(**kw):
    base = dict(brand="UNAL", alias_txt="Universidad Nacional", voceros_txt="", criterio=None,
                incluir_tema=False, incluir_prominencia=False, enable_ai=True, api_key="k",
                typesafe_api_key=None, historial_dir=None, tone_pkl_bytes=None,
                theme_pkl_bytes=None)
    base.update(kw)
    return pipeline.construir_ai_config_custom(**base)


class ListaTest(unittest.TestCase):
    def test_lista_por_defecto(self):
        cats = subc.parse_lista_subtemas(subc.SUBTEMAS_POR_DEFECTO)
        self.assertEqual(len(cats), 23)
        self.assertEqual(sum(c.seccion == "Categorías específicas" for c in cats), 5)
        self.assertEqual(subc.categoria_respaldo(cats), "Vida universitaria")

    def test_formato_libre_y_duplicados(self):
        cats = subc.parse_lista_subtemas("- Deportes: fútbol\n1. Salud\nDEPORTES: repetido\n\nOtros:\n* Varios")
        self.assertEqual([c.nombre for c in cats], ["Deportes", "Salud", "Varios"])
        self.assertEqual(cats[2].seccion, "Otros")
        self.assertEqual(subc.categoria_respaldo(cats), subc.SIN_CLASIFICAR)

    def test_interpretar_respuesta(self):
        cats = subc.parse_lista_subtemas("• Deportes\n• Cultura y patrimonio")
        self.assertEqual(subc.interpretar_respuesta({"id": 2}, cats).nombre, "Cultura y patrimonio")
        self.assertEqual(subc.interpretar_respuesta({"categoria": "cultura y PATRIMONIO"}, cats).nombre,
                         "Cultura y patrimonio")
        self.assertIsNone(subc.interpretar_respuesta({"id": 9}, cats))
        self.assertIsNone(subc.interpretar_respuesta({"categoria": "Inventada"}, cats))

    def test_columna_tras_renombrar(self):
        f = subc.columna_tras_renombrar
        self.assertEqual(f("TITULAR", "TITULAR", "TEXTO"), "Título")
        self.assertEqual(f("TEXTO", "TITULAR", "TEXTO"), "Resumen - Aclaracion")
        self.assertEqual(f("Texto", "TITULAR", "TEXTO"), "Texto (original)")
        self.assertEqual(f("Medio", "TITULAR", "TEXTO"), "Medio")

    def test_config_sin_lista_no_cambia(self):
        self.assertNotIn("subtemas_cerrados", _cfg())
        self.assertNotIn("columnas_subtema", _cfg())
        self.assertEqual(_cfg(), _cfg(subtemas_cerrados=None, columnas_subtema=None))

    def test_config_con_lista(self):
        cats = subc.categorias_a_config(subc.parse_lista_subtemas("• A\n• B"))
        cfg = _cfg(subtemas_cerrados=cats, columnas_subtema=["Título"])
        self.assertEqual([c["nombre"] for c in cfg["subtemas_cerrados"]], ["A", "B"])
        self.assertEqual(cfg["columnas_subtema"], ["Título"])
        # Sin IA la lista no aplica.
        self.assertNotIn("subtemas_cerrados", _cfg(enable_ai=False, incluir_prominencia=True,
                                                    subtemas_cerrados=cats))


def _dossier():
    wb = Workbook()
    ws = wb.active
    ws.append(["ID", "TITULAR", "TEXTO", "Medio"])
    ws.append(["1", "UNAL abre doctorado en IA", "La Universidad Nacional lanza un doctorado.", "El Tiempo"])
    ws.append(["2", "Debate de la reforma a la Ley 30", "El Congreso discute la reforma.", "Semana"])
    ws.append(["3", "Concierto en el campus de la UNAL", "Estudiantes disfrutan.", "El País"])
    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def _fake_enrich(rows, km, ai_config, ai_extra, **k):
    for r in rows:
        r["Contexto analizado"] = "x"
        r["Tono_IA"] = "Neutro"
        r["Subtema_IA"] = "Subtema automático"
        r["Tema_IA"] = "Tema automático"
    return rows, {"costo_aprox_usd": 0.01, "tiempos": {}}


LEIDO = []


def _fake_llm(cfg, mensajes, json_mode=True, max_tokens=4000, uso=None, **k):
    noticia = mensajes[-1]["content"].split("NOTICIA:\n", 1)[1]
    LEIDO.append(noticia)
    if uso is not None:
        uso["input"] = uso.get("input", 0) + 100
    if "Ley 30" in noticia:
        return json.dumps({"id": 19})
    if "doctorado" in noticia:
        return json.dumps({"categoria": "Formación académica"})
    return "no es json"


class E2ETest(unittest.TestCase):
    def _correr(self, cfg):
        LEIDO.clear()
        blob = pipeline.renombrar_columnas_xlsx(_dossier(), "TITULAR", "TEXTO")
        with patch.object(pipeline, "enrich_con_enfoque_por_fila", side_effect=_fake_enrich), \
             patch.object(az, "llamar_llm", side_effect=_fake_llm):
            res = pipeline.process_dossier(io.BytesIO(blob), {}, {}, ai_config=cfg)
        ws = load_workbook(io.BytesIO(res["output_data"])).active
        head = [c.value for c in ws[1]]
        filas = {str(r[head.index("ID")]): dict(zip(head, r))
                 for r in ws.iter_rows(min_row=2, values_only=True)}
        return head, filas, res

    def test_sin_lista_queda_igual(self):
        head, filas, _ = self._correr(_cfg())
        self.assertEqual({f["Subtema_IA"] for f in filas.values()}, {"Subtema automático"})
        self.assertEqual(LEIDO, [])

    def test_con_lista(self):
        cats = subc.categorias_a_config(subc.parse_lista_subtemas(subc.SUBTEMAS_POR_DEFECTO))
        cols = [subc.columna_tras_renombrar(x, "TITULAR", "TEXTO") for x in ("TITULAR", "TEXTO")]
        head, filas, res = self._correr(_cfg(subtemas_cerrados=cats, columnas_subtema=cols,
                                             incluir_tema=True))
        self.assertEqual(filas["1"]["Subtema_IA"], "Formación académica")
        self.assertEqual(filas["2"]["Subtema_IA"], "Reforma a la educación superior")
        self.assertEqual(filas["2"]["Tema_IA"], "Categorías específicas")
        # Respuesta inválida -> categoría residual.
        self.assertEqual(filas["3"]["Subtema_IA"], "Vida universitaria")
        self.assertEqual(filas["1"]["Tono_IA"], "Neutro")  # el tono no se toca
        self.assertIn("Título: UNAL abre doctorado en IA", LEIDO[0])
        self.assertEqual(res["analisis"]["subtemas_cerrados"]["sin_respuesta_valida"], 1)

    def test_solo_una_columna(self):
        cats = subc.categorias_a_config(subc.parse_lista_subtemas(subc.SUBTEMAS_POR_DEFECTO))
        self._correr(_cfg(subtemas_cerrados=cats, columnas_subtema=["ID"]))
        self.assertEqual(set(LEIDO), {"1", "2", "3"})


if __name__ == "__main__":
    unittest.main()


class SinTituloTest(unittest.TestCase):
    """v4.91: archivos que solo traen resumen."""

    def _blob(self):
        wb = Workbook()
        ws = wb.active
        ws.append(["ID", "Titulo", "RESUMEN", "Medio"])
        ws.append(["1", "no usar", "La Universidad Nacional abrió un doctorado en IA.", "El Tiempo"])
        ws.append(["2", "no usar", "El Congreso debatió la reforma a la Ley 30.", "Semana"])
        bio = io.BytesIO()
        wb.save(bio)
        return bio.getvalue()

    def test_renombrar_sin_titulo(self):
        out = pipeline.renombrar_columnas_xlsx(self._blob(), None, "RESUMEN")
        head = [c.value for c in load_workbook(io.BytesIO(out)).active[1]]
        self.assertEqual(head, ["ID", "Titulo (original)", "Resumen - Aclaracion", "Medio"])
        self.assertEqual(subc.columna_tras_renombrar("Titulo", None, "RESUMEN"), "Titulo (original)")
        self.assertEqual(subc.columna_tras_renombrar("RESUMEN", None, "RESUMEN"), "Resumen - Aclaracion")

    def test_con_titulo_no_cambia(self):
        out = pipeline.renombrar_columnas_xlsx(self._blob(), "Titulo", "RESUMEN")
        head = [c.value for c in load_workbook(io.BytesIO(out)).active[1]]
        self.assertEqual(head, ["ID", "Título", "Resumen - Aclaracion", "Medio"])
        self.assertNotIn("sin_titulo", _cfg())

    def test_e2e_sin_titulo(self):
        vistos = []

        def _enrich(rows, km, ai_config, ai_extra, **k):
            for r in rows:
                vistos.append(r.get("Título"))
                r["Tono_IA"], r["Subtema_IA"] = "Neutro", "S"
            return rows, {}

        blob = pipeline.renombrar_columnas_xlsx(self._blob(), None, "RESUMEN")
        with patch.object(pipeline, "enrich_con_enfoque_por_fila", side_effect=_enrich):
            res = pipeline.process_dossier(io.BytesIO(blob), {}, {}, ai_config=_cfg(sin_titulo=True))
        self.assertEqual(vistos, ["", ""])  # vacío, nunca "None"/"nan"/"no usar"
        head = [c.value for c in load_workbook(io.BytesIO(res["output_data"])).active[1]]
        self.assertNotIn("Título", head)  # no aparece una columna nueva
        self.assertIn("Titulo (original)", head)
