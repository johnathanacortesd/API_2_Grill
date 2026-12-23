"""v4.95: el tono es de la marca y de cada nota; un hecho = un subtema."""
import json
import os
import sys
import types

import pytest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
sys.path.insert(0, os.path.join(RAIZ, 'tools'))
_s = types.ModuleType('openai'); _s.OpenAI = object; sys.modules.setdefault('openai', _s)

import banco_skills  # noqa: E402
import perfil_cliente  # noqa: E402
import precision_marca as pm  # noqa: E402

DEF = ['Defensoría del Pueblo', 'Defensoría']
ALC = ['Alcaldía de Bogotá', 'Alcaldía Mayor de Bogotá']
FIJA = {'contiene': 'alerta temprana', 'subtema': 'Alerta temprana', 'modo': 'emite'}


@pytest.mark.parametrize('modo,sub_min', [('perfecto', 35), ('redacciones', 33)])
def test_banco_de_las_revisiones(modo, sub_min):
    r = banco_skills.medir(modo)
    assert r['tono_ok'] >= 34 and r['subtema_ok'] >= sub_min
    assert r['hechos_unidos'] == r['hechos'] == 4 and r['fusiones'] == 0


@pytest.mark.parametrize('texto,terminos,espera', [
    ('Lloverá en la costa. Foto: Alcaldía Mayor de Bogotá.', ALC, 'foto'),
    ('Máxima de 32 grados. Cuál será la temperatura en la ciudad (Alcaldía de Bogotá)', ALC, 'foto'),
    ('Un ataque dejó dos heridos en Condoto.\nLea también: Defensoría del Pueblo registra 162 casos', DEF,
     'relacionado'),
    ('Mejora la imagen de la ciudad. La imagen de la Alcaldía de Bogotá cayó en las encuestas.', ALC, None),
    ('Foto: Alcaldía de Bogotá. La Alcaldía de Bogotá abrió un comedor en Suba.', ALC, None),
    ('Lea también: otra nota. La Defensoría del Pueblo pidió investigar el caso.', DEF, None),
    ('La nota no nombra a nadie.', DEF, None),
])
def test_foto_y_relacionado(texto, terminos, espera):
    assert pm.tipo_mencion('Un titular cualquiera', [texto], terminos) == espera


@pytest.mark.parametrize('texto,espera', [
    ('Mediante la Alerta Temprana 027-2022, identificó el peligro.', True),
    ('La Defensoría emitió una alerta temprana en Cauca.', True),
    ('La Corte ordenó que las alertas tempranas emitidas por la Defensoría sean incorporadas.', False),
])
def test_alerta_temprana_solo_si_la_emite(texto, espera):
    assert pm.regla_fija_aplica(FIJA, texto) is espera


def test_contexto_trae_la_critica_de_mas_abajo():
    texto = ('La Defensoría asistió a la mesa. ' + 'Otro asunto sin relación con nadie. ' * 60
             + 'Líderes cuestionaron a la Defensoría por su silencio.')
    c = pm.contexto_para_modelo('La Defensoría asistió a la mesa.', texto, DEF)
    assert 'por su silencio' in c and 'Otro asunto' not in c and len(c) <= pm.TOPE_CONTEXTO_MODELO


def _g(i, titulo, texto):
    return {'grupo': i, 'n': 1, 'idxs': [i - 1], 'titulo': titulo, 'titulos_alt': [], 'texto': texto, 'contexto': texto}


CASO = [
    _g(1, 'Murió el docente apuñalado en Suba', 'Murió Juan Cubillos, profesor apuñalado en Suba, dijo la Alcaldía.'),
    _g(2, 'Estudiantes despiden a su maestro', 'Los estudiantes despidieron al profesor Juan Cubillos en Suba.'),
    _g(3, 'Festival de salsa llega al parque', 'El festival de salsa abre este sábado con entrada libre.'),
]


def _etq():
    return {1: {'sub_tema': 'Fallecimiento del docente Juan Cubillos', 'tono': 'Neutro'},
            2: {'sub_tema': 'Velatón por Juan Cubillos', 'tono': 'Positivo'},
            3: {'sub_tema': 'Festival de salsa en el parque', 'tono': 'Positivo'}}


def _resp(ids, sub='Ataque y muerte del profesor Juan Cubillos'):
    return lambda _s, _u: json.dumps({'hechos': [{'ids': ids, 'sub_tema': sub}]})


CFG = {'brand': 'Alcaldía de Bogotá', 'aliases': [], 'voceros': []}


def test_consolida_el_hecho_y_no_toca_el_tono():
    e = _etq()
    r = pm.consolidar_hechos(CFG, CASO, e, _resp([1, 2, 3]))
    assert set(r) == {1, 2}                                   # el festival no comparte nada: queda fuera
    assert e[1]['sub_tema'] == e[2]['sub_tema'] == 'Ataque y muerte del profesor Juan Cubillos'
    assert (e[1]['tono'], e[2]['tono']) == ('Neutro', 'Positivo')


def test_no_une_lo_que_el_evaluador_separo_ni_los_fijos():
    e = _etq()
    assert pm.consolidar_hechos(CFG, CASO, e, _resp([1, 2]), separados=[frozenset((1, 2))]) == {}
    assert pm.consolidar_hechos(CFG, CASO, e, _resp([1, 2]), omitir=[1]) == {}
    assert e == _etq()


def test_nombre_inventado_no_entra_y_un_fallo_no_tumba():
    e = _etq()
    pm.consolidar_hechos(CFG, CASO, e, _resp([1, 2], 'Homenaje a Pedro Ramírez en Suba'))
    assert 'Ramírez' not in e[1]['sub_tema']

    def falla(_s, _u):
        raise RuntimeError('sin red')
    e = _etq()
    assert pm.consolidar_hechos(CFG, CASO, e, falla) == {} and e == _etq()


def test_no_se_restituye_un_rotulo_de_otra_noticia():
    km = {'titulo': 'Título', 'resumen': 'Resumen'}
    rows = [{'Título': 'La marca recibe premio', 'Resumen': 'La marca recibe un premio nacional.',
             'Subtema_IA': 'Premio nacional a la marca'}]
    n = pm.restituir_rotulos(rows, {0: 1}, km, {1: 'Avance del programa de vacunación'}, {}, [[0]], 'Marca')
    assert n == 0 and rows[0]['Subtema_IA'] == 'Premio nacional a la marca'


def _correr_auditor(monkeypatch, auditados):
    """Una nota donde la regla y el modelo no coinciden; el auditor lee o no."""
    import analyzer_tono_tema as az
    import motor_haiku as mh
    rows = [{'ID Noticia': '1', 'Título': 'Balance del comercio en Suba',
             'Resumen - Aclaracion': 'El comercio de Suba creció, según un gremio local.'}]
    monkeypatch.setattr(az, 'sugerencias_tono', lambda g, e, c: {g[0]['grupo']: 'Negativo'})
    monkeypatch.setattr(az, '_etiquetar_con_haiku', lambda cfg, gs, *a, **k: (
        {g['grupo']: {'sub_tema': 'Balance del comercio en Suba', 'tono': 'Neutro'} for g in gs}, {},
        {'etiquetas': {'1': {}}, 'corrida': 1}))
    monkeypatch.setattr(mh, 'consulta_simple', lambda *a, **k: '{"hechos":[]}')
    monkeypatch.setattr(mh, 'auditar_tono', lambda *a, alarmas=None, **k: {
        'cambios': [], 'aplicados': {}, 'costo_usd': 0.0, 'auditados': list(alarmas) if auditados else []})
    km = {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion', 'idnoticia': 'ID Noticia'}
    out = az.enrich_rows_with_ai(rows, km, 'Marca', [], '', extra={'motor': 'haiku', 'memoria': False,
                                                                  'agrupacion_estricta': True})
    return out[0]['Tono_IA']


def test_la_lectura_manda_y_la_regla_solo_suple_al_auditor(monkeypatch):
    assert _correr_auditor(monkeypatch, True) == 'Neutro'
    assert _correr_auditor(monkeypatch, False) == 'Negativo'


def test_perfiles_validos_y_con_los_campos_nuevos():
    d = perfil_cliente.cargar_perfil('defensoria_del_pueblo')
    s = perfil_cliente.cargar_perfil('secretaria_general_de_la_alcaldia_de_bogota')
    assert not perfil_cliente.validar_perfil(d) and not perfil_cliente.validar_perfil(s)
    assert d['subtemas_fijos'] == [FIJA]
    assert {r['subtema'] for r in s['rotulos_fijos']} == {'Entorno Gustavo Petro', 'Aspirantes Alcaldía'}
    p = perfil_cliente.precision_de(s)
    assert set(p) == set(perfil_cliente.CAMPOS_PRECISION) and p['tono_por_lectura'] is True


# ─── vale para cualquier cliente, no solo Defensoría y Secretaría ──────────

@pytest.mark.parametrize('modo', ['perfecto', 'redacciones', 'excede'])
def test_otros_clientes_y_sin_perfil(modo):
    import banco_clientes
    r = banco_clientes.medir(modo, clientes=banco_clientes.clientes())
    assert r['tono_ok'] == r['notas'] == 19
    # `excede` propone además rótulos inválidos («ia»): un hecho cuyos rótulos
    # tampoco pasan la validación queda sin unir. Lo que no puede haber es fusiones.
    assert r['fusiones'] == 0 and r['hechos'] == 6
    assert r['hechos_unidos'] >= (5 if modo == 'excede' else 6)


def test_un_grupo_mal_mezclado_se_divide():
    gs = [_g(1, 'Trescientos empleos en Nariño', 'Andina abrió una planta de quesos en Pasto con empleos.'),
          _g(2, 'Boyacá estrena industria', 'Andina abrió una planta de quesos en Duitama con empleos.'),
          _g(3, 'Campesinos venden más leche', 'La planta de quesos de Andina en Pasto compra leche y da empleos.')]
    e = {1: {'sub_tema': 'Planta de quesos en Pasto'}, 2: {'sub_tema': 'Fábrica de quesos en Duitama'},
         3: {'sub_tema': 'Compra de leche en Pasto'}}
    r = pm.consolidar_hechos({'brand': 'Andina', 'aliases': [], 'voceros': []}, gs, e,
                             _resp([2, 1, 3], 'Planta de quesos en Pasto'))
    assert set(r) == {1, 3} and e[2]['sub_tema'] == 'Fábrica de quesos en Duitama'


def test_la_regla_de_hechos_llega_con_cualquier_guia(monkeypatch):
    import analyzer_tono_tema as az
    import app
    vistas = []

    def etiquetar(cfg, gs, *_a, **_k):
        vistas.append(cfg['guia_subtema'])
        return {g['grupo']: {'sub_tema': 'Apertura de clínica en Cartagena', 'tono': 'Neutro'} for g in gs}, {}, {}
    monkeypatch.setattr(az, '_etiquetar_con_haiku', etiquetar)
    km = {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion', 'idnoticia': 'ID Noticia'}
    for guia in (app.GUIA_SUBTEMA_GENERAL, 'Usa siempre el nombre de la sede.'):
        rows = [{'ID Noticia': '1', 'Título': 'Abre clínica', 'Resumen - Aclaracion': 'La Marca abrió una clínica.'}]
        az.enrich_rows_with_ai(rows, km, 'Marca', [], '', extra={
            'motor': 'haiku', 'memoria': False, 'agrupacion_estricta': True, 'guia_subtema': guia})
        assert pm.REGLA_HECHOS in vistas[-1] and guia in vistas[-1]
    # Nada propio de un cliente en lo que comparten todos.
    for t in (pm.REGLA_HECHOS, pm.PROMPT_HECHOS, app.GUIA_SUBTEMA_GENERAL):
        assert not any(x in t for x in ('Defensoría', 'Alcaldía', 'lerta temprana'))
    for c in ('fenavi', 'fundacion_santa_fe', 'universidad_simon_bolivar'):
        assert not perfil_cliente.cargar_perfil(c).get('subtemas_fijos')


def test_un_hecho_en_dos_lotes_termina_con_un_subtema(monkeypatch):
    import lotes_dossier as ld
    import motor_haiku as mh
    datos = [
        ('Invima ordena sacar producto', 'Invima ordenó retirar leche en polvo de Andina por salmonela.',
         'Alerta sanitaria por leche en polvo', 'Negativo'),
        ('Trescientos empleos llegan', 'Andina abrió una planta de quesos en Pasto con trescientos empleos.',
         'Planta de quesos en Pasto', 'Positivo'),
        ('Empresa devolverá el dinero', 'Andina devolverá el dinero de la leche en polvo con salmonela.',
         'Devolución de dinero por leche en polvo', 'Positivo'),
        ('Boyacá estrena industria', 'Andina abrió una planta de quesos en Duitama para campesinos.',
         'Planta de quesos en Duitama', 'Positivo')]
    rows = [{'ID Noticia': str(i), 'Título': t, 'Resumen - Aclaracion': x, 'original_index': i}
            for i, (t, x, _s, _t) in enumerate(datos)]

    def correr(sub, _extra, _prog):
        for r in sub:
            r['Subtema_IA'], r['Tono_IA'] = datos[int(r['ID Noticia'])][2:]
        return sub, {'para_revisar': [{'id': r['ID Noticia'], 'subtema': r['Subtema_IA']} for r in sub]}

    def consulta(_s, u):          # junta bien la leche y mal las dos plantas
        import re
        ids = {t: int(i) for i, t in re.findall(r'id=(\d+) \|.*?TITULAR: (.*?) \| CONTEXTO', u)}
        a, b = ([ids[datos[i][0]] for i in p] for p in ((0, 2), (1, 3)))
        return json.dumps({'hechos': [{'ids': a, 'sub_tema': 'Retiro de lote de leche en polvo'},
                                      {'ids': b, 'sub_tema': 'Apertura de planta de quesos'}]})
    monkeypatch.setattr(mh, 'consulta_simple', consulta)
    km = {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion', 'idnoticia': 'ID Noticia'}
    out, an = ld.enrich_por_lotes(rows, km, {'brand': 'Andina', 'motor': 'haiku'}, {}, correr, tam=2)
    assert [r['Subtema_IA'] for r in out] == [
        'Retiro de lote de leche en polvo', 'Planta de quesos en Pasto',
        'Retiro de lote de leche en polvo', 'Planta de quesos en Duitama']
    assert [r['Tono_IA'] for r in out] == [d[3] for d in datos]
    assert an['lotes']['hechos_unidos_entre_lotes'] == 1
    assert {x['id']: x['subtema'] for x in an['para_revisar']}['0'] == 'Retiro de lote de leche en polvo'
