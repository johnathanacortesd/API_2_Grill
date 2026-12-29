"""v4.100: un caso = un subtema (la denuncia, su desmentido y las respuestas),
nombres que no dicen qué pasó y protagonista con un solo titular."""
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
DENUNCIA, DEBATE = 'Denuncia de plan criminal contra Ana Ruiz', 'Debate sobre plan criminal contra Ana Ruiz'


def _fila(titulo, texto, sub, tono='Neutro', **k):
    return dict({'Título': titulo, 'Resumen - Aclaracion': texto, 'CuerpoEs': texto, 'Contexto analizado': texto,
                 'Tono_IA': tono, 'Subtema_IA': sub}, **k)


def _caso(n=6, m=4):
    a = 'La fiscalía denunció un plan criminal contra Ana Ruiz en la Clínica Andina: ofrecían dinero por atacarla.'
    b = 'La familia de Ana Ruiz negó que existiera un plan criminal en la Clínica Andina y pidió pruebas a la fiscalía.'
    return [_fila('Fiscalía denuncia plan contra Ana Ruiz, versión %d' % i, a, DENUNCIA) for i in range(n)] \
        + [_fila('Familia niega el plan contra Ana Ruiz, versión %d' % i, b, DEBATE) for i in range(m)]


# ─── un par suelto no parte un caso ───────────────────────────────────────

def test_separados_por_mayoria():
    grupo = {i: 1 for i in range(6)} | {i: 2 for i in range(6, 10)}
    assert pm.separados_por_mayoria([(0, 6)], grupo) == []                     # 1 de 24
    assert pm.separados_por_mayoria([(a, b) for a in range(6) for b in (6, 7)], grupo) == []      # la mitad justa
    assert pm.separados_por_mayoria([(a, b) for a in range(6) for b in (6, 7, 8)], grupo) == [frozenset((1, 2))]
    assert pm.separados_por_mayoria([(0, 1)], {0: 1, 1: 2}) == [frozenset((1, 2))]      # entre dos notas sí separa
    assert pm.separados_por_mayoria([(0, 1), (0, 9)], {0: 1, 1: 1}) == []


def test_pares_de_filas_cuenta_las_filas_identicas():
    estado = {'pares': {frozenset((0, 5))}, 'miembros': {0: [0, 1, 2], 5: [5]}}
    assert sorted(ev.pares_de_filas(estado)) in ([(0, 5), (1, 5), (2, 5)], [(5, 0), (5, 1), (5, 2)])
    assert ev.pares_de_filas({}) == []


@pytest.mark.parametrize('separadas,unidas', [
    ([(0, 6)], True),
    ([(a, b) for a in range(6) for b in range(6, 10)], False),
])
def test_vecinos_un_par_suelto_no_impide_unir(separadas, unidas):
    def une(_s, u):
        return json.dumps({'hechos': [{'ids': [int(p.split(' ')[0]) for p in u.split('id=')[1:]], 'sub_tema': DENUNCIA}]})
    rows = _caso()
    pm.unir_subtemas_vecinos(rows, KM, {'brand': CLI[0], 'aliases': CLI[1:]}, une, separadas=separadas)
    assert (len({r['Subtema_IA'] for r in rows}) == 1) is unidas


# ─── la reacción va con su caso, sin consultar al modelo ──────────────────

def test_la_reaccion_va_con_su_caso_y_el_tono_no_cambia():
    rows = _caso()
    rows[7]['Tono_IA'] = 'Positivo'
    tonos = [r['Tono_IA'] for r in rows]
    assert pm.unir_reaccion_con_su_caso(rows, CLI) == {DEBATE: DENUNCIA}
    assert {r['Subtema_IA'] for r in rows} == {DENUNCIA} and [r['Tono_IA'] for r in rows] == tonos


@pytest.mark.parametrize('a,b', [
    (DENUNCIA, 'Debate sobre plan criminal contra Luis Mora'),                  # otra persona
    ('Homenaje a Ana Ruiz', 'Respuesta de Ana Ruiz'),                           # solo comparten a la persona
    ('Entrega de vivienda rural en Boyacá', 'Subsidio de vivienda rural en Boyacá'),      # ninguna es una reacción
    ('Proyecto de ley sobre playas libres', 'Rechazo a proyecto de ley sobre playas libres'),   # sin nombre propio
])
def test_no_une_casos_distintos(a, b):
    rows = [_fila('Uno', 'Texto uno.', a), _fila('Dos', 'Texto dos.', b)]
    assert pm.unir_reaccion_con_su_caso(rows, CLI) == {}
    assert [r['Subtema_IA'] for r in rows] == [a, b]


def test_no_toca_los_subtemas_fijos_ni_las_duplicadas():
    rows = _caso(1, 1)
    assert pm.unir_reaccion_con_su_caso(rows, CLI, [DEBATE]) == {}
    assert pm.unir_reaccion_con_su_caso(rows, CLI, [DENUNCIA]) == {}
    rows[1]['is_duplicate'] = True
    assert pm.unir_reaccion_con_su_caso(rows, CLI) == {}


# ─── nombres ──────────────────────────────────────────────────────────────

def test_un_nombre_vago_se_reescribe():
    tits = [r['Título'] for r in _caso(0, 4)]
    assert pm.reaccion_minoritaria(DEBATE, tits) == (0, 4)
    assert pm.reaccion_minoritaria('Debate sobre el metro', ['Concejo debate el metro', 'Sigue la polémica del metro']) is None
    assert pm.reaccion_minoritaria('Debate presidencial en Tunja', tits) is None      # un debate de verdad
    rows, pedidos = _caso(0, 4), []
    pm.nombrar_por_mayoria(rows, KM, lambda s, u: pedidos.append(s) or json.dumps(
        {'sub_tema': 'Desmentido de la familia de Ana Ruiz'}), CLI[0])
    assert pedidos == [pm.PROMPT_NOMBRE] and rows[0]['Subtema_IA'] == 'Desmentido de la familia de Ana Ruiz'
    rows = _caso(0, 4)
    pm.nombrar_por_mayoria(rows, KM, None, CLI[0])
    assert rows[0]['Subtema_IA'] == 'Caso de plan criminal contra Ana Ruiz'


CUERPO = ('Murió en Tunja monseñor Noel, amigo de esta casa. Tuve una amistad con monseñor Noel. El diagnóstico llegó en '
          'la Clínica Andina. Descanse en paz, querido Noel.')


@pytest.mark.parametrize('sub,titulo,cuerpo,falta', [
    ('Diagnóstico de paciente en Tunja', 'Monseñor Noel en presencia de Dios', CUERPO, 'Noel'),
    ('Diagnóstico de monseñor Noel', 'Monseñor Noel en presencia de Dios', CUERPO, ''),
    ('Campaña de salud visual', 'Dios recibe hoy a Monseñor Noel en Tunja', CUERPO, ''),      # no deja a nadie sin nombre
    ('Campaña de salud visual', 'Monseñor Noel en presencia de Dios', CUERPO, 'Noel'),        # v4.101: abre el titular
    ('Diagnóstico de paciente en Tunja', 'Monseñor Noel en presencia de Dios', 'Otro texto.', ''),
    ('Diagnóstico de paciente en Tunja', 'Clínica Andina en la mira', CUERPO, ''),            # la marca no cuenta
])
def test_protagonista_con_un_solo_titular(sub, titulo, cuerpo, falta):
    assert pm.protagonista_ausente(sub, [titulo], CLI, cuerpo=cuerpo) == falta


def test_el_lugar_del_subtema_no_es_su_protagonista():
    tits = ['La Villa Soñada avanza con la llegada de El Club Campestre Tibasosa',
            'La Villa Soñada se consolida con la llegada de El Club Campestre Tibasosa']
    cuerpo = 'Abrió ayer el Club Campestre en la Villa Soñada. Los socios del Club Campestre estrenan la Villa Soñada. '
    assert pm.protagonista_ausente('Sede deportiva en La Villa Soñada', tits, CLI, cuerpo=cuerpo).startswith('Club Campestre')
    assert pm.protagonista_ausente('Avance de La Villa Soñada', tits, CLI, cuerpo=cuerpo) == ''


# ─── corrida completa con PKL ─────────────────────────────────────────────

def _correr(monkeypatch, rows, decision, **modelos):
    """La corrida real con el agente y el evaluador simulados. `decision` recibe
    {titular: nota} y devuelve la decisión del evaluador."""
    sub = {r['Título']: r['Subtema_IA'] for r in rows}
    rows = [dict(r, **{'ID Noticia': str(i)}) for i, r in enumerate(rows)]
    monkeypatch.setattr(az, '_etiquetar_con_haiku', lambda cfg, gs, *a, **k: (
        {g['grupo']: {'tono': 'Neutro', 'sub_tema': sub[g['titulo']]} for g in gs},
        {}, {'corrida': 1, 'etiquetas': {g['grupo']: 1 for g in gs}}))

    def evaluar(cands, filas, mapa, *a, **k):
        d = [ev.normalizar_decision(decision, list(range(len(rows))))]
        ev.ULTIMO.clear()
        ev.ULTIMO.update(decisiones=d)
        return d
    monkeypatch.setattr(ev, 'evaluar', evaluar)
    monkeypatch.setattr(mh, 'consulta_simple', lambda s, u: '{"hechos":[]}')
    return az.enrich_rows_with_ai(rows, dict(KM, cuerpoes='CuerpoEs'), CLI[0], CLI[1:], '', extra={
        'motor': 'haiku', 'memoria': False, 'agrupacion_estricta': True, 'incluir_tema': 'theme_model' in modelos}, **modelos)


def test_corrida_el_desmentido_queda_con_la_denuncia(monkeypatch):
    class Tema:
        classes_ = ['Fallecimientos', 'Judicial']

        def predict(self, textos):
            return ['Fallecimientos' if 'neg' in t else 'Judicial' for t in textos]
    casos = [('Fiscalía revela oferta de dinero para atacar a Ana Ruiz', 'La fiscalía denunció un plan criminal contra '
              'Ana Ruiz en la Clínica Andina: ofrecían dinero a un sicario.', DENUNCIA),
             ('Investigan amenazas a testigos del caso Ana Ruiz', 'Los fiscales investigan el plan criminal contra Ana '
              'Ruiz en la Clínica Andina y las amenazas a dos testigos.', DENUNCIA),
             ('«Es falso»: habla la familia de Ana Ruiz', 'La hermana de Ana Ruiz negó que existiera un plan criminal '
              'en la Clínica Andina y pidió pruebas.', DEBATE)]
    out = _correr(monkeypatch, [_fila(*c) for c in casos], {'decision': 'separar', 'subtemas': {}}, theme_model=Tema())
    assert {r['Subtema_IA'] for r in out} == {DENUNCIA}
    assert len({r['Tema_IA'] for r in out}) == 1


def test_corrida_la_evidencia_sobrevive_al_juntar_un_caso(monkeypatch):
    """Con PKL, un subtema lleva el tono de la mayoría; la evidencia literal va
    después y es de cada nota."""
    class Tono:
        classes_ = ['Neutro', 'Positivo']

        def predict(self, textos):
            return ['Neutro'] * len(textos)
    x = 'Incendio en el mercado de Tunja: '
    casos = [('Incendio consume el mercado de Tunja', x + 'los heridos llegaron a la Clínica Andina.'),
             ('Comerciantes piden ayuda tras las llamas', x + 'un comerciante sigue en la Clínica Andina.'),
             ('Homenaje a quienes atendieron a los heridos', x + 'fueron reconocidos los bomberos y la Clínica Andina.')]
    out = _correr(monkeypatch, [_fila(t, c, 'Incendio del mercado de Tunja') for t, c in casos],
                  {'decision': 'agrupar', 'ids': [0, 1, 2], 'subtema': 'Incendio del mercado de Tunja', 'tono': 'Neutro'},
                  tone_model=Tono())
    assert {r['Subtema_IA'] for r in out} == {'Incendio del mercado de Tunja'}
    assert [r['Tono_IA'] for r in out] == ['Neutro', 'Neutro', 'Positivo']


# ─── la misma regla para todos los agentes ────────────────────────────────

def test_la_regla_llega_a_todos_los_agentes():
    for p in (mh.SYSTEM_PROMPT, mh.PROMPT_REVISOR, ev._prompt_evaluador()):
        assert mh.REGLA_UN_CASO in p and '__REGLA_UN_CASO__' not in p
    assert 'desmentido' in pm.REGLA_HECHOS and 'desmiente' in pm.PROMPT_HECHOS
