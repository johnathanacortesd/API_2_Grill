"""v4.101: el subtema nombra a quien es, lo que anuncia el titular y qué evento
fue; una nota de otro asunto que se coló en un caso vuelve a su subtema."""
import json
import os
import sys
import types

import pytest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
_s = types.ModuleType('openai'); _s.OpenAI = object; sys.modules.setdefault('openai', _s)

import analyzer_tono_tema as az  # noqa: E402
import evaluador_agrupacion as ev  # noqa: E402
import motor_haiku as mh  # noqa: E402
import precision_marca as pm  # noqa: E402

KM = {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion', 'idnoticia': 'ID Noticia'}
CLI = ['Clínica Andina', 'Andina']
CFG = {'brand': CLI[0], 'aliases': CLI[1:]}


def _fila(titulo, texto, sub, tono='Neutro', **k):
    return dict({'Título': titulo, 'Resumen - Aclaracion': texto, 'CuerpoEs': texto, 'Contexto analizado': texto,
                 'Tono_IA': tono, 'Subtema_IA': sub}, **k)


def _dice(nombre, pedidos=None):
    def consulta(_s, u):
        if pedidos is not None:
            pedidos.append(u)
        return json.dumps({'sub_tema': nombre}, ensure_ascii=False)
    return consulta


# ─── la persona equivocada ────────────────────────────────────────────────

MAL = 'Señalamientos de Páramo contra Luis Mora'
BIEN = 'Señalamientos de Pedro Páramo contra Ana Ruiz'
TITS = ['Pedro Páramo destapa episodios de Ana Ruiz en la embajada',
        'Pedro Páramo responde a la denuncia contra Luis Mora con episodios de Ana Ruiz',
        'Viajes y fiestas: Páramo revela nuevos episodios de Ana Ruiz']
CUERPO = 'Pedro Páramo defendió a Luis Mora y recordó que Ana Ruiz llegó de urgencia a la Clínica Andina.'


def test_persona_equivocada():
    assert pm.persona_equivocada(MAL, TITS, CLI) == ('Luis Mora', 'Ana Ruiz')
    assert pm.persona_equivocada(BIEN, TITS, CLI) is None
    assert pm.persona_equivocada(MAL, TITS[:1], CLI) is None                                   # un titular no basta


@pytest.mark.parametrize('sub,tits', [
    # El lugar, una sigla o la marca no son «otra persona».
    ('Presencia de Ana Ruiz en Casa del Joropo', ['Ana Ruiz bailó anoche con su hija', 'Ana Ruiz reapareció con Luis Mora']),
    ('Ventas del proyecto Arrayán', ['Apartamentos VIS cerca del mar', 'Venden viviendas VIS en la costa']),
    ('Convenio de Clínica Andina con Tunja', ['Firman convenio de salud', 'Convenio de salud para el norte']),
])
def test_persona_equivocada_sin_falsas_alarmas(sub, tits):
    assert pm.persona_equivocada(sub, tits, CLI) is None


def test_la_persona_equivocada_se_corrige_solo_si_el_modelo_lo_confirma():
    rows = [_fila(t, CUERPO, MAL) for t in TITS]
    pedidos = []
    assert pm.nombrar_por_mayoria(rows, KM, _dice(BIEN, pedidos), CLI[0]) == {MAL: BIEN}
    assert 'defendió a Luis Mora' in pedidos[0]                       # el modelo lee la nota, no solo el titular
    for respuesta in (MAL, 'Señalamientos de Páramo contra la oposición', 'Denuncia de Ana Ruiz contra Rosa Paz', ''):
        rows = [_fila(t, CUERPO, MAL) for t in TITS]
        assert pm.nombrar_por_mayoria(rows, KM, _dice(respuesta), CLI[0]) == {}
        assert {r['Subtema_IA'] for r in rows} == {MAL}
    assert pm.nombrar_por_mayoria(rows, KM, None, CLI[0]) == {}


# ─── un antecedente no es el hecho ────────────────────────────────────────

COLUMNA = 'El ministro de Vivienda favorece a las constructoras y castiga a los compradores'
TEXTO = ('El ministro defiende a las constructoras. Los compradores pagan más cada año. Rosa Paz dirigió la Clínica '
         'Andina e impulsó la Ley Mora en 2010. El ministro debe responder a los compradores.')


def test_detalle_secundario():
    assert pm.detalle_secundario('Aprobación de la Ley Mora en 2010', [COLUMNA], [TEXTO]) == 'Mora'
    assert pm.detalle_secundario('Aprobación de la Ley Mora en 2010', [COLUMNA], [TEXTO + ' La Ley Mora sigue.']) == ''
    assert pm.detalle_secundario('Críticas al ministro por la Ley Mora', [COLUMNA], [TEXTO]) == ''
    assert pm.detalle_secundario('Perfil del oftalmólogo Luis Mora', ['La Figura'], ['Luis Mora opera hace años.']) == ''


def test_el_antecedente_se_cambia_por_lo_que_anuncia_el_titular():
    sub, bien = 'Aprobación de la Ley Mora en 2010', 'Críticas al ministro por favorecer constructoras'
    rows = [_fila(COLUMNA, TEXTO, sub)]
    assert pm.nombrar_por_mayoria(rows, KM, _dice(bien), CLI[0]) == {sub: bien}
    rows = [_fila(COLUMNA, TEXTO, sub)]                                # otro antecedente no sirve
    assert pm.nombrar_por_mayoria(rows, KM, _dice('Dirección de Rosa Paz en la clínica'), CLI[0]) == {}


# ─── eventos y nombres vagos ──────────────────────────────────────────────

def test_debate_regional_sobre_tambien_es_vago():
    tits = ['Cinco ideas para mejorar la atención', 'Lo que falta en los hospitales rurales', 'Médicos piden más puestos en las veredas']
    x = 'El encuentro regional Salud Sabia reunió expertos en Tunja con la Clínica Andina.'
    otra = 'El Encuentro Nacional Salud Sabia cerró en Pasto con la Clínica Andina.'
    rows = [_fila(t, x, 'Debate regional sobre acceso en salud') for t in tits] \
        + [_fila('Reflexiones que deja Salud Sabia para el sistema', otra, 'Debate nacional sobre sistema de salud')]
    nombre = {'regional': 'Encuentro regional Salud Sabia en Tunja', 'nacional': 'Encuentro Nacional Salud Sabia en Pasto'}

    def consulta(_s, u):
        return json.dumps({'sub_tema': nombre['regional' if 'Debate regional' in u else 'nacional']})
    pm.nombrar_por_mayoria(rows, KM, consulta, CLI[0])
    # Dos ediciones son dos eventos: cada uno con su nombre, también con una sola nota.
    assert [r['Subtema_IA'] for r in rows] == [nombre['regional']] * 3 + [nombre['nacional']]


def test_sin_modelo_no_se_inventa_un_caso():
    rows = [_fila('Cinco claves para la salud %d' % i, 'Texto.', 'Debate regional sobre acceso en salud') for i in range(3)]
    assert pm.nombrar_por_mayoria(rows, KM, None, CLI[0]) == {}         # no «Caso de acceso en salud»
    rows = [_fila('Un debate de verdad en Tunja', 'Texto.', 'Debate regional sobre acceso en salud')]
    assert pm.nombrar_por_mayoria(rows, KM, _dice('Foro de salud en Tunja'), CLI[0]) == {}


# ─── el nombre que abre el titular, también con apóstrofo ─────────────────

CAMPANA = "Campaña Manos Pa'lante alcanza 3.400 millones en donaciones"
CUERPO_C = "Durante el reporte de la campaña Manos Pa'lante se sumó otro aporte. Con Manos Pa'lante estudian más jóvenes."


def test_un_nombre_con_apostrofo_es_fiel_al_texto():
    assert az._etiqueta_fiel_a_texto("Recaudo de la campaña Manos Pa'lante", CAMPANA, CUERPO_C)
    assert not az._etiqueta_fiel_a_texto("Recaudo de la campaña Manos Pa'rriba", CAMPANA, CUERPO_C)


def test_el_nombre_que_abre_el_titular_va_en_el_subtema():
    sub, bien = 'Recaudo de millones en donaciones', "Recaudo de la campaña Manos Pa'lante"
    assert pm.protagonista_ausente(sub, [CAMPANA], CLI, cuerpo=CUERPO_C) == "Manos Pa'lante"
    rows = [_fila(CAMPANA, CUERPO_C, sub)]
    assert pm.nombrar_por_mayoria(rows, KM, _dice(bien), CLI[0]) == {sub: bien}
    # Quien sale al final del titular no es el protagonista.
    assert pm.protagonista_ausente('Alerta por lista de líderes amenazados', [
        'Activista alertó sobre una lista de líderes en riesgo: Ana Ruiz estaba en ella'], CLI,
        cuerpo='El activista dijo que Ana Ruiz estaba. También Ana Ruiz lo supo.') == ''


# ─── notas de otro asunto dentro de un caso ───────────────────────────────

PLAN, JUSTICIA = 'Denuncia de plan criminal contra Ana Ruiz', 'Petición de justicia por el asesinato de Ana Ruiz'
AJENA = 'Congresistas exigen justicia por el asesinato de Ana Ruiz'


def _caso_con_ajena(n=9):
    plan = 'La fiscalía investiga la denuncia de un plan criminal contra Ana Ruiz en la Clínica Andina.'
    just = 'Dos congresistas piden justicia por el asesinato de Ana Ruiz, que murió en la Clínica Andina.'
    fam = 'Sus hermanos entregaron ayer una petición ante el tribunal de Tunja. La joven murió en la Clínica Andina en mayo.'
    return [_fila('Fiscalía denuncia un plan contra Ana Ruiz, versión %d' % i, plan, PLAN) for i in range(n)] \
        + [_fila(AJENA, just, PLAN), _fila('Familia de Ana Ruiz pide justicia', fam, JUSTICIA, 'Positivo')]


def _mueve(destino):
    return lambda _s, u: json.dumps({'notas': [{'id': int(l[3:l.index(' ')]), 'sub_tema': destino}
                                               for l in u.split('\n') if l.startswith('id=')]})


def test_una_nota_de_otro_asunto_vuelve_a_su_subtema():
    rows, pedidos = _caso_con_ajena(), []

    def consulta(s, u):
        pedidos.append((s, u))
        return _mueve(JUSTICIA)(s, u)
    assert pm.reubicar_notas_ajenas(rows, KM, CFG, consulta) == {9: JUSTICIA}
    assert len(pedidos) == 1 and mh.REGLA_UN_CASO in pedidos[0][0]
    assert [l for l in pedidos[0][1].split('\n') if l.startswith('id=')][0].count('«%s»' % JUSTICIA) == 1
    assert [r['Tono_IA'] for r in rows] == ['Neutro'] * 10 + ['Positivo']                      # el tono no cambia


@pytest.mark.parametrize('consulta', [
    _mueve('Un subtema inventado'), _mueve(''), lambda s, u: '{"notas":[]}', lambda s, u: 'no sé', lambda s, u: 1 / 0, None])
def test_solo_se_mueve_a_un_subtema_que_existe(consulta):
    rows = _caso_con_ajena()
    assert pm.reubicar_notas_ajenas(rows, KM, CFG, consulta) == {}
    assert rows[9]['Subtema_IA'] == PLAN


def test_no_se_pregunta_por_lo_que_si_es_del_caso():
    def falla(_s, u):
        raise AssertionError(u)
    x = 'La familia de Ana Ruiz niega el plan criminal que investiga la Clínica Andina.'
    rows = _caso_con_ajena()[:9] + [_fila('Hablan los parientes de Ana Ruiz', x, PLAN), _caso_con_ajena()[10]]
    assert pm.notas_ajenas(PLAN, [(r['Título'], r['Contexto analizado']) for r in rows[:10]], CLI) == []
    assert pm.reubicar_notas_ajenas(rows, KM, CFG, falla) == {}
    # Si no lo dicen más de una de cada cinco, el problema es el nombre del subtema.
    assert pm.notas_ajenas(PLAN, [('Homenaje a Ana Ruiz', 'Misa por Ana Ruiz.')] * 3
                           + [('Denuncia de plan', 'Un plan criminal.')] * 6, CLI) == []
    # Los subtemas fijos del cliente no se tocan, ni como origen ni como destino.
    for fijo in (PLAN, JUSTICIA):
        assert pm.reubicar_notas_ajenas(_caso_con_ajena(), KM, CFG, lambda s, u: falla(s, u), [fijo]) == {}


# ─── la corrida completa ──────────────────────────────────────────────────

def _correr(monkeypatch, rows, consulta):
    sub = {r['Título']: r['Subtema_IA'] for r in rows}
    rows = [dict(r, **{'ID Noticia': str(i)}) for i, r in enumerate(rows)]
    monkeypatch.setattr(az, '_etiquetar_con_haiku', lambda cfg, gs, *a, **k: (
        {g['grupo']: {'tono': 'Neutro', 'sub_tema': sub[g['titulo']]} for g in gs},
        {}, {'corrida': 1, 'etiquetas': {g['grupo']: 1 for g in gs}}))
    monkeypatch.setattr(ev, 'evaluar', lambda *a, **k: [])
    monkeypatch.setattr(mh, 'consulta_simple', consulta)
    return az.enrich_rows_with_ai(rows, dict(KM, cuerpoes='CuerpoEs'), CLI[0], CLI[1:], '', extra={
        'motor': 'haiku', 'memoria': False, 'agrupacion_estricta': True, 'incluir_tema': False})


def test_corrida_corrige_nombres_y_reubica_sin_cambiar_el_tono(monkeypatch):
    nuevos = {MAL: BIEN, 'Recaudo de millones en donaciones': "Recaudo de la campaña Manos Pa'lante"}

    def consulta(s, u):
        if 'NOTAS POR DECIDIR' in u:
            return _mueve(JUSTICIA)(s, u)
        actual = u.split('SUBTEMA ACTUAL: «')[-1].split('»')[0] if 'SUBTEMA ACTUAL' in u else ''
        return json.dumps({'sub_tema': nuevos.get(actual, actual)}) if actual else '{"hechos":[]}'
    rows = _caso_con_ajena() + [_fila(t, CUERPO, MAL) for t in TITS] \
        + [_fila(CAMPANA, CUERPO_C + ' La Clínica Andina no participa.', 'Recaudo de millones en donaciones')]
    con = _correr(monkeypatch, rows, consulta)
    sin = _correr(monkeypatch, rows, lambda s, u: '{"hechos":[]}')
    por = {r['Título']: r['Subtema_IA'] for r in con}
    assert por[AJENA] == JUSTICIA
    assert {por[t] for t in TITS} == {BIEN}
    assert por[CAMPANA] == "Recaudo de la campaña Manos Pa'lante"
    assert sum(r['Subtema_IA'] == PLAN for r in con) == 9
    assert [r['Tono_IA'] for r in con] == [r['Tono_IA'] for r in sin]


def test_las_reglas_llegan_a_los_agentes():
    for p in (mh.SYSTEM_PROMPT, mh.PROMPT_REVISOR, ev._prompt_evaluador()):
        assert 'NUNCA a quien X defiende' in p and 'dos ediciones o sedes son dos eventos' in p
        assert 'quien pide justicia por el asesinato' in p
    assert 'no a quien defiende' in pm.PROMPT_HECHOS and 'un crimen ya cometido' in pm.PROMPT_HECHOS
