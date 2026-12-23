"""v4.98: el nombre del subtema le sirve a la mayoría de sus notas."""
import os
import sys
import types

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
_s = types.ModuleType('openai'); _s.OpenAI = object; sys.modules.setdefault('openai', _s)

import precision_marca as pm  # noqa: E402

KM = {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion'}
MAL = 'Desmentido de plan contra Ana Ruiz'
BIEN = 'Denuncia de presunto plan contra Ana Ruiz'


def _rows(denuncias, desmentidos, sub=MAL):
    ts = ['Fiscalía investiga oferta para atacar a la senadora número %d' % i for i in range(denuncias)] \
        + ['Familia de la senadora niega el ataque, versión %d' % i for i in range(desmentidos)]
    ctx = 'La Fiscalía recibió una denuncia de un presunto plan contra la senadora Ana Ruiz.'
    return [{'Título': t, 'Resumen - Aclaracion': ctx, 'Contexto analizado': ctx, 'Subtema_IA': sub,
             'Tono_IA': 'Neutro'} for t in ts]


def _dice(s):
    return lambda *_a: '{"sub_tema":"%s"}' % s


def test_renombra_todas_las_filas_y_nada_mas():
    rows = _rows(6, 2) + [{'Título': 'Feria', 'Subtema_IA': 'Apertura de la feria', 'Tono_IA': 'Positivo'}]
    rows.append({'Título': 'Copia', 'Subtema_IA': '-', 'Tono_IA': 'Duplicada', 'is_duplicate': True})
    assert pm.nombrar_por_mayoria(rows, KM, _dice(BIEN)) == {MAL: BIEN}
    assert [r['Subtema_IA'] for r in rows] == [BIEN] * 8 + ['Apertura de la feria', '-']
    assert [r['Tono_IA'] for r in rows] == ['Neutro'] * 8 + ['Positivo', 'Duplicada']


def test_si_la_mayoria_es_el_desmentido_o_el_rotulo_es_fijo_no_cambia():
    assert pm.nombrar_por_mayoria(_rows(2, 6), KM, _dice(BIEN)) == {}
    assert pm.nombrar_por_mayoria(_rows(6, 2), KM, _dice(BIEN), protegidos=[MAL]) == {}
    assert pm.nombrar_por_mayoria(_rows(2, 0), KM, _dice(BIEN)) == {}          # muy pocas notas


def test_respuesta_mala_o_caida_usa_el_respaldo():
    def cae(*_a):
        raise RuntimeError('sin red')
    for c in (None, cae, _dice('Negación del plan contra Ana Ruiz'), _dice('Denuncia contra Pedro Páramo en Tunja')):
        assert pm.nombrar_por_mayoria(_rows(6, 2), KM, c) == {MAL: 'Caso de plan contra Ana Ruiz'}


def test_no_se_mezcla_con_otro_subtema_existente():
    rows = _rows(6, 2) + _rows(3, 0, sub=BIEN)
    pm.nombrar_por_mayoria(rows, KM, _dice(BIEN))
    assert {r['Subtema_IA'] for r in rows[:8]} == {'Caso de plan contra Ana Ruiz'}


def test_corrida_completa(monkeypatch):
    import analyzer_tono_tema as az
    import evaluador_agrupacion as ev
    import motor_haiku as mh
    monkeypatch.setattr(az, '_etiquetar_con_haiku', lambda cfg, gs, *a, **k: (
        {g['grupo']: {'tono': 'Neutro', 'sub_tema': MAL} for g in gs}, {}, {'etiquetas': {}}))
    monkeypatch.setattr(ev, 'evaluar', lambda *a, **k: [])
    monkeypatch.setattr(mh, 'consulta_simple', lambda s, u: _dice(BIEN)() if s == pm.PROMPT_NOMBRE else '{"hechos":[]}')
    rows = [dict(r, **{'ID Noticia': str(i)}) for i, r in enumerate(_rows(5, 1))]
    out = az.enrich_rows_with_ai(rows, dict(KM, idnoticia='ID Noticia'), 'Clínica Andina', [], '', extra={
        'motor': 'haiku', 'memoria': False, 'agrupacion_estricta': True, 'incluir_tema': False})
    assert {r['Subtema_IA'] for r in out} == {BIEN}
