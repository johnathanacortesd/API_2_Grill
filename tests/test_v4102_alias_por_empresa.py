"""v4.102: «centro hospitalario» es el cliente solo en las filas de su empresa."""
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
import perfil_cliente as pc  # noqa: E402
import pipeline  # noqa: E402
import precision_marca as pm  # noqa: E402

KM = {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion', 'cuerpoes': 'CuerpoEs',
      'menciones': 'Menciones - Empresa', 'idnoticia': 'ID Noticia'}
SDM, FSF = 'Centro Hosp. Serena del Mar - Fundación Santa Fe', 'Cliente - Fundación Santa Fe de Bogotá'
PERFIL = pc.cargar_perfil('fundacion_santa_fe')
REGLAS = PERFIL['reglas_menciones']
FOTO = ('Serena del Mar ya tiene vecinos. El proyecto de vivienda avanza en Serena del Mar. Se generan empleos en Serena '
        'del Mar. En primer plano el centro hospitalario y su helipuerto.')


def _fila(texto, empresa=SDM, tono='Neutro', titulo='Crece un barrio'):
    return {'Título': titulo, 'Resumen - Aclaracion': texto, 'CuerpoEs': texto, 'Menciones - Empresa': empresa,
            'Contexto analizado': texto.split('. ')[0] + '.', 'Tono_IA': tono, 'Subtema_IA': 'Un hecho'}


@pytest.mark.parametrize('texto,empresa,tono', [
    (FOTO, SDM, 'Neutro'),
    (FOTO.replace('centro hospitalario', 'Centro  Hospitalario'), SDM, 'Neutro'),
    (FOTO.replace('el centro hospitalario', 'la marina'), SDM, 'No aplica'),
    (FOTO, FSF, 'Neutro'),                                              # la regla no es de esa empresa
])
def test_centro_hospitalario_cuenta_en_su_empresa(texto, empresa, tono):
    r = _fila(texto, empresa)
    pm.aplicar_reglas_menciones([r], KM, REGLAS)
    assert r['Tono_IA'] == tono


def test_el_alias_es_solo_de_esa_empresa():
    assert pm.alias_de_fila(_fila(FOTO), KM, REGLAS) == ['centro hospitalario']
    assert pm.alias_de_fila(_fila(FOTO, FSF), KM, REGLAS) == []
    assert 'centro hospitalario' not in [a.lower() for a in PERFIL['aliases']]


def test_el_contexto_muestra_la_frase():
    def ctx(r):
        return pm.contexto_con_alias_de_empresa(r['Contexto analizado'], r, KM, REGLAS)
    r = _fila(FOTO)
    assert ctx(r) == 'Serena del Mar ya tiene vecinos. En primer plano el centro hospitalario y su helipuerto.'
    r['Contexto analizado'] = ctx(r)
    assert ctx(r) == r['Contexto analizado']                             # no la repite
    # No cambia el contexto de otra empresa, ni el de una nota que ya nombra al hospital.
    for otra in (_fila(FOTO, FSF), _fila(FOTO + ' El Hospital Serena del Mar abrió.'), _fila('Serena del Mar crece.')):
        assert ctx(otra) == otra['Contexto analizado']
    largo = _fila('palabra ' * 400 + 'llegó al centro hospitalario ' + 'palabra ' * 400)     # radio sin puntos
    assert 'centro hospitalario' in ctx(largo) and len(ctx(largo)) < len(largo['Contexto analizado']) + 520


def test_el_alias_da_evidencia_de_tono_solo_en_su_empresa():
    x = 'El centro hospitalario fue reconocido por su aporte a la niñez.'
    propias = [PERFIL['brand']] + PERFIL['aliases'] + PERFIL['voceros']
    for f in (lambda rs: pm.corregir_con_evidencia(rs, KM, propias, REGLAS),
              lambda rs: pm.garantizar_reconocimiento(rs, KM, propias, REGLAS)):
        rows = [_fila(x), _fila(x, FSF), _fila(x)]
        f(rows)
        assert [r['Tono_IA'] for r in rows] == ['Positivo', 'Neutro', 'Positivo']
    rows = [_fila(x), _fila(x, FSF)]
    pipeline.evidencia_solo_pkl(rows, KM, dict(pc.precision_de(PERFIL), brand=PERFIL['brand'],
                                               aliases=PERFIL['aliases'], voceros=PERFIL['voceros']))
    assert [r['Tono_IA'] for r in rows] == ['Positivo', 'Neutro']


def test_perfil():
    assert pc.validar_perfil(PERFIL) == []
    mala = {'brand': 'A', 'reglas_menciones': [{'empresa': 'B', 'exige': ['C'], 'alias': 'centro'}]}
    assert pc.validar_perfil(mala)
    assert pm.alias_de_fila(_fila(FOTO), KM, [{'empresa': SDM, 'exige': ['C']}]) == []


@pytest.mark.parametrize('con_pkl', [False, True])
def test_corrida_completa(monkeypatch, con_pkl):
    class Neutro:
        classes_ = ['Neutro', 'Positivo']

        def predict(self, textos):
            return ['Neutro'] * len(textos)
    criterio = {}

    def etiquetar(cfg, grupos, *a, **k):
        criterio['texto'] = cfg['criterio_texto']
        return ({g['grupo']: {'tono': 'Neutro', 'sub_tema': 'Hecho de la nota %d' % g['grupo']} for g in grupos}, {},
                {'corrida': 1, 'etiquetas': {}})
    monkeypatch.setattr(az, '_etiquetar_con_haiku', etiquetar)
    monkeypatch.setattr(mh, 'auditar_tono', lambda *a, **k: {
        'candidatos': 0, 'cambios': [], 'aplicados': {}, 'auditados': [], 'costo_usd': 0})
    monkeypatch.setattr(ev, 'evaluar', lambda *a, **k: [])
    monkeypatch.setattr(mh, 'consulta_simple', lambda s, u: '')
    casos = [(SDM, 'Crece un barrio de Cartagena', FOTO),
             (SDM, 'Nueva división territorial', 'La localidad incluye Manzanillo, Serena del Mar y Tierra Baja.'),
             (FSF, 'Herido en accidente', 'Fue llevado a la Fundación Santa Fe. Otro joven está en un centro hospitalario.')]
    rows = [dict(_fila(x, e, titulo=t), **{'ID Noticia': str(i)}) for i, (e, t, x) in enumerate(casos)]
    az.enrich_rows_with_ai(rows, KM, PERFIL['brand'], PERFIL['aliases'], '', extra=dict(
        pc.precision_de(PERFIL), motor='haiku', memoria=False, incluir_tema=False, voceros=PERFIL['voceros'],
        agrupacion_estricta=True), **({'tone_model': Neutro()} if con_pkl else {}))
    assert [r['Tono_IA'] for r in rows] == ['Neutro', 'No aplica', 'Neutro']
    assert 'centro hospitalario y su helipuerto' in rows[0]['Contexto analizado']
    assert 'En las notas de Centro Hosp. Serena del Mar, «centro hospitalario» es el CLIENTE.' in criterio['texto']
