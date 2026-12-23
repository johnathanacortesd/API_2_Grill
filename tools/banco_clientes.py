#!/usr/bin/env python3
"""Banco de agrupación por hecho y tono con clientes de OTROS sectores: un
gremio, una clínica, una universidad y una empresa sin perfil. Comprueba que lo
aprendido de Defensoría y Secretaría vale para cualquier cliente.

El modelo es simulado (ver banco_skills.py). Además de `perfecto` y
`redacciones`, el modo `excede` simula un consolidador que se equivoca y junta
hechos distintos del mismo tipo (dos ciudades, dos personas): mide si el
código lo impide.

Uso: python3 tools/banco_clientes.py [--detalle]      (no llama a ninguna API)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from banco_skills import N, P, X, medir  # noqa: E402

from perfil_cliente import _defaults, cargar_perfil  # noqa: E402

FEN, FSF, UNI, EMP = 'fenavi', 'fundacion_santa_fe', 'universidad_simon_bolivar', 'sin_perfil'
SIN_PERFIL = dict(_defaults(), brand='Lácteos Andina', aliases=['Andina'], voceros=['Laura Peña'],
                  agrupacion_estricta=True)

# cliente, tono, hecho, otra redacción del subtema, titular, texto, con qué lo confunde `excede`
CASOS = [
    (FEN, P, 'Brote de influenza aviar en Sincelejo', 'Contención de gripe aviar en Sincelejo',
     'Avicultores activan cerco sanitario en Sucre',
     'Fenavi activó un cerco sanitario en granjas de Sincelejo tras detectarse influenza aviar y acompañó a los productores afectados.', 'influenza'),
    (FEN, N, 'Brote de influenza aviar en Sincelejo', 'Casos de influenza aviar en Sincelejo',
     'ICA confirma aves enfermas en la sabana',
     'El ICA confirmó influenza aviar en tres granjas de Sincelejo. La reunión contó con delegados de Fenavi, alcaldes y veterinarios.', 'influenza'),
    (FEN, N, 'Brote de influenza aviar en Popayán', 'Foco de influenza aviar en Popayán',
     'Cierran mercado de animales vivos en Popayán',
     'La Alcaldía de Popayán cerró el mercado de animales vivos por un foco de influenza aviar, según datos citados por Fenavi.', 'influenza'),
    (FEN, X, 'Alza del precio del huevo', 'Reclamos por precio del huevo',
     'Consumidores no entienden cuánto pagan por la cubeta',
     'Ligas de consumidores criticaron a Fenavi por el alza del precio del huevo y le reprocharon no dar explicaciones.', 'huevo'),
    (FEN, P, 'Alza del precio del huevo', 'Explicación de Fenavi por costo del huevo',
     'Gonzalo Moreno explica qué encarece la canasta',
     'El presidente de Fenavi, Gonzalo Moreno, presentó un plan para frenar el alza del precio del huevo y proteger a los hogares.', 'huevo'),
    (FSF, P, 'Trasplante de corazón a niño de Quibdó', 'Cirugía cardíaca de menor chocoano',
     'Emiliano vuelve a casa con un corazón nuevo',
     'Médicos de la Fundación Santa Fe realizaron con éxito el trasplante de corazón a Emiliano Mosquera, un niño de Quibdó.', 'trasplante'),
    (FSF, N, 'Trasplante de corazón a niño de Quibdó', 'Donación de órganos para Emiliano Mosquera',
     'Familia agradece al donante anónimo',
     'La familia de Emiliano Mosquera agradeció al donante del corazón. El niño de Quibdó fue atendido en la Fundación Santa Fe.', 'trasplante'),
    (FSF, X, 'Demanda por cirugía de Marta Rincón', 'Proceso judicial por operación de Marta Rincón',
     'Juez admite demanda contra clínica bogotana',
     'Un juez admitió la demanda contra la Fundación Santa Fe por presunta negligencia en la cirugía de Marta Rincón.', 'demanda'),
    (FSF, X, 'Demanda por cirugía de Marta Rincón', 'Denuncia de familia de Marta Rincón',
     'Piden respuestas por la muerte de una paciente',
     'La familia de Marta Rincón denunció a la Fundación Santa Fe por la cirugía en la que murió y reclamó respuestas.', 'demanda'),
    (FSF, N, 'Congreso de cardiología en Cartagena', 'Encuentro de cardiólogos en Cartagena',
     'Cartagena recibe a mil especialistas',
     'El congreso de cardiología reúne en Cartagena a mil especialistas; entre los asistentes hay médicos de la Fundación Santa Fe.', 'congreso'),
    (UNI, P, 'Laboratorio de inteligencia artificial en Barranquilla', 'Nuevo centro de IA en Barranquilla',
     'Estudiantes estrenan supercomputador',
     'La Universidad Simón Bolívar inauguró en Barranquilla un laboratorio de inteligencia artificial con supercomputador para estudiantes.', 'ia'),
    (UNI, P, 'Laboratorio de inteligencia artificial en Barranquilla', 'Inversión en laboratorio de IA',
     'Así funciona el espacio donde se entrenan algoritmos en el Caribe',
     'El rector José Consuegra destacó la inversión de la Universidad Simón Bolívar en el laboratorio de inteligencia artificial de Barranquilla.', 'ia'),
    (UNI, N, 'Nombramiento de secretario de Salud de Soledad', 'Nuevo secretario de Salud en Soledad',
     'Alcaldesa presenta a su nuevo funcionario',
     'Andrés Barrios, egresado de la Universidad Simón Bolívar, fue nombrado secretario de Salud de Soledad.', 'nombramiento'),
    (UNI, N, 'Nombramiento de gerente del hospital de Malambo', 'Nueva gerente en hospital de Malambo',
     'Hospital estrena dirección tras meses de interinidad',
     'Lucía Ortega, egresada de la Universidad Simón Bolívar, fue nombrada gerente del hospital de Malambo.', 'nombramiento'),
    (EMP, X, 'Retiro de lote de leche en polvo', 'Alerta sanitaria por leche en polvo',
     'Invima ordena sacar producto de los supermercados',
     'El Invima ordenó a Lácteos Andina retirar un lote de leche en polvo por contaminación con salmonela y le abrió una investigación.', 'leche'),
    (EMP, P, 'Retiro de lote de leche en polvo', 'Devolución de dinero por leche en polvo',
     'Empresa devolverá el dinero a compradores',
     'Lácteos Andina retiró de forma voluntaria el lote de leche en polvo con salmonela y anunció que devolverá el dinero a los hogares.', 'leche'),
    (EMP, N, 'Retiro de lote de leche en polvo', 'Recomendaciones ante leche contaminada',
     'Qué hacer si compró el producto con salmonela',
     'Expertos explican los síntomas de la salmonela y qué hacer con la leche en polvo del lote retirado de Lácteos Andina.', 'leche'),
    (EMP, P, 'Planta de quesos en Pasto', 'Apertura de fábrica de quesos en Pasto',
     'Trescientos empleos llegan a Nariño',
     'Lácteos Andina abrió una planta de quesos en Pasto que genera trescientos empleos para campesinos de Nariño.', 'planta'),
    (EMP, P, 'Planta de quesos en Duitama', 'Apertura de fábrica de quesos en Duitama',
     'Boyacá estrena industria láctea',
     'Lácteos Andina abrió una planta de quesos en Duitama que compra leche a doscientos campesinos de Boyacá.', 'planta'),
]


def clientes():
    return [(c, [x for x in CASOS if x[0] == c], SIN_PERFIL if c == EMP else dict(
        cargar_perfil(c), agrupacion_estricta=True)) for c in (FEN, FSF, UNI, EMP)]


def main():
    for modo in ('perfecto', 'redacciones', 'excede'):
        r = medir(modo, clientes=clientes())
        print('%-12s tono %d/%d · subtema %d/%d · hechos con un solo subtema %d/%d · fusiones indebidas %d'
              % (modo, r['tono_ok'], r['notas'], r['subtema_ok'], r['notas'],
                 r['hechos_unidos'], r['hechos'], r['fusiones']))
        if '--detalle' in sys.argv:
            for t, te, tr, se, sr in r['fallos']:
                print('   - %s\n       tono %s -> %s | subtema «%s» -> «%s»' % (t, te, tr, se, sr))


if __name__ == '__main__':
    main()
