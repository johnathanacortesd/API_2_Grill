"""v4.96: reconocimiento, atención y acusación sin respuesta; reglas por empresa."""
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
import precision_marca as pm  # noqa: E402

CLI = ['Clínica Andina', 'Andina']


@pytest.mark.parametrize('texto,tono,clave', [
    ('El acto incluyó un reconocimiento a las entidades aliadas. Entre ellas estuvieron Coosalud y la '
     'Clínica Andina.', 'Neutro', 'reconocer'),
    ('Fueron reconocidos el colegio, la alcaldía y la Clínica Andina.', 'Neutro', 'reconocer'),
    ('Tras 93 solicitudes, el bebé fue recibido en la Clínica Andina.', 'Neutro', 'atendiendo'),
    ('El barrio suma la Clínica Andina, que este año inauguró su aula hospitalaria.', 'Neutro', 'resultado'),
    ('El examen llegó a la Clínica Andina. La familia sostiene que ese reporte no apareció en la historia '
     'clínica.', 'Neutro', 'acusación'),
    # El lugar donde pasó algo, o el reconocimiento de otro, no disparan nada.
    ('El senador murió en la Clínica Andina, donde estuvo dos meses.', 'Neutro', ''),
    ('La alcaldesa recibió un reconocimiento. Asistieron delegados de la Clínica Andina.', 'Neutro', ''),
    # Lo que ya tiene ese tono no se vuelve a pedir.
    ('Fueron reconocidos el colegio y la Clínica Andina.', 'Positivo', ''),
])
def test_senales(texto, tono, clave):
    m = pm.senales_tono([texto], CLI, tono)
    assert (clave in m) if clave else m == ''


def test_el_auditor_recibe_la_senal_y_solo_el_cambia_el_tono():
    g = {'grupo': 1, 'idxs': [0], 'titulo': 'Navidad inclusiva', 'contexto_modelo':
         'Fueron reconocidos el colegio y la Clínica Andina.'}
    et = {1: {'tono': 'Neutro', 'sub_tema': 'Navidad inclusiva', 'rol': 'referencial'}}
    cfg = {'brand': 'Clínica Andina', 'aliases': [], 'voceros': []}
    assert az.candidatos_tono_luna(cfg, [g], et) == []
    c = az.candidatos_tono_luna(dict(cfg, _senales_tono={1: 'podría reconocer'}), [g], et)
    assert c[0]['motivos'] == ['podría reconocer'] and et[1]['tono'] == 'Neutro'


def test_la_rubrica_llega_a_los_dos_motores():
    for p in (mh.SYSTEM_PROMPT, mh.PROMPT_AUDITOR_TONO, mh.PROMPT_REVISOR):
        assert 'RECONOCIMIENTO:' in p and 'ACUSACIÓN SIN RESPUESTA:' in p
    assert 'ACUSACIÓN SIN RESPUESTA = NEGATIVO' in list(az.CRITERIOS_TONO.values())[0]


def test_contexto_prefiere_la_entidad_exacta():
    urb = ' '.join('Serena del Mar suma el proyecto número %d con torres y vías nuevas.' % k for k in range(60))
    c = pm.contexto_para_modelo('Serena del Mar cumple diez años.',
                                urb + ' El Hospital Serena del Mar cerrará el año con 67 mil urgencias.',
                                ['Serena del Mar'], primero=['Hospital Serena del Mar'])
    assert '67 mil' in c and len(c) <= pm.TOPE_CONTEXTO_MODELO


@pytest.mark.parametrize('empresa,titulo,texto,tono,subtema', [
    ('Centro Hosp. Serena del Mar - Fundación Santa Fe', 'Cinco localidades',
     'La localidad incluye Manzanillo del Mar, Serena del Mar y Tierra Baja.', 'No aplica', 'Sin mención a hospital'),
    ('Centro Hosp. Serena del Mar - Fundación Santa Fe', 'Premios ambientales',
     'Ganó la Fundación Serena del Mar. Asistió una clínica.', 'No aplica', 'Fundación Serena del Mar'),
    ('Centro Hosp. Serena del Mar - Fundación Santa Fe', 'Vivienda',
     'Portal de Serena del Mar integra vivienda, salud y comercio.', 'No aplica', 'Sin mención a hospital'),
    ('Centro Hosp. Serena del Mar - Fundación Santa Fe', 'Bebé con hidrocefalia',
     'Fue aceptado en Serena del Mar para recibir la atención médica.', 'Neutro', 'Un hecho'),
    ('Centro Hosp. Serena del Mar - Fundación Santa Fe', 'Navidad',
     'Fue reconocido el Hospital Serena del Mar.', 'Neutro', 'Un hecho'),
    # La regla es de esa empresa: las filas de la Fundación no se tocan.
    ('Cliente - Fundación Santa Fe de Bogotá', 'Club', 'Avanza Serena del Mar.', 'Neutro', 'Un hecho'),
])
def test_regla_por_empresa(empresa, titulo, texto, tono, subtema):
    reglas = pc.cargar_perfil('fundacion_santa_fe')['reglas_menciones']
    r = {'Título': titulo, 'Resumen - Aclaracion': texto, 'Menciones - Empresa': empresa,
         'Tono_IA': 'Neutro', 'Subtema_IA': 'Un hecho'}
    pm.aplicar_reglas_menciones([r], {}, reglas)
    assert (r['Tono_IA'], r['Subtema_IA']) == (tono, subtema)


def test_duplicadas_y_clientes_sin_regla_no_cambian():
    r = {'Título': 'X', 'Resumen - Aclaracion': 'Serena del Mar', 'is_duplicate': True, 'Tono_IA': 'Duplicada',
         'Subtema_IA': '-', 'Menciones - Empresa': 'Centro Hosp. Serena del Mar'}
    assert pm.aplicar_reglas_menciones([r], {}, pc.cargar_perfil('fundacion_santa_fe')['reglas_menciones']) == 0
    assert pc.precision_de()['reglas_menciones'] == []
    assert pc.validar_perfil({'brand': 'A', 'reglas_menciones': [{'empresa': 'B'}]})


def test_corrida_completa(monkeypatch):
    """La señal llega al auditor, el auditor decide y la regla por empresa cierra."""
    vistos = {}

    def etiquetar(cfg, grupos, *a, **k):
        return ({g['grupo']: {'tono': 'Neutro', 'sub_tema': 'Hecho de la nota %d' % g['grupo'], 'rol': 'referencial'}
                 for g in grupos}, {}, {'corrida': 1, 'etiquetas': {}})

    def auditar(brand, aliases, voceros, crit, alarmas=None, **k):
        vistos.update(alarmas or {})
        ap = {i: ('Positivo' if 'reconocer' in m else 'Negativo') for i, m in vistos.items()}
        return {'candidatos': len(ap), 'cambios': [], 'aplicados': ap, 'auditados': list(ap), 'costo_usd': 0}

    import evaluador_agrupacion as ev
    monkeypatch.setattr(az, '_etiquetar_con_haiku', etiquetar)
    monkeypatch.setattr(mh, 'auditar_tono', auditar)
    monkeypatch.setattr(ev, 'evaluar', lambda *a, **k: [])
    monkeypatch.setattr(az, 'consolidar_hechos', lambda *a, **k: {}, raising=False)
    sdm, fsf = 'Centro Hosp. Serena del Mar - Fundación Santa Fe', 'Cliente - Fundación Santa Fe de Bogotá'
    casos = [
        (sdm, 'Estrellas en Navidad en Cartagena', 'Fueron reconocidos por su aporte Coosalud y el Hospital Serena del Mar.'),
        (fsf, 'Abogado revela examen de Alicia', 'El resultado llegó a la Fundación Santa Fe. La familia sostiene que ese '
              'reporte no apareció en la copia de la historia clínica.'),
        (sdm, 'Concejo aprueba nueva división territorial', 'La localidad incluye Manzanillo, Serena del Mar y Tierra Baja.'),
        (fsf, 'Exigen justicia por el senador', 'El senador murió en la Fundación Santa Fe en agosto.'),
    ]
    rows = [{'ID Noticia': str(i), 'Título': t, 'Resumen - Aclaracion': x, 'CuerpoEs': x, 'Menciones - Empresa': e}
            for i, (e, t, x) in enumerate(casos)]
    p = pc.cargar_perfil('fundacion_santa_fe')
    az.enrich_rows_with_ai(rows, {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion', 'cuerpoes': 'CuerpoEs',
                                  'menciones': 'Menciones - Empresa', 'idnoticia': 'ID Noticia'},
                           p['brand'], p['aliases'], '',
                           extra=dict(pc.precision_de(p), motor='haiku', memoria=False, incluir_tema=False,
                                      voceros=p['voceros'], agrupacion_estricta=True))
    assert [r['Tono_IA'] for r in rows] == ['Positivo', 'Negativo', 'No aplica', 'Neutro']
    assert len(vistos) == 2


def test_unir_lotes_no_toca_las_no_aplica(monkeypatch):
    pedidos = []
    monkeypatch.setattr(pm, 'consolidar_hechos', lambda c, grupos, *a, **k: pedidos.extend(
        g['titulo'] for g in grupos) or {})
    rows = [{'Título': t, 'Resumen - Aclaracion': t, 'Tono_IA': tono, 'Subtema_IA': sub} for t, tono, sub in (
        ('Nuevas localidades de la ciudad', 'No aplica', 'Sin mención a hospital'),
        ('Hospital amplía urgencias', 'Positivo', 'Ampliación de urgencias'),
        ('Más camas en urgencias', 'Positivo', 'Más camas en urgencias'))]
    pm.unir_hechos_entre_lotes(rows, [[0, 1], [2]], {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion'},
                               {'brand': 'Hospital', 'motor': 'haiku'})
    assert pedidos == ['Hospital amplía urgencias', 'Más camas en urgencias']
