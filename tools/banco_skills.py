#!/usr/bin/env python3
"""Banco con los casos reales de las skills de revisión (Defensoría y Secretaría).

Cada caso trae la verdad de base (tono hacia la marca y hecho). El modelo es
SIMULADO y responde perfecto, así que lo que se mide es el CÓDIGO: cuántas
respuestas correctas pisan las reglas y las unificaciones posteriores.

* `perfecto`: el modelo da el tono y el subtema correctos de cada nota.
* `redacciones`: tono correcto, pero cada nota del mismo hecho trae otra
  redacción del subtema (como pasa con varios agentes en paralelo). El
  consolidador de hechos, también simulado, reconoce los hechos.

Uso: python3 tools/banco_skills.py [--detalle]      (no llama a ninguna API)
"""
import argparse
import json
import os
import re
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import analyzer_tono_tema as az  # noqa: E402
import motor_haiku as mh  # noqa: E402
from perfil_cliente import cargar_perfil  # noqa: E402

DEF, SEC = 'defensoria_del_pueblo', 'secretaria_general_de_la_alcaldia_de_bogota'
P, N, X, NA = 'Positivo', 'Neutro', 'Negativo', 'No aplica'

# (cliente, tono, subtema correcto, otra redacción del modelo, título, resumen)
CASOS = [
    (DEF, P, 'Rechazo al asesinato de Anyi Jácome', 'Condena por crimen de Anyi Jácome',
     'Asesinan a la lideresa Anyi Jácome en el Catatumbo',
     'La lideresa Anyi Jácome fue asesinada en el Catatumbo. "Rechazamos el asesinato de Anyi y expresamos las más sentidas condolencias a su familia", dijo la Defensoría del Pueblo.'),
    (DEF, P, 'Rechazo al asesinato de Anyi Jácome', 'Homicidio de lideresa Anyi Jácome',
     'Conmoción en Norte de Santander por el crimen de Anyi Jácome',
     'Organizaciones sociales lamentaron el crimen de Anyi Jácome. La Defensoría del Pueblo rechazó el asesinato y acompaña a la familia de la lideresa.'),
    (DEF, N, 'Rechazo al asesinato de Anyi Jácome', 'Investigación por asesinato de Anyi Jácome',
     'Fiscalía designa equipo para investigar el homicidio de Anyi Jácome',
     'La Fiscalía designó un equipo especial para esclarecer el asesinato de Anyi Jácome. A la reunión asistieron delegados de la Policía, la Personería y la Defensoría del Pueblo.'),
    (DEF, P, 'Pronunciamiento por captura de Carlos Caicedo', 'Captura de Carlos Caicedo en España',
     'Capturan en España a Carlos Caicedo',
     'La Defensoría del Pueblo calificó como un avance de la justicia la captura del exgobernador del Magdalena, Carlos Caicedo Omar, en España.'),
    (DEF, P, 'Alerta temprana', 'Alerta temprana',
     'El riesgo de los niños en la frontera',
     'En septiembre de 2022, mediante la Alerta Temprana 027-2022, la Defensoría del Pueblo identificó el peligro de que estructuras criminales utilizaran a niños de la región.'),
    (DEF, P, 'Advertencias por crisis humanitaria en Arenal', 'Llamado por situación humanitaria en Arenal',
     'Se agrava la situación en Arenal, sur de Bolívar',
     'La Defensoría del Pueblo hizo un llamado urgente al Gobierno Nacional para atender el deterioro de la crisis humanitaria en Arenal, sur de Bolívar.'),
    (DEF, P, 'Advertencias por drones en Bolívar', 'Ataque del Eln con drones en Bolívar',
     'Lanzan explosivos con drones en el sur de Bolívar',
     'Otra vez, como ya lo había advertido la Defensoría del Pueblo, presuntos integrantes del Eln habrían lanzado explosivos con drones en Bolívar.'),
    (DEF, P, 'Balance de feminicidios de la Defensoría', 'Balance de feminicidios de la Defensoría',
     'Reportan 135 feminicidios en Colombia',
     'En Colombia, la Defensoría del Pueblo reportó 135 feminicidios entre enero y octubre, según el balance de la entidad.'),
    (DEF, P, 'Visita de Supersociedades a La Silla Vacía', 'Inspección administrativa a La Silla Vacía',
     'Polémica por inspección de Supersociedades a La Silla Vacía',
     'La Defensoría del Pueblo advirtió que las facultades de inspección de Supersociedades en la visita a La Silla Vacía no pueden convertirse en mecanismos de presión sobre los medios.'),
    (DEF, N, 'Visita de Supersociedades a La Silla Vacía', 'Respuesta de Supersociedades por La Silla Vacía',
     'Supersociedades explica por qué fue a La Silla Vacía',
     'La Superintendencia de Sociedades respondió formalmente a la Defensoría del Pueblo sobre la visita administrativa a La Silla Vacía y dijo que era rutinaria.'),
    (DEF, N, 'Cifras de violencia intrafamiliar y feminicidios', 'Cifras de violencia intrafamiliar en Colombia',
     'World Vision alerta por violencia contra las mujeres',
     'Entre enero y septiembre de 2026, 75.708 mujeres fueron víctimas de violencia intrafamiliar y hubo feminicidios, de acuerdo con cifras de la Defensoría del Pueblo citadas por World Vision.'),
    (DEF, N, 'Perfil del nuevo embajador en Portugal', 'Designación de embajador en Portugal',
     'Quién es Óscar Gómez, nuevo embajador en Portugal',
     'El nuevo embajador en Portugal es abogado y ha prestado servicios a la Alcaldía de Bogotá y a la Defensoría del Pueblo, según su perfil.'),
    (DEF, N, 'Anuncio de Casa de Justicia Familiar en Tunja', 'Casa de Justicia Familiar en Tunja',
     'Tunja tendrá Casa de Justicia Familiar',
     'El anuncio de la Casa de Justicia Familiar lo hizo el ministro. Participaron también la alcaldesa de Tunja, representantes del Inpec, la Defensoría del Pueblo y autoridades locales.'),
    (DEF, N, 'Desplazamiento en Pilizá tras asesinato', 'Desplazamiento de familias en Pilizá',
     'Familias huyen de Pilizá tras asesinato de comunero',
     'Tras el asesinato y el desplazamiento en Pilizá, la organización instó al Gobierno Nacional, a la Defensoría del Pueblo y al Ministerio Público a intervenir de manera inmediata.'),
    (DEF, N, 'Corte ordena a UNP incluir alertas tempranas', 'Orden de la Corte a la UNP',
     'Corte protege a periodistas y da órdenes a la UNP',
     'La Corte ordenó a la UNP que las alertas tempranas emitidas por la Defensoría del Pueblo sean incorporadas obligatoriamente en los estudios de seguridad de los periodistas.'),
    (DEF, N, 'Joven detenido por suplantación de identidad', 'Joven preso por suplantación de identidad',
     'Llevan preso a un joven por el delito de otro',
     'La familia del joven detenido por suplantación de identidad espera que un abogado de oficio de la Defensoría del Pueblo asuma el caso.'),
    (DEF, X, 'Críticas a la Defensoría por omisión en Tumaco', 'Reclamo por inacción de Defensoría en Tumaco',
     'Víctimas de Tumaco se sienten solas',
     'Líderes de Tumaco criticaron a la Defensoría del Pueblo por su omisión y la acusaron de guardar silencio frente a las amenazas en Tumaco.'),
    (DEF, NA, 'Cont relacionado', 'Ataque armado en Condoto',
     'Ataque armado deja dos muertos en Condoto',
     'Dos personas murieron en un ataque armado en Condoto, Chocó. La Policía investiga los móviles.\nLea también: Defensoría del Pueblo registra 162 casos de reclutamiento de menores en Colombia\nLas autoridades ofrecieron recompensa por los responsables.'),
    (DEF, N, 'Foto', 'Protesta campesina en Arauca',
     'Campesinos protestan en Arauca',
     'Cientos de campesinos bloquearon la vía principal de Arauca para exigir inversión en vías terciarias.\nFoto: Defensoría del Pueblo.'),
    # --- Secretaría General / Alcaldía de Bogotá ---
    (SEC, P, 'Entrega de primera etapa del Bronx Distrito Creativo', 'Finalización de obras del Bronx Distrito Creativo',
     'El antiguo Bronx estrena cara',
     '"Hoy es un hito para Bogotá la finalización de las obras de la primera etapa del Bronx Distrito Creativo", expresó el alcalde Mayor, Carlos Fernando Galán.'),
    (SEC, P, 'Entrega de primera etapa del Bronx Distrito Creativo', 'Renovación del sector del Bronx',
     'Así quedó La Milla tras años de abandono',
     'La Alcaldía de Bogotá entregó la primera etapa del Bronx Distrito Creativo, que recupera La Facultad, La Milla y La Flauta para la cultura.'),
    (SEC, X, 'Peñalosa critica a la Alcaldía por el Bronx', 'Críticas de Peñalosa por el Bronx',
     'Peñalosa reclama por el Bronx',
     'Enrique Peñalosa reclamó el crédito histórico por la intervención del Bronx y cuestionó a la Alcaldía de Bogotá por el manejo del entorno urbano.'),
    (SEC, P, 'Megaoperativo contra celulares robados en la calle 13', 'Operativo por celulares robados en calle 13',
     'Golpe al mercado ilegal en la calle 13',
     'La orden del alcalde de Bogotá, Carlos Fernando Galán, fue clara: inspección, vigilancia y control todos los días contra los celulares robados en la calle 13.'),
    (SEC, N, 'Riesgo de apagón por El Niño', 'Riesgo de apagón por fenómeno de El Niño',
     'Expertos advierten riesgo de apagón por El Niño',
     'El alcalde de Bogotá, Carlos Fernando Galán, dijo que el consumo de energía está creciendo más que la energía disponible ante el riesgo de apagón por El Niño.'),
    (SEC, N, 'Pico y placa en Bogotá', 'Pico y placa para particulares',
     'Pico y placa en Bogotá: así rige este lunes',
     'La medida de pico y placa en Bogotá, según confirmó la Alcaldía de Bogotá, se aplica de lunes a viernes entre las 6:00 a.m. y las 9:00 p.m.'),
    (SEC, N, 'Convocatoria del SENA para 60.000 cupos', 'Cupos del SENA para formación',
     'Abren 60.000 cupos gratuitos en el SENA',
     'Según detalló la Alcaldía de Bogotá, quien informó de la convocatoria, estos 60.000 cupos del SENA son para formación técnica virtual.'),
    (SEC, N, 'Aniversario del Hilton Bogotá', 'Aniversario del hotel Hilton Bogotá',
     'Hilton Bogotá celebra quince años',
     'El Hilton Bogotá celebra su aniversario. En 2025 fue reconocido por la Alcaldía de Bogotá, a través del Instituto Distrital de Turismo, por su operación.'),
    (SEC, N, 'Aspirantes Alcaldía', 'Aspirantes Alcaldía',
     'Se mueven los nombres para las elecciones de 2027',
     'En el partido se analizan nombres para diferentes cargos, como la Alcaldía de Bogotá, de cara a las elecciones regionales de 2027.'),
    (SEC, N, 'Entorno Gustavo Petro', 'Entorno Gustavo Petro',
     'El futuro del expresidente',
     'El expresidente Gustavo Petro no ha confirmado ni desmentido una posible aspiración en 2027 a la Alcaldía de Bogotá.'),
    (SEC, X, 'Quejas de vecinos de Villemar por inseguridad', 'Inseguridad en el barrio Villemar',
     'Vecinos de Villemar no aguantan más',
     'Los vecinos de Villemar denunciaron la inseguridad del barrio y reclamaron a la Alcaldía de Bogotá por la falta de respuesta a sus quejas.'),
    (SEC, N, 'Foto', 'Pronóstico del clima en Barranquilla',
     'Clima en Barranquilla: pronóstico para este domingo',
     'Barranquilla tendrá cielo parcialmente nublado y máxima de 32 grados este domingo, de acuerdo con el pronóstico del Ideam para la región Caribe.\nCuál será la temperatura máxima en la ciudad (Alcaldía de Bogotá)'),
    (SEC, P, 'Apertura de tramos de TransMilenio en avenida 68', 'Nuevos tramos de TransMilenio en la 68',
     'Abren nuevos tramos de TransMilenio en la avenida 68',
     'La Alcaldía de Bogotá abrió los nuevos tramos de TransMilenio por la avenida 68, que benefician a miles de usuarios. El alcalde Galán reconoció que faltan obras por terminar.'),
    (SEC, P, 'Ataque y muerte del profesor Juan Cubillos', 'Orden de captura por ataque a Juan Cubillos',
     'Galán pide capturar a los atacantes de Juan Cubillos',
     'El alcalde Carlos Fernando Galán ordenó desplegar un equipo especial para capturar a los responsables del ataque contra el profesor Juan Cubillos en Bogotá.'),
    (SEC, N, 'Ataque y muerte del profesor Juan Cubillos', 'Fallecimiento del docente Juan Cubillos',
     'Murió el docente apuñalado en Suba',
     'Murió Juan Cubillos, el docente apuñalado en Suba. La información fue confirmada por el hospital y la Alcaldía de Bogotá.'),
    (SEC, N, 'Ataque y muerte del profesor Juan Cubillos', 'Velatón por el profesor Juan Cubillos',
     'Estudiantes despiden a su maestro con una velatón',
     'Con velas y flores, los estudiantes despidieron al profesor Juan Cubillos frente al colegio. La jornada fue acompañada en redes por mensajes de la Alcaldía de Bogotá y de sindicatos.'),
]


def _filas(cliente, casos=None):
    casos = casos or [c for c in CASOS if c[0] == cliente]
    rows = [{'ID Noticia': str(i + 1), 'Título': c[4], 'Resumen - Aclaracion': c[5], 'CuerpoEs': c[5],
             'Medio': 'Medio %d' % i, 'Tipo de Medio': 'Internet'} for i, c in enumerate(casos)]
    return casos, rows


def correr(cliente, modo='perfecto', extra=None, casos=None, perfil=None):
    """[(caso, fila)] tras pasar por el motor completo con el modelo simulado."""
    casos, rows = _filas(cliente, casos)
    por_tit = {c[4]: c for c in casos}
    p = perfil or cargar_perfil(cliente)
    km = {'titulo': 'Título', 'resumen': 'Resumen - Aclaracion', 'medio': 'Medio',
          'idnoticia': 'ID Noticia', 'tipodemedio': 'Tipo de Medio'}

    def etiquetar(cfg, grupos, *_a, **_k):
        et = {}
        for g in grupos:
            c = por_tit[g['titulo']]
            t = c[1] if c[1] != NA else N
            et[g['grupo']] = {'sub_tema': c[3] if (modo != 'perfecto' or c[2] in ('Foto', 'Cont relacionado'))
                              else c[2], 'tono': t}
        return et, {}, {'etiquetas': {str(k): v for k, v in et.items()}, 'corrida': 1}

    def auditar(*_a, alarmas=None, **_k):
        """Auditor simulado: relee lo señalado y confirma el tono correcto."""
        return {'candidatos': len(alarmas or {}), 'cambios': [], 'aplicados': {}, 'costo_usd': 0.0,
                'auditados': list(alarmas or {}), 'error': None}

    def consulta(sistema, usuario, *_a, **_k):
        """Consolidador de hechos simulado: agrupa por la verdad de base."""
        hechos = defaultdict(list)
        for m in re.finditer(r'id=(\d+) \|.*?TITULAR: (.*?) \| CONTEXTO', usuario):
            c = por_tit.get(m.group(2))
            if c:
                # `excede`: el modelo se equivoca y junta hechos distintos (c[6]).
                k = c[6] if modo == 'excede' and len(c) > 6 else c[2]
                hechos[k].append(int(m.group(1)))
        return json.dumps({'hechos': [{'ids': v, 'sub_tema': k} for k, v in hechos.items()
                                      if k not in ('Foto', 'Cont relacionado')]})

    prev = (az._etiquetar_con_haiku, mh.consulta_simple, mh.auditar_tono)
    az._etiquetar_con_haiku, mh.consulta_simple, mh.auditar_tono = etiquetar, consulta, auditar
    try:
        ex = dict(p, motor='haiku', memoria=False, incluir_tema=False,
                  criterio_texto=p.get('criterio_custom'))
        ex.update(extra or {})
        out = az.enrich_rows_with_ai(rows, km, p['brand'], p['aliases'], '', extra=ex)
    finally:
        az._etiquetar_con_haiku, mh.consulta_simple, mh.auditar_tono = prev
    return list(zip(casos, out))


def medir(modo='perfecto', extra=None, clientes=None):
    """Resumen: tonos correctos y hechos (>=2 notas) con un solo subtema."""
    r = {'notas': 0, 'tono_ok': 0, 'subtema_ok': 0, 'hechos': 0, 'hechos_unidos': 0,
         'fusiones': 0, 'fallos': []}
    for cliente, casos, perfil in clientes or ((DEF, None, None), (SEC, None, None)):
        pares = correr(cliente, modo, extra, casos, perfil)
        por_hecho, por_sub = defaultdict(set), defaultdict(set)
        for c, f in pares:
            s, t = f['Subtema_IA'], f['Tono_IA']
            r['notas'] += 1
            ok_s = az.nz(s) in (az.nz(c[2]), az.nz(c[3])) if modo != 'perfecto' else az.nz(s) == az.nz(c[2])
            r['tono_ok'] += t == c[1]
            r['subtema_ok'] += ok_s
            if t != c[1] or not ok_s:
                r['fallos'].append((c[4], c[1], t, c[2], s))
            por_hecho[c[2]].add(az.nz(s))
            por_sub[az.nz(s)].add(c[2])
        for h, ss in por_hecho.items():
            if sum(1 for c, _f in pares if c[2] == h) > 1:
                r['hechos'] += 1
                r['hechos_unidos'] += len(ss) == 1
        r['fusiones'] += sum(1 for v in por_sub.values() if len(v) > 1)
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--detalle', action='store_true')
    a = ap.parse_args()
    for modo in ('perfecto', 'redacciones'):
        r = medir(modo)
        print('%-12s tono %d/%d · subtema %d/%d · hechos con un solo subtema %d/%d · fusiones indebidas %d'
              % (modo, r['tono_ok'], r['notas'], r['subtema_ok'], r['notas'],
                 r['hechos_unidos'], r['hechos'], r['fusiones']))
        if a.detalle:
            for t, te, tr, se, sr in r['fallos']:
                print('   - %s\n       tono %s -> %s | subtema «%s» -> «%s»' % (t, te, tr, se, sr))


if __name__ == '__main__':
    main()
