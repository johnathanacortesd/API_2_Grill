"""v4.99: evidencia literal sobre el PKL de tono, subtema con su protagonista,
subtemas vecinos comparados de a pares, homónimo deportivo y enlaces."""
import json
import os
import sys
import types

import pytest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
_s = types.ModuleType('openai'); _s.OpenAI = object; sys.modules.setdefault('openai', _s)

import analyzer_tono_tema as az  # noqa: E402
import motor_haiku as mh  # noqa: E402
import perfil_cliente as pc  # noqa: E402
import pkl_classifier as pk  # noqa: E402
import precision_marca as pm  # noqa: E402

KM = {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion', 'idnoticia': 'ID Noticia'}
CLI = ['Clínica Andina', 'Andina']


def _fila(titulo, texto, tono='Neutro', sub='Un hecho', **k):
    return dict({'Título': titulo, 'Resumen - Aclaracion': texto, 'CuerpoEs': texto, 'Contexto analizado': texto,
                 'Tono_IA': tono, 'Subtema_IA': sub}, **k)


# ─── tono: la marca como punto del mapa ───────────────────────────────────

@pytest.mark.parametrize('texto,es_lugar', [
    ('El sector ubicado frente a la Clínica Andina, entre las calles 116 y 119, ya está en servicio.', True),
    ('Ya se entregó la obra en el sector de la Clínica Andina, que mejora la movilidad.', True),
    ('Fue entregado al frente de obra el espacio correspondiente a la Clínica Andina.', True),
    ('Hubo trancones a la altura de la Clínica Andina.', True),
    # Una zona DE la clínica, sin vías ni obras, es de la clínica.
    ('Los pacientes estrenan el área de la Clínica Andina para recién nacidos.', False),
    # Basta una mención que diga otra cosa.
    ('El carril frente a la Clínica Andina abrió ayer. La Clínica Andina donó las sillas del andén.', False),
    ('La Clínica Andina, frente a la crisis, amplió sus urgencias.', False),
    ('La alcaldía firmó un convenio junto a la Clínica Andina.', False),
    ('El puente quedó listo.', False),
])
def test_mencion_de_lugar(texto, es_lugar):
    assert bool(pm.mencion_de_lugar('Avanza la obra de la Séptima', [texto], CLI)) is es_lugar


@pytest.mark.parametrize('texto,suspende', [
    ('La Clínica Andina anunció la suspensión de la atención a los afiliados de dos EPS.', True),
    ('Clínica Andina suspende atención a afiliados de Nueva EPS', True),
    ('La Clínica Andina dejará de prestar el servicio de pediatría.', True),
    ('La EPS suspendió los servicios y la Clínica Andina recibió a los pacientes.', False),
    ('La Clínica Andina atendió a 40 personas tras el cierre de urgencias del hospital vecino.', False),
    ('La Clínica Andina celebró su aniversario.', False),
])
def test_suspende_servicio(texto, suspende):
    assert bool(pm.suspende_servicio([texto], CLI)) is suspende


def test_anunciar_una_suspension_no_es_accion_a_favor():
    t = 'El gerente de la Clínica Andina anunció la suspensión de la atención a los afiliados de dos EPS.'
    assert pm.accion_explicita([t], CLI) == ''
    assert 'suspende' in pm.senales_tono([t], CLI, 'Neutro') and 'suspende' not in pm.senales_tono([t], CLI, 'Negativo')
    assert pm.accion_explicita(['Llegamos a la Clínica Andina y ya está en las mejores manos.'], CLI)


def test_corregir_con_evidencia_cambia_solo_lo_literal():
    lugar = 'El tramo frente a la Clínica Andina ya fue habilitado.'
    rows = [
        _fila('Avanza la obra', lugar, 'Positivo'),
        _fila('Premios de salud', 'Fueron reconocidos el colegio y la Clínica Andina.', 'Neutro'),
        _fila('Clínica Andina suspende atención a afiliados', 'La medida rige desde hoy.', 'Positivo'),
        _fila('Caso Ana Ruiz', 'El examen llegó a la Clínica Andina. La familia dice que ese reporte no apareció en '
              'la historia clínica.', 'Neutro'),
        _fila('Caso Ana Ruiz', 'El examen llegó a la Clínica Andina. La familia dice que ese reporte no apareció en '
              'la historia clínica. La Clínica Andina respondió que lo entregó.', 'Neutro'),
        _fila('Expertos', 'El doctor Luis Mora, de la Clínica Andina, explicó cómo prevenir quemaduras.', 'Positivo'),
        _fila('Avanza la obra', lugar, 'Negativo'),
        _fila('Avanza la obra', lugar, 'No aplica'),
        _fila('Avanza la obra', lugar, 'Duplicada', is_duplicate=True),
    ]
    av = pm.corregir_con_evidencia(rows, KM, CLI)
    assert [r['Tono_IA'] for r in rows] == ['Neutro', 'Positivo', 'Neutro', 'Neutro', 'Neutro', 'Positivo',
                                            'Negativo', 'No aplica', 'Duplicada']
    assert [(a['fila'], a['de'], a['a']) for a in av] == [
        (0, 'Positivo', 'Neutro'), (1, 'Neutro', 'Positivo'), (2, 'Positivo', 'Neutro'), (3, 'Neutro', 'Neutro')]


class _Pkl:
    """PKL de tono falso: siempre Positivo."""
    classes_ = ['Negativo', 'Neutro', 'Positivo']

    def predict(self, textos):
        return ['Positivo'] * len(textos)


def _correr(monkeypatch, rows, consulta=lambda s, u: '{"hechos":[]}', sub=None, **extra):
    import evaluador_agrupacion as ev
    tono = extra.pop('tono', 'Neutro')
    monkeypatch.setattr(az, '_etiquetar_con_haiku', lambda cfg, gs, *a, **k: (
        {g['grupo']: {'tono': tono, 'sub_tema': (sub or {}).get(g['titulo'], 'Hecho de la nota %d' % g['grupo'])}
         for g in gs}, {}, {'corrida': 1, 'etiquetas': {g['grupo']: 1 for g in gs}}))
    monkeypatch.setattr(ev, 'evaluar', lambda *a, **k: [])
    monkeypatch.setattr(mh, 'consulta_simple', consulta)
    modelos = {k: extra.pop(k) for k in ('tone_model', 'theme_model') if k in extra}
    rows = [dict(r, **{'ID Noticia': str(i)}) for i, r in enumerate(rows)]
    return az.enrich_rows_with_ai(rows, dict(KM, cuerpoes='CuerpoEs'), 'Clínica Andina', ['Andina'], '', extra=dict(
        {'motor': 'haiku', 'memoria': False, 'agrupacion_estricta': True, 'incluir_tema': False}, **extra), **modelos)


NOTAS = [
    _fila('Avanza el puente de la calle 100', 'El tramo frente a la Clínica Andina ya fue habilitado por el distrito.'),
    _fila('Consejos para evitar quemaduras', 'El doctor Luis Mora, de la Clínica Andina, explicó cómo prevenirlas.'),
]


def test_corrida_con_pkl_de_tono(monkeypatch):
    out = _correr(monkeypatch, NOTAS, tone_model=_Pkl())
    assert [r['Tono_IA'] for r in out] == ['Neutro', 'Positivo']
    res = az._ULTIMO_RESUMEN
    assert res['evidencia_sobre_pkl'] == {'corregidas': 1, 'por_revisar': 0}
    x = next(x for x in res['para_revisar'] if x['motivo'] == 'Tono del PKL corregido por el texto')
    assert x['id'] == '0' and 'punto de referencia' in x['detalle']


def test_el_perfil_puede_dejar_mandar_solo_al_pkl(monkeypatch):
    out = _correr(monkeypatch, NOTAS, tone_model=_Pkl(), evidencia_sobre_pkl=False)
    assert [r['Tono_IA'] for r in out] == ['Positivo', 'Positivo']
    assert pc.precision_de()['evidencia_sobre_pkl'] is True
    assert pc.validar_perfil({'brand': 'A', 'evidencia_sobre_pkl': 'no'})


def test_solo_pkl_sin_ia_tambien_corrige(monkeypatch):
    import io
    import pipeline
    from openpyxl import Workbook, load_workbook

    def correr(**k):
        wb = Workbook()
        wb.active.append(['ID Noticia', 'Título', 'Resumen - Aclaracion', 'Medio', 'Fecha'])
        for i, n in enumerate(NOTAS):
            wb.active.append([str(i), n['Título'], n['Resumen - Aclaracion'], 'Prensa', '2026-09-0%d' % (i + 1)])
        buf = io.BytesIO()
        wb.save(buf)
        monkeypatch.setattr(pipeline, '_load_optional_pkl_models', lambda cfg: (_Pkl(), None))
        res = pipeline.process_dossier(io.BytesIO(buf.getvalue()), {}, {}, ai_config=dict(
            {'enabled': False, 'brand': 'Clínica Andina', 'aliases': ['Andina'], 'voceros': []}, **k))
        cab, *filas = load_workbook(io.BytesIO(res['output_data']), read_only=True).active.iter_rows(values_only=True)
        return res, {str(d['ID Noticia']): d['Tono_IA'] for d in (dict(zip(cab, f)) for f in filas)}
    res, tonos = correr()
    assert tonos == {'0': 'Neutro', '1': 'Positivo'}
    assert res['analisis']['evidencia_sobre_pkl'] == {'corregidas': 1, 'por_revisar': 0}
    assert [x['id'] for x in res['analisis']['para_revisar']] == ['0']
    assert correr(evidencia_sobre_pkl=False)[1] == {'0': 'Positivo', '1': 'Positivo'}
    assert correr(brand='')[1] == {'0': 'Positivo', '1': 'Positivo'}      # sin marca no hay evidencia que medir


def test_solo_pkl_mide_hacia_la_marca_de_cada_fila():
    import pipeline
    km = dict(KM, menciones='Menciones - Empresa')
    x = 'Fueron reconocidos el colegio y la Clínica Andina. También asistió Hospital Boreal.'
    rows = [_fila('Premios', x, **{'Menciones - Empresa': m}) for m in ('Clínica Andina', 'Hospital Boreal')]
    pipeline.evidencia_solo_pkl(rows, km, {'brand': 'Clínica Andina; Hospital Boreal', 'aliases': []})
    assert [r['Tono_IA'] for r in rows] == ['Positivo', 'Neutro']


def test_solo_pkl_no_premia_a_la_empresa_equivocada():
    import pipeline
    km = dict(KM, menciones='Menciones - Empresa')
    p = pc.cargar_perfil('fundacion_santa_fe')
    emp = {'Menciones - Empresa': 'Centro Hosp. Serena del Mar - Fundación Santa Fe'}
    rows = [_fila('Premios ambientales', 'Novus y la Fundación Serena del Mar recibieron el reconocimiento en biodiversidad.', **emp),
            _fila('Premios de salud', 'El Hospital Serena del Mar recibió el reconocimiento en calidad.', **emp)]
    pipeline.evidencia_solo_pkl(rows, km, dict(pc.precision_de(p), brand=p['brand'], aliases=p['aliases'], voceros=p['voceros']))
    assert [r['Tono_IA'] for r in rows] == ['Neutro', 'Positivo']


def test_sin_pkl_el_punto_de_referencia_va_al_auditor(monkeypatch):
    vistos = {}

    def auditar(brand, aliases, voceros, crit, alarmas=None, **k):
        vistos.update(alarmas or {})
        return {'candidatos': 0, 'cambios': [], 'aplicados': {}, 'auditados': [], 'costo_usd': 0}
    monkeypatch.setattr(mh, 'auditar_tono', auditar)
    out = _correr(monkeypatch, NOTAS, tono='Positivo')
    assert any('sugiere Neutro' in m for m in vistos.values())
    assert out[0]['Tono_IA'] == 'Neutro'       # el auditor no la leyó: queda la regla
    assert 'evidencia_sobre_pkl' not in az._ULTIMO_RESUMEN


def test_la_rubrica_llega_a_todos_los_agentes():
    for p in (mh.SYSTEM_PROMPT, mh.PROMPT_AUDITOR_TONO, mh.PROMPT_REVISOR):
        assert 'PUNTO DE REFERENCIA:' in p and 'SUSPENSIÓN:' in p
    assert 'Protagonista:' in mh.SYSTEM_PROMPT


# ─── subtema: el protagonista ─────────────────────────────────────────────

TALIO = ['Familia de Ana Ruiz pide respuestas por el talio', 'Abogado revela el examen de Ana Ruiz',
         'Lo que se sabe de la muerte de Ana Ruiz', 'Fiscalía avanza en el caso del talio']


@pytest.mark.parametrize('sub,tits,falta', [
    ('Muertes de dos estudiantes por talio', TALIO, 'Ana Ruiz'),
    ('Muerte de Ana Ruiz por talio', TALIO, ''),
    ('Críticas de Pedro Páramo contra presidente', [
        'Las duras críticas que lanzó Pedro Páramo contra Luis Mora por su gobierno',
        'Nuevos episodios sobre la salud de Luis Mora según contó Pedro Páramo'], 'Luis Mora'),
    # Otro nombre igual de frecuente no falta si el subtema ya tiene protagonista.
    ('Acusación contra Pedro Páramo', ['Acusan a Pedro Páramo por el caso Tunja', 'Nueva acusación a Pedro Páramo en Tunja'], ''),
    # «Miguel» va con «Uribe», que sí está.
    ('Atentado contra Uribe', ['Hablan del atentado a Miguel Uribe', 'Nuevos datos sobre Miguel Uribe'], ''),
    # Lugares, un solo titular y titulares sin nombres no piden nada.
    ('Aumento de comparendos', ['Suben los comparendos en Tunja', 'Más comparendos en Tunja'], ''),
    ('Muertes de dos estudiantes', ['El caso de Ana Ruiz'], ''),
    ('Jornada de vacunación', ['Avanza la jornada de vacunas', 'Sigue la vacunación'], ''),
])
def test_protagonista_ausente(sub, tits, falta):
    assert pm.protagonista_ausente(sub, tits, CLI) == falta


def _rows_talio(sub='Muertes de dos estudiantes por talio'):
    x = 'El caso del talio y la muerte de Ana Ruiz siguen en investigación. La Clínica Andina la atendió.'
    return [_fila(t, x, sub=sub) for t in TALIO]


def test_renombra_con_el_protagonista_y_valida_la_respuesta():
    pedidos = []

    def dice(s):
        return lambda sis, u: pedidos.append((sis, u)) or json.dumps({'sub_tema': s})
    rows = _rows_talio()
    assert pm.nombrar_por_mayoria(rows, KM, dice('Muerte de Ana Ruiz por talio'), CLI[0], aliases=CLI[1:])
    assert {r['Subtema_IA'] for r in rows} == {'Muerte de Ana Ruiz por talio'}
    assert pedidos[0][0] == pm.PROMPT_PROTAGONISTA and 'no nombra a Ana Ruiz' in pedidos[0][1]
    # Sin el nombre, con otra persona o sin modelo, el subtema queda como estaba.
    for c in (dice('Muertes por talio en la capital'), dice('Muerte de Luz Díaz por talio'), None):
        rows = _rows_talio()
        assert pm.nombrar_por_mayoria(rows, KM, c, CLI[0]) == {}
    rows = _rows_talio()
    assert pm.nombrar_por_mayoria(rows, KM, dice('Muerte de Ana Ruiz por talio'), CLI[0],
                                  ['Muertes de dos estudiantes por talio']) == {}


# ─── subtema: vecinos ─────────────────────────────────────────────────────

def _rows_vecinos():
    a = 'Empresarios de CEIBA presentaron proyectos de inversión en puertos por 1.200 millones al presidente.'
    b = 'Los empresarios de CEIBA visitaron la ciudad con proyectos de inversión en puertos y vivienda.'
    c = 'La alcaldía de Tunja entregó becas de música a 30 niños del barrio Centro.'
    return [_fila('Llegan los empresarios de CEIBA', a, sub='Proyectos de inversión de CEIBA'),
            _fila('Agenda empresarial en la región', b, sub='Visita de inversión de Ceiba a Tunja'),
            _fila('Becas para niños músicos', c, sub='Becas de música en Tunja', tono='Positivo')]


def test_vecinos_pregunta_solo_por_los_parecidos_y_une():
    pedidos = []

    def consulta(sis, u):
        pedidos.append(u)
        ids = [int(p.split(' ')[0]) for p in u.split('id=')[1:]]
        return json.dumps({'hechos': [{'ids': ids, 'sub_tema': 'Proyectos de inversión de CEIBA'}]})
    rows = _rows_vecinos()
    out = pm.unir_subtemas_vecinos(rows, KM, {'brand': CLI[0], 'aliases': CLI[1:]}, consulta)
    assert out == {'Visita de inversión de Ceiba a Tunja': 'Proyectos de inversión de CEIBA'}
    assert [r['Subtema_IA'] for r in rows] == ['Proyectos de inversión de CEIBA'] * 2 + ['Becas de música en Tunja']
    assert [r['Tono_IA'] for r in rows] == ['Neutro', 'Neutro', 'Positivo']
    assert len(pedidos) == 1 and 'PARES POR DECIDIR' in pedidos[0] and 'Becas' not in pedidos[0]


def test_vecinos_respeta_al_modelo_al_evaluador_y_a_los_fijos():
    def une(sis, u):
        return json.dumps({'hechos': [{'ids': [int(p.split(' ')[0]) for p in u.split('id=')[1:]],
                                       'sub_tema': 'Proyectos de inversión de CEIBA'}]})

    def cae(*_a):
        raise RuntimeError('sin red')
    cfg = {'brand': CLI[0], 'aliases': []}
    for consulta, k in ((lambda *a: '{"hechos":[]}', {}), (cae, {}), (None, {}), (une, {'separadas': [(0, 1)]}),
                        (une, {'protegidos': ['Proyectos de inversión de CEIBA']})):
        rows = _rows_vecinos()
        assert pm.unir_subtemas_vecinos(rows, KM, cfg, consulta, **k) == {}
        assert [r['Subtema_IA'] for r in rows] == [r['Subtema_IA'] for r in _rows_vecinos()]


def test_corrida_une_vecinos_con_pkl_de_tema(monkeypatch):
    class Tema(_Pkl):
        classes_ = ['Economía', 'Educación']

        def predict(self, textos):
            return ['Economía'] * len(textos)
    v = _rows_vecinos()

    def consulta(sis, u):
        if 'PARES POR DECIDIR' not in u:
            return '{"hechos":[]}'
        return json.dumps({'hechos': [{'ids': [int(p.split(' ')[0]) for p in u.split('id=')[1:]],
                                       'sub_tema': 'Proyectos de inversión de CEIBA'}]})
    out = _correr(monkeypatch, v, consulta, sub={r['Título']: r['Subtema_IA'] for r in v}, theme_model=Tema())
    assert out[0]['Subtema_IA'] == out[1]['Subtema_IA'] != out[2]['Subtema_IA']
    assert {r['Tema_IA'] for r in out} == {'Economía'}


# ─── PKL de tema: dudas, sin cambiar nada ─────────────────────────────────

def test_dudas_de_tema_solo_avisan():
    import numpy as np

    class Tema:
        classes_ = np.array(['Eventos', 'Fallecimientos', 'Mención'])
        p = {'a': [.1, .2, .7], 'b': [.35, .33, .32], 'c': [.9, .05, .05], 'd': [.05, .05, .9]}

        def predict_proba(self, ts):
            return np.array([self.p[t] for t in ts])

        def predict(self, ts):
            return self.classes_[self.predict_proba(ts).argmax(1)]
    rows = [_fila('t', c, sub=s, Tema_IA=t) for c, s, t in (
        ('a', 'Muerte de Ana Ruiz', 'Mención'), ('b', 'Desfile de moda', 'Eventos'),
        ('c', 'Feria del libro', 'Eventos'), ('c', 'Obras del puente', 'Eventos'), ('d', 'Obras del puente', 'Eventos'))]
    antes = [r['Tema_IA'] for r in rows]
    d = dict(pk.dudas_de_tema(rows, Tema()))
    assert sorted(d) == [0, 1, 3] and [r['Tema_IA'] for r in rows] == antes
    assert 'Fallecimientos' in d[0] and '35 %' in d[1] and 'distintos' in d[3]

    class SinProba:
        def predict(self, ts):
            return ['Eventos'] * len(ts)
    assert pk.dudas_de_tema(rows[1:3], SinProba()) == []


# ─── contexto de la marca ─────────────────────────────────────────────────

FSF = ['Fundación Santa Fe', 'santa fe', 'santafe']


def test_el_club_no_es_la_fundacion():
    t = ('Investigan el plan contra el senador en la Fundación Santa Fe. Bucaramanga venció 2-0 a Santa Fe en la final '
         'de la Liga. El paciente llegó a la Santa Fe de urgencia.')
    c = az._contexto_exacto_marca(t, 'Titulares', FSF[0], FSF[1:])
    assert 'Liga' not in c and 'senador' in c and 'urgencia' in c
    assert 'Liga' not in pm.contexto_para_modelo('Titulares del día.', t, FSF)
    # Sin la marca completa en el texto, o si el cliente es el club, nada se quita.
    solo = 'Santa Fe perdió la final de la Liga.'
    assert az._contexto_exacto_marca(solo, 'T', FSF[0], FSF[1:]) == solo
    club = 'Independiente Santa Fe juega la Liga. Santa Fe entrenó en el estadio.'
    assert 'entrenó' in az._contexto_exacto_marca(club, 'T', 'Independiente Santa Fe', ['Santa Fe'])
    # Un alias corto que no es nombre de club no se filtra.
    otro = 'Comfenalco Valle abrió su sede. Comfenalco organiza un torneo de fútbol.'
    assert 'torneo' in az._contexto_exacto_marca(otro, 'T', 'Comfenalco Valle', ['Comfenalco'])


def test_lea_con_dos_puntos_es_un_enlace():
    cola = ' El fútbol perdió a defensores irrepetibles como Franco Baresi y a otros campeones del mundo que ' \
           'marcaron época en sus equipos durante varias décadas, con finales, goles y títulos que nadie olvida'
    t = 'Lea : La ciudad despide el año corriendo: 400 atletas en la Clínica Andina' + cola + '.'
    assert pm.tipo_mencion('Adiós a los íconos', [t], CLI) == 'relacionado'
    t = 'Lea : La ciudad despide el año corriendo' + cola + ' y la Clínica Andina atendió a los atletas.'
    assert pm.tipo_mencion('Adiós a los íconos', [t], CLI) is None


def test_texto_que_empieza_por_una_url_no_se_vuelve_link():
    import pipeline
    vals = {}

    class Hoja:
        def __getattr__(self, n):
            return lambda f, c, *a, **k: vals.__setitem__(c, (n, k.get('string', a[0] if a else None)))
    cols = ['Contexto analizado', 'Nota URL']
    pipeline._write_xlsx_rows(Hoja(), [{'Contexto analizado': 'https://ejemplo.com/a El hospital abrió su sede.',
                                        'Nota URL': 'https://ejemplo.com/a'}], {}, 1, 1, None,
                              None, None, None, None, None, None, cols)
    assert vals[0] == ('write', 'https://ejemplo.com/a El hospital abrió su sede.')
    assert vals[1] == ('write_url', 'Link')
