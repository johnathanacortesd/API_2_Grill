"""v4.97: el reconocimiento a la marca es Positivo por código; hechos completos."""
import json
import os
import re
import sys
import types

import pytest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
_s = types.ModuleType('openai'); _s.OpenAI = object; sys.modules.setdefault('openai', _s)

import precision_marca as pm  # noqa: E402

CLI = ['Clínica Andina', 'Andina']


@pytest.mark.parametrize('texto,espera', [
    ('Hubo un reconocimiento a las entidades aliadas. Entre ellas estuvieron Coosalud y Hospital Andina.', True),
    ('La jornada incluyó reconocimientos a entidades que apoyan, entre ellas Coosalud y Hospital Andina.', True),
    ('Casa del Niño, Coosalud y Hospital Andina recibieron reconocimientos por su compromiso.', True),
    ('Directores de Coosalud y Hospital Andina, junto a la rectora, acompañaron el acto y recibieron un '
     'reconocimiento especial.', True),
    ('Fueron reconocidos la Casa del Niño, Coosalud y Hospital Andina, por su apoyo.', True),
    ('La Clínica Andina ganó el premio nacional de salud.', True),
    # La marca entrega, es el lugar, asiste, o el premio es de otro.
    ('El hotel fue reconocido por la Clínica Andina.', False),
    ('María recibió un premio en la Clínica Andina.', False),
    ('El alcalde recibió un reconocimiento en el Hospital Andina.', False),
    ('Fue premiado el alcalde. Asistieron delegados de la Clínica Andina.', False),
    ('Hubo un reconocimiento a los docentes. La Clínica Andina asistió.', False),
    ('Fue reconocido el colegio y asistieron delegados de Coosalud y Andina.', False),
    ('La Clínica Andina no recibió el premio.', False),
    ('El senador murió en la Clínica Andina.', False),
])
def test_reconocimiento_explicito(texto, espera):
    assert bool(pm.reconocimiento_explicito([texto], CLI)) is espera


@pytest.mark.parametrize('texto,espera', [
    ('Tras 93 solicitudes sin recibir respuesta, el bebé logró ser recibido en la Clínica Andina.', True),
    ('El barrio suma el Hospital Andina, que este año inauguró su primera aula.', True),
    ('El gerente del Hospital Andina, reveló que cerrará el año con 67 mil urgencias.', True),
    ('El herido fue recibido en la Clínica Andina.', False),
    ('El director de la Clínica Andina anunció la muerte del senador.', False),
    ('La alcaldesa inauguró un parque frente a la Clínica Andina.', False),
])
def test_accion_explicita(texto, espera):
    assert bool(pm.accion_explicita([texto], CLI)) is espera


def test_solo_sube_neutros():
    x = 'Fueron reconocidos Coosalud y la Clínica Andina.'
    rows = [{'Título': 'Acto', 'Resumen - Aclaracion': x, 'Tono_IA': t} for t in ('Neutro', 'Negativo', 'No aplica')]
    rows.append(dict(rows[0], is_duplicate=True, Tono_IA='Duplicada'))
    assert pm.garantizar_reconocimiento(rows, {'titulo': 'Título'}, CLI) == [0]
    assert [r['Tono_IA'] for r in rows] == ['Positivo', 'Negativo', 'No aplica', 'Duplicada']


def _g(i, titulo, texto):
    return {'grupo': i, 'n': 1, 'idxs': [i], 'titulo': titulo, 'titulos_alt': [], 'texto': texto, 'contexto_marca': texto}


GR = [_g(1, 'Fiscalía revela plan contra Ana Ruiz',
         'La Fiscalía reveló un plan para atacar a la senadora Ana Ruiz en la Clínica Andina.'),
      _g(2, 'Esposo de Ana Ruiz niega el plan',
         'El esposo de la senadora Ana Ruiz negó que existiera un plan para atacarla en la Clínica Andina.'),
      _g(3, 'Noticias del 13 de diciembre',
         'Bucaramanga ganó la final. Sube el dólar. Niegan plan para atacar a la senadora Ana Ruiz en la Clínica Andina.'),
      _g(4, 'Feria del libro abre puertas', 'La feria del libro abre con un puesto de la Clínica Andina en el recinto.')]
SUBS = {1: 'Denuncia de plan de 500 millones', 2: 'Desmentido del esposo de Ana Ruiz', 3: 'Titulares con final de fútbol',
        4: 'Apertura de la feria del libro'}


def test_segunda_vuelta_une_lo_que_la_primera_dejo_partido():
    vueltas = []

    def consulta(_s, u):
        vueltas.append(re.findall(r'^id=(\d+)', u, re.M))
        return json.dumps({'hechos': [] if len(vueltas) == 1 else [
            {'ids': [1, 2], 'sub_tema': 'Presunto plan contra Ana Ruiz'}]})
    et = {i: {'sub_tema': s, 'tono': 'Neutro'} for i, s in SUBS.items()}
    pm.consolidar_hechos({'brand': 'Clínica Andina', 'aliases': ['Andina']}, GR, et, consulta)
    # El resumen de titulares va con el hecho donde sale la marca; la feria, no.
    assert len(vueltas) == 2 and [et[i]['sub_tema'] for i in (1, 2, 3, 4)] == \
        ['Presunto plan contra Ana Ruiz'] * 3 + [SUBS[4]]


def test_un_par_separado_no_bloquea_un_hecho_grande_pero_si_a_dos_notas():
    cfg = {'brand': 'Clínica Andina', 'aliases': ['Andina']}

    def une(ids):
        return lambda *_a: json.dumps({'hechos': [{'ids': ids, 'sub_tema': 'Presunto plan contra Ana Ruiz'}]})
    et = {i: {'sub_tema': SUBS[i]} for i in (1, 2)}
    assert pm.consolidar_hechos(cfg, GR[:2], et, une([1, 2]), separados=[frozenset((1, 2))]) == {}
    et = {i: {'sub_tema': SUBS[i]} for i in (1, 2, 3)}
    pm.consolidar_hechos(cfg, GR[:3], et, une([1, 3, 2]), separados=[frozenset((2, 3))])
    assert et[2]['sub_tema'] == et[1]['sub_tema'] == 'Presunto plan contra Ana Ruiz'


def test_el_pedido_muestra_donde_sale_la_marca():
    g = _g(1, 'Titulares', 'Otra noticia sin relación. ' * 30 + 'Ana Ruiz fue atendida en la Clínica Andina.')
    assert 'Ana Ruiz fue atendida' in pm._pedido_hechos({'brand': 'Clínica Andina'}, [g], {1: {'sub_tema': 'x'}})
