# -*- coding: utf-8 -*-
"""Motor de Tono, Tema y Sub-tema (reemplaza el analisis de ai_analyzer.enrich_rows_with_ai).

CONTRATO (identico al motor anterior, para no tocar pipeline.py ni el formato de salida):
    entra -> rows (lista de dicts), km, brand, aliases, api_key, model, progress_callback,
             tone_model, theme_model, extra
    sale  -> los mismos rows con: 'Contexto analizado', 'Tono_IA', 'Tema_IA', 'Subtema_IA'
             (las filas duplicadas conservan 'Duplicada', '-', '-').

POR QUE ESTE MOTOR DA MEJOR RESULTADO QUE UN PROMPT SUELTO
  1. La etiqueta se decide por GRUPO de notas equivalentes, nunca fila por fila: dos notas
     iguales no pueden salir con tono distinto.
  2. Primero el SUB-TEMA (sintesis del hecho) y despues el TONO, con rubrica ordenada P1/P2/P3.
  3. VALIDADOR duro (3-7 palabras, sin verbo conjugado al inicio, sin terminar en preposicion,
     sin rotulos vacios) + ciclo de reparacion contra el propio modelo.
  4. El TEMA se arma BOTTOM-UP en ESTE LOTE: se canonizan subtemas del mismo hecho y se agrupan
     subtemas afines bajo un nombre mas general. No hay lista cerrada ni memoria entre corridas.
     Un subtema canonico tiene exactamente un tema. Nunca "Otros". Nunca un Tema vacio:
     si el gate rechaza, se repara o se usa un fallback no vacio (frase nominal del
     subtema/titulo). Rechazo ≠ celda en blanco.
     EXCEPCION: si el cliente sube un PKL de tema, las clases de ese modelo son la
     fuente de Tema_IA. El gate del lote NO las reescribe. Si sube un PKL de tono,
     ese modelo es la fuente de Tono_IA (la guarda LLM no lo pisa).
  5. Los sub-temas ya usados viajan en cada lote como CANDIDATOS: un mismo hecho reutiliza el
     mismo texto en vez de generar variantes.

Regla central del tono: el tema no decide el tono. Una nota triste o grave (desempleo, salud
mental, muertes, robos) NO es negativa para la marca; Negativo exige critica, denuncia o
señalamiento DIRIGIDO a la marca o a su vocero.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import requests

from coherencia_texto import expandir_voceros, matriz_similitud, texto_noticia, tokens_marca
from precision_marca import (  # v4.95 (importa este módulo de forma perezosa)
    REGLA_HECHOS,
    TOPE_CONTEXTO_MODELO, aplicar_reglas_menciones, aplicar_tipo_mencion, bloques_mismo_pasaje, consolidar_hechos,
    accion_explicita, contexto_con_alias_de_empresa, corregir_con_evidencia, garantizar_reconocimiento, mencion_de_lugar, nombrar_por_mayoria,
    oraciones_de_marca, reconocimiento_explicito, contexto_para_modelo,
    grupos_con_rotulo_fijo, guia_rotulos, motivo_alarma, regla_fija_aplica, restituir_rotulos,
    rotulo_valido, senales_tono, separados_por_mayoria, sugerencias_tono,
    reubicar_notas_ajenas, unir_reaccion_con_su_caso, unir_subtemas_vecinos)
from catalogo_tono_tema import (
    CRITERIOS_TONO, CUBO_PROHIBIDO, EJEMPLOS, EJEMPLOS_SECTOR, EJEMPLOS_TEMA, MAX_PAL, META_CUBO,
    MIN_PAL, REGLAS_SUBTEMA, REGLAS_TEMA, TEMA_MAX_PAL, TEMA_MIN_PAL, TEMAS_EJEMPLO_BUENOS,
    TEMAS_EJEMPLO_MALOS, TONOS, taxonomia_por_nombre,
)


def _regex_coincidencia(brand: str, aliases: Sequence[str], voceros: Sequence[str]) -> List[str]:
    """Regexes de marca + alias + voceros para localizar la evidencia en el texto."""
    rx = []
    alineados = [x for x in aliases if x and len(str(x).strip()) >= 2]
    vocs = [v for v in voceros if v and len(str(v).strip()) >= 2]
    for nombre in [brand] + list(alineados) + list(vocs):
        n = nz(nombre)
        if not n or len(n) < 2:
            continue
        # frase exacta con bordes de palabra, sobre texto normalizado
        rx.append(r'(?<![a-z0-9])' + re.escape(n) + r'(?![a-z0-9])')
    return rx


def _mención_normalizada_en(p_norm: str, rx) -> bool:
    return bool(rx) and any(re.search(r, p_norm) for r in rx)


def _mención_bruta(texto: str, brand: str, aliases, voceros) -> Optional[int]:
    """Devuelve el offset (en chars del texto crudo) de la primera mención de
    la marca, un alias o un vocero, comparando sin acentos ni mayusculas.
    Es el offset que sí se puede usar para recortar el texto original."""
    palabras = ' '.join(texto.split()).split()  # crudas, sin saltos
    for nombre in [brand] + [a for a in aliases if a] + [v for v in voceros if v]:
        target = nz(nombre).split()
        if not target or len(target) < 1:
            continue
        tlen = len(target)
        for k in range(len(palabras) - tlen + 1):
            if [nz(w) for w in palabras[k:k + tlen]] == target:
                pos = sum(len(palabras[q]) + 1 for q in range(k))
                return pos
    return None


def _texto_hasta_terminal(texto: str, n: int) -> str:
    """Recorta el texto terminando despues del n-esimo punto final (. ! ? …)."""
    if not texto:
        return ""
    idx = -1
    for _ in range(n):
        m = re.search(r'[.!?\u2026]', texto[idx + 1:])
        if not m:
            break
        idx = idx + 1 + m.end()
    return texto[:idx + 1] if idx >= 0 else texto


# Abreviaturas y formas que NO cierran una oración: contar su punto como
# fin de frase partiría la oración a la mitad («a las 5:12 a. m. de este
# martes» no son dos oraciones). También se ignoran los puntos de
# decimales/miles («12.500») y las iniciales («J. Pérez»).
_ABREV_PUNTO = {'a', 'm', 'p', 'dr', 'dra', 'sr', 'sra', 'srta', 'ing',
                'lic', 'no', 'art', 'aprox', 'ej', 'etc', 'vs', 'ud',
                'uds', 'sres', 'd', 'c', 'e', 'g', 'ph', 'jr'}


def _cortar_tercer_punto(texto: str, n: int = 3) -> str:
    """v4.65: recorta al n-ésimo punto de oración (regla del usuario
    2026-10-29: Contexto analizado y texto no pueden traer la noticia
    entera). Cuenta cierres . ! ? … seguidos de mayúscula, dígito o fin
    de texto; no cuentan abreviaturas, iniciales ni puntos decimales.
    Con menos de n oraciones devuelve el texto tal cual.
    """
    s = re.sub(r'\s+', ' ', (texto or '')).strip()
    if not s:
        return ''
    contados = 0
    for m in re.finditer(r'[.!?\u2026]+', s):
        if (m.start() > 0 and m.end() < len(s)
                and s[m.start() - 1].isdigit() and s[m.end()].isdigit()):
            continue  # decimal o miles: 12.500
        antes = s[:m.start()].strip()
        prev = re.split(r'\s+', antes)[-1] if antes else ''
        prev_limpia = re.sub(r'[^a-záéíóúüñ]', '', prev.lower())
        if prev_limpia in _ABREV_PUNTO:
            continue
        if len(prev_limpia) == 1 and prev_limpia.isalpha():
            continue  # inicial: J. Pérez
        sig = s[m.end():].lstrip()
        if sig and not (sig[0].isupper() or sig[0].isdigit()
                        or sig[0] in '"“('):
            continue
        contados += 1
        if contados == n:
            return s[:m.end()].strip()
    return s


# v4.64: tope de la ventana de lead con la que se completa un contexto
# mínimo. Antes era el cuerpo completo (6000): una mención marginal —p.
# ej. solo el crédito de foto «Foto:Comfenalco»— dejaba Contexto analizado
# (y, por tanto, la columna texto) del tamaño del artículo entero.
VENTANA_CTX_MINIMO = 1500


def _ventana_lead(cuerpo: str) -> str:
    """Primeras ~1500 caracteres del cuerpo, cortados en fin de oración.

    El lead lleva el hecho principal; es el complemento honesto cuando el
    extracto de mención es un fragmento inservible, sin convertir Contexto
    analizado en el artículo completo.
    """
    c = re.sub(r'\s+', ' ', (cuerpo or '')).strip()
    if len(c) <= VENTANA_CTX_MINIMO:
        return c
    corte = c[:VENTANA_CTX_MINIMO]
    fines = [m.end() for m in re.finditer(r'[.!?…]\s', corte) if m.end() >= 600]
    return corte[:fines[-1]].strip() if fines else corte.strip()


# Umbrales de la regla del usuario 2026-10-29 para extender el texto:
# texto corto = 60 palabras o menos, o 370 caracteres o menos, según sus
# fórmulas de Excel: palabras = LARGO(ESPACIOS(Y)) - LARGO(SUSTITUIR(
# ESPACIOS(Y); " "; "")) + 1; caracteres = LARGO(Y). En la práctica
# coinciden (60 palabras ≈ 370 caracteres); se extiende si cumple
# CUALQUIERA de las dos medidas.
UMBRAL_TEXTO_PALABRAS = 60
UMBRAL_TEXTO_CARACTERES = 370


def _titulo_menciona_marca(titulo: str, brand: str, aliases,
                           voceros) -> bool:
    """True si el título menciona la marca, un alias o un vocero.

    Misma coincidencia que el extracto (bordes de palabra sobre texto
    normalizado): «Comfenalco» en el título cuenta; «Comfenalcos» no.
    """
    if not (titulo or '').strip():
        return False
    rx = _regex_coincidencia(brand, aliases or [], voceros or [])
    return bool(rx) and _mención_normalizada_en(nz(titulo), rx)


def _texto_desde_contexto(contexto: str, titulo: str) -> str:
    """Mismo cálculo que la columna «texto» del escritor (pipeline.py
    v4.56): Contexto analizado sin el Título, espacios limpiados."""
    base = str(contexto or '')
    if titulo:
        base = base.replace(str(titulo), '')
    return ' '.join(base.split())


def _oracion_siguiente_en_cuerpo(ctx_exact: str, cuerpo: str) -> str:
    """Oración del cuerpo inmediatamente posterior a la última mención.

    El extracto reúne solo oraciones con mención; cuando ya no quedan
    oraciones de mención (el extracto tiene 1-2 oraciones y el texto es
    corto), «hasta el siguiente punto» significa la oración que sigue a
    la última mención en el cuerpo, no otra oración de mención. Se ancla
    en la ÚLTIMA aparición de la última oración del extracto (el extracto
    deduplica, así que una mención repetida no debe anclar en su primera
    aparición) y no se devuelve una oración que ya esté en el extracto.
    """
    if not (ctx_exact or '').strip() or not (cuerpo or '').strip():
        return ''
    def _norm(x):
        return re.sub(r'\s+', ' ', x or '').strip()
    cuerpo_or = [_norm(o) for o in re.split(r'(?<=[.!?…])\s+|\r?\n+',
                                            cuerpo) if _norm(o)]
    extracto_or = [_norm(o) for o in re.split(r'(?<=[.!?…])\s+|\r?\n+',
                                              ctx_exact) if _norm(o)]
    if not cuerpo_or or not extracto_or:
        return ''
    ultima = extracto_or[-1]
    idxs = [i for i, o in enumerate(cuerpo_or) if o == ultima]
    if not idxs:
        return ''
    idx = idxs[-1]
    if idx + 1 >= len(cuerpo_or):
        return ''
    siguiente = cuerpo_or[idx + 1]
    if siguiente in set(extracto_or):
        return ''
    return siguiente


def _contexto_con_titulo_y_extension(ctx_exact: str, titulo: str,
                                     cuerpo: str, brand: str, aliases,
                                     voceros) -> str:
    """Contexto final v4.66 (regla del usuario 2026-10-29, dos partes):

    1. Título en Contexto: si el título menciona la marca, un alias o un
       vocero, el título se incluye al inicio de Contexto analizado
       (revoca parcialmente v4.28: allí se quitó el antepuesto porque el
       prompt usaba el contexto para todo; desde v4.63 el prompt usa el
       cuerpo para el subtema y el contexto solo para el tono, así que el
       título con marca vuelve como evidencia de tono). Si el título ya
       está en el contexto (fila solo-título) no se duplica.
    2. Texto un poco más extenso: si el texto derivado (Contexto sin el
       Título) tiene 60 palabras o menos, o 370 caracteres o menos, se
       agrega UNA oración más, hasta el siguiente punto: la 4ª oración
       del extracto si la hay; si el extracto ya se agotó (1-2 oraciones
       de mención), la oración del cuerpo que sigue a la última mención.
       Si ya es mayor, se deja tal cual.
       Como texto deriva de Contexto, la extensión se hace aquí, en el
       extracto, para que texto siga siendo Contexto sin el Título.
    """
    base = _contexto_minimo_util(ctx_exact, titulo, cuerpo)
    titulo_limpio = (titulo or '').strip()
    prefijo = ''
    if (titulo_limpio and titulo_limpio not in base
            and _titulo_menciona_marca(titulo_limpio, brand, aliases,
                                       voceros)):
        prefijo = titulo_limpio + ' '
    texto = _texto_desde_contexto(prefijo + base, titulo_limpio)
    if (len(texto.split()) <= UMBRAL_TEXTO_PALABRAS
            or len(texto) <= UMBRAL_TEXTO_CARACTERES):
        fuente = (ctx_exact or '').strip() or _ventana_lead(cuerpo or '')
        extendido = _cortar_tercer_punto(fuente, 4)
        if extendido and extendido != base:
            base = extendido
        elif (ctx_exact or '').strip():
            # Extracto agotado (1-2 oraciones de mención y texto corto):
            # el siguiente punto es la oración del cuerpo que sigue a
            # la última mención, no otra oración de mención.
            siguiente = _oracion_siguiente_en_cuerpo(ctx_exact, cuerpo)
            if siguiente:
                base = (base + ' ' + siguiente).strip() if base else siguiente
    return _extender_a_minimo(prefijo, base, cuerpo, titulo_limpio)


# Clausifier 2026-11-07 (regla del usuario): Contexto analizado mide al
# menos 403 caracteres (LARGO() de Excel = len() de Python sobre la celda).
# Se completa con oraciones literales del cuerpo, alternando la anterior a
# la primera mención y la posterior a la última, sin cortar oraciones ni
# duplicar. Única excepción: el cuerpo entero es más corto.
MIN_CONTEXTO_CARACTERES = 403
CONTEXTO_CUERPO_CORTO = {'filas': 0}


def _oraciones_cuerpo(cuerpo: str) -> List[str]:
    out = []
    for o in re.split(r'(?<=[.!?…])\s+|\r?\n+', cuerpo or ''):
        o = re.sub(r'\s+', ' ', o).strip()
        if o:
            out.append(o)
    return out


def _extender_a_minimo(prefijo: str, base: str, cuerpo: str, titulo: str,
                       minimo: int = MIN_CONTEXTO_CARACTERES) -> str:
    """Extiende `prefijo + base` hasta `minimo` caracteres con oraciones
    literales del cuerpo (antes de la primera mención / después de la
    última, alternando). Conserva el orden original del cuerpo."""
    actual = (prefijo + base).strip()
    if len(actual) >= minimo:
        return actual
    orac = _oraciones_cuerpo(cuerpo)
    if not orac:
        return actual
    base_n = re.sub(r'\s+', ' ', base or '').strip()
    tit_n = nz(titulo or '')
    usadas = [i for i, o in enumerate(orac) if o in base_n]
    if usadas:
        lo, hi = min(usadas) - 1, max(usadas) + 1
    else:
        lo, hi = -1, 0           # sin ancla: se completa desde el inicio
    antes: List[str] = []
    despues: List[str] = []

    def _largo():
        return len(' '.join(x for x in [prefijo.strip(), ' '.join(antes),
                                        base_n, ' '.join(despues)] if x))

    def _sirve(o):
        return o not in base_n and nz(o) != tit_n

    turno_antes = True
    while _largo() < minimo and (lo >= 0 or hi < len(orac)):
        if (turno_antes and lo >= 0) or hi >= len(orac):
            o = orac[lo]
            lo -= 1
            if _sirve(o):
                antes.insert(0, o)
        else:
            o = orac[hi]
            hi += 1
            if _sirve(o):
                despues.append(o)
        turno_antes = not turno_antes
    if _largo() < minimo:
        CONTEXTO_CUERPO_CORTO['filas'] += 1
    return ' '.join(x for x in [prefijo.strip(), ' '.join(antes), base_n,
                                ' '.join(despues)] if x).strip()


def _contexto_minimo_util(ctx: str, titulo: str, texto: str) -> str:
    """Contexto final de la fila (columna Contexto analizado; texto deriva
    de aquí quitando el Título).

    v4.65 (regla del usuario 2026-10-29): Contexto analizado y texto NO
    pueden traer la noticia entera: todo se recorta al tercer punto de
    oración. Si hay extracto de mención —aunque sea una sola oración,
    como el crédito «Guacarí Foto:Comfenalco Valle del Cauca.»— se
    CONSERVA (es el extracto de la marca, y el usuario pidió que el
    crédito sí cuente como mención); la vieja expansión de fragmentos
    tiny al lead/cuerpo queda revocada: era la que convertía una mención
    marginal en un texto del tamaño del artículo. Solo cuando NO hay
    mención se usa el lead, también recortado a 3 oraciones; el titular
    solo como último recurso (fila solo-título), también recortado.
    """
    c = (ctx or '').strip()
    if c:
        return _cortar_tercer_punto(c)
    lead = _cortar_tercer_punto(_ventana_lead(texto or ''))
    if lead:
        return lead
    return _cortar_tercer_punto(titulo or '')


def _contexto_marca(texto: str, titulo: str, brand: str, aliases: Sequence[str],
                    voceros: Optional[Sequence[str]] = None) -> str:
    """Extrae contexto literal y amplio, sin resumir ni inventar texto.

    Conserva cada párrafo de ``CuerpoEs`` que menciona explícitamente la marca,
    alias o vocero. Una sola oración suele omitir el verbo que explica la
    participación (por ejemplo, ``con la colaboración de``) o el objeto del
    estudio, por eso no se devuelve solo el fragmento posterior a la mención.
    """
    def limpiar(s) -> str:
        if not s:
            return ""
        s = ctrl(s)
        s = re.sub(r'https?://\S+|www\.\S+', '', s)
        s = re.sub(r'^[ \t]*link[ \t]*', '', s, flags=re.I)
        s = re.sub(r'[ \t]+', ' ', s)
        return s.strip()

    cuerpo = limpiar(texto)
    titulo_limpio = limpiar(titulo)
    rx = _regex_coincidencia(brand, aliases, voceros or [])
    if not rx:
        return titulo_limpio[:6000]

    parrafos = [p.strip() for p in re.split(r'\n+', cuerpo) if p.strip()]
    relevantes = [p for p in parrafos if _mención_normalizada_en(nz(p), rx)]
    if relevantes:
        salida = '\n\n'.join(relevantes)
        if len(salida) <= 6000:
            return salida
        # Si el export pegó todo el artículo en un solo párrafo, conservar las
        # oraciones con evidencia y sus vecinas inmediatas, literalmente.
        trozos = []
        for p in relevantes:
            oraciones = [x.strip() for x in re.split(r'(?<=[.!?…])\s+', p) if x.strip()]
            hits = [i for i, o in enumerate(oraciones) if _mención_normalizada_en(nz(o), rx)]
            indices = sorted({j for i in hits for j in (i - 1, i, i + 1)
                              if 0 <= j < len(oraciones)})
            trozos.extend(oraciones[j] for j in indices)
        return '\n'.join(dict.fromkeys(trozos))[:6000]

    if _mención_normalizada_en(nz(titulo_limpio), rx):
        return (titulo_limpio + ('\n\n' + parrafos[0] if parrafos else '')).strip()[:6000]
    return titulo_limpio[:6000]

# Tipos de medio de radiodifusión (comparación con nz(): minúsculas, sin
# tildes). Los transcripts son largos y repiten menciones: el extracto se
# acota más. Calibración 2026-09-23: el contexto debe ser el extracto exacto
# de las menciones, no párrafos completos.
MEDIOS_RADIODIFUSION = {'radio', 'television', 'tv', 'aire', 'cable', 'am', 'fm'}

# Topes del extracto exacto de menciones (caracteres). Antes: 6000 parejo.
TOPE_CTX_GENERAL = 2000
TOPE_CTX_RADIODIFUSION = 1200


def _contexto_exacto_marca(texto: str, titulo: str, brand: str,
                           aliases: Sequence[str], voceros: Sequence[str] = (),
                           tipo_medio: str = '') -> str:
    """Extracto exacto de las menciones de marca, alias o vocero.

    Devuelve las oraciones que contienen la mención, literales y sin resumir,
    deduplicadas y en orden de aparición. No se devuelven párrafos completos:
    en prensa y sobre todo en radio/televisión los párrafos y transcripts son
    largos y el contexto se volvía inmanejable. Se acumulan oraciones
    completas hasta el tope (1200 caracteres en radiodifusión, 2000 en el
    resto); el texto conserva literalmente ortografía, tildes y puntuación.
    """
    fuente = str(texto or '')
    nombres = [str(x).strip() for x in [brand, *(aliases or []), *(voceros or [])]
               if str(x or '').strip() and len(nz(x)) >= 2]
    if not fuente or not nombres:
        return str(titulo or '').strip()[:TOPE_CTX_GENERAL]

    # Oraciones: los transcripts de radio/tv no traen párrafos; partir por
    # puntuación y por saltos de línea cubre ambos casos.
    oraciones = [o.strip() for o in re.split(r'(?<=[.!?…])\s+|\r?\n+', fuente)
                 if o.strip()]
    # v4.65 (revoca v4.64, decisión del usuario 2026-10-29): un crédito
    # de foto («Guacarí Foto:Comfenalco Valle del Cauca.»,
    # «Foto:Comfenalco») SÍ cuenta como mención: la marca digitada para
    # el cliente debe encontrarse aunque vaya pegada a «Foto:». El
    # riesgo de v4.64 (extracto tiny → texto del tamaño del artículo)
    # ya no existe porque _contexto_minimo_util conserva el extracto
    # corto y lo recorta a 3 oraciones en vez de expandirlo.
    # v4.99: «Santa Fe» en los titulares de la Liga no es la Fundación.
    hits = oraciones_de_marca(oraciones, nombres)
    if not hits:
        # La marca solo aparece en el titular o no aparece: no se inventa
        # contexto de cuerpo. Se devuelve '' y `_contexto_minimo_util`
        # decidirá: cuerpo si lo hay, titular solo como último recurso
        # (fila solo-título). Devolver el titular aquí lo convertía en
        # "contexto" y empujaba al modelo a copiarlo como subtema.
        return ''

    es_rtv = nz(tipo_medio) in MEDIOS_RADIODIFUSION
    tope = TOPE_CTX_RADIODIFUSION if es_rtv else TOPE_CTX_GENERAL
    # Fix anti-copia 2026-10-28: se REVOCA el antepuesto del titular de
    # v4.35. El titular ya va como campo aparte en el prompt; anteponerlo
    # aquí lo duplicaba y hacía que Contexto analizado se dejara llevar
    # por el título. El contexto es SOLO oraciones del cuerpo con mención.
    vistas = []
    for o in hits:
        o = re.sub(r'\s+', ' ', o).strip()
        # v4.35: deduplicación normalizada (el mismo cable repetido con
        # distinta puntuación no aporta información).
        if o and nz(o) not in {nz(v) for v in vistas}:
            vistas.append(o)
    # Oraciones completas hasta el tope; al menos la primera mención va
    # entera (si una sola oración supera el tope, se corta ahí).
    salida, total = [], 0
    for o in vistas:
        if salida and total + len(o) + 1 > tope:
            break
        salida.append(o)
        total += len(o) + 1
    texto_out = ' '.join(salida).strip()
    return texto_out[:tope] if len(texto_out) > tope else texto_out
BASE_URL_DEFECTO = "https://api.openai.com/v1"
# v4.42: gpt-6-luna es el default. gpt-4.1-nano-2025-04-14 se descontinúa
# en la API de OpenAI el 2026-10-23 (aviso de deprecación).
MODELO_DEFECTO = "gpt-6-luna"
# v4.53: sello del analizador. El encabezado de la app lo muestra junto a
# APP_VERSION; si el despliegue muestra un sello distinto (o "sin-sello"),
# el contenedor NO corre este archivo aunque el encabezado diga otra versión.
ANALYZER_BUILD = "v4.102-alias-por-empresa"  # v4.102: alias que solo valen en las filas de una empresa; v4.101: el subtema nombra a quien es y lo que anuncia el titular; v4.100: la denuncia, su desmentido y las respuestas llevan un subtema; v4.99: evidencia literal sobre el PKL de tono, subtema con su protagonista y vuelta de subtemas vecinos; v4.98: el subtema nombra lo que cuenta la mayoría de sus notas; v4.97: reconocimiento explícito = Positivo y segunda vuelta de hechos; v4.96: los Neutros con señales se releen y reglas por empresa; v4.95: la lectura manda en el tono y un subtema por hecho (v4.89: fusión por cuerpo, agrupación PKL, cachés, tema por subtema y lugares; v4.88: forma del subtema)
# v4.53: solo cambia el sello (la lógica del analizador no se toca en esta versión;
# el cambio es de interfaz).
JEV_URL_DEFECTO = "https://api.typesafe.ai/v1/systemone"
TAM_LOTE_DEFECTO = 10
WORKERS_DEFECTO = 8
UMBRAL_TITULO_DEFECTO = 92
UMBRAL_CUERPO_DEFECTO = 85
# v4.87 (restaurado de v4.74): veto textual de uniones débiles (solo por
# titular). Un titular con ratio/token_sort >= 0.90 es casi copia (unión
# fuerte). Si la unión es débil y los dos CuerpoEs tienen >= 250 caracteres
# con coseno TF-IDF < 0.20, no son la misma noticia (hechos distintos del
# mismo asunto ≈ 0.15-0.20; la misma noticia reescrita ≈ 0.55+).
TITULO_CASI_IDENTICO = 0.90
MIN_CUERPO_VETO = 250
SIM_VETO_CUERPO = 0.20
K_BODY, MIN_GRAMAS, MIN_PALABRAS_TITULO = 5, 30, 3

_ULTIMO_RESUMEN: Dict[str, object] = {}


# Tarifas USD por millón de tokens: (entrada, salida).
# nano: tarifas indicadas por el cliente. luna/sol: anuncio OpenAI 2026-09-22.
PRECIOS_MODELO_USD: Dict[str, Tuple[float, float]] = {
    'gpt-4.1-nano-2025-04-14': (0.10, 0.40),
    'gpt-6-luna': (0.10, 0.50),
    'gpt-6-sol': (2.00, 10.00),
}

_USO_LOCK = threading.Lock()


def _precios_modelo(modelo: Optional[str]) -> Tuple[float, float]:
    """(USD/millón entrada, USD/millón salida) para el modelo dado."""
    m = (str(modelo or '')).lower()
    for prefijo, precios in PRECIOS_MODELO_USD.items():
        if m.startswith(prefijo):
            return precios
    return (0.10, 0.40)


def _sumar_uso(uso: Optional[dict], prompt_tokens: object, completion_tokens: object) -> None:
    """Acumula tokens de una llamada LLM exitosa (seguro entre hilos)."""
    if uso is None:
        return
    try:
        pin, pout = int(prompt_tokens or 0), int(completion_tokens or 0)
    except (TypeError, ValueError):
        pin, pout = 0, 0
    with _USO_LOCK:
        uso['input'] = uso.get('input', 0) + pin
        uso['output'] = uso.get('output', 0) + pout
        uso['llamadas'] = uso.get('llamadas', 0) + 1


def _costo_aprox_usd(modelo: Optional[str], uso: dict) -> Tuple[float, float, float]:
    """(costo_usd, precio_input_millon, precio_output_millon)."""
    pin, pout = _precios_modelo(modelo)
    costo = (uso.get('input', 0) / 1_000_000) * pin + (uso.get('output', 0) / 1_000_000) * pout
    return round(costo, 4), pin, pout


def ultimo_resumen() -> Dict[str, object]:
    """Estadisticas de la ultima corrida (la interfaz las muestra al terminar)."""
    return dict(_ULTIMO_RESUMEN)


# ============================================================================
# 1. Utilidades de texto
# ============================================================================
def ctrl(s) -> str:
    return ''.join(ch for ch in str(s or '') if (ch >= ' ' or ch in '\n\t') and ch not in '\ufffe\uffff')


# v4.74 (agilidad): nz/words/raiz son funciones puras que el motor llama
# millones de veces con los mismos textos (una corrida de 200 notas pasaba
# 281 de 308 s normalizando). Se memorizan: el resultado es idéntico.
_RX_NO_ALNUM = re.compile(r'[^a-z0-9ñ ]+')
_RX_ESPACIOS = re.compile(r'\s+')
_RX_PALABRA = re.compile(r'[a-z0-9ñ]+')


_CACHE_TXT_MAX = 600   # solo textos cortos (palabras, titulares, rótulos): RAM acotada


def _nz_calc(s: str) -> str:
    s = unicodedata.normalize('NFKD', ctrl(s))
    s = ''.join(c for c in s if not unicodedata.combining(c)).lower()
    return _RX_ESPACIOS.sub(' ', _RX_NO_ALNUM.sub(' ', s)).strip()


_nz_corto = lru_cache(maxsize=120000)(_nz_calc)
# Textos largos (cuerpo, contexto): pocos y muy repetidos por los pases
# finales; un caché pequeño (≈ 3000 textos) basta.
_nz_largo = lru_cache(maxsize=3000)(_nz_calc)


def nz(s) -> str:
    s = s if isinstance(s, str) else str(s or '')
    return _nz_corto(s) if len(s) <= _CACHE_TXT_MAX else _nz_largo(s)


def _words_calc(s: str) -> tuple:
    s = unicodedata.normalize('NFKD', ctrl(s))
    s = ''.join(c for c in s if not unicodedata.combining(c)).lower()
    return tuple(_RX_PALABRA.findall(s))


_words_corto = lru_cache(maxsize=60000)(_words_calc)
_words_largo = lru_cache(maxsize=3000)(_words_calc)


def words(s) -> List[str]:
    s = s if isinstance(s, str) else str(s or '')
    return list(_words_corto(s) if len(s) <= _CACHE_TXT_MAX else _words_largo(s))


def limpiar_caches_texto() -> None:
    """v4.89 (restaurado de v4.71): libera las cachés de texto del módulo
    (nz, words, raíces, contenido discriminante, nombres propios…). Se llama
    al inicio de cada corrida para que la memoria no crezca entre dossiers;
    no cambia resultados (las funciones son puras)."""
    for f in list(globals().values()):
        if callable(f) and hasattr(f, 'cache_clear') and hasattr(f, 'cache_info'):
            f.cache_clear()


def grams(w: List[str], k: int) -> set:
    return set(tuple(w[i:i + k]) for i in range(max(0, len(w) - k + 1)))


@lru_cache(maxsize=60000)
def _raiz_str(t: str) -> str:
    t = nz(t)
    if len(t) > 4 and t.endswith('es'):
        return t[:-2]
    if len(t) > 3 and t.endswith('s'):
        return t[:-1]
    return t


def raiz(t) -> str:
    return _raiz_str(t if isinstance(t, str) else str(t or ''))


def sq(s) -> str:
    return re.sub(r'\s+', ' ', ctrl(s)).strip()


GENERIC_TITULO = set("""a al algo algunos ante antes aqui asi aun aunque bien cada como con contra cual cuando
de del desde donde dos el ella ellas ellos en entre era eran es esa esas ese eso esos esta estaba
estan este esto estos fue fueron ha hace hacia hasta hay la las le le los lo los mas me mi mis
mucho muy nos o os otra otras otro otros para pero poco por porque que quien se sea segun ser si
sin sobre son su sus tal tambien tan tanto te tiene tienen todo todos tu tus un una uno unos y ya""".split())


# ============================================================================
# 2. Grupo de notas equivalentes (republicaciones y duplicados de contenido)
# ============================================================================
def _texto_fila(row: dict, km: dict) -> str:
    """Devuelve el texto más completo disponible para juzgar el contexto.

    En los dossiers de Grill el cuerpo suele estar en CuerpoEs y el resumen puede
    ser un extracto vacío o demasiado corto. Escoger el primer campo disponible
    hacía que el tono se decidiera por el titular y por el tono general de la
    nota, no por el párrafo donde aparece la marca.
    """
    candidatos = [
        row.get('CuerpoEs'), row.get('Cuerpo'), row.get('Texto'),
        row.get('Texto completo'), row.get('Resumen - Aclaracion'),
        row.get('resumen corto'), row.get('Resumen'),
        row.get(km.get('resumen', 'Resumen - Aclaracion')),
    ]
    return max((str(v) for v in candidatos if v and str(v).strip()), key=len, default='')


def _titulo_fila(row: dict, km: dict) -> str:
    return str(row.get(km.get('titulo', 'Título')) or row.get('Título') or '')


SIM_FUSION_GRUPOS = 0.35   # parecido mínimo (coseno TF-IDF) entre dos grupos para unirlos


def fusionar_grupos_por_noticia(rows: List[dict], grupos: List[dict], mapa: Dict[int, int],
                                km: dict, brand: str = '', aliases: Sequence[str] = (),
                                voceros: Sequence[str] = (),
                                umbral: float = SIM_FUSION_GRUPOS
                                ) -> Tuple[List[dict], Dict[int, int], int]:
    """Portado de Secretaría v1.47: antes de clasificar, une los grupos que son la MISMA noticia
    por su CuerpoEs (y título y Contexto analizado): mismo texto, texto muy
    parecido (TF-IDF) o pasajes literales compartidos, con el veto de lugar
    o persona distinta de `conflicto_entre_bloques`. Es la evidencia de
    `noticias_por_evidencia`, que antes solo corría al final, cuando el
    modelo ya había escrito un subtema distinto para cada pedazo de la misma
    noticia (17 notas de la «Alerta Fase 1» en varios grupos con rótulos
    distintos). Así el modelo ve la noticia completa una sola vez y le da un
    solo subtema. Devuelve (grupos, mapa, grupos_fusionados)."""
    if len(grupos) < 2:
        return grupos, mapa, 0
    noticias = noticias_por_evidencia(rows, mapa, {}, km, brand, aliases, voceros)
    por_gid = {g['grupo']: g for g in grupos}
    par = {g['grupo']: g['grupo'] for g in grupos}

    def raiz(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    # Dentro de cada noticia, dos grupos se unen solo si alguna nota de uno
    # se parece de verdad (texto completo) a alguna del otro: una frase
    # literal compartida o una cadena de parecidos no basta antes de
    # clasificar («Embalses se alejan del 80 %» no es el plan de ahorro de
    # la Alcaldía; el reclamo de Hollman Morris por un corte de luz no es el
    # aviso de cortes programados de Enel).
    import numpy as np
    filas_n = sorted({i for n in noticias if len({mapa.get(j) for j in n}) > 1 for i in n})
    S = pos = None
    if filas_n:
        S = matriz_similitud(
            [texto_noticia(_titulo_fila(rows[i], km), _texto_fila(rows[i], km),
                           str(rows[i].get('Contexto analizado') or '').strip(' -')) for i in filas_n],
            excluir=tokens_marca(brand, aliases, voceros))
        pos = {i: k for k, i in enumerate(filas_n)}
    for n in noticias:
        gids = list(dict.fromkeys(mapa[i] for i in n if i in mapa))
        if len(gids) < 2:
            continue
        miembros = defaultdict(list)
        for i in n:
            if i in mapa:
                miembros[mapa[i]].append(pos[i])
        for x in range(len(gids)):
            for y in range(x + 1, len(gids)):
                a, b = raiz(gids[x]), raiz(gids[y])
                if a == b:
                    continue
                if float(S[np.ix_(miembros[gids[x]], miembros[gids[y]])].max()) >= umbral:
                    par[max(a, b)] = min(a, b)
    bloques = defaultdict(list)
    for g in grupos:
        bloques[raiz(g['grupo'])].append(por_gid[g['grupo']])
    fusionados = sum(len(v) - 1 for v in bloques.values())
    if not fusionados:
        return grupos, mapa, 0
    nuevos: List[dict] = []
    for partes in bloques.values():
        if len(partes) == 1:
            nuevos.append(dict(partes[0]))
            continue
        idxs = sorted(i for g in partes for i in g.get('idxs', []))
        reps = Counter(sq(_titulo_fila(rows[i], km)) for i in idxs)
        rep = reps.most_common(1)[0][0]
        alt = [t for t, _c in reps.most_common() if t and t != rep][:5]
        cuerpo = max((str(g.get('texto') or '') for g in partes), key=len)
        contexto = '\n\n'.join(dict.fromkeys(
            x.strip() for g in partes for x in str(g.get('contexto') or '').split('\n\n') if x.strip()))
        nuevos.append({'grupo': 0, 'n': len(idxs), 'idxs': idxs, 'titulo': rep,
                       'titulos_alt': alt, 'texto': cuerpo[:9000], 'contexto': contexto[:9000]})
    nuevos.sort(key=lambda g: (-len(g['idxs']), min(g['idxs'])))
    mapa_n: Dict[int, int] = {}
    for gid, g in enumerate(nuevos, 1):
        g['grupo'] = gid
        for i in g['idxs']:
            mapa_n[i] = gid
    return nuevos, mapa_n, fusionados


def construir_grupos(
    rows: List[dict],
    km: dict,
    umbral_titulo: int = UMBRAL_TITULO_DEFECTO,
    umbral_cuerpo: int = UMBRAL_CUERPO_DEFECTO,
    estricta: bool = False,
    excluir_similitud: Sequence[str] = (),
) -> Tuple[List[dict], Dict[int, int]]:
    """Agrupa filas no duplicadas por similitud de titulo (palabras de contenido) y de resumen.

    v4.87: guardas de v4.71-v4.74 restauradas (veto por nombre propio,
    veto por cuerpo de las uniones débiles y guarda entre bloques).
    `excluir_similitud` son los tokens de marca/alias/voceros, que no
    cuentan en la similitud TF-IDF del veto textual (están en todas las notas).

    Devuelve (grupos, mapa_indice_fila -> id de grupo). Las filas 'is_duplicate' se excluyen:
    heredan la etiqueta de su original por 'ID duplicada' en el flujo de limpieza.
    """
    from rapidfuzz import fuzz, process

    idx_validos = [i for i, r in enumerate(rows) if not r.get('is_duplicate')]
    if not idx_validos:
        return [], {}

    # Orden determinista A–Z: facilita inspección, hace estable el representante
    # del grupo y evita que el orden de llegada cambie la canonización.
    idx_validos = sorted(
        idx_validos,
        key=lambda i: (nz(_titulo_fila(rows[i], km)), i),
    )
    base = []
    _excl0 = {nz(t) for t in (excluir_similitud or ())}
    for i in idx_validos:
        # v4.71: la cola de llamado («…: lo que dijo Diana Mejía», «…: esto
        # se sabe») no es la noticia: no cuenta para comparar titulares
        # (unía hechos distintos que citaban a la misma persona).
        tit_orig = _titulo_fila(rows[i], km)
        tit = _titulo_sin_cola(tit_orig)
        txt = _texto_fila(rows[i], km)
        ctx = str(rows[i].get('Contexto analizado') or '')
        ctx = '' if ctx.strip() in ('', '-') else ctx
        # v4.35: hash del cuerpo normalizado para la señal de cuerpo idéntico
        # (vía rápida O(n): mismo CuerpoEs => misma noticia aunque el título
        # difiera). Solo cuerpos con sustancia (>=120 caracteres).
        _nz_txt = nz(txt)
        base.append({
            'idx': i,
            'titulo': sq(tit_orig),
            'texto': sq(txt),
            'hash_cuerpo': (hashlib.md5(_nz_txt.encode('utf-8')).hexdigest()
                            if len(_nz_txt) >= 120 else ''),
            'ctit': set(w for w in words(tit) if w not in GENERIC_TITULO),
            'g5': grams(words(txt), K_BODY),
            # Contexto analizado de la marca: párrafos donde aparece la marca.
            # Dos noticias del mismo hecho suelen compartir pasajes citados
            # (declaraciones, cifras) aunque título y cuerpo difieran.
            'g5ctx': grams(words(ctx), K_BODY),
            # v4.71: nombres propios del titular (lugar, persona, sede).
            # v4.72: si el titular no nombra ninguno («…sede de urgencias en
            # el norte de Bogotá»), los de la primera oración del cuerpo.
            'prop': (_nombres_propios_titular(tit) - _excl0) or (
                _nombres_propios_titular(_primera_oracion(txt)) - _excl0),
            'toks': set(words(tit_orig + ' ' + txt + ' ' + ctx)),
        })

    par = list(range(len(base)))

    # --- freno anti-encadenamiento (v4.16): las palabras omnipresentes del
    # dossier (p. ej. 'terremoto', 'hoteles', 'cali' en una cobertura sísmica)
    # no sirven como puente distintivo entre hechos. Sin esto, '36 hoteles
    # resultaron afectados' se encadenaba con 'traslado de adultos mayores
    # a hoteles' por compartir solo {cali, hoteles, terremoto}. El umbral es
    # adaptativo al dossier: >12% de los titulares (mínimo 8).
    # v4.60: el df se cuenta sobre TITULARES DISTINTOS, no sobre filas: las
    # filas expandidas (mismo titular en varias filas) inflaban el df y
    # volvían omnipresente al sujeto de pocas noticias («Unión Vial Camino
    # del Pacífico» en 5 titulares distintos contaba 10 por las copias y
    # superaba el corte 8: sus palabras dejaban de ser puente y el par no
    # se unía ni en la agrupación ni en la unificación final).
    _dfq = Counter()
    _tit_vistos = set()
    for b in base:
        if b['titulo'] in _tit_vistos:
            continue
        _tit_vistos.add(b['titulo'])
        for w in b['ctit']:
            _dfq[w] += 1
    _omni_corte = max(8, int(len(_tit_vistos) * 0.12))
    OMNI = {w for w, c in _dfq.items() if c > _omni_corte}

    def _puente_distintivo(a, b, minimo):
        """True si a y b comparten >= `minimo` palabras de contenido
        DISTINTIVAS (no omnipresentes en el dossier)."""
        return len((a - OMNI) & (b - OMNI)) >= minimo

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    # v4.74: cada unión queda registrada con su fuerza. Las uniones solo
    # por parecido del TITULAR (token_set, Jaccard, titulares cortos) son
    # débiles: al final se vetan si los dos CuerpoEs son sustanciales y no
    # se parecen (TF-IDF), para no agrupar "por agrupar" ni encadenar
    # hechos distintos que solo comparten palabras del titular.
    aristas: List[Tuple[int, int, bool]] = []
    # v4.72: puntaje de cada arista (más alto = evidencia más fuerte) y si
    # se salta la guarda de nombre propio (cuerpo idéntico). Las uniones se
    # aplican al final de la más fuerte a la más débil, con la guarda de
    # nombre propio a nivel de BLOQUE: antes, una nota puente sin lugar en
    # el titular («…sede de urgencias en el norte de Bogotá») encadenaba
    # «…en Chía» con «…en Usaquén» aunque cada par directo estuviera vetado.
    puntaje: Dict[Tuple[int, int], float] = {}
    fuerza: Dict[Tuple[int, int], bool] = {}
    sin_guarda_par: set = set()

    _excl_prop = {nz(t) for t in (excluir_similitud or ())}

    def _conflicto_nombre(a, b):
        # v4.71: dos titulares casi iguales que nombran cada uno un lugar o
        # una persona que el otro no nombra («…becas en Cartagena» /
        # «…becas en Medellín», «Entrega de colegio en Bosa» / «…en Usme»)
        # son el MISMO TIPO de hecho, no la misma noticia.
        # La prueba es el texto completo: si el nombre propio de cada
        # titular no aparece en NINGUNA parte (título, cuerpo, contexto) de
        # la otra nota, cuentan hechos distintos. La misma noticia
        # reescrita por otro medio nombra los mismos lugares y personas.
        pa = base[a]['prop'] - _excl_prop - base[b]['toks']
        pb = base[b]['prop'] - _excl_prop - base[a]['toks']
        return bool(pa) and bool(pb)

    def uni(a, b, fuerte=True, por_titulo=False, sin_guarda=False, score=0.5):
        # v4.71: una unión con conflicto de nombre propio no se hace (por
        # titular ni por pasajes compartidos de cuerpo/contexto): es el
        # mismo tipo de hecho en otro lugar o con otra persona, no la misma
        # noticia. Solo el cuerpo idéntico (sin_guarda) no se revisa.
        if not sin_guarda and _conflicto_nombre(a, b):
            _ULTIMO_RESUMEN['uniones_titular_vetadas_por_nombre'] = \
                _ULTIMO_RESUMEN.get('uniones_titular_vetadas_por_nombre', 0) + 1
            return
        clave = (min(a, b), max(a, b))
        # La misma pareja por otra señal: conserva la más fuerte.
        fuerza[clave] = fuerza.get(clave, False) or bool(fuerte)
        puntaje[clave] = max(puntaje.get(clave, 0.0), float(score))
        if sin_guarda:
            sin_guarda_par.add(clave)
        ra, rb = find(a), find(b)
        if ra != rb:
            par[max(ra, rb)] = min(ra, rb)

    tit = [' '.join(sorted(b['ctit'])) for b in base]
    if len(base) > 1:
        t1 = process.cdist(tit, tit, scorer=fuzz.ratio, workers=-1) / 100.0
        t2 = process.cdist(tit, tit, scorer=fuzz.token_sort_ratio, workers=-1) / 100.0
        t3 = process.cdist(tit, tit, scorer=fuzz.token_set_ratio, workers=-1) / 100.0
        import numpy as np
        T = np.maximum(t1, np.maximum(t2, t3))
        for i in range(len(base)):
            for j in np.where(T[i] >= umbral_titulo / 100.0)[0]:
                if j <= i:
                    continue
                # v4.30: titulares casi idénticos (scorers sensibles a orden y
                # longitud) se agrupan con solo 2 palabras de contenido en
                # común, aunque sean omnipresentes en el dossier (p. ej. la
                # marca). Regla del usuario: título igual o similar => misma
                # noticia => mismo tono/tema/subtema, aunque el cuerpo
                # difiera. El puente distintivo de 3 palabras se conserva
                # para la señal laxa token_set_ratio (subconjuntos), que no
                # distingue diferencias de longitud.
                if max(t1[i, j], t2[i, j]) >= umbral_titulo / 100.0 and \
                        len(base[i]['ctit'] & base[j]['ctit']) >= 2:
                    # Titular casi idéntico: fuerte solo si es casi copia.
                    uni(i, j, fuerte=max(t1[i, j], t2[i, j]) >= TITULO_CASI_IDENTICO,
                        por_titulo=True, score=max(t1[i, j], t2[i, j]))
                elif _puente_distintivo(base[i]['ctit'], base[j]['ctit'],
                                        MIN_PALABRAS_TITULO):
                    uni(i, j, fuerte=False, por_titulo=True, score=0.8 * T[i, j])

        # --- Señal de bolsa de palabras (orden-independiente): dos noticias
        # parecidas pueden ordenar las palabras distinto. Se fusionan si Jaccard
        # de las palabras de CONTENIDO supera un suelo y comparten mínimo de
        # tokens. Cubre el caso real "Soledad fortalece la nutrición ... PAE" vs
        # "Soledad pone la nutrición ... el PAE fortalece el seguimiento ...".
        for i in range(len(base)):
            wi = base[i]['ctit']
            for j in range(i + 1, len(base)):
                wj = base[j]['ctit']
                inter = wi & wj
                if len(inter) < MIN_PALABRAS_TITULO:
                    continue
                union = wi | wj
                if not union:
                    continue
                jac = len(inter) / len(union)
                # piso de Jaccard para evtar fusionar hechos distintos que solo
                # comparten pocas palabras comunes de la ciudad/entidad; además
                # el puente debe ser distintivo (v4.16: freno anti-encadenamiento).
                if (jac >= 0.42 or (jac >= 0.32 and t3[i, j] >= 0.88)) \
                        and _puente_distintivo(wi, wj, MIN_PALABRAS_TITULO):
                    uni(i, j, fuerte=False, por_titulo=True, score=0.7 * jac + 0.1)

        # Titulares cortos casi iguales: 2 palabras distintivas + token_set alto.
        # (Pase unico: antes quedo anidado por error dentro del loop anterior y
        # se ejecutaba len(base) veces; los merges son idempotentes asi que el
        # resultado es identico pero 445x mas rapido en dossiers medianos.)
        for i in range(len(base)):
            for j in range(i + 1, len(base)):
                if _puente_distintivo(base[i]['ctit'], base[j]['ctit'], 2) \
                        and t3[i, j] >= 0.90:
                    uni(i, j, fuerte=False, por_titulo=True, score=0.6 * t3[i, j])

    # --- v4.35: CUERPO IDÉNTICO (vía rápida O(n)) ---
    # Mismo CuerpoEs normalizado => misma noticia aunque el título difiera
    # (el exportador a veces cambia el titular pero conserva el texto).
    # Señal fuerte: no exige puente de título.
    por_hash_cuerpo = defaultdict(list)
    for k, b in enumerate(base):
        if b.get('hash_cuerpo'):
            por_hash_cuerpo[b['hash_cuerpo']].append(k)
    for ks in por_hash_cuerpo.values():
        if len(ks) > 1:
            for a in range(len(ks)):
                for c in range(a + 1, len(ks)):
                    uni(ks[a], ks[c], sin_guarda=True, score=3.0)

    inv = defaultdict(set)
    for j, b in enumerate(base):
        for g in b['g5']:
            inv[g].add(j)

    # --- v4.35: CUERPO CONTENIDO (una noticia dentro de otra) ---
    # El cuerpo más corto (>=200 caracteres) contenido literalmente en el más
    # largo => misma noticia (agregadores que pegan la noticia con encabezado
    # o cola propios). Prefiltro: solo pares que comparten >=3 5-gramas (vía
    # el índice `inv`), para no hacer O(n^2) búsquedas de subcadena.
    for i, b in enumerate(base):
        ti = nz(b['texto'])
        if len(ti) < 200 or len(b['g5']) < MIN_GRAMAS:
            continue
        hits = Counter()
        for g in b['g5']:
            for j in inv.get(g, ()):
                if j != i:
                    hits[j] += 1
        for j, inter in hits.items():
            if j <= i or inter < 3:
                continue
            tj = nz(base[j]['texto'])
            if len(tj) < 200:
                continue
            lo, hi = (ti, tj) if len(ti) <= len(tj) else (tj, ti)
            if len(hi) <= 6 * len(lo) and lo in hi:
                uni(i, j, score=2.0)
    for i, b in enumerate(base):
        if len(b['g5']) < MIN_GRAMAS:
            continue
        hits = Counter()
        for g in b['g5']:
            for j in inv.get(g, ()):
                if j != i:
                    hits[j] += 1
        for j, inter in hits.items():
            if j > i and min(len(b['g5']), len(base[j]['g5'])) >= MIN_GRAMAS and \
                    inter / min(len(b['g5']), len(base[j]['g5'])) >= umbral_cuerpo / 100.0:
                uni(i, j, score=1.0 + inter / min(len(b['g5']), len(base[j]['g5'])))

    # --- bolsa de palabras del CUERPO: mismo hecho con título muy distinto ---
    # Solo se evaluan pares que comparten AL MENOS un 5-gramo (via el indice inv),
    # asi el costo queda cerca de lineal en lugar de O(n^2) en dossiers grandes.
    for i, b in enumerate(base):
        if len(b['g5']) < 8:
            # cuerpos muy cortos usan token_set_ratio del texto plano
            continue
        candidatos = set()
        for g in b['g5']:
            for j in inv.get(g, ()):
                if j != i:
                    candidatos.add(j)
        for j in candidatos:
            if j < i:
                continue
            bj = base[j]
            if len(bj['g5']) < 8:
                continue
            same_g = len(b['g5'] & bj['g5']) / max(1, min(len(b['g5']), len(bj['g5'])))
            # v4.35: cuerpo casi idéntico (>=0.85) agrupa SIN puente de título:
            # igual o similar texto en CuerpoEs, aunque el título sea
            # diferente, puede ser la misma noticia. El puente distintivo de
            # título se conserva para el rango 0.70-0.85 (señal más débil).
            if same_g >= 0.85 or (same_g >= 0.70 and _puente_distintivo(
                    b['ctit'], bj['ctit'], MIN_PALABRAS_TITULO)):
                uni(i, j, score=1.0 + same_g)

    # --- señal de CONTEXTO ANALIZADO: mismo hecho, título y cuerpo distintos ---
    # Se fusionan si comparten >= 6 5-gramas del contexto de marca y el
    # solapamiento sobre el menor supera 0.55. Conservador: boilerplates
    # genéricos no alcanzan ese solapamiento porque los contextos son largos.
    inv_c = defaultdict(set)
    for j, b in enumerate(base):
        for g in b['g5ctx']:
            inv_c[g].add(j)
    for i, b in enumerate(base):
        if len(b['g5ctx']) < 6:
            continue
        hits = Counter()
        for g in b['g5ctx']:
            for j in inv_c.get(g, ()):
                if j != i:
                    hits[j] += 1
        for j, inter in hits.items():
            if j > i:
                den = min(len(b['g5ctx']), len(base[j]['g5ctx']))
                if den >= 6 and inter >= 6 and inter / den >= 0.55:
                    uni(i, j, score=1.0 + inter / den)

    # --- v4.62: misma historia de riesgo con sinónimos (ancla de cuerpo) ---
    # Título y cuerpo distintos, mismo riesgo + mismo grupo + misma ancla
    # (ver _misma_historia_riesgo). Sin ancla no hay unión: es el freno
    # que evita volver a la sobre-agrupación de v4.50.
    # v1.31: en agrupación estricta solo agrupan título, cuerpo o contexto
    # iguales o muy parecidos; las uniones por «ancla» semántica (misma
    # historia de riesgo, mismo evento fechado) se omiten.
    for i, b in enumerate(base if not estricta else []):
        for j in range(i + 1, len(base)):
            if find(i) == find(j):
                continue
            if _misma_historia_riesgo(
                    b['titulo'], b['texto'],
                    base[j]['titulo'], base[j]['texto']):
                uni(i, j, score=0.6)

    # --- v4.63: mismo evento fechado con ancla distintiva ---
    # Mismo patrón que el pase de riesgo: solo une con fecha + bigrama
    # distintivo + palabra titular compartida; sin ancla no hay unión.
    for i, b in enumerate(base if not estricta else []):
        for j in range(i + 1, len(base)):
            if find(i) == find(j):
                continue
            if _mismo_evento(
                    b['titulo'], b['texto'],
                    base[j]['titulo'], base[j]['texto']):
                uni(i, j, score=0.6)

    # --- v4.74: veto textual de las uniones débiles (solo titular) ---
    # Título y CuerpoEs son las columnas clave: si dos notas quedaron
    # unidas solo por palabras del titular y ambas traen un CuerpoEs
    # sustancial que no se parece (coseno TF-IDF < SIM_VETO_CUERPO), no son
    # la misma noticia. Se rehace la unión sin esas aristas; las uniones
    # fuertes (cuerpo idéntico/contenido, 5-gramas de cuerpo o contexto,
    # ancla de riesgo/evento, titular casi copia) se conservan siempre.
    aristas = [(a, b, f) for (a, b), f in fuerza.items()]
    validas = list(aristas)
    if any(not f for _a, _b, f in aristas):
        S = matriz_similitud(
            [texto_noticia(b['titulo'], b['texto']) for b in base],
            excluir=excluir_similitud or ())
        vetadas = 0
        validas = []
        for a, b, fuerte in aristas:
            if not fuerte:
                largos = (len(base[a]['texto']) >= MIN_CUERPO_VETO
                          and len(base[b]['texto']) >= MIN_CUERPO_VETO)
                if largos and S[a, b] < SIM_VETO_CUERPO:
                    vetadas += 1
                    continue
            validas.append((a, b, fuerte))
        if vetadas:
            _ULTIMO_RESUMEN['uniones_titular_vetadas_por_cuerpo'] = vetadas

    # v4.72: uniones definitivas de la más fuerte a la más débil, con la
    # guarda de nombre propio entre BLOQUES (cualquier par de titulares
    # distintos de los dos bloques en conflicto => no se unen).
    for k in range(len(base)):
        par[k] = k
    miembros_de = {k: [k] for k in range(len(base))}
    validas.sort(key=lambda e: (-puntaje.get((e[0], e[1]), 0.0), e[0], e[1]))
    vetadas_bloque = 0

    def _reps_bloque(bloque):
        vistos, out = set(), []
        for x in bloque:
            if base[x]['prop'] and base[x]['titulo'] not in vistos:
                vistos.add(base[x]['titulo'])
                out.append(x)
        return out[:15]

    for a, b, _f in validas:
        ra, rb = find(a), find(b)
        if ra == rb:
            continue
        if (a, b) not in sin_guarda_par and conflicto_entre_bloques(
                [base[x]['titulo'] for x in _reps_bloque(miembros_de[ra])],
                ' '.join(base[x]['texto'][:3000] for x in miembros_de[ra][:6]),
                [base[y]['titulo'] for y in _reps_bloque(miembros_de[rb])],
                ' '.join(base[y]['texto'][:3000] for y in miembros_de[rb][:6]),
                excluir_similitud):
            vetadas_bloque += 1
            continue
        nueva, vieja = min(ra, rb), max(ra, rb)
        par[vieja] = nueva
        miembros_de[nueva] = miembros_de[nueva] + miembros_de.pop(vieja)
    if vetadas_bloque:
        _ULTIMO_RESUMEN['uniones_vetadas_por_nombre_en_bloque'] = vetadas_bloque

    por_raiz = defaultdict(list)
    for k in range(len(base)):
        por_raiz[find(k)].append(k)

    grupos, mapa = [], {}
    for gid, miembros in enumerate(sorted(por_raiz.values(), key=lambda v: -len(v)), 1):
        idxs = [base[k]['idx'] for k in miembros]
        reps = Counter(base[k]['titulo'] for k in miembros)
        rep = reps.most_common(1)[0][0] or base[miembros[0]]['texto'][:120]
        cuerpo = max((base[k]['texto'] for k in miembros), key=len)
        contextos = [str(rows[base[k]['idx']].get('Contexto analizado') or '')
                     for k in miembros]
        contexto = '\n\n'.join(dict.fromkeys(x.strip() for x in contextos if x.strip() and x.strip() != '-'))
        alt = [t for t in sorted(set(base[k]['titulo'] for k in miembros)) if t and t != rep][:3]
        grupos.append({'grupo': gid, 'n': len(idxs), 'idxs': idxs, 'titulo': rep,
                       'titulos_alt': alt, 'texto': cuerpo[:9000],
                       'contexto': contexto[:9000]})
        for i in idxs:
            mapa[i] = gid
    return grupos, mapa


# ============================================================================
# 3. Validador de etiquetas
# ============================================================================
PREP_FIN = {'de', 'del', 'la', 'el', 'los', 'las', 'un', 'una', 'unos', 'unas', 'para', 'en', 'con',
            'por', 'y', 'o', 'a', 'al', 'que', 'su', 'sus', 'sin', 'sobre', 'entre', 'tras', 'ni'}
CONECT = PREP_FIN | {'se', 'lo', 'le', 'les', 'es', 'son', 'como', 'mas', 'más', 'muy'}
# Preposiciones que nunca pueden abrir un TEMA ("Para Carnaval 2027").
PREP_INICIO_TEMA = {'para', 'de', 'del', 'en', 'con', 'por', 'sobre', 'entre', 'tras',
                    'desde', 'hacia', 'segun', 'según', 'sin', 'a', 'al', 'ante'}
VERBOS1 = set("""entregan anuncian avanza avanzan instalan reconocen firman inauguran denuncian alertan
piden exigen rechazan critican senalan señalan aseguran confirman advierten solicitan denunciaron
anunciaron instalaron avanzaron reconocieron inauguraron entregaron logran obtienen reciben presentan
lideran realizan adelantan ejecutan mejoran aumentan disminuyen reducen destinan aprueban celebran
conmemoran rinden posesionan nombran designan ratifican reafirman garantizan benefician participan
visitan recorren supervisan verifican socializan capacitan forman graduan certifican arranca culmina
inicia termina sigue siguen mantiene mantienen trabaja trabajan llevan deja dejan abre abren obtiene
recibe recibio recibieron pidieron exigieron superviso entrego anuncio advirtio aseguro confirmo
denuncio critico lidero presento aprobo celebro conmemoro designo nombro""".split())
RE_VERBO = re.compile(r'(aron|ieron|ió|eó|arán|erán|irán|aba|aban|amos|imos)$')
# Verbos inequívocos que encabezan un rótulo aunque les siga artículo o
# preposición («Tuvo un papel…», «Provoca un amplio duelo…»): la exención
# nexo2 de validar/_empieza_con_verbo existe para homógrafos verbo/sustantivo
# («Entrega de premios»), no para estas formas, que jamás son sustantivo.
# Se excluyen a propósito los ambiguos: 'vino' (vino tinto) y 'genero'
# (género), y 'marca'/'causa' (sustantivos frecuentes en rótulos).
_VERBOS_IRREGULARES = {
    'tuvo', 'fue', 'dio', 'vio', 'hizo', 'puso', 'dijo', 'supo', 'quiso',
    'estuvo', 'pudo', 'anduvo', 'trajo', 'hubo', 'fueron', 'dieron',
    'dijeron', 'trajeron', 'provoca', 'provocan', 'provoco', 'genera',
    'generan',
}
ROTULO_GEN = {
    'gestion gubernamental', 'gestion institucional', 'gestion departamental', 'actividad institucional',
    'actividad gubernamental', 'noticias de la entidad', 'noticias generales', 'temas generales',
    'cobertura informativa', 'panorama regional', 'informacion general', 'actualidad departamental',
    'eventos institucionales', 'otros', 'varios', 'general', 'miscelaneo', 'miscelanea',
}
MARCO = {'noticias', 'informacion', 'información', 'cobertura', 'actualidad', 'eventos', 'actividades',
         'destacados', 'panorama', 'menciones', 'informe'}
FILLER = MARCO | {'importantes', 'relevantes', 'generales', 'varias', 'diversos', 'diversas',
                  'departamental', 'institucional', 'gubernamental', 'regional', 'recientes', 'varios'}


# Fix anti-copia 2026-10-28: palabras genéricas que GENERIC_TITULO no
# cubre en todas sus formas (femenino/plural). Solo se usan para el cotejo
# de casi-identidad, no para cambiar la agrupación.
_GENERICO_COPIA = GENERIC_TITULO | {'toda', 'todas', 'alguna', 'algunas',
                                     'alguno', 'algunos'}


def _contenido_para_copia(s: str) -> List[str]:
    """Palabras de contenido de una frase, en orden, sin nexos ni genéricos.

    No se usan stems: la casi-identidad se mide sobre palabras, para no
    confundir "tienden" con "tendencia" ni otras familias.
    """
    return [w for w in words(s)
            if w not in CONECT and w not in _GENERICO_COPIA]


def _es_copia_casi_identica(sub_tema: str, titulo: str) -> bool:
    """True si el subtema ES el titular (o su recorte casi total).

    Caso real 2026-10-28: título "Todas las empresas tienden a morir -
    CAMBIO COLOMBIA" y subtema "Empresas tienden a morir - CAMBIO
    COLOMBIA": tras quitar genéricos, ambas secuencias de contenido son
    idénticas, pero la igualdad exacta normalizada no lo veía (faltaban
    "Todas las") y la excepción de etiqueta válida de v4.21 lo eximía.
    Regla: identidad de contenido, o subsecuencia en orden que cubra
    >=90% del contenido del título (con >=3 palabras). Una frase nominal
    parcial legítima ("Estado de salud de Yamid Amat" en un titular más
    largo, ~67%) NO se marca: la excepción de v4.21 sigue valiendo para
    ella, pero nunca para la casi-identidad.
    """
    sub = _contenido_para_copia(sub_tema)
    tit = _contenido_para_copia(titulo)
    if not sub or not tit or len(sub) < 3:
        return False
    if sub == tit:
        return True
    if len(sub) < 0.9 * len(tit):
        return False
    # Subsecuencia en orden (recorte casi total, p. ej. quitar la primera
    # o la última palabra de contenido).
    j = 0
    for w in tit:
        if j < len(sub) and w == sub[j]:
            j += 1
    return j == len(sub)


def _quitar_sufijo_medio(sub_tema: str, medios: Sequence[str]) -> str:
    """Quita un sufijo " - <medio>" / " – <medio>" del final del subtema.

    `medios` son los nombres de medio del dossier (columna Medio), no una
    lista fija: un subtema nunca debe llevar el medio, pero el corte solo
    se hace si el sufijo coincide EXACTAMENTE con un medio presente, para
    no romper nombres propios con guion ("Variante Sampués - Segovia").
    """
    s = str(sub_tema or '').strip()
    for m in medios or []:
        nombre = str(m or '').strip()
        if not nombre:
            continue
        nuevo = re.sub(r'\s*[-–—]\s*' + re.escape(nombre) + r'\s*$', '',
                       s, flags=re.I).strip()
        if nuevo and nuevo != s:
            return nuevo
    return s


# v1.34 (pedido del usuario 2026-11-02): un subtema jamás lleva comas ni
# puntos, jamás empieza con pronombre («Ellos, una bebé de dos meses») ni es
# una oración «sujeto + verbo» («Días dejan cinco muertos en el
# suroccidente»). Venían del respaldo que arma el rótulo con el titular o
# una oración del cuerpo, después de la puerta anti-copia.
_PRONOMBRE_INICIAL = {
    'ellos', 'ellas', 'el', 'ella', 'ello', 'esto', 'eso', 'aquello', 'este', 'esta',
    'estos', 'estas', 'ese', 'esa', 'esos', 'esas', 'aquel', 'aquella', 'aquellos',
    'aquellas', 'quien', 'quienes', 'cual', 'cuales', 'lo', 'le', 'les', 'se', 'nos',
    'me', 'te', 'su', 'sus', 'nuestro', 'nuestra', 'nuestros', 'nuestras', 'mi', 'mis',
    'tu', 'tus', 'otro', 'otra', 'otros', 'otras', 'dicho', 'dicha', 'dichos', 'dichas',
    'cuyo', 'cuya', 'cuyos', 'cuyas', 'alguien', 'nadie', 'todos', 'todas', 'ambos',
    'ambas', 'varios', 'varias', 'algunos', 'algunas', 'muchos', 'muchas', 'tambien',
    'ademas', 'luego', 'despues', 'entonces', 'asi', 'aqui', 'alli', 'ahi', 'ya',
}
_PUNTUACION_PAT = re.compile(r'(?<!\d)[.,](?!\d)|[.,]$')


# Verbos de titular frecuentes que VERBOS1 no cubre (solo para detectar
# «sujeto + verbo»; no cambian otras reglas).
_VERBOS_TITULAR = set('''
asume asumen deja dejan pide piden dice dicen llega llegan muere mueren fallece fallecen
matan mata asesinan asesina atacan ataca capturan captura denuncia advierte alerta alertan
revela revelan responde responden niega niegan rechaza acusa acusan anuncia pierde pierden
gana ganan cae caen sube suben baja bajan crece crecen aumenta disminuye propone proponen
busca buscan quiere quieren pone ponen hace hacen tiene tienen va van son es esta estan
pasa pasan cumple cumplen enfrenta enfrentan exige exigen ordena ordenan prohibe prohiben
suspende suspenden cierra cierran amenaza amenazan desaparece desaparecen huyen huye
'''.split())


def _verbo_finito(tok: str) -> bool:
    """Forma verbal conjugada (no sustantivo ni nombre propio)."""
    n = nz(tok)
    conocidos = VERBOS1 | _VERBOS_IRREGULARES | _VERBOS_TITULAR
    if not tok or (tok[:1].isupper() and n not in conocidos):
        return False
    return n in conocidos or (len(n) > 4 and bool(RE_VERBO.search(n)))


def _comas_de_nombre_propio(s: str) -> bool:
    """True si las comas son parte de un nombre propio de programa o campaña
    («Bogotá, mi Ciudad, mi Casa»): no hay puntos y cada tramo tras una coma
    lleva una palabra con mayúscula inicial. «Ellos, una bebé de dos meses»
    no lo es (tramo sin mayúscula y pronombre inicial)."""
    if re.search(r'(?<!\d)\.(?!\d)|\.$', s):
        return False
    tramos = [t.strip() for t in re.split(r'(?<!\d),(?!\d)', s)]
    if len(tramos) < 2 or not tramos[0][:1].isupper():
        return False
    return all(any(w[:1].isupper() for w in t.split()) for t in tramos[1:])


# v4.88: guiones, rayas y viñetas al inicio del subtema.
_INICIO_GUION = re.compile(r'^[\s\-\u2010-\u2015\u2212•·*_~=+>|/\\]+')
# Coma que no es decimal («$42,7 billones» sí se permite: es parte de la cifra).
_COMA_TEXTO = re.compile(r'(?<!\d),|,(?!\d)')
_TOKEN_NUMERO = re.compile(r'^[(\[]?[\d][\d.,:%°ºª$#/\-]*[)\]]?$')


def _problemas_forma_subtema(sub_tema: str) -> List[str]:
    """Problemas de forma que ningún subtema puede tener (v1.34)."""
    s = str(sub_tema or '').strip()
    w = s.split()
    if not w:
        return []
    p = []
    # v4.88 (regla del usuario): NUNCA comas, ni en nombres propios.
    if _COMA_TEXTO.search(s) or (_PUNTUACION_PAT.search(s) and not _comas_de_nombre_propio(s)):
        p.append('puntuacion')
    # v4.88: nunca empieza con número ni con guion o viñeta.
    if _INICIO_GUION.match(s):
        p.append('inicio_guion')
    elif s[:1].isdigit():
        p.append('inicio_numero')
    if nz(w[0].strip('"\'«»“”¡¿')) in _PRONOMBRE_INICIAL:
        p.append('inicio_pronombre')
    if len(w) >= 3 and any(_verbo_finito(t) for t in w[1:3]):
        p.append('clausula_verbal')
    return p


def _reparar_forma_subtema(sub_tema: str) -> str:
    """Intenta convertir un rótulo con mala forma en una frase nominal, sin
    inventar palabras: se queda con el tramo más largo entre comas o puntos,
    quita el pronombre o artículo inicial y, si es una oración «sujeto +
    verbo + complemento», usa el complemento («Días dejan cinco muertos en
    el suroccidente» -> «Cinco muertos en el suroccidente»). '' si no
    queda una frase nominal de al menos 2 palabras."""
    s = str(sub_tema or '').strip()
    if not s:
        return ''
    # v4.88: comas siempre parten (también entre cifras) y se quita el guion inicial.
    tramos = [_INICIO_GUION.sub('', t).strip(' "\'«»“”')
              for t in re.split(r'(?<!\d),|,(?!\d)|(?<!\d)[.;:](?!\d)', s) if t.strip()]
    candidatos = []
    for tr in sorted(tramos, key=lambda x: -len(x.split())):
        w = tr.split()
        # v4.71: también se quitan verbos iniciales («según informó este
        # miércoles» -> sin hecho) y conectores como «según».
        while w and (nz(w[0]) in _PRONOMBRE_INICIAL or nz(w[0]) in _ART_INICIAL
                     or nz(w[0]) in _PREP_INICIO_ETIQUETA or nz(w[0]) == 'segun'
                     or _TOKEN_NUMERO.match(w[0]) or _empieza_con_verbo(w)):
            w = w[1:]
        for k in range(1, min(4, len(w))):
            if _verbo_finito(w[k]):
                w = w[k + 1:]
                while w and (nz(w[0]) in _ART_INICIAL or nz(w[0]) in _PREP_INICIO_ETIQUETA):
                    w = w[1:]
                break
        if len(w) >= 2:
            c = ' '.join(w[:7]).strip(' .,')
            c = c[0].upper() + c[1:]
            if not _problemas_forma_subtema(c) and nz(w[-1]) not in PREP_FIN \
                    and not _empieza_con_verbo(c.split()) \
                    and not _es_subtema_sin_hecho(c):
                candidatos.append(c)
    return candidatos[0] if candidatos else ''


def _es_nombre_de_tema(sub_tema: str) -> bool:
    """v1.30: True si el rótulo es el NOMBRE propio de un proyecto,
    programa, obra o servicio («Metro de Bogotá», «Regiotram del Norte»,
    «Línea 137», «Corredor Verde de la Séptima»): 2 a 6 palabras, empieza
    con mayúscula y cada palabra de contenido va en mayúscula inicial o es
    una cifra. Ese nombre ES el tema de la nota: se repite tal cual en los
    titulares por naturaleza, así que no es copia ni rótulo corto."""
    w = str(sub_tema or '').split()
    if not (2 <= len(w) <= 6) or not w[0][:1].isupper():
        return False
    contenido = [t for t in w if nz(t) not in CONECT]
    if len(contenido) < 2:
        return False
    return all(t[:1].isupper() or t.isdigit() for t in contenido)


_NO_VERBO_O_TILDE = {'domino', 'rococo', 'lando', 'yoyo', 'bebo'}


def _preterito_acentuado(tok) -> bool:
    t = str(tok or '').strip().strip('«»"\'¿¡.,;:()').lower()
    return (len(t) >= 4 and t.endswith('ó') and t.isalpha()
            and nz(t) not in _NO_VERBO_O_TILDE)


_NOMBRES_PILA = {
    'juliana', 'juan', 'maria', 'pedro', 'luis', 'ana', 'carlos', 'sofia',
    'andres', 'camila', 'diego', 'laura', 'felipe', 'valentina', 'sebastian',
    'daniela', 'alejandro', 'isabella', 'santiago', 'mariana', 'ricardo',
    'paola', 'diana', 'jorge', 'natalia', 'mauricio', 'andrea', 'hector',
    'martha', 'marta', 'oscar', 'ivan', 'gloria', 'wilson', 'adriana',
    'nelson', 'liliana', 'edgar', 'beatriz', 'fabio', 'rocio', 'hernan',
    'yolanda', 'german', 'clara', 'alvaro', 'gustavo', 'claudia', 'jose',
    'miguel', 'francisco', 'javier', 'fernando', 'jaime', 'alberto',
    'eduardo', 'manuel', 'antonio', 'sergio', 'gabriel', 'cesar', 'julian',
    'catalina', 'carolina', 'alejandra', 'monica', 'patricia', 'sandra',
    'angela', 'lina', 'luz', 'gina', 'viviana', 'lorena', 'marcela',
    'ximena', 'tatiana', 'johana', 'paula', 'lucia', 'isabel', 'elena',
    'william', 'jhon', 'john', 'david', 'daniel', 'camilo', 'mateo',
    'nicolas', 'esteban', 'ivan', 'rafael', 'ramiro', 'rodrigo', 'enrique',
}


_PALABRAS_NO_NOMBRE = {
    'según', 'segun', 'el', 'la', 'los', 'las', 'para', 'por', 'con', 'y', 'e', 'de', 'del',
    'alcalde', 'mandatario', 'señor', 'senor', 'que', 'como', 'cuando', 'donde', 'pero',
    'también', 'tambien', 'a', 'al', 'en', 'su', 'sus', 'este', 'esta', 'dijo', 'afirmó',
}


def _es_solo_persona(s: str) -> bool:
    """«Ricardo Salazar», «Paola Cárdenas»: 2-4 palabras con mayúscula que
    empiezan con un nombre de pila frecuente y no traen sustantivo común."""
    ws = [w for w in re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+", str(s or ''))
          if nz(w) not in CONECT]
    return (2 <= len(ws) <= 4 and nz(ws[0]) in _NOMBRES_PILA
            and all(w[0].isupper() for w in ws))


_TIEMPO_SIN_HECHO = {
    'fin', 'semana', 'semanas', 'ano', 'anos', 'mes', 'meses', 'dia', 'dias',
    'hoy', 'ayer', 'manana', 'pasado', 'pasada', 'proximo', 'proxima',
    'este', 'esta', 'noche', 'tarde', 'madrugada',
}


_PREP_CIRCUNSTANCIA = {'tras', 'durante', 'desde', 'hasta', 'este', 'esta',
                       'antes', 'despues', 'luego', 'mientras'}


_NOMINALIZA = {
    'lanza': 'Lanzamiento', 'lanzan': 'Lanzamiento', 'lanzo': 'Lanzamiento',
    'anuncia': 'Anuncio', 'anuncian': 'Anuncio', 'anuncio': 'Anuncio',
    'presenta': 'Presentación', 'presentan': 'Presentación', 'presento': 'Presentación',
    'entrega': 'Entrega', 'entregan': 'Entrega', 'entrego': 'Entrega',
    'inaugura': 'Inauguración', 'inauguran': 'Inauguración', 'inauguro': 'Inauguración',
    'firma': 'Firma', 'firman': 'Firma', 'firmo': 'Firma',
    'abre': 'Apertura', 'abren': 'Apertura', 'abrio': 'Apertura',
    'crea': 'Creación', 'crean': 'Creación', 'creo': 'Creación',
    'aprueba': 'Aprobación', 'aprueban': 'Aprobación', 'aprobo': 'Aprobación',
    'denuncia': 'Denuncia', 'denuncian': 'Denuncia', 'denuncio': 'Denuncia',
    'critica': 'Críticas', 'critican': 'Críticas', 'critico': 'Críticas',
    'rechaza': 'Rechazo', 'rechazan': 'Rechazo', 'rechazo': 'Rechazo',
    'capturan': 'Captura', 'captura': 'Captura', 'capturo': 'Captura',
    'conmemora': 'Conmemoración', 'conmemoran': 'Conmemoración',
    'termina': 'Fin', 'terminan': 'Fin', 'finaliza': 'Fin', 'finalizan': 'Fin',
    'inicia': 'Inicio', 'inician': 'Inicio', 'arranca': 'Inicio', 'arrancan': 'Inicio',
    'amplia': 'Ampliación', 'amplian': 'Ampliación',
    'suspende': 'Suspensión', 'suspenden': 'Suspensión',
    'investiga': 'Investigación', 'investigan': 'Investigación',
    'sanciona': 'Sanción', 'sancionan': 'Sanción',
    'convoca': 'Convocatoria', 'convocan': 'Convocatoria',
    'realiza': 'Realización', 'realizan': 'Realización',
    'reconoce': 'Reconocimiento', 'reconocen': 'Reconocimiento',
    'construye': 'Construcción', 'construyen': 'Construcción',
    'implementa': 'Implementación', 'implementan': 'Implementación',
}


_COLA_ATRIBUCION = re.compile(
    r',\s*(?:advierte|advierten|asegura|aseguran|dice|dicen|afirma|afirman|seg[uú]n|revela|'
    r'revelan|alerta|alertan|indica|indican|reporta|reportan|explica|explican|se[ñn]ala|'
    r'se[ñn]alan|denuncia|denuncian|confirma|confirman)\b[^,]*$', re.I)


def _nominalizar_titular(t: str) -> str:
    """«Sujeto + verbo + complemento» → «Sustantivo de + complemento».
    Solo si el verbo está entre la 2ª y la 6ª palabra, el sujeto empieza
    con mayúscula y el complemento tiene 2+ palabras; si no, ''."""
    pals = t.split()
    for k in range(1, min(6, len(pals) - 2)):
        nom = _NOMINALIZA.get(nz(pals[k]))
        if not nom or not pals[0][:1].isupper():
            continue
        if any(nz(w) in _NOMINALIZA for w in pals[:k]):
            return ''
        comp = ' '.join(pals[k + 1:]).strip(' .,;:')
        # «a» personal y contracción: «conmemora a víctimas» → «de víctimas»,
        # «rinde homenaje al alcalde» → «del alcalde».
        comp = re.sub(r'^a\s+', '', comp, flags=re.I)
        comp = re.sub(r'^al\s+', 'el ', comp, flags=re.I)
        if len(comp.split()) < 2:
            return ''
        frase = '%s de %s' % (nom, comp)
        frase = re.sub(r'^(\S+) de el\b', r'\1 del', frase)
        pf = frase.split()
        if len(pf) > MAX_PAL:
            # 1) Cola circunstancial («tras un año», «durante la semana»):
            # se quita si así cabe; el núcleo del hecho va al inicio.
            for c in range(len(pf) - 1, 2, -1):
                if nz(pf[c]) in _PREP_CIRCUNSTANCIA and 3 <= c <= MAX_PAL:
                    pf = pf[:c]
                    break
            frase = ' '.join(pf)
        if len(frase.split()) > MAX_PAL:
            # 2) Sin artículo tras «de»: «Aprobación de la reforma
            # pensional en segundo debate» (8) → «Aprobación de reforma
            # pensional en segundo debate» (7).
            frase = re.sub(r'^(\S+) (?:del|de (?:el|la|los|las|un|una)) ',
                           r'\1 de ', frase)
        return frase if len(frase.split()) <= MAX_PAL else ''
    return ''


def validar(sub_tema, tono, fuentes, min_pal=MIN_PAL, max_pal=MAX_PAL,
            _con_copia=True) -> List[str]:
    """Problemas encontrados. Lista vacia = etiqueta valida. Los avisos 'revisar_anclaje' son blandos.

    v4.21: `copia_titular` solo se marca cuando el subtema NO es ya una
    etiqueta valida por si misma. Que una etiqueta nominal bien formada
    aparezca dentro del titular («Estado de salud de Yamid Amat» en
    «Actualización sobre el estado de salud…») no es pereza del modelo:
    es lo esperado. Sin este filtro, docenas de etiquetas buenas iban a
    la vuelta de reparacion LLM, desperdiciando llamadas y arriesgando
    que el modelo «arregle» lo que estaba bien.
    """
    p = []
    sub_tema = str(sub_tema or '').strip()
    if not sub_tema:
        return ['vacio']
    if re.search(r'[:;|"\'«»—–]', sub_tema):
        p.append('caracter_marcador')
    w = sub_tema.split()
    nombre_tema = _es_nombre_de_tema(sub_tema)
    if len(w) < min_pal and not (nombre_tema and len(w) >= 2):
        p.append('corto(%d)' % len(w))
    if len(w) > max_pal:
        p.append('largo(%d)' % len(w))
    if nz(w[-1]) in PREP_FIN:
        p.append('termina_preposicion')
    prim = nz(w[0])
    nexo2 = len(w) > 1 and nz(w[1]) in PREP_FIN
    if prim in _VERBOS_IRREGULARES or _preterito_acentuado(w[0]) \
            or (not nexo2 and (prim in VERBOS1 or (len(prim) > 4 and RE_VERBO.search(prim)))):
        p.append('verbo_inicial(%s)' % prim)
    if prim in _PREP_INICIO_ETIQUETA:
        p.append('preposicion_inicial')
    if nz(sub_tema) in ROTULO_GEN:
        p.append('rotulo_generico')
    # v4.63: una llamada o una lista de nombres no es un subtema, aunque
    # parezca etiqueta bien formada: se marca como problema duro para que
    # ni la excepción de etiqueta válida ni la puerta final la dejen pasar.
    if _es_subtema_sin_hecho(sub_tema):
        p.append('subtema_sin_hecho')
    toks = [nz(t) for t in w]
    if toks and toks[0] in MARCO and all(t in FILLER for t in toks[1:]):
        p.append('marco_vacio')
    # El subtema no debe recortar el titular en el mismo orden: es reformulación,
    # no copia ("Medicina multimodal y personalizada" ← "La medicina que viene
    # será multimodal y personalizada…"). El titular es fuentes[0].
    titulo = (fuentes or [''])[0] or ''
    # v4.34: identidad total con el titular (normalizada) SIEMPRE es copia,
    # aunque el titular "parezca etiqueta" (nominal corto). La excepción de
    # v4.21 (etiqueta válida que coincide con PARTE del titular) solo vale
    # para solapamiento parcial; el subtema jamás es el titular idéntico.
    # Fix anti-copia 2026-10-28: la casi-identidad (mismo contenido tras
    # quitar genéricos, o recorte >=90% en orden) TAMBIÉN es siempre copia,
    # sin excepción de etiqueta válida. Sin esto, "Empresas tienden a
    # morir - CAMBIO COLOMBIA" pasaba como válida frente a "Todas las
    # empresas tienden a morir - CAMBIO COLOMBIA".
    if _con_copia and titulo and nz(sub_tema) == nz(titulo):
        p.append('copia_titular')
    elif nombre_tema:
        # v1.30: el nombre propio del tema no es recorte del titular.
        pass
    elif _con_copia and titulo and _es_copia_casi_identica(sub_tema, titulo):
        p.append('copia_titular')
    elif _con_copia and titulo and _subtema_trozo_verbatim(sub_tema, titulo):
        # v4.67: trozo verbatim del titular, sin excepción de etiqueta
        # válida (ver _subtema_trozo_verbatim). Caso real 2026-10-30:
        # «Colombia al poner fin a práctica» = cola literal del titular.
        p.append('copia_titular')
    elif _con_copia and _subtema_copia_titular(sub_tema, titulo) \
            and not _es_etiqueta_valida(sub_tema):
        p.append('copia_titular')
    # Vago: solo evento genérico + sujeto genérico, sin objeto distintivo
    # ("Reunión de expertos en crimen").
    if _subtema_vago(sub_tema):
        p.append('subtema_vago')
    p.extend(_problemas_forma_subtema(sub_tema))
    if tono not in TONOS:
        p.append('tono_invalido(%s)' % tono)
    fuente = ' '.join(nz(f) for f in (fuentes or []))
    ft = set(re.findall(r'[a-z0-9ñ]+', fuente))
    fr = {raiz(t) for t in ft}
    faltan = [t for t in toks if len(t) >= 4 and t not in CONECT and t not in ft and raiz(t) not in ft]
    if len(faltan) > 1:
        p.append('revisar_anclaje(%s)' % ','.join(faltan[:4]))
    return p


# ============================================================================
# 3b. Calidad del subtema: anti-copia del titular y anti-vaguedad
# ============================================================================
_VAGO_SUBTEMA = {
    'reunion', 'encuentro', 'evento', 'jornada', 'cita',           # evento genérico
    'experto', 'especialista', 'lider', 'actor', 'representante',  # sujeto genérico
}
# Nombres de evento: el subtema puede (y suele) repetirlos tal cual.
_EVENTO_NOMBRE = {
    'congreso', 'cumbre', 'foro', 'seminario', 'encuentro', 'feria', 'festival',
    'simposio', 'jornada', 'conversatorio', 'concurso', 'premio', 'asamblea',
    'inauguracion', 'lanzamiento', 'presentacion',
}
# 2026-11-09: nombres de programa, plan u operación («Plan Motos y Vehículos
# en Engativá», «Operación Kratos», «Inspecciones de Convivencia y Paz»)
# nombran el hecho: no son una lista de nombres sin hecho. Solo se usa en
# `_es_subtema_sin_hecho` (no cambia la detección de copia del titular).
_PROGRAMA_NOMBRE = {
    'plan', 'programa', 'operacion', 'operativo', 'estrategia', 'proyecto', 'campana',
    'inspeccion', 'inspecciones', 'linea', 'ruta', 'corredor', 'mision', 'mesa',
}


def _subtema_vago(sub_tema: str) -> bool:
    """True si el subtema es solo evento genérico + sujeto genérico.

    "Reunión de expertos en crimen" no dice el asunto; "Cumbre internacional
    de criminología" sí (tiene objeto distintivo).
    """
    toks = [raiz(w) for w in words(sub_tema) if nz(w) not in CONECT]
    if len(toks) < 2:
        return False
    n = sum(1 for w in toks if w in _VAGO_SUBTEMA)
    return n >= 2 and n / len(toks) >= 0.5


def _subtema_trozo_verbatim(sub_tema: str, titulo: str) -> bool:
    """True si el subtema ES un trozo verbatim y contiguo del titular.

    v4.67: la excepción de v4.21 («una etiqueta válida que aparece en el
    titular no es pereza») tragaba recortes literales: «Colombia al poner
    fin a práctica» es la cola exacta del titular y validar() la veía
    como etiqueta válida, así que ni la vuelta de reparación ni la puerta
    final la marcaban. Un trozo contiguo de >=3 palabras de contenido
    SIEMPRE es copia, parezca o no etiqueta válida: el subtema se
    sintetiza del hecho, nunca se recorta del titular. La excepción de
    v4.21 sobrevive solo para el solapamiento NO contiguo (palabras del
    titular en orden con huecos: reformulación genuina, no recorte).
    Los rótulos de <=2 palabras de contenido no se marcan aquí (una
    etiqueta nominal corta comparte palabras con el titular por
    naturaleza: «Feria Laboral»).
    """
    s, t = nz(sub_tema), nz(titulo or '')
    if not s or not t or s not in t:
        return False
    contenido = [w for w in s.split() if w not in CONECT]
    if len(contenido) < 3:
        return False
    # Los nombres de evento se repiten tal cual por naturaleza (misma
    # exención que en _subtema_copia_titular): «Cumbre internacional de
    # criminología» es el nombre del evento, no un recorte perezoso.
    if any(w in _EVENTO_NOMBRE for w in contenido):
        return False
    return True


def _subtema_copia_titular(sub_tema: str, titulo: str) -> bool:
    """True si el subtema recorta el titular conservando el orden.

    "Medicina multimodal y personalizada" ← "La medicina que viene será
    multimodal y personalizada…" es copia; "Desafíos de la criminología con IA"
    ← "Criminología frente a la IA: …nuevos desafíos…" es reformulación válida
    (el orden cambia) y no se marca.
    """
    s, t = nz(sub_tema), nz(titulo or '')
    if not s or not t:
        return False
    sw = [w for w in s.split() if w not in CONECT]
    if any(w in _EVENTO_NOMBRE for w in sw):
        # Los nombres de evento se repiten tal cual por naturaleza
        # ("Cumbre internacional de criminología"); no es copia perezosa.
        return False
    if s in t:
        return True
    if len(sw) < 3:
        return False
    tw = t.split()
    j = 0
    for w in sw:
        while j < len(tw) and tw[j] != w:
            j += 1
        if j >= len(tw):
            return False
        j += 1
    return True


# v4.63: palabras funcionales de llamado (CTA) y deícticos: una frase hecha
# solo con ellas no nombra ningún hecho («Conozca cuándo será», «Así puede
# participar», «Qué llevar»). Caso real Comfenalco 2026-10-29: el modelo
# devolvió la cola de llamado del titular y validar() la dejó pasar porque
# _es_etiqueta_valida la veía como «etiqueta bien formada» (3 palabras, sin
# verbo en VERBOS1, sin marca de titular). Un subtema sin sustantivo del
# hecho no es síntesis: es recorte mediocre, aunque parezca etiqueta.
_LLAMADO_FUNCIONAL = {
    'conozca', 'conozcan', 'conocer', 'vea', 'vean', 'ver', 'sepa', 'sepan',
    'saber', 'enterese', 'enterense', 'descubra', 'descubran', 'mire', 'miren',
    'lea', 'lean', 'revise', 'revisen', 'tenga', 'tengan', 'cuenta',
    'asi', 'esto', 'eso', 'este', 'esta', 'que', 'cuando', 'donde', 'como',
    'cual', 'cuales', 'quien', 'quienes', 'puede', 'pueden', 'podra', 'podran',
    'sera', 'seran', 'fue', 'va', 'van', 'debe', 'deben', 'hay',
    'participar', 'asistir', 'llevar', 'inscribir', 'inscribirse',
    'registrar', 'registrarse', 'detalles', 'detalle', 'informacion',
    'aqui', 'ahi', 'ahora',
}


# Sustantivos que hacen que una frase nombre un hecho aunque el resto
# sean nombres propios («Nacimiento de Gael en Santa Fe»): sin uno de
# estos, una frase de solo nombres propios es una lista, no un subtema.
_SUSTANTIVO_HECHO = {
    # v1.5 (nuevos repos): 'alerta' es sustantivo de hecho (como 'anuncio' o
    # 'convocatoria'): una etiqueta que empieza por ella ("Alertas
    # Defensoría del Pueblo", "Alerta Temprana en Cauca") nombra un hecho y
    # NO es una lista de nombres propios, así que no debe marcarse
    # 'subtema_sin_hecho' ni caer a un marcador genérico en la puerta final.
    'alerta', 'alertas',
    'nacimiento', 'fallecimiento', 'muerte', 'reconocimiento', 'entrega',
    'apertura', 'clausura', 'inauguracion', 'lanzamiento', 'anuncio',
    'designacion', 'nombramiento', 'posesion', 'renuncia', 'destitucion',
    'visita', 'reunion', 'firma', 'acuerdo', 'convenio', 'alianza',
    'inversion', 'donacion', 'construccion', 'remodelacion', 'ampliacion',
    'cierre', 'creacion', 'fundacion', 'celebracion', 'conmemoracion',
    'graduacion', 'premiacion', 'postulacion', 'convocatoria', 'jornada',
    'feria', 'festival', 'congreso', 'foro', 'seminario', 'encuentro',
    'premio', 'concurso', 'asamblea', 'presentacion', 'conversatorio',
    'simposio', 'cumbre',
}


# Meses y días de semana (sin tildes: nz() las quita) + rangos de fecha,
# para la forma (c) de _es_subtema_sin_hecho: solo lugar + fecha.
_MESES_ANIO = {
    'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio',
    'agosto', 'septiembre', 'setiembre', 'octubre', 'noviembre', 'diciembre',
}
_DIAS_SEMANA = {
    'lunes', 'martes', 'miercoles', 'jueves', 'viernes', 'sabado', 'domingo',
}
_RE_RANGO_FECHA = re.compile(r'\b\d+\s*(al|a|/|-)\s*\d+\b|\b\d{1,2}\s+de\b')


def _es_solo_lugar_fecha(s: str, contenido) -> bool:
    """True si el subtema es solo lugar + fecha, sin hecho.

    «Bogotá del 3 al 7 de noviembre» nombra cuándo y dónde, pero no QUÉ:
    quitando funcionales, dígitos y meses/días, no queda ningún
    sustantivo en minúscula, solo nombres de lugar en mayúscula (o nada,
    si es fecha pura). Los dígitos rompían la regla de lista de nombres
    y el mes no se trataba como fecha, así que se colaba como válido.
    No toca etiquetas con hecho («Jornada de vacunación del 3 al 7 de
    noviembre», «Entrega de residuos 3 de noviembre») ni nombres sin
    fecha («Universidad de Atalaya») ni cifras sin fecha («Ruta 66»).
    """
    toks_fecha = set(words(s))
    tiene_fecha = (bool(toks_fecha & _MESES_ANIO)
                   or bool(toks_fecha & _DIAS_SEMANA)
                   or bool(toks_fecha & _TIEMPO_SIN_HECHO)
                   or bool(_RE_RANGO_FECHA.search(nz(s))))
    if not tiene_fecha:
        return False
    if any(w in _EVENTO_NOMBRE for w in contenido):
        return False
    if any(w in _SUSTANTIVO_HECHO for w in contenido):
        return False
    resto = [w for w in re.findall(
        r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]+", s)
        if nz(w) not in CONECT and not w.isdigit()
        and nz(w) not in _MESES_ANIO and nz(w) not in _DIAS_SEMANA
        and nz(w) not in _TIEMPO_SIN_HECHO]
    if not resto:
        return True
    return all((w[0].isupper()
                and (len(w) == 1 or w[1:].islower() or w.isupper()))
               for w in resto)


def _es_subtema_sin_hecho(sub_tema: str) -> bool:
    """True si el subtema no nombra ningún hecho concreto.

    Tres formas, todas sin sustantivo del hecho:
    a) Solo palabras funcionales de llamado («Conozca cuándo será»,
       «Así puede participar», «Qué llevar»).
    b) Solo nombres propios («Comfenalco Valle en Restrepo, Buenaventura
       y Cali»): una lista de nombres sin el hecho (jornadas de empleo).
       Los nombres de evento quedan fuera: si hay un sustantivo de evento
       («Premio Mujer Cafam», «Feria Laboral») sí hay hecho.
    c) Solo lugar + fecha («Bogotá del 3 al 7 de noviembre»): cuándo y
       dónde, sin QUÉ. Los dígitos y el mes no deben romper la regla.
    Una frase con un sustantivo común («Convocatoria laboral en Restrepo»,
    «Estado de salud de Yamid Amat», «Conexión entre educación media y
    superior») NO se marca: la regla no persigue recortes con hecho, solo
    llamadas y listas de nombres.
    """
    s = str(sub_tema or '').strip()
    if not s:
        return False
    contenido = _contenido_para_copia(s)
    if not contenido:
        return False
    if all(w in _LLAMADO_FUNCIONAL for w in contenido):
        return True
    if any(w in _EVENTO_NOMBRE or w in _PROGRAMA_NOMBRE for w in contenido):
        return False
    # Lista de nombres: cada palabra de contenido va en mayúscula inicial
    # (o sigla) en el texto ORIGINAL, sin ningún sustantivo en minúscula.
    # v4.63 (ajuste tras pruebas): dos precisiones para no romper
    # etiquetas válidas: (a) hacen falta al menos 3 nombres — «Universidad
    # de Atalaya» (2) es el tema legítimo de su noticia; (b) si la
    # primera palabra es un sustantivo de hecho («Nacimiento de Gael en
    # Santa Fe»), la frase SÍ nombra un hecho y no es una lista.
    originales = [w for w in re.findall(
        r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]+", s) if nz(w) not in CONECT]
    if (len(originales) >= 3 and contenido
            and contenido[0] not in _SUSTANTIVO_HECHO and all(
            (w[0].isupper() and (len(w) == 1 or w[1:].islower() or w.isupper()))
            for w in originales)):
        return True
    # Sec v1.23 / Def v1.20 (caso real Secretaría 2026-11-01): solo lugar
    # + fecha no es subtema («Bogotá del 3 al 7 de noviembre»): dice
    # cuándo y dónde pero no QUÉ. Los dígitos rompían la regla de lista
    # de nombres y el mes no se trataba como fecha, así que se colaba
    # como válido y llegaba al xlsx final.
    if _es_solo_lugar_fecha(s, contenido):
        return True
    # v4.71: solo el nombre de una persona («Ricardo Salazar»): sin hecho.
    if _es_solo_persona(s):
        return True
    return False


def _es_etiqueta_valida(sub_tema: str) -> bool:
    """True si el subtema ya es una etiqueta tematica valida por si misma,
    sin mirar el titular.

    v4.21: distingue «etiqueta que coincide con (parte de) el titular»
    de «titular copiado como subtema». Reusa validar() con _con_copia=False
    (sin ese flag habria recursion infinita: validar -> _es_etiqueta_valida
    -> validar). Los avisos blandos 'revisar_anclaje' se excluyen porque sin
    fuentes siempre saltarian. Una etiqueta nunca lleva ¡!¿?: un titular
    copiado con interjecciones («¡Atención! …») no es etiqueta valida.
    """
    s = str(sub_tema or '')
    if re.search(r'[¡!¿?]', s):
        return False
    pr = validar(s, 'Neutro', [], _con_copia=False)
    duros = [x for x in pr if not x.startswith('revisar_anclaje')]
    return not duros


# ============================================================================
# 4. Taxonomia de Temas (lista cerrada + propuesta de cubo nuevo especifico)
# ============================================================================
def patron(kw: str) -> str:
    if '(' in kw or '?' in kw:
        return r'(?<![a-z])' + kw
    if kw.endswith('*'):
        return r'(?<![a-z])' + re.escape(nz(kw[:-1])) + r'[a-z]*'
    return r'(?<![a-z])' + re.escape(nz(kw)) + r'(?![a-z])'


GEOGRAFIA_GENERICA = {
    'colombia', 'colombiano', 'colombiana', 'pais', 'nacional', 'region', 'regional',
    'barranquilla', 'cartagena', 'bogota', 'medellin', 'cali', 'sincelejo', 'monteria',
    'valledupar', 'santa marta', 'riohacha', 'soledad', 'atlantico', 'bolivar',
    'sucre', 'cordoba', 'magdalena', 'cesar', 'guajira', 'antioquia', 'bogotá',
}


_GEOGRAFIA_NZ = frozenset(nz(x) for x in GEOGRAFIA_GENERICA)


def _es_geografia(token: str) -> bool:
    # v4.74 (agilidad): el conjunto se normaliza una sola vez (antes en cada
    # llamada: 554 mil veces en una corrida de 200 notas).
    return nz(token) in _GEOGRAFIA_NZ


def tema_de(sub_tema: str, titulo: str, tax: dict):
    """Dos pasadas: manda el sub-tema (sintesis limpia); el titulo solo si parece titular corto."""
    for txt in (nz(sub_tema), nz(titulo) if len(str(titulo or '')) <= 160 else ''):
        if not txt:
            continue
        for r in tax['reglas']:
            for k in r['claves']:
                if _es_geografia(k):
                    continue
                if re.search(patron(k), txt) and _tema_distinto_de_subtema(r['tema'], sub_tema):
                    return r['tema'], k
    return None, None


ARTICULOS = {'el', 'la', 'los', 'las', 'un', 'una', 'unos', 'unas'}
PREP_SINTAXIS = {'de', 'del', 'en', 'para', 'por', 'con', 'sobre', 'a', 'al', 'y', 'e',
                 'entre', 'contra', 'desde', 'sin'}
ADJ_PRENOMINAL = {
    'nuevo', 'nueva', 'nuevos', 'nuevas', 'gran', 'grande', 'grandes', 'alto', 'alta',
    'altos', 'altas', 'primer', 'primera', 'primeros', 'primeras', 'buen', 'buena',
    'buenos', 'buenas', 'mejor', 'mayor', 'menor',
}
ADJETIVOS_TEMA = {
    'escolar', 'juvenil', 'laboral', 'mental', 'social', 'publico', 'publica', 'publicos',
    'publicas', 'rural', 'urbano', 'urbana', 'forestal', 'ambiental', 'nutricional',
    'deportivo', 'deportiva', 'cultural', 'economico', 'economica', 'politico', 'politica',
    'comunitaria', 'comunitario', 'avicola', 'medica', 'medico', 'sanitaria', 'sanitario',
    'educativo', 'educativa', 'tecnologico', 'tecnologica', 'nacional', 'municipal',
    'local', 'internacional', 'familiar', 'industrial', 'comercial', 'alimentaria',
    'alimentario', 'temprana', 'temprano', 'iberoamericano', 'iberoamericana',
    'multimodal', 'personalizada', 'personalizado', 'ciudadana', 'ciudadano',
    'universitario', 'universitaria', 'universitarios', 'universitarias',
    'ecologica', 'ecologico', 'ecologicas', 'ecologicos', 'estudiantil',
    'profesional', 'tecnica', 'tecnico', 'superior', 'inferiores', 'anterior',
    'posterior',
}
_RE_ADJETIVO = re.compile(
    r'(ales|iles|icos|icas|ivos|ivas|osos|osas|entes|antes|bles|al|il|ico|ica|ivo|iva|'
    r'oso|osa|ente|ante|ble)$'
)
# Terminaciones adjetivales que _RE_ADJETIVO no cubre; solo se usan para no
# marcar como "mash" un sustantivo seguido de adjetivos ("urbana", "costeña").
_RE_ADJ_EXTRA = re.compile(r'(ano|ana|ense|ensa|eño|eña|ino|ina)$')
_MARCO_HEAD = MARCO | {'estudio', 'estudios', 'reporte', 'reportes', 'cifra', 'cifras',
                       'balance', 'balances'}


def _capitalizar_etiqueta(s: str) -> str:
    s = sq(s)
    if not s:
        return s
    return s[0].upper() + s[1:]


# Sustantivos que el regex de adjetivos confunde por su terminación
# ("carnaval" termina en -al). Como cabeza de tema son sustantivos plenos:
# "Carnaval de Barranquilla", "Festival de cine".
_SUSTANTIVOS_NO_ADJETIVO = frozenset({
    'carnaval', 'carnavales', 'festival', 'festivales', 'hospital', 'hospitales',
    'canal', 'canales', 'animal', 'animales', 'portal', 'portales',
})


def _es_adjetivo_tematico(tok: str) -> bool:
    t = nz(tok)
    if t in _SUSTANTIVOS_NO_ADJETIVO:
        return False
    if t in ADJ_PRENOMINAL or t in ADJETIVOS_TEMA:
        return True
    return bool(t) and len(t) >= 5 and _RE_ADJETIVO.search(t)


def _token_es_lugar(w: str) -> bool:
    if _es_geografia(w):
        return True
    if not w or nz(w) in CONECT:
        return False
    if w.isupper() and 2 <= len(w) <= 5:
        return False
    return w[0].isupper() and not w.isupper()


def _pp_es_lugar(pp_toks: Sequence[str]) -> bool:
    if not pp_toks:
        return False
    prep = nz(pp_toks[0])
    rest = list(pp_toks[1:])
    i = 0
    while i < len(rest) and nz(rest[i]) in ARTICULOS:
        i += 1
    names = rest[i:]
    if not names:
        return False
    if prep in {'en', 'desde'}:
        return _token_es_lugar(names[0]) or _es_geografia(names[0])
    if prep in {'de', 'del'}:
        return all(_es_geografia(n) or _token_es_lugar(n) for n in names) and any(
            _es_geografia(n) for n in names)
    return False


def _quitar_marco_inicial(frase: str) -> str:
    toks = sq(frase).split()
    if len(toks) >= 4 and nz(toks[0]) in _MARCO_HEAD and nz(toks[1]) in {'sobre', 'de', 'del'}:
        rest = toks[2:]
        if len(rest) >= 2:
            return ' '.join(rest)
    return sq(frase)


def _quitar_cola_lugar(frase: str) -> str:
    toks = sq(frase).split()
    while len(toks) >= 3:
        prep_i = None
        for i in range(len(toks) - 1, 0, -1):
            if nz(toks[i]) in {'en', 'desde', 'de', 'del'} and _pp_es_lugar(toks[i:]):
                prep_i = i
                break
        if prep_i is None or prep_i < 2:
            break
        left = toks[:prep_i]
        if len(left) < 2 or nz(left[-1]) in PREP_FIN:
            break
        toks = left
    return ' '.join(toks)


def _quitar_ultimo_pp(frase: str) -> str:
    toks = sq(frase).split()
    last = None
    for i, t in enumerate(toks):
        if i > 0 and nz(t) in PREP_SINTAXIS:
            last = i
    if last is None or last < 2:
        return sq(frase)
    left = toks[:last]
    if len(left) < 2 or nz(left[-1]) in PREP_FIN:
        return sq(frase)
    return ' '.join(left)


VERBOS_CLAUSULA = VERBOS1 | set("""
hace hacen hacia hacian hizo hicieron
viene vienen vino vinieron
cuida cuidan cuidaba cuidaron
estudia estudian estudio estudiaron estudiar
consigue consiguen conseguir
lleva llevan llevar
va van fue fueron ir
gana ganan gano ganaron
hace visible
es son era eran
esta estan
tiene tienen
queda quedan
pasa pasan
dice dicen
pide piden
pone ponen
quiere quieren
sabe saben
sale salen
sigue siguen
viene
cuida
""".split())
INFINITIVOS_TEMA = set("""
estudiar conseguir hacer venir cuidar llevar ver ir ser estar tener haber
decir dar saber querer llegar pasar deber poner parecer quedar hablar
dejar seguir encontrar llamar pensar salir volver tomar conocer vivir
sentir tratar mirar contar empezar esperar buscar existir entrar trabajar
escribir perder producir ocurrir entender pedir recibir recordar terminar
permitir aparecer comenzar servir sacar necesitar mantener resultar leer
caer cambiar presentar crear abrir considerar oir acabar convertir ganar
formar traer partir morir aceptar realizar suponer comprender lograr
explicar preguntar tocar reconocer alcanzar nacer dirigir correr utilizar
pagar ofrecer descubrir decidir intentar visibilizar
""".split())
PRONOMBRES_BASURA = {
    'quien', 'quienes', 'cual', 'cuales', 'donde', 'adonde', 'cuando',
    'quien', 'quienes',
}
SIGLAS_PROHIBIDAS = {'ia', 'ai'}
EVENTOS_PERSONA = {
    'muerte', 'fallecimiento', 'asesinato', 'homicidio', 'velorio', 'funeral',
    'homenaje', 'deceso',
}
EVENTOS_PUNTUALES = {
    'graduacion', 'grado', 'titulacion', 'diplomado',
}
HECHOS_INCIDENTALES = {'intento', 'intentos', 'caso', 'casos'}
OBJETOS_INCOMPLETOS = {
    'nutricion', 'manejo', 'salud', 'conexion', 'ia',
}
ROTULOS_VAGOS_TEMA = {
    'reunion de expertos', 'reunion de especialistas', 'encuentro de expertos',
    'encuentro de especialistas', 'mesa de expertos', 'panel de expertos',
    'ayuda en salud', 'ayuda de salud', 'reunion de trabajo',
}
RE_INFINITIVO = re.compile(r'(ar|er|ir)$')
NOMBRES_PERSONA_FREQ = {
    'juliana', 'juan', 'maria', 'pedro', 'luis', 'ana', 'carlos', 'sofia',
    'andres', 'camila', 'diego', 'laura', 'felipe', 'valentina', 'sebastian',
    'daniela', 'alejandro', 'isabella', 'santiago', 'mariana',
}


def _es_verbo_clausula(tok: str) -> bool:
    t = nz(tok)
    if not t:
        return False
    if t in VERBOS_CLAUSULA or t in INFINITIVOS_TEMA:
        return True
    if t in ADJETIVOS_TEMA or t in ADJ_PRENOMINAL or t in CONECT:
        return False
    return len(t) > 4 and bool(RE_VERBO.search(t))


def _parece_infinitivo(tok: str) -> bool:
    return nz(tok) in INFINITIVOS_TEMA


def _tema_copia_o_prefijo_titulo(tema: str, titulos: Optional[Sequence[str]]) -> bool:
    """True si el tema es el titular, un near-copy o un prefijo de sus primeras palabras."""
    from rapidfuzz import fuzz
    t = nz(tema)
    if not t:
        return False
    tw = t.split()
    if not tw:
        return False

    def sin_art(toks: List[str]) -> List[str]:
        out = list(toks)
        while out and out[0] in ARTICULOS:
            out = out[1:]
        return out

    def tras_verbo_inicial(toks: List[str]) -> List[str]:
        out = sin_art(toks)
        if out and _parece_verbo_finito(out[0]):
            out = out[1:]
            while out and out[0] in ARTICULOS | {'y', 'e', 'o'}:
                out = out[1:]
        return out

    for tit in titulos or []:
        ntit = nz(tit)
        if not ntit:
            continue
        titw = ntit.split()
        if not titw:
            continue
        if t == ntit:
            return True
        if fuzz.ratio(t, ntit) >= 86:
            return True
        if len(tw) >= 3 and fuzz.token_sort_ratio(t, ntit) >= 92:
            return True
        if len(tw) >= 2 and len(titw) >= len(tw) and titw[:len(tw)] == tw:
            return True
        ta, ti = sin_art(tw), sin_art(titw)
        if len(ta) >= 2 and len(ti) >= len(ta) and ti[:len(ta)] == ta:
            return True
        lead = tras_verbo_inicial(titw)
        if len(ta) >= 2 and len(lead) >= len(ta) and lead[:len(ta)] == ta:
            return True
        # mismas palabras de contenido en la apertura del titular
        def contenido(toks: List[str]) -> List[str]:
            return [x for x in toks if x not in CONECT and x not in ARTICULOS]
        tc, tic = contenido(tw), contenido(titw)
        if len(tc) >= 2 and len(tic) >= len(tc) and tic[:len(tc)] == tc:
            return True
    return False


def _es_etiqueta_tematica_canonica(nombre: str) -> bool:
    """Frases temáticas de la tabla de significado / ejemplos buenos: no son un clip del titular."""
    clave = nz(nombre)
    if clave in {nz(x) for x in TEMAS_EJEMPLO_BUENOS}:
        return True
    reglas = globals().get('_REGLAS_TEMA_SEGURO') or ()
    return any(clave == nz(r[3]) for r in reglas)


def _parece_verbo_finito(tok: str) -> bool:
    """Detecta infinitivo, cláusula y 3ª persona presente de verbos conocidos.

    El gate lingüístico ya usa `_es_verbo_clausula`; este helper es más cubriente
    para el fallback (anuncia/presenta/roban) y no se usa para rechazar temas
    buenos del LLM.
    """
    if _es_verbo_clausula(tok) or _parece_infinitivo(tok):
        return True
    t = nz(tok)
    if t in VERBOS1 or t in VERBOS_CLAUSULA or t in {'roba', 'roban', 'hurtan'}:
        return True
    stems = []
    for v in VERBOS1 | VERBOS_CLAUSULA | INFINITIVOS_TEMA:
        vv = nz(v)
        if len(vv) < 4:
            continue
        if vv.endswith(('ar', 'er', 'ir', 'an', 'en')):
            stems.append(vv[:-2])
        else:
            stems.append(vv)
    for st in stems:
        if len(st) < 4:
            continue
        if t == st or t == st + 'a' or t == st + 'e' or t == st + 'o':
            return True
        if t == st + 'an' or t == st + 'en':
            return True
    return False


def problemas_calidad_tema(nombre: str, permitir_vago: bool = False,
                           titulos: Optional[Sequence[str]] = None) -> List[str]:
    """Problemas duros de un TEMA. Lista vacia = frase nominal tematica completa."""
    p: List[str] = []
    nombre = sq(nombre)
    if not nombre:
        return ['vacio']
    clave = nz(nombre)
    if clave in {nz(x) for x in TEMAS_EJEMPLO_MALOS}:
        p.append('ejemplo_malo_lote')
    if re.search(r'[:;,|"\'«»—–¿?¡!]', nombre):
        p.append('caracter_marcador')
    w = nombre.split()
    if len(w) < TEMA_MIN_PAL:
        p.append('corto(%d)' % len(w))
    if len(w) > TEMA_MAX_PAL:
        p.append('largo(%d)' % len(w))
    if not w:
        return p or ['vacio']
    toks = [nz(t) for t in w]
    if any(len(t) <= 1 and t not in {'a', 'y', 'o', 'e', 'u'} for t in toks):
        p.append('token_truncado')
    if any(t in SIGLAS_PROHIBIDAS for t in toks):
        p.append('sigla_suelta')
    if any(len(t) == 2 and t.isalpha() and t not in CONECT and t not in ARTICULOS
           and t not in {'un', 'al', 'de', 'en', 'el', 'la', 'lo', 'su', 'ya'}
           for t in toks):
        p.append('sigla_o_fragmento')
    if toks[-1] in PREP_FIN:
        p.append('termina_preposicion')
    if toks[0] in PREP_INICIO_TEMA:
        # "Para Carnaval 2027", "De cuidado territorial": el tema no puede
        # ser un sintagma preposicional truncado.
        p.append('empieza_preposicion')
    if toks[0] in PRONOMBRES_BASURA or any(t in PRONOMBRES_BASURA for t in toks):
        p.append('pronombre_basura')
    if _es_verbo_clausula(w[0]) or _parece_infinitivo(w[0]):
        p.append('verbo_inicial(%s)' % toks[0])
    if any(_es_verbo_clausula(t) or _parece_infinitivo(t) for t in w[1:]
           if nz(t) not in CONECT):
        # "Estudiar y conseguir empleo", "Cuidado para llevar"
        if any(_parece_infinitivo(t) for t in w[1:]) or any(
                _es_verbo_clausula(t) for t in w[1:]):
            p.append('clausula_verbal')
    for i, t in enumerate(toks[:-1]):
        if t == 'para' and _parece_infinitivo(w[i + 1]):
            p.append('para_infinitivo')
            break
    if 'entre' in toks:
        after = toks[toks.index('entre') + 1:]
        if 'y' not in after and 'e' not in after:
            p.append('entre_incompleto')
    if toks[-1] in OBJETOS_INCOMPLETOS and not any(
            _es_adjetivo_tematico(x) for x in w[1:]):
        p.append('objeto_incompleto(%s)' % toks[-1])
    if toks[0] in EVENTOS_PERSONA:
        p.append('evento_de_persona')
    if any(t in NOMBRES_PERSONA_FREQ for t in toks):
        p.append('nombre_de_persona')
    if toks[0] in EVENTOS_PUNTUALES:
        p.append('evento_puntual')
    if toks[0] in HECHOS_INCIDENTALES:
        p.append('hecho_incidental')
    if not permitir_vago and (clave in ROTULOS_VAGOS_TEMA or clave in ROTULO_GEN
                              or clave in CUBO_PROHIBIDO):
        p.append('rotulo_vago')
    if (not permitir_vago and len(w) == 3 and toks[0] in {'reunion', 'encuentro', 'mesa', 'panel'}
            and toks[1] in {'de', 'del'} and toks[2] in {'expertos', 'especialistas', 'tecnicos'}):
        p.append('rotulo_vago')
    if toks[0] in MARCO and all(t in FILLER or t in CONECT for t in toks[1:]):
        p.append('marco_vacio')
    contenido_i = [i for i, t in enumerate(toks) if t not in CONECT and t not in ARTICULOS]
    contenido = [toks[i] for i in contenido_i]
    nexos = [t for t in toks if t in PREP_SINTAXIS]
    if not contenido:
        p.append('sin_contenido')
    if contenido and all(_es_adjetivo_tematico(w[i]) for i in contenido_i):
        p.append('solo_adjetivos')
    if contenido and _es_adjetivo_tematico(w[0]) and toks[0] not in ADJ_PRENOMINAL:
        p.append('empieza_por_adjetivo')
    if len(contenido) >= 3 and not nexos:
        # Sustantivo + adjetivos ("Movilidad urbana sostenible") es sintaxis,
        # no un mash de keywords: se acepta si lo que sigue al núcleo son
        # adjetivos (el regex no cubre -ano/-ana, -ense ni -eño/-eña).
        resto = [w[i] for i in contenido_i[1:]]
        if not all(_es_adjetivo_tematico(x) or _RE_ADJ_EXTRA.search(x) for x in resto):
            p.append('mash_keywords')
    if len(contenido) == 2 and not nexos:
        w0, w1 = w[contenido_i[0]], w[contenido_i[1]]
        # "Carnaval 2027", "Elecciones 2026": sustantivo + año no es mash.
        es_ano = bool(re.fullmatch(r'(19|20)\d{2}', w1))
        if not es_ano and not (_es_adjetivo_tematico(w1) or nz(w0) in ADJ_PRENOMINAL):
            p.append('mash_keywords')
    if titulos and _tema_copia_o_prefijo_titulo(nombre, titulos):
        if not _es_etiqueta_tematica_canonica(nombre):
            p.append('copia_titular')
    return p


def tema_frase_natural(nombre: str, permitir_vago: bool = False,
                       titulos: Optional[Sequence[str]] = None) -> bool:
    """True si el tema es una frase nominal tematica COMPLETA, apta para Power BI."""
    return not problemas_calidad_tema(nombre, permitir_vago=permitir_vago, titulos=titulos)


def _tema_en_blanco(valor) -> bool:
    """True si el tema está vacío, None, solo espacios o es un nulo textual."""
    s = sq(valor)
    if not s:
        return True
    return nz(s) in {'nan', 'none', 'null', 'na'}


def _tema_util(valor) -> bool:
    """Tema usable en una fila no duplicada (no blanco y no el marcador '-')."""
    return not _tema_en_blanco(valor) and sq(valor) != '-'


def cubo_valido(nombre, tax, permitir_nuevos=True):
    nombre = sq(nombre)
    if not nombre:
        return None
    n = nz(nombre)
    if n in CUBO_PROHIBIDO or n in ROTULO_GEN:
        return None
    en_lista = next((t for t in tax['temas'] if nz(t) == n), None)
    if en_lista:
        return en_lista
    if not permitir_nuevos or not (TEMA_MIN_PAL <= len(nombre.split()) <= TEMA_MAX_PAL):
        return None
    toks = [t for t in n.split() if t]
    if any(t in META_CUBO for t in toks):
        return None
    if not tema_frase_natural(nombre):
        return None
    contenido = [t for t in toks if t not in CONECT and t not in FILLER and t not in MARCO and len(t) > 3]
    return nombre if contenido else None


def _cubo_mas_cercano(sub_tema: str, titulo: str, tax: dict) -> Optional[str]:
    """Devuelve un cubo relacionado sin fabricar etiquetas."""
    from rapidfuzz import fuzz
    objetivo = {raiz(t) for t in words(sub_tema)
                if t not in CONECT and t not in FILLER and t not in MARCO and len(t) > 3}
    candidatos = []
    for nombre in tax.get('temas', []):
        if nz(nombre) in CUBO_PROHIBIDO or not _tema_distinto_de_subtema(nombre, sub_tema):
            continue
        claves = {raiz(t) for t in words(nombre)
                  if t not in CONECT and t not in FILLER and t not in MARCO and len(t) > 3}
        comun = objetivo & claves
        if comun:
            candidatos.append((len(comun), len(claves), nombre))
    if candidatos:
        return max(candidatos, key=lambda x: (x[0], x[1]))[2]

    # Respaldo semántico sobre la taxonomía existente. No crea un tema nuevo
    # ni usa una etiqueta default: elige el cubo más relacionado con toda la
    # evidencia disponible.
    evidencia = nz('%s %s %s' % (sub_tema, titulo, ' '.join(tax.get('evidencia', []) or [])))
    posibles = []
    for nombre in tax.get('temas', []):
        if nz(nombre) in CUBO_PROHIBIDO or not _tema_distinto_de_subtema(nombre, sub_tema):
            continue
        score = fuzz.token_set_ratio(nz(nombre), evidencia)
        posibles.append((score, nombre))
    return max(posibles, key=lambda x: x[0])[1] if posibles else None



# ============================================================================
# 5. Prompts (rubrica ordenada + ejemplos + contrato JSON)
# ============================================================================
# ============================================================================
# v1.6 (nuevos repos): TIPO y GÉNERO — mecanismo GENÉRICO, activado por
# perfil (campo "clasificar_tipo_genero"). Solo se activa cuando el perfil
# lo pide; con el flag apagado el prompt, la normalización y la salida son
# exactamente los de antes. TIPO describe la relación de la noticia con la
# entidad (no el tipo de medio); GÉNERO describe la forma periodística.
# ============================================================================
TIPOS_VALIDOS = ["Institucional", "Proyectos y programas", "Información general",
                 "Ranking", "Opinión de terceros"]
GENEROS_VALIDOS = ["Noticia", "Opinión", "Entrevista", "Editorial", "Reportaje"]
TIPO_DEFECTO = "Información general"
GENERO_DEFECTO = "Noticia"
REGLAS_TIPO_GENERO = (
    # v1.30: definiciones del usuario (2026-11-02). Antes, la sola
    # intervención del vocero hacía Institucional cualquier nota, aunque
    # anunciara un programa; ahora manda el ASUNTO de la nota.
    "TIPO (tipo de información respecto a la entidad; NO es el tipo de medio). Elige UNO: "
    "«Ranking»: la entidad aparece en un ranking, encuesta de favorabilidad o listado de "
    "posicionamiento (puestos, escalafón, «entre los mejores», aprobación del alcalde). "
    "«Opinión de terceros»: la sustancia de la nota es la opinión, crítica o valoración de "
    "personas que NO hacen parte de la entidad (concejales, expertos, columnistas, gremios, "
    "ciudadanos) acerca de la entidad, el alcalde o el secretario; si quien opina es de la "
    "entidad, no es esto. "
    "«Institucional»: información de la entidad como institución: nombramientos, renuncias o "
    "salidas de funcionarios, presupuesto, ampliación, cambios de sede, estructura, contratación "
    "interna, rendición de cuentas, decisiones o investigaciones sobre la propia entidad o sus "
    "funcionarios. "
    "«Proyectos y programas»: gestión y labores de la entidad hacia la ciudadanía: programas, "
    "proyectos, obras, subsidios, jornadas de acompañamiento, servicios, campañas, anuncios de "
    "inversión o de políticas, aunque los anuncie el alcalde o el secretario. "
    "«Información general»: la nota solo menciona a la entidad, la Alcaldía o el alcalde de "
    "forma referencial o de paso, o no cumple el criterio de otra categoría. "
    "Precedencia: Ranking -> Opinión de terceros -> Institucional -> Proyectos y programas "
    "-> Información general. "
    "GÉNERO (forma periodística): «Entrevista» solo si hay un diálogo claro de preguntas y "
    "respuestas entre dos personas que se alternan (por ejemplo, marcas como «VD: ¿…? / DJ: …» "
    "con preguntas y respuestas sucesivas). «Opinión» solo si es una columna de opinión firmada, "
    "con voz argumentativa del autor; una noticia que cita o recoge la intervención de otra "
    "persona NO es opinión, y una sola declaración o cita tampoco es entrevista. «Editorial» "
    "si es la voz institucional del medio, sin firma de un tercero (sección o URL editorial). "
    "«Reportaje» si es crónica, investigación o especial extenso con estructura narrativa y "
    "varias fuentes, sin diálogo de preguntas y respuestas ni firma de opinión. En cualquier "
    "otro caso, y SIEMPRE que dudes, «Noticia»."
)


def _canon_tipo_genero(valor, validos):
    """Canónico exacto tolerante a mayúsculas/acentos; None si no es válido.

    v1.20: el spec escribe "Programas y proyectos" y el literal
    publicado es "Proyectos y programas": se acepta el orden
    invertido y se mapea al canónico (no se renombra lo publicado).
    """
    v = nz(str(valor or ""))
    if v == nz("Programas y proyectos") and "Proyectos y programas" in validos:
        return "Proyectos y programas"
    for c in validos:
        if nz(c) == v:
            return c
    return None


def aplicar_guardia_genero(grupos, etiquetas):
    """Freno determinista para Entrevista: sin preguntas ni marcas de dos
    interlocutores en el texto del grupo, una Entrevista baja a Noticia.
    Solo baja, nunca sube: el modelo sigue siendo quien detecta el diálogo.
    Devuelve nº de grupos bajados."""
    cambios = 0
    for g in grupos:
        e = etiquetas.get(g.get("grupo")) or {}
        if e.get("genero") != "Entrevista":
            continue
        texto = " ".join([
            str(g.get("titulo") or ""),
            " ".join(g.get("titulos_alt") or []),
            str(g.get("texto") or ""),
            str(g.get("contexto") or ""),
            str(g.get("contexto_marca") or ""),
        ])
        tiene_pregunta = ("?" in texto) or ("¿" in texto)
        marcas = set(re.findall(r"\b[A-ZÁÉÍÓÚÑ]{2,4}:", texto))
        if not tiene_pregunta and len(marcas) < 2:
            e["genero"] = "Noticia"
            cambios += 1
    return cambios


def _quitar_nombre_la_opinion(s: str) -> str:
    """Quita el nombre del diario La Opinión de un texto ya normalizado.

    El nombre contiene "opinion" pero NO es evidencia del género Opinión:
    una nota de laopinion.com o con Sección "La Opinión" no es columna de
    opinión por eso (v1.19, orden del usuario; lo demás se mantiene).
    Se quitan las formas con/sin espacio, con/sin .com y "desopinion",
    que también contiene "opinion" como subcadena. Una sección /opinion/
    genuina o una columna real siguen contando: solo se quita el nombre.
    """
    t = s
    for tok in ('laopinion.com', 'desopinion.com', 'la opinion',
                'laopinion', 'desopinion'):
        t = t.replace(tok, '')
    return t


def aplicar_genero_por_seccion(rows, mapa, etiquetas, km):
    """Rescate de columnas de opinión por la Sección del dossier: si alguna
    fila del grupo trae Sección - Programa con opinión o columna y el grupo
    está como Noticia, pasa a Opinión. Solo rescata omisiones: nunca
    sobrescribe una Entrevista ni una Opinión ya asignadas. El nombre del
    diario La Opinión no cuenta como Opinión (v1.19). Devuelve nº
    de grupos cambiados."""
    sec_col = km.get("seccion_programa", "Sección - Programa") if isinstance(km, dict) else "Sección - Programa"
    filas_por_grupo = defaultdict(list)
    for i, gid in (mapa or {}).items():
        if gid:
            filas_por_grupo[gid].append(i)
    cambios = 0
    for gid, idxs in filas_por_grupo.items():
        e = etiquetas.get(gid) or {}
        if e.get("genero") != "Noticia":
            continue
        for i in idxs:
            if i >= len(rows):
                continue
            sec = _quitar_nombre_la_opinion(nz(str(rows[i].get(sec_col) or rows[i].get("Sección - Programa") or "")))
            # v1.20: Editorial y Reportaje antes que Opinión.
            if "editorial" in sec:
                e["genero"] = "Editorial"
                cambios += 1
                break
            if ("reportaje" in sec or "especial" in sec
                    or "investigacion" in sec or "cronica" in sec):
                e["genero"] = "Reportaje"
                cambios += 1
                break
            if "opinion" in sec or "columna" in sec:
                e["genero"] = "Opinión"
                cambios += 1
                break
    return cambios


_RANKING_TITULO_PAT = re.compile(r'\b(ranking|listado|posicionamiento|escalaf[óo]n)\b', re.IGNORECASE)


def aplicar_tipo_por_ranking(rows, mapa, etiquetas, km, brand, aliases):
    """Rescate TIPO=Ranking (v1.20, solo con flag clasificar_tipo_genero):
    título con ranking/listado/posicionamiento/escalafón + marca/alias
    presente, y tipo actual Información general, pasa a Ranking. Solo
    sube desde Información general: nunca pisa Institucional ni otros
    valores. Devuelve nº de grupos cambiados."""
    actores = [nz(x) for x in [brand] + list(aliases or [])
               if x and len(nz(x)) >= 4]
    if not actores:
        return 0
    filas_por_grupo = defaultdict(list)
    for i, gid in (mapa or {}).items():
        if gid:
            filas_por_grupo[gid].append(i)
    cambios = 0
    for gid, idxs in filas_por_grupo.items():
        e = etiquetas.get(gid) or {}
        if e.get("tipo") != "Información general":
            continue
        for i in idxs:
            if i >= len(rows):
                continue
            titulo = _titulo_fila(rows[i], km) or ""
            nt = nz("%s\n%s" % (titulo, _texto_fila(rows[i], km) or ""))
            if _RANKING_TITULO_PAT.search(titulo) and any(a in nt for a in actores):
                e["tipo"] = "Ranking"
                cambios += 1
                break
    return cambios


def prompt_sistema(cfg: dict) -> str:
    crit = cfg.get('criterio') or list(CRITERIOS_TONO)[0]
    # Criterio personalizado del perfil de cliente: gana sobre el catálogo.
    regla = (cfg.get('criterio_texto') or '').strip() or CRITERIOS_TONO.get(crit) \
        or list(CRITERIOS_TONO.values())[0]
    lineas = [
        'Eres analista senior de monitoreo de medios en Colombia. Etiquetas cada GRUPO de notas',
        '(una nota publicada por varios medios = un grupo) y devuelves JSON.',
        '',
        'MARCA / ENTIDAD OBJETIVO: %s' % (cfg.get('brand') or 'la entidad'),
        'VOCERO(S): %s' % (', '.join(cfg.get('voceros') or []) or 'no definido'),
        'ALIAS Y FORMAS DE NOMBRARLA: %s' % (', '.join(
            (cfg.get('aliases') or []) + (cfg.get('relacionados') or [])) or 'ninguno'),
        '',
        'REGLA DE TONO',
        regla,
        '',
        # v4.85: el tono se decide por el ROL del cliente en la nota (la misma
        # rúbrica del motor Claude Haiku). Si la regla del cliente de arriba
        # nombra un caso, esa regla manda y el rol es el que corresponde a ese tono.
        _rubrica_rol(),
        'Si la REGLA DE TONO del cliente indica otro tono para un caso, usa ese tono y el rol '
        'que corresponde a ese tono.',
        '',
        'REGLA DE SUB-TEMA',
        REGLAS_SUBTEMA,
        ('GUÍA DE SUBTEMAS PARA ESTE CLIENTE: ' + cfg.get('guia_subtema')
         if (cfg.get('guia_subtema') or '').strip() else ''),
        # v4.35: fidelidad — el sub-tema debe corresponder al titular y al
        # contexto literal del grupo (caso real 2026-09-28: «Designación de
        # Vélez» en noticias que no la mencionaban).
        'El sub-tema corresponde al TITULAR y al CONTEXTO LITERAL del grupo: no menciones '
        'personas, cargos con nombre propio ni lugares que no aparezcan en ellos.',
        '',
        'EJEMPLOS YA ETIQUETADOS (imita el criterio, la brevedad y las mayusculas)',
    ]
    # v1.6: TIPO/GÉNERO solo si el perfil lo pide; se inserta antes del
    # encabezado de ejemplos para que quede junto a las demás reglas.
    if cfg.get('clasificar_tipo_genero'):
        idx_ej = lineas.index('EJEMPLOS YA ETIQUETADOS (imita el criterio, la brevedad y las mayusculas)')
        lineas[idx_ej:idx_ej] = ['', 'REGLA DE TIPO Y GÉNERO', REGLAS_TIPO_GENERO]
    # v1.20: tono del distrito (solo si el perfil lo pide): el primer
    # pase LLM ya se acerca; la función determinista corrige lo que desvíe.
    if cfg.get('tono_distrito_positivo'):
        idx_ej = lineas.index('EJEMPLOS YA ETIQUETADOS (imita el criterio, la brevedad y las mayusculas)')
        lineas[idx_ej:idx_ej] = ['', 'REGLA DE TONO DEL DISTRITO: un hecho del distrito para bien (gestión, obra, programa, zona segura, plantación de árboles) sin críticas es Positivo; con críticas al hecho bueno es Neutro.']
    ejemplos = list(EJEMPLOS) + EJEMPLOS_TEMA
    if crit.startswith('Favorabilidad'):
        ejemplos += EJEMPLOS_SECTOR
    for e in ejemplos:
        lineas.append('  TITULAR: %s' % e['titulo'])
        lineas.append('  ->  sub_tema: "%s"  |  tono: %s' % (e['sub_tema'], e['tono']))
    if cfg.get('clasificar_tipo_genero'):
        lineas += [
            '',
            'SALIDA: solo JSON, sin markdown y sin explicaciones:',
            '{"resultados":[{"id":<numero de grupo>,"sub_tema":"<3 a 5 palabras>",'
            '"rol":"gestion|logro|critica|afectacion|equilibrada|referencial",'
            '"tono":"Positivo|Neutro|Negativo",'
            '"tipo":"Institucional|Proyectos y programas|Información general|Ranking|Opinión de terceros",'
            '"genero":"Noticia|Opinión|Entrevista|Editorial|Reportaje"}]}',
            'Un objeto por cada grupo recibido, con su id exacto.',
        ]
    else:
        lineas += [
            '',
            'SALIDA: solo JSON, sin markdown y sin explicaciones:',
            '{"resultados":[{"id":<numero de grupo>,"sub_tema":"<3 a 5 palabras>",'
            '"rol":"gestion|logro|critica|afectacion|equilibrada|referencial",'
            '"tono":"Positivo|Neutro|Negativo"}]}',
            'Un objeto por cada grupo recibido, con su id exacto.',
        ]
    return '\n'.join(lineas)


# ============================================================================
# v4.85 — Motor Luna con las dos guardas del motor Claude Haiku:
#   1. Tono por ROL: Luna declara el papel del cliente en la nota (gestion,
#      logro, critica, afectacion, equilibrada, referencial) y el tono debe
#      corresponder a ese rol; si no, la fila vuelve al modelo con el motivo.
#   2. Validador de subtema de Haiku (3-7 palabras de contenido, sin verbo
#      conjugado, sin copiar titular/contexto, sin la entidad o el vocero como
#      tema): sus motivos van a la vuelta de reparación con el modelo.
# ============================================================================
ROLES_TONO = {
    'gestion': 'Positivo', 'logro': 'Positivo',
    'critica': 'Negativo', 'afectacion': 'Negativo',
    'equilibrada': 'Neutro', 'referencial': 'Neutro',
}


def _rubrica_rol() -> str:
    try:
        import motor_haiku as _mh
        return _mh.RUBRICA_TONO
    except Exception:  # pragma: no cover
        return ('El tono sale del rol del cliente en la nota: gestion y logro = Positivo; '
                'critica y afectacion = Negativo; equilibrada y referencial = Neutro.')


def _rol_canon(v) -> str:
    r = nz(v).replace(' ', '')
    r = {'gestión': 'gestion', 'afectación': 'afectacion', 'crítica': 'critica'}.get(r, r)
    return r if r in ROLES_TONO else ''


# ============================================================================
# v4.86 — Auditor de tono con OpenAI Luna (el mismo del motor Claude Haiku):
# una segunda lectura, en lotes de 20 y en paralelo, de los grupos con tono de
# riesgo (hasta 160 por corrida), con el prompt del auditor de Haiku. Solo se
# aplica un veredicto con tono válido y rol coherente.
# ============================================================================
LOTE_AUDITOR_LUNA = 20
MAX_AUDITOR_LUNA = 160


def auditor_luna_activo(cfg: dict) -> bool:
    """Con Jev, PKL de tono o «Solo Subtema» el tono no lo pone Luna."""
    return bool(cfg.get('auditor_tono', True) and (cfg.get('api_key') or '').strip()
                and not (cfg.get('typesafe_api_key') or '').strip()
                and not cfg.get('_tono_pkl') and cfg.get('columnas_ia') != 'subtema')


def candidatos_tono_luna(cfg: dict, grupos: Sequence[dict], etiquetas: Dict[int, dict]) -> List[dict]:
    """Grupos cuyo tono conviene volver a leer, con el motivo. Sin IA."""
    import motor_haiku as _mh
    terminos = _mh.terminos_cliente(
        cfg.get('brand') or '', (cfg.get('aliases') or []) + (cfg.get('relacionados') or []),
        cfg.get('voceros') or [])
    alarmas = cfg.get('_alarmas_tono') or {}
    dudosos = set(cfg.get('_tono_dudoso_luna') or ())
    tonos_sub: Dict[str, set] = defaultdict(set)
    for g in grupos:
        e = etiquetas.get(g['grupo']) or {}
        if e.get('tono') and e.get('sub_tema'):
            tonos_sub[nz(e['sub_tema'])].add(e['tono'])
    out = []
    for g in grupos:
        e = etiquetas.get(g['grupo']) or {}
        tono = e.get('tono')
        if tono not in TONOS:
            continue
        tit = str(g.get('titulo') or '')
        ctx = str(g.get('contexto_modelo') or g.get('contexto_marca') or g.get('contexto')
                  or g.get('texto') or '')
        motivos, peso = [], 0
        if g['grupo'] in alarmas:
            motivos.append(motivo_alarma(alarmas[g['grupo']]))
            peso = 3
        if g['grupo'] in (cfg.get('_senales_tono') or {}):
            motivos.append(cfg['_senales_tono'][g['grupo']])
            peso = 3
        if g['grupo'] in dudosos:
            motivos.append('el rol y el tono no coincidían')
            peso = 4
        if tono != 'Neutro' and not _mh.menciona_cliente(tit + ' ' + ctx, terminos):
            motivos.append('tono %s sin mención literal del cliente, alias ni voceros' % tono)
            peso = max(peso, 4)
        if len(tonos_sub.get(nz(e.get('sub_tema') or ''), ())) > 1:
            motivos.append('su subtema tiene grupos con tonos distintos')
            peso = max(peso, 3)
        if tono == 'Negativo':
            motivos.append('Negativo: confirma que la crítica o el hecho adverso recae en el cliente')
            peso = max(peso, 2)
        elif tono == 'Positivo' and not _mh.menciona_cliente(tit, terminos):
            motivos.append('Positivo y el cliente no está en el título: confirma que la acción o el '
                           'resultado favorable es suyo y no una mención de paso')
            peso = max(peso, 1)
        if motivos:
            out.append({'id': str(g['grupo']), 'titulo': tit[:220], 'contexto': ctx[:TOPE_CONTEXTO_MODELO],
                        'subtema': e.get('sub_tema') or '', 'tono_actual': tono,
                        'rol_actual': e.get('rol') or '', 'motivos': motivos, '_peso': peso})
    out.sort(key=lambda c: -c['_peso'])
    out = out[:MAX_AUDITOR_LUNA]
    out.sort(key=lambda c: nz(c['subtema']))
    for c in out:
        del c['_peso']
    return out


def auditar_tono_luna(cfg: dict, grupos: Sequence[dict], etiquetas: Dict[int, dict],
                      uso: Optional[dict] = None, workers: int = WORKERS_DEFECTO) -> dict:
    """Devuelve {candidatos, lotes, cambios:[{grupo, de, a, rol, razon}], confirmados,
    error}. No modifica `etiquetas` (corre a la vez que el evaluador de
    agrupación): los cambios se aplican después. Nunca lanza."""
    out = {'candidatos': 0, 'lotes': 0, 'cambios': [], 'confirmados': 0, 'auditados': [], 'error': None}
    try:
        import motor_haiku as _mh
        cands = candidatos_tono_luna(cfg, grupos, etiquetas)
    except Exception as e:  # noqa: BLE001
        out['error'] = '%s: %s' % (type(e).__name__, e)
        return out
    out['candidatos'] = len(cands)
    if not cands:
        return out
    lotes = [cands[i:i + LOTE_AUDITOR_LUNA] for i in range(0, len(cands), LOTE_AUDITOR_LUNA)]
    out['lotes'] = len(lotes)
    cliente = {'marca': cfg.get('brand') or '', 'alias': list(cfg.get('aliases') or []),
               'voceros': list(cfg.get('voceros') or [])}
    crit = ((cfg.get('criterio_texto') or '').strip()
            or str(CRITERIOS_TONO.get(cfg.get('criterio') or '', '') or ''))

    def _uno(chunk):
        pedido: Dict[str, object] = {'cliente': cliente}
        if crit:
            pedido['criterio_tono'] = _mh.limpiar_criterio(crit)
        pedido['filas'] = chunk
        txt = llamar_llm(cfg, [{'role': 'system', 'content': _mh.PROMPT_AUDITOR_TONO},
                               {'role': 'user', 'content': json.dumps(pedido, ensure_ascii=False)}],
                         uso=uso)
        return _json_loose(txt) or {}

    pedidos = {c['id'] for c in cands}
    with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(lotes)))) as ex:
        futs = [ex.submit(_uno, c) for c in lotes]
        for f in futs:
            try:
                data = f.result()
            except Exception as e:  # noqa: BLE001 - un lote que falla no tumba los demás
                out['error'] = '%s: %s' % (type(e).__name__, e)
                continue
            for r in (data.get('resultados') or []) if isinstance(data, dict) else []:
                if not isinstance(r, dict):
                    continue
                fid = str(r.get('id'))
                tono = sq(r.get('tono')).capitalize()
                rol = _rol_canon(r.get('rol'))
                if fid not in pedidos or tono not in TONOS or ROLES_TONO.get(rol) != tono:
                    continue
                pedidos.discard(fid)            # un veredicto por grupo
                try:
                    gid = int(fid)
                except ValueError:
                    continue
                antes = (etiquetas.get(gid) or {}).get('tono')
                out['auditados'].append(gid)
                if antes == tono:
                    out['confirmados'] += 1
                    continue
                out['cambios'].append({'grupo': gid, 'de': antes, 'a': tono, 'rol': rol,
                                       'razon': str(r.get('razon') or '')[:160]})
    return out


def _luna_guardas_activas(cfg: dict) -> Tuple[bool, bool]:
    """(chequear_rol, chequear_forma) para el motor Luna."""
    if not cfg.get('luna_guardas_haiku', True):
        return False, False
    rol = not cfg.get('_tono_pkl') and cfg.get('columnas_ia') != 'subtema'
    return rol, True


def _problemas_luna(cfg: dict, g: dict, e: dict, permitidos: set, terminos: Sequence[str]) -> List[str]:
    """Motivos adicionales (rol↔tono y forma de Haiku) para la reparación Luna."""
    chequear_rol, chequear_forma = _luna_guardas_activas(cfg)
    out: List[str] = []
    try:
        import motor_haiku as _mh
    except Exception:  # pragma: no cover
        return out
    sub = str(e.get('sub_tema') or '').strip()
    if chequear_forma and sub and _mh._simple(sub) not in permitidos:
        ctx = g.get('contexto_marca') or g.get('contexto') or ''
        for m in _mh.problemas_subtema(sub, g.get('titulo') or '', ctx):
            if m.startswith('nombra a la entidad'):
                continue   # se evalúa abajo con los términos de ESTE cliente
            out.append('forma(%s)' % m)
        if terminos and _mh.es_rotulo_de_entidad(sub, terminos):
            out.append('forma(nombra a la entidad o al vocero como tema: escribe el asunto '
                       'concreto de ESTA nota)')
    if chequear_rol:
        rol = e.get('rol') or ''
        tono = e.get('tono') or 'Neutro'
        if rol and ROLES_TONO[rol] != tono:
            out.append("rol_tono(el rol '%s' corresponde a tono %s, no a %s: decide primero el rol "
                       "del cliente en la nota y pon el tono de ese rol)" % (rol, ROLES_TONO[rol], tono))
        elif not rol and tono in ('Positivo', 'Negativo'):
            out.append('rol_tono(falta el rol del cliente: indica el rol y pon el tono que le corresponde)')
    return out


def prompt_lote(grupos_lote: Sequence[dict], candidatos: Sequence[str]) -> str:
    bloques = []
    for g in grupos_lote:
        b = ['GRUPO id=%d (%d menciones)' % (g['grupo'], g['n']),
             'TITULAR: %s' % sq(g['titulo'])[:220]]
        if g.get('titulos_alt'):
            b.append('OTROS TITULARES DEL MISMO GRUPO: %s'
                     % ' // '.join(sq(t)[:120] for t in g['titulos_alt']))
        b.append('CONTEXTO LITERAL DE LA MARCA (fuente para el TONO: como sale la marca/alias/voceros): %s'
                 % sq(g.get('contexto_modelo') or g.get('contexto') or g.get('texto', ''))[:6000])
        # v4.63: el SUBTEMA se sintetiza del hecho principal de la noticia
        # completa, no del parrafo de la marca: enviar el cuerpo (lead) es
        # lo que evita etiquetas de parrafo lateral («Inscripcion
        # empresarial» para una feria de aspirantes, «Torneo de tenis»
        # para un corte de luz) y colas de llamado del titular.
        b.append('CUERPO DE LA NOTICIA (fuente para el SUBTEMA: hecho principal): %s'
                 % sq(g.get('texto') or '')[:2500])
        bloques.append('\n'.join(b))
    msg = '\n\n'.join(bloques)
    msg += ('\n\nRecuerda: el sub_tema de cada grupo debe tener entre 3 y 5 palabras, y solo JSON. '
            'El sub_tema SINTETIZA el hecho PRINCIPAL de la noticia completa (cuerpo) en frase nominal: NUNCA copies '
            'el titular ni su recorte, NUNCA una cola de llamado del titular (conozca cuando/donde/como, '
            'asi puede participar, que llevar), NUNCA una lista de nombres sin el hecho, ni incluyas el nombre del medio (p. ej. un sufijo "- MEDIO").')
    if candidatos:
        msg += ('\n\nCANDIDATOS (sub-temas ya usados; reutiliza el texto exacto si es el mismo hecho):\n'
                + '\n'.join('- %s' % c for c in list(candidatos)[-120:]))
    return msg


def prompt_reparacion(fallos: Sequence[dict]) -> str:
    detalle = []
    hay_rol = False
    for f in fallos:
        _b = ('GRUPO id=%d\nTITULAR: %s\nTEXTO: %s\nSUB-TEMA ACTUAL: "%s"\nPROBLEMAS: %s'
              % (f['grupo'], sq(f['titulo'])[:180], sq(f['texto'])[:450],
                 f['sub_tema'], '; '.join(f['problemas'])))
        # v4.85: para corregir el tono hace falta lo que la nota dice del cliente.
        if any(str(p).startswith('rol_tono') for p in f['problemas']):
            hay_rol = True
            _b += ('\nTONO ACTUAL: %s  |  ROL ACTUAL: %s\nCONTEXTO DE LA MARCA: %s'
                   % (f.get('tono') or '-', f.get('rol') or '-', sq(f.get('contexto') or '')[:1500]))
        detalle.append(_b)
    _rol_txt = ('Si un problema es rol_tono, decide primero el ROL del cliente en la nota '
                '(gestion, logro, critica, afectacion, equilibrada o referencial) y pon el tono de ese '
                'rol: gestion y logro = Positivo; critica y afectacion = Negativo; equilibrada y '
                'referencial = Neutro. Ante la duda, referencial (Neutro).\n') if hay_rol else ''
    return ('Corrige SOLO estos sub-temas. Devuelve el mismo tono salvo que el tono no sea valido\n'
            'o que un problema sea rol_tono.\n' + _rol_txt +
            'Un sub-tema valido tiene 3 a 5 palabras (maximo 7) en frase nominal, no empieza con verbo\n'
            'conjugado, no termina en preposicion y no lleva marcadores ni rotulos vacios. Nunca devuelvas\n'
            'una cola de llamado del titular (conozca cuando/donde/como, asi puede participar, que llevar)\n'
            'ni una lista de nombres sin el hecho: el sub-tema es el hecho principal del TEXTO. Si el problema\n'
            'dice largo(N), recorta a 5 palabras sin perder el hecho. Si dice copia_titular, reformula\n'
            'con tus palabras e incluye el actor o lugar distintivo. Si dice subtema_vago, agrega el\n'
            'objeto o asunto concreto del que se trata.\n\n'
            + '\n\n'.join(detalle)
            + '\n\nResponde UNICAMENTE con {"resultados":[{"id":<grupo>,"sub_tema":"...",'
              '"rol":"gestion|logro|critica|afectacion|equilibrada|referencial","tono":"..."}]}')


def prompt_cubos(pendientes: Sequence[dict], tax: dict, permitir_nuevos: bool) -> str:
    lista = '\n'.join('- %s' % t for t in tax['temas'] if nz(t) not in CUBO_PROHIBIDO)
    extra = ('Si ningun cubo sirve, propón uno NUEVO en 2 a 5 palabras que describa el asunto concreto\n'
             '(por ejemplo "Tramite de pasaportes"). No se acepta un cubo generico.\n'
             if permitir_nuevos else 'No propongas cubos nuevos: elige siempre uno de la lista.\n')
    bloques = ['GRUPO id=%d\nSUB-TEMA: %s\nTITULAR: %s\nCONTEXTO: %s' %
               (p['grupo'], p['sub_tema'], sq(p['titulo'])[:180],
                sq(p.get('contexto') or '')[:5000])
               for p in pendientes]
    return ('Clasificas notas de prensa en cubos tematicos cerrados.\nCubos disponibles:\n%s\n\n%s'
            'Responde UNICAMENTE con {"resultados":[{"id":<grupo>,"cubo":"<nombre del cubo>"}]}\n\n%s'
            % (lista, extra, '\n\n'.join(bloques)))


# ============================================================================
# 6. Capa LLM
# ============================================================================
def _json_loose(txt):
    txt = re.sub(r'^```(?:json)?|```$', '', str(txt or '').strip(), flags=re.M).strip()
    try:
        return json.loads(txt)
    except Exception:
        pass
    m = re.search(r'\{.*\}', txt, flags=re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


def _tono_con_jev(cfg: dict, grupo: dict) -> Optional[str]:
    """Clasifica solo el tono dirigido a la marca, alias o vocero con Jev."""
    api_key = (cfg.get('typesafe_api_key') or '').strip()
    if not api_key:
        return None
    contexto = sq(grupo.get('contexto') or grupo.get('texto') or '')[:9000]
    payload = {
        'model': cfg.get('typesafe_model') or 'jev-latest',
        'state': {
            'marca_objetivo': cfg.get('brand') or 'la entidad objetivo',
            'alias': list(cfg.get('aliases') or []),
            'voceros': list(cfg.get('voceros') or []),
            'titular': sq(grupo.get('titulo') or '')[:500],
            'contexto_literal': contexto,
        },
        'questions': {
            'tono': {
                'type': 'choice',
                'instructions': (
                    'Clasifica exclusivamente el tono expresado sobre la marca, '
                    'sus alias o sus voceros. No clasifiques el tono general de la '
                    'noticia ni un problema que afecte a terceros. Si la marca o '
                    'alias mencionado corresponde a una entidad homónima de otro '
                    'país (el hecho ocurre en otro país y no hay vocero ni '
                    'referencia al cliente), clasifica Neutro: no es la marca objetivo.'
                ),
                'criteria': {
                    'Positivo': 'La marca o vocero realiza, recibe o expresa una acción favorable, beneficio, apoyo, alianza, reconocimiento o logro.',
                    'Negativo': 'Existe crítica, denuncia, reclamo, sanción, acusación, falla o señalamiento dirigido explícitamente a la marca o vocero.',
                    'Neutro': 'La marca o vocero aparece de forma informativa, incidental o sin valoración dirigida.',
                },
            }
        },
    }
    try:
        response = requests.post(
            cfg.get('typesafe_url') or JEV_URL_DEFECTO,
            headers={'Authorization': 'Bearer %s' % api_key, 'Content-Type': 'application/json'},
            json=payload,
            timeout=int(cfg.get('typesafe_timeout', 60)),
        )
        if response.status_code != 200:
            raise RuntimeError('HTTP %s: %s' % (response.status_code, response.text[:250]))
        value = str(response.json().get('answers', {}).get('tono', {}).get('choice') or '').strip().capitalize()
        return value if value in TONOS else None
    except Exception as exc:
        _ULTIMO_RESUMEN.setdefault('errores_jev', []).append(str(exc)[:200])
        return None


def _param_limite(modelo: str) -> str:
    """Nombre del parametro de limite de tokens segun la familia del modelo.

    Los modelos nuevos (GPT-5/6, serie o) rechazan 'max_tokens' con HTTP 400 y
    exigen 'max_completion_tokens'; los anteriores usan 'max_tokens'.
    """
    m = str(modelo or '').strip().lower()
    if re.match(r'^(gpt-[5-9]|o[0-9])', m):
        return 'max_completion_tokens'
    return 'max_tokens'


_SESION_HTTP = None


def _http_post(url, headers, payload, timeout):
    """POST con sesion reutilizada: evita renegociar TLS en cada llamada.

    La sesion (y su pool de conexiones) es segura para uso concurrente desde
    los workers del ThreadPoolExecutor.
    """
    global _SESION_HTTP
    if _SESION_HTTP is None:
        _SESION_HTTP = requests.Session()
    return _SESION_HTTP.post(url, headers=headers, json=payload, timeout=timeout)


def llamar_llm(cfg: dict, mensajes: List[dict], json_mode: bool = True,
               max_tokens: int = 4000, temperatura: float = 0.0, intentos: int = 3,
               uso: Optional[dict] = None) -> str:
    url = (cfg.get('base_url') or BASE_URL_DEFECTO).rstrip('/') + '/chat/completions'
    modelo = cfg.get('model') or MODELO_DEFECTO
    clave_limite = _param_limite(modelo)
    payload = {'model': modelo, 'messages': mensajes,
               'temperature': temperatura, clave_limite: max_tokens}
    if json_mode:
        payload['response_format'] = {'type': 'json_object'}
    cab = {'Authorization': 'Bearer %s' % cfg.get('api_key', ''), 'Content-Type': 'application/json'}
    ultimo = ''
    limite_ajustado = False
    temp_ajustada = False
    for k in range(intentos):
        try:
            r = _http_post(url, cab, payload, cfg.get('timeout', 120))
            if r.status_code in (429, 500, 502, 503):
                ultimo = 'HTTP %s' % r.status_code
                time.sleep(2 + 3 * k)
                continue
            if r.status_code == 400:
                cuerpo = (r.text or '').lower()
                if (not limite_ajustado and 'max_completion_tokens' in cuerpo
                        and clave_limite == 'max_tokens'):
                    # El modelo rechaza max_tokens: autocorregir y reintentar.
                    payload['max_completion_tokens'] = payload.pop('max_tokens')
                    clave_limite = 'max_completion_tokens'
                    limite_ajustado = True
                    ultimo = 'HTTP 400 (max_tokens no soportado; reintentando con max_completion_tokens)'
                    continue
                if (not temp_ajustada and 'temperature' in cuerpo
                        and 'temperature' in payload):
                    # El modelo no acepta temperature distinta del default.
                    payload.pop('temperature', None)
                    temp_ajustada = True
                    ultimo = 'HTTP 400 (temperature no soportada; reintentando sin temperature)'
                    continue
            if r.status_code != 200:
                raise RuntimeError('HTTP %s: %s' % (r.status_code, r.text[:300]))
            data = r.json()
            _sumar_uso(uso, (data.get('usage') or {}).get('prompt_tokens'),
                       (data.get('usage') or {}).get('completion_tokens'))
            return data['choices'][0]['message']['content']
        except requests.RequestException as e:
            ultimo = str(e)[:200]
            time.sleep(2 + 3 * k)
    raise RuntimeError('Fallo la llamada al modelo: %s' % ultimo)


def _normaliza_label(d: dict, ids_lote: Sequence[int], con_tipo_genero: bool = False) -> Dict[int, dict]:
    salida = {}
    for r in (d or {}).get('resultados', []) or []:
        try:
            gid = int(r.get('id'))
        except Exception:
            continue
        if gid in ids_lote:
            tono = sq(r.get('tono')).capitalize()
            e = {'sub_tema': sq(r.get('sub_tema')),
                 'tono': tono if tono in TONOS else 'Neutro'}
            _rol = _rol_canon(r.get('rol'))
            if _rol:
                e['rol'] = _rol
            if con_tipo_genero:
                tip = _canon_tipo_genero(r.get('tipo'), TIPOS_VALIDOS)
                gen = _canon_tipo_genero(r.get('genero'), GENEROS_VALIDOS)
                if tip:
                    e['tipo'] = tip
                if gen:
                    e['genero'] = gen
            salida[gid] = e
    return salida


def _voto_mayoria(por_grupo: List[Dict[int, dict]], ids_lote: Sequence[int]) -> Dict[int, dict]:
    """Combina las pasadas de votacion: gana el tono mas votado (empate -> Neutro) y el sub-tema
    mas repetido (empate -> el mas corto). Reduce el ruido de los modelos pequenos en los casos
    limite: si una nota sale Negativa en una pasada y Neutra en otra, queda Neutra."""
    salida = {}
    for gid in ids_lote:
        tonos = [v[gid]['tono'] for v in por_grupo if gid in v and v[gid].get('tono')]
        subs = [v[gid]['sub_tema'] for v in por_grupo if gid in v and v[gid].get('sub_tema')]
        if not tonos and not subs:
            continue
        c = Counter(tonos)
        top = c.most_common()
        if not top:
            tono = 'Neutro'
        elif len(top) > 1 and top[0][1] == top[1][1]:
            tono = 'Neutro' if 'Neutro' in [top[0][0], top[1][0]] else top[0][0]
        else:
            tono = top[0][0]
        cs = Counter(nz(s) for s in subs)
        if not cs:
            sub = ''
        else:
            maxrep = max(cs.values())
            candidatos = [s for s in subs if cs[nz(s)] == maxrep]
            # En empate gana el MAS LARGO (más específico): es el mismo grupo
            # y el mismo hecho, así que el largo detalla mejor. El empate-corto
            # amplificaba un voto cruzado del modelo (caso Unisimón: un voto
            # ajeno y corto como «Investigación sobre Carnaval 2027» le ganaba
            # a «Creación de la Universidad de Atalaya»). Criterio v4.15.
            sub = max(candidatos, key=len)
        e_out = {'sub_tema': sub, 'tono': tono}
        # v4.85: el rol que acompaña al tono ganador (el más votado entre los
        # coherentes con ese tono; si ninguno lo es, el más votado).
        _roles = [v[gid].get('rol') for v in por_grupo if gid in v and v[gid].get('rol')]
        if _roles:
            _coh = [r for r in _roles if ROLES_TONO.get(r) == tono]
            e_out['rol'] = Counter(_coh or _roles).most_common(1)[0][0]
        for _campo, _validos, _defecto in (('tipo', TIPOS_VALIDOS, TIPO_DEFECTO),
                                           ('genero', GENEROS_VALIDOS, GENERO_DEFECTO)):
            _vals = [v[gid][_campo] for v in por_grupo
                     if gid in v and v[gid].get(_campo) in _validos]
            if _vals:
                _c2 = Counter(_vals)
                _top2 = _c2.most_common()
                e_out[_campo] = (_top2[0][0] if len(_top2) == 1 or _top2[0][1] > _top2[1][1]
                                 else _defecto)
        salida[gid] = e_out
    return salida


def etiquetar_grupos(cfg: dict, grupos: List[dict], progress: Optional[Callable] = None,
                     tam_lote: int = TAM_LOTE_DEFECTO, workers: int = WORKERS_DEFECTO,
                     max_reparaciones: int = 2, votos: int = 2,
                     uso: Optional[dict] = None) -> Dict[int, dict]:
    """Etiqueta todos los grupos: lotes en paralelo -> votacion -> validacion -> reparacion.

    Con `votos=2` cada lote se etiqueta dos veces y se toma la mayoria: los casos limite dejan de
    bailar entre corridas (un empate en el tono cae a Neutro, que es la regla de prudencia).
    La canonizacion de sub-temas se hace despues, de forma determinista, porque los lotes corren
    en paralelo y no ven las etiquetas de los demas mientras trabajan.
    """
    if not grupos:
        return {}
    votos = max(1, int(votos))
    lotes = [grupos[i:i + tam_lote] for i in range(0, len(grupos), tam_lote)]
    etiquetas: Dict[int, dict] = {}
    fallidos: List[int] = []
    hechos = [0]

    def trabajo(lote):
        ids = [g['grupo'] for g in lote]
        sys_msg = [{'role': 'system', 'content': prompt_sistema(cfg)},
                   {'role': 'user', 'content': prompt_lote(lote, [])}]
        for intento in range(2):
            try:
                txt = llamar_llm(cfg, sys_msg, uso=uso)
                labels = _normaliza_label(_json_loose(txt), ids,
                                         con_tipo_genero=bool(cfg.get('clasificar_tipo_genero')))
                if labels:
                    return lote, labels
            except Exception:
                if intento == 1:
                    raise
                time.sleep(2)
        return lote, {}

    # v1.31 (agilidad): la auditoría de tono Jev solo depende del grupo
    # (titular + contexto), no de las etiquetas del modelo: se lanza en
    # paralelo con el etiquetado en vez de esperar a que termine. Mismas
    # llamadas y mismos resultados; solo cambia el tiempo total.
    ex_jev = None
    futs_jev = {}
    if cfg.get('typesafe_api_key'):
        ex_jev = ThreadPoolExecutor(max_workers=max(1, int(workers)))
        futs_jev = {ex_jev.submit(_tono_con_jev, cfg, g): g['grupo'] for g in grupos}

    resultados = []
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        futuros = {}
        for lote in lotes:
            for _v in range(votos):
                futuros[ex.submit(trabajo, lote)] = lote
        for fut in as_completed(futuros):
            lote = futuros[fut]
            try:
                resultados.append(fut.result())
            except Exception as e:
                resultados.append((lote, {'__error__': str(e)[:200]}))
            hechos[0] += len(lote)
            # v4.54: el progreso se emite en CADA lote terminado (antes solo cuando
            # hechos era múltiplo del nº de lotes, así que el reloj del panel en vivo
            # quedaba congelado minutos enteros durante el etiquetado con IA).
            if progress:
                avance = min(1.0, hechos[0] / max(1, len(grupos) * votos))
                progress(min(92, 70 + int(18 * avance)),
                         'Analizando con IA… %d/%d grupos%s'
                         % (min(hechos[0], len(grupos) * votos), len(grupos) * votos,
                            ' (doble verificación)' if votos > 1 else ''))

    con_error = []
    if votos > 1:
        por_lote: Dict[int, List[Dict[int, dict]]] = defaultdict(list)
        for lote, labels in resultados:
            if '__error__' in labels:
                con_error.append(labels['__error__'])
                continue
            por_lote[lote[0]['grupo']].append(labels)
        for lote in lotes:
            comb = _voto_mayoria(por_lote.get(lote[0]['grupo'], []), [g['grupo'] for g in lote])
            for g in lote:
                etiquetas[g['grupo']] = comb.get(g['grupo'], {'sub_tema': '', 'tono': ''})
    else:
        for lote, labels in resultados:
            if '__error__' in labels:
                con_error.append(labels['__error__'])
                labels = {}
            for g in lote:
                etiquetas[g['grupo']] = labels.get(g['grupo'], {'sub_tema': '', 'tono': ''})

    # ---- reparacion secuencial de etiquetas invalidas (segunda vuelta al modelo) ----
    por_grupo = {g['grupo']: g for g in grupos}
    # v4.85: guardas de Haiku (rol↔tono y forma del subtema) en la reparación.
    _permitidos: set = set()
    _terminos: List[str] = []
    try:
        import motor_haiku as _mh_l
        _permitidos = _mh_l.rotulos_permitidos_de(
            cfg.get('guia_subtema') or '',
            [str((r or {}).get('subtema') or '') for r in (cfg.get('subtemas_fijos') or [])
             if isinstance(r, dict)])
        _terminos = _mh_l.terminos_cliente(cfg.get('brand') or '', cfg.get('aliases') or [],
                                           cfg.get('voceros') or [])
    except Exception:  # pragma: no cover
        pass
    _stats_luna = {'rol_tono': 0, 'forma': 0}
    for ronda in range(max_reparaciones):
        fallos = []
        for g in grupos:
            e = etiquetas[g['grupo']]
            if grupos_con_rotulo_fijo({0: e}, cfg.get('rotulos_fijos') or []):
                continue        # rótulo fijo del perfil («Aspirantes Alcaldía»)
            pr = validar(e['sub_tema'], e['tono'],
                         [g['titulo']] + g.get('titulos_alt', []) + [g['texto']])
            duros = [x for x in pr if not x.startswith('revisar_anclaje')]
            extra = _problemas_luna(cfg, g, e, _permitidos, _terminos)
            for _x in extra:
                _stats_luna[_x.split('(')[0]] = _stats_luna.get(_x.split('(')[0], 0) + (ronda == 0)
            if duros or not e['sub_tema'] or extra:
                fallos.append({'grupo': g['grupo'], 'titulo': g['titulo'], 'texto': g['texto'],
                               'contexto': g.get('contexto') or g.get('contexto_marca') or '',
                               'sub_tema': e['sub_tema'], 'tono': e.get('tono') or '',
                               'rol': e.get('rol') or '',
                               'problemas': (duros + extra) or ['vacio']})
        # v4.21: reparacion determinista primero para los problemas mecanicos
        # (titular copiado como subtema, cita o pregunta como etiqueta). Lo
        # que se repara aqui no gasta llamada LLM; el resto sigue a la vuelta
        # de reparacion con el modelo.
        pendientes = []
        for f in fallos:
            base = [p.split('(')[0] for p in f['problemas']]
            if base and all(b in _PROBLEMAS_MECANICOS for b in base):
                nuevo = reparar_subtema_determinista(f['sub_tema'], f['titulo'])
                if nuevo:
                    etiquetas[f['grupo']]['sub_tema'] = nuevo
                    _ULTIMO_RESUMEN['subtemas_reparados_determinista'] = \
                        _ULTIMO_RESUMEN.get('subtemas_reparados_determinista', 0) + 1
                    continue
            pendientes.append(f)
        fallos = pendientes
        if not fallos:
            break
        if progress:
            progress(min(93, 92), 'Reparando %d etiquetas…' % len(fallos))
        def _reparar(trozo):
            try:
                txt = llamar_llm(cfg, [{'role': 'system', 'content': prompt_sistema(cfg)},
                                       {'role': 'user', 'content': prompt_reparacion(trozo)}],
                                 uso=uso)
                return _normaliza_label(_json_loose(txt), [f['grupo'] for f in trozo],
                                         con_tipo_genero=bool(cfg.get('clasificar_tipo_genero')))
            except Exception:
                return {}

        # Los trozos son independientes (cada grupo aparece en uno solo): se
        # reparan en paralelo con los mismos workers. Mismo resultado, menos
        # tiempo cuando hay muchas etiquetas por corregir.
        trozos = [fallos[i:i + 12] for i in range(0, len(fallos), 12)]
        if len(trozos) > 1:
            with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex_rep:
                correcciones = list(ex_rep.map(_reparar, trozos))
        else:
            correcciones = [_reparar(t) for t in trozos]
        for corr in correcciones:
            for gid, v in corr.items():
                if v.get('sub_tema'):
                    # v1.6: no perder tipo/género: la reparación solo devuelve
                    # sub_tema/tono, así que se fusiona sobre la etiqueta vieja.
                    _nuevo = dict(etiquetas.get(gid) or {})
                    _nuevo.update(v)
                    if 'rol' not in v and _nuevo.get('rol') and \
                            ROLES_TONO.get(_nuevo['rol']) != _nuevo.get('tono'):
                        _nuevo.pop('rol', None)
                    etiquetas[gid] = _nuevo

    # v4.85: si tras las vueltas el rol y el tono siguen sin cuadrar, regla de
    # prudencia (la misma de Haiku): ante la duda, Neutro.
    _rol_chk, _ = _luna_guardas_activas(cfg)
    _a_neutro = 0
    if _rol_chk:
        for g in grupos:
            e = etiquetas[g['grupo']]
            if e.get('rol') and e.get('tono') and ROLES_TONO.get(e['rol']) != e['tono'] \
                    and e['tono'] != 'Neutro':
                e['tono'] = 'Neutro'
                _a_neutro += 1
                # v4.86: el auditor de tono de Luna los vuelve a leer.
                cfg.setdefault('_tono_dudoso_luna', set()).add(g['grupo'])
    _ULTIMO_RESUMEN['luna_guardas_haiku'] = {
        'rol_tono_a_revisar': _stats_luna.get('rol_tono', 0),
        'forma_subtema_a_revisar': _stats_luna.get('forma', 0),
        'tono_incoherente_a_neutro': _a_neutro,
    }

    # ---- fallback determinista para lo que quedo vacio: nunca dejamos una fila sin etiqueta ----
    # v4.21: el rótulo se deriva del titular con _subtema_desde_titulo (rótulo
    # honesto y corto) en vez del recorte crudo de 5 palabras, que dejaba
    # medio titular como subtema.
    for g in grupos:
        e = etiquetas[g['grupo']]
        if not e.get('sub_tema'):
            e['sub_tema'] = _subtema_especifico(
                g.get('titulo'),
                [g.get('contexto') or g.get('contexto_marca') or '',
                 g.get('texto') or ''])
            fallidos.append(g['grupo'])
        if not e.get('tono'):
            e['tono'] = 'Neutro'
        if cfg.get('clasificar_tipo_genero'):
            if e.get('tipo') not in TIPOS_VALIDOS:
                e['tipo'] = TIPO_DEFECTO
            if e.get('genero') not in GENEROS_VALIDOS:
                e['genero'] = GENERO_DEFECTO

    # v1.6: guardia determinista de género (freno para Entrevista sin diálogo).
    if cfg.get('clasificar_tipo_genero'):
        aplicar_guardia_genero(grupos, etiquetas)

    # Jev decide el tono aspectual sobre la entidad; el LLM existente conserva
    # la generación de subtema y el resto del flujo.
    if cfg.get('typesafe_api_key'):
        # v1.12/v1.8 (2026-10-31): la auditoría Jev era secuencial (una
        # llamada por grupo) y dominaba el tiempo de 123 notas. Ahora corre
        # en paralelo con los mismos workers; las llamadas y los resultados
        # por grupo son idénticos, y la aplicación sigue en orden de grupo.
        _tonos_jev = {}
        for _fut in as_completed(futs_jev):
            try:
                _tonos_jev[futs_jev[_fut]] = _fut.result()
            except Exception:
                _tonos_jev[futs_jev[_fut]] = None
        if ex_jev is not None:
            ex_jev.shutdown(wait=True)
        for g in grupos:
            tono_jev = _tonos_jev.get(g['grupo'])
            if tono_jev:
                etiquetas[g['grupo']]['tono'] = tono_jev
        _ULTIMO_RESUMEN['motor_tono'] = 'jev'
    else:
        _ULTIMO_RESUMEN['motor_tono'] = 'modelo_configurado'

    _ULTIMO_RESUMEN['grupos'] = len(grupos)
    _ULTIMO_RESUMEN['errores_api'] = con_error[:5]
    _ULTIMO_RESUMEN['grupos_con_fallback'] = fallidos
    return etiquetas


def _contenido_discriminante(s) -> set:
    """v4.74 (agilidad): memorizado; devuelve una copia (el llamador puede
    modificarla). Ver _contenido_discriminante_calc."""
    s = s if isinstance(s, str) else str(s or '')
    if len(s) > _CACHE_TXT_MAX:
        return set(_contenido_discriminante_calc(s))
    return set(_contenido_discriminante_corto(s))


def _contenido_discriminante_calc(s: str) -> frozenset:
    """Tokens de contenido (sin nexos, relleno ni geografía genérica).

    v4.20: los tokens se normalizan por clase de evento («hospitalización»,
    «internación», «ingreso», «uci» → 'salud'; «lanzamiento»/«presentación» →
    'lanzamiento'...) para que las paráfrasis del mismo hecho se reconozcan
    como tal. Los nombres propios siguen discriminando: dos pacientes o dos
    ciudades distintas no se unen aunque compartan clase.
    """
    toks = [w for w in words(s)
            if w not in CONECT and w not in FILLER and w not in MARCO
            and len(w) >= 3 and not _es_geografia(w)]
    r = [raiz(w) for w in toks]
    sal = set()
    usados = set()
    for k in range(len(r) - 1):
        cid = _BIGRAM_CLASE.get((r[k], r[k + 1]))
        if cid:
            sal.add(cid)
            usados.add(k)
            usados.add(k + 1)
    for k, t in enumerate(r):
        if k in usados:
            continue
        sal.add(_CLASE_DE.get(t, _EQUIV_STEMS.get(t, t)))
    return frozenset(sal)


_contenido_discriminante_corto = lru_cache(maxsize=60000)(_contenido_discriminante_calc)


# Familias morfológicas que el stemmer simple no une y sí comparten asunto.
# Es el mecanismo probado (v4.4): se canoniza ANTES de comparar, y el
# clustering usa igualdad exacta. La afinidad por prefijo generaba
# uniones sorpresa ('empleo'~'desempleo', 'medica'~'medicina'...).
_EQUIV_STEMS = {
    'juvenil': 'joven', 'juventud': 'joven', 'jovenes': 'joven',
    'criminalidad': 'crimen', 'criminologia': 'crimen',
    'suicidologia': 'suicidio', 'suicidiologia': 'suicidio',
    'educativo': 'educacion', 'educativa': 'educacion',
}
# Palabras de evento tan genéricas que no prueban asunto común
# ("congreso" aparece en el de criminología, el de psicología y el de suicidología).
GENERICO_NO_UNEN = {
    'congreso', 'internacional', 'nacional', 'evento', 'encuentro', 'jornada',
    'seminario', 'simposio', 'conferencia', 'feria', 'festival', 'reunion', 'cumbre',
}


# ============================================================================
# v4.20: clases de evento (vocabulario de dominio, no de cliente).
#
# Caso real (Fundación Santa Fe, dossier 2026-09-24): la atención a un mismo
# paciente salió con 10+ subtemas («Estado de salud de Yamid Amat»,
# «Hospitalización de Yamid Amat», «Yamid Amat en UCI», «Ingreso a UCI de
# Yamid»...) porque ninguna comparación de cadenas une «hospitalización» con
# «estado de salud». Las clases normalizan paráfrasis del MISMO evento antes
# de comparar: «hospitalización», «internación», «ingreso a UCI» → 'salud'.
# Los nombres propios siguen discriminando: dos pacientes distintos no se
# unen aunque compartan clase. Para clientes de salud esto además garantiza
# «ver los pacientes tratados»: el hecho se agrupa por el paciente.
# ============================================================================
# Clases de evento asistencial separadas por etapa (v4.20): el ingreso a
# clínica, el nacimiento/parto y la cirugía son hechos distintos aunque
# compartan paciente («Ingreso de Lina Tejeiro a clínica» ≠ «Nacimiento de
# Gael en Santa Fe»). «salud» queda como clase genérica para el estado
# clínico general (pronóstico, complicación, tratamiento...).
_CLASES_EVENTO = {
    'salud': (
        'hospitalizacion hospitalizado hospitalizada hospitalizan '
        'internacion internado internada '
        'ingreso ingresado ingresada ingresa ingresan '
        'uci cuidado cuidados intensivo intensivos '
        'salud medico medica '
        'pronostico '
        'complicacion complicaciones '
        'tratamiento tratamientos '
        'consulta diagnostico recuperacion emergencia urgencia urgencias'
    ).split(),
    'nacimiento': (
        'nacimiento nacio nacen parto alumbramiento cesarea'
    ).split(),
    'cirugia': (
        'cirugia operacion operado operada operan'
    ).split(),
    'lanzamiento': (
        'lanzamiento lanzamientos presentacion debut estreno estrenos '
        'revelacion unveiling'
    ).split(),
    'reunion': (
        'reunion reuniones encuentro conversatorio mesa foro foros cumbre '
        'dialogo junta asamblea'
    ).split(),
    'reconocimiento': (
        'reconocimiento premio premios galardon distincion homenaje '
        'condecoracion'
    ).split(),
    'ranking': 'ranking listado listados clasificacion escalafon'.split(),
    'inauguracion': 'inauguracion apertura reapertura inaugura inauguran'.split(),
    'firma': 'firma firmas alianza alianzas convenio acuerdo pacto firman'.split(),
    # v4.62: clases de sinonimia que antes partian un mismo hecho en
    # subtemas distintos. Caso real Unsimón 2026-10-29: la misma historia
    # (riesgo para estudiantes cerca de Unisimón) salía como
    # «Intimidaciones…», «Alerta por engaños…», «Alerta por intentos de
    # secuestro», «Mesa sobre intimidaciones…» y «Alertas por acoso…»
    # porque intimidación/acoso/engaño/secuestro/trata son palabras
    # distintas para el mismo riesgo, y «estudiantes/universitarias»
    # para el mismo grupo. Igual para nombramiento: «Nombramiento del
    # director de Medicina» se partía de su pareja «asumirá la dirección
    # del programa de Medicina» porque nombramiento/asumir y
    # director/dirección no compartían stem. Estas clases SOLO se usan
    # en _contenido_discriminante (comparación de subtemas y guarda de
    # fidelidad) y en el pase de ancla de cuerpo de v4.62; no crean
    # uniones por sí solas en el puente de títulos.
    'riesgo': (
        'acoso acosar acosada acosado acosadas acosados '
        'intimidacion intimidar intimidada intimidado '
        'engano enganar enganada enganado '
        'secuestro secuestrar secuestrado secuestrada '
        'rapto raptar raptada raptado trata persecucion '
        'hostigamiento hostigada hostigado amenaza amenazas'
    ).split(),
    'nombramiento': (
        # Formas flexionadas: raiz() no une 'designación' con
        # 'designada' ni 'nombramiento' con 'nombrado'; sin listarlas,
        # la guarda v4.62 volvía a partir el caso Vélez (v4.35) porque
        # 'designada' no caía en la clase 'nombramiento'.
        'nombramiento designacion designaciones '
        'designada designado designadas designados designa designan '
        'posesion posesionada posesionado posesiono '
        'asume asumir asumira asumio asumen asumiran asumida asumido '
        'nombra nombran nombrado nombrada nombrados nombradas'
    ).split(),
    'direccion': 'director directora direccion direcciones'.split(),
    'estudiantil': (
        # Ojo: raiz() quita 'es' final, así que 'estudiantes' da
        # 'estudiant' y no 'estudiante': hay que listar ambas formas
        # para que singular y plural caigan en la misma clase.
        'estudiante estudiantes universitaria universitario '
        'alumna alumno estudiantil'
    ).split(),
}
# Mapa stem → clase (se normaliza con raiz() igual que el resto de tokens).
_CLASE_DE = {}
for _cid, _pals in _CLASES_EVENTO.items():
    for _pal in _pals:
        _CLASE_DE.setdefault(raiz(_pal), _cid)
del _cid, _pals, _pal
# Bigramas que solo significan evento de salud juntos («reporte» o «parte»
# solos son genéricos: «reporte policial» no es un evento de salud).
_BIGRAM_CLASE = {
    ('reporte', 'medico'): 'salud',
    ('parte', 'medico'): 'salud',
    ('estado', 'salud'): 'salud',
    ('cuidado', 'intensivo'): 'salud',
    ('trabajo', 'parto'): 'salud',
    ('labor', 'parto'): 'salud',
    ('dar', 'luz'): 'salud',
    ('atencion', 'medica'): 'salud',
}
# Condiciones/enfermedades: NO son eventos. Veto para no unir dos atenciones
# distintas del mismo paciente («hospitalizado por fiebre» vs «nacimiento»).
_CONDICION_NO_EVENTO = {
    raiz(p) for p in (
        'epoc cancer diabetes fiebre covid coronavirus infarto tumor tumores '
        'neumonia asma hipertension alzheimer parkinson artritis lupus anemia '
        'bronquitis hepatitis rubeola varicela sarampion'
    ).split()
}


# Modificadores tan genéricos que no prueban asunto común por sí solos
# ("prevención" aparece en suicidio y en delitos tecnológicos; "desafío" en
# criminología y en juventud; "impacto"/"debate" igual). Se excluyen del
# núcleo que une familias; el asunto lo ponen los stems temáticos.
MODIFICADOR_GENERICO_NO_UNE = {
    'prevencion', 'prevenir', 'desafio', 'impacto', 'debate', 'reto',
    'perspectiva', 'analisis', 'balance', 'panorama', 'frente',
}


# Atributos demográficos: describen A QUIÉN, no el asunto. No bastan para unir
# familias en la regla combinada (1 núcleo + 1 evidencia): "jóvenes" une
# desempleo juvenil con suicidio juvenil, que son asuntos distintos.
# Siguen contando en las reglas clásicas de 2+ pares.
ATRIBUTO_DEMOGRAFICO = {
    'joven', 'mujer', 'hombre', 'nino', 'nina', 'adulto', 'adulta',
    'adolescente', 'infantil', 'ninez', 'juventud',
}


# ============================================================================
# v4.62: misma historia de riesgo, contada con sinónimos (pase de ancla).
#
# El puente de títulos y el solapamiento de 5-gramas no ven que
# «intimidaciones», «acoso», «engaños», «secuestro» y «trata» son el mismo
# riesgo cuando el cuerpo lo ancla en la misma persona, el mismo colectivo
# o el mismo lugar. Este pase exige las TRES cosas a la vez, para no
# reabrir la sobre-agrupación de v4.50:
#   1. riesgo (sinónimo de la clase 'riesgo') en título o cuerpo;
#   2. grupo afectado (mujeres / estudiantes / universitarias) en título
#      o cuerpo;
#   3. un ancla específica compartida: un nombre (Barrera, Moreno), un
#      colectivo (Mariposa Púrpura), el modus (desconocidos que abordan)
#      o el lugar exacto (carrera 54, calle 67).
# Un «Lea también» suelto no basta: exige ancla, y la nota de tarifas
# (61652963) queda fuera porque su cuerpo solo trae la línea de
# «Lea también» sin ancla. Tampoco une historias de riesgo distintas:
# sin ancla compartida, dos delitos en la misma ciudad no se juntan.
# ============================================================================
_RIESGO_RAICES = {raiz(w) for w in (
    'acoso acosar acosada acosado intimidacion intimidar intimidada '
    'engano enganar enganada secuestro secuestrar secuestrado secuestrada '
    'rapto raptar raptada trata persecucion hostigamiento amenaza amenazas'
).split()}
_DEMOGRAFICO_RIESGO = {
    'mujer', 'mujeres', 'estudiante', 'estudiantes',
    'universitaria', 'universitarias', 'universitario', 'universitarios',
    'alumna', 'alumnas', 'alumno', 'alumnos',
}
_ANCLA_HISTORIA = {'barrera', 'moreno', 'mariposa', 'purpura',
                   'desconocido', 'desconocidos'}


def _huella_historia_riesgo(titulo: str, texto: str):
    """(riesgo, demográfico, anclas) de una noticia, o None si le falta
    riesgo o demográfico. Los tokens se normalizan con raiz() para que
    «intimidaciones» y «intimidación» cuenten igual."""
    toks = {raiz(w) for w in words(str(titulo or '') + ' ' + str(texto or ''))}
    crudo = set(words(str(titulo or '') + ' ' + str(texto or '')))
    if not (toks & _RIESGO_RAICES):
        return None
    if not (crudo & _DEMOGRAFICO_RIESGO):
        return None
    anclas = set(t for t in _ANCLA_HISTORIA if t in crudo)
    if 'carrera' in crudo and '54' in crudo:
        anclas.add('carrera54')
    if 'calle' in crudo and '67' in crudo:
        anclas.add('calle67')
    return anclas


def _misma_historia_riesgo(tit_a: str, txt_a: str, tit_b: str, txt_b: str) -> bool:
    """True si dos noticias son la misma historia de riesgo anclada."""
    ha = _huella_historia_riesgo(tit_a, txt_a)
    hb = _huella_historia_riesgo(tit_b, txt_b)
    return bool(ha is not None and hb is not None and (ha & hb))


_MESES_ES = {'enero': 1, 'febrero': 2, 'marzo': 3, 'abril': 4, 'mayo': 5,
            'junio': 6, 'julio': 7, 'agosto': 8, 'septiembre': 9,
            'setiembre': 9, 'octubre': 10, 'noviembre': 11, 'diciembre': 12}
# Bigramas de tipo de evento: genéricos, no distinguen un evento de otro
# («feria laboral» la comparten dos ferias distintas). Un ancla de evento
# exige un bigrama DISTINTIVO (nombre del evento o sede), no uno de estos.
_BIGRAMA_GENERICO_EVENTO = {
    ('feria', 'laboral'), ('feria', 'empleo'), ('jornada', 'empleo'),
    ('jornada', 'laboral'), ('convocatoria', 'laboral'), ('feria', 'libro'),
    ('festival', 'cine'), ('encuentro', 'empresarial'), ('evento', 'empresarial'),
}


def _fechas_evento(texto: str) -> set:
    """Fechas (día, mes) mencionadas en título/cuerpo: «4 de noviembre»."""
    out = set()
    for m in re.finditer(
            r'(\d{1,2})\s+(?:de\s+)?(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre)\b',
            nz(texto or '')):
        out.add((int(m.group(1)), _MESES_ES[m.group(2)]))
    return out


def _bigramas_distintivos(texto: str) -> set:
    """Bigramas de palabras de contenido, sin nexos ni genéricos.

    v4.63: se excluyen números y meses: sin esto, la propia fecha
    («4 noviembre») contaba como «bigrama distintivo» y un concierto en
    Cali el mismo día se unía a la feria (falso positivo detectado en
    pruebas). La fecha ya es su propio requisito; el bigrama debe ser
    nombre del evento o sede.
    """
    ws = [w for w in words(texto or '')
          if w not in CONECT and not w.isdigit() and w not in _MESES_ES]
    return {(ws[i], ws[i + 1]) for i in range(len(ws) - 1)
            if (ws[i], ws[i + 1]) not in _BIGRAMA_GENERICO_EVENTO}


def _mismo_evento(tit_a: str, txt_a: str, tit_b: str, txt_b: str) -> bool:
    """True si dos noticias son el mismo evento fechado y anclado.

    Caso real Comfenalco 2026-10-29: cuatro notas sobre la segunda Feria
    Laboral Más Empleos Cali (4 de noviembre, coliseo de Ciudad Córdoba,
    400 vacantes) quedaron en 3 grupos porque los titulares comparten
    pocas palabras («feria/laboral/cali») y los cuerpos son reescrituras.
    El ancla es paramétrica, no de cliente: misma fecha (día+mes) en
    título/cuerpo + un bigrama distintivo compartido en los cuerpos
    (nombre del evento o sede: «más empleos», «ciudad cordoba») + una
    palabra de contenido compartida en los titulares. Sin fecha o sin
    bigrama distintivo no hay unión: dos ferias distintas el mismo día en
    sedes distintas, o el mismo evento en fechas distintas, no se unen.
    """
    fa = _fechas_evento((tit_a or '') + ' ' + (txt_a or ''))
    fb = _fechas_evento((tit_b or '') + ' ' + (txt_b or ''))
    if not (fa & fb):
        return False
    ba = _bigramas_distintivos(txt_a or '')
    bb = _bigramas_distintivos(txt_b or '')
    if not (ba & bb):
        return False
    ta = {w for w in words(tit_a or '') if w not in CONECT}
    tb = {w for w in words(tit_b or '') if w not in CONECT}
    return bool(ta & tb)


def _solapamiento_contexto(a: str, b: str, min_gramas: int = 6) -> float:
    """Solapamiento de 5-gramas entre dos contextos (0.0 si no hay base).

    Mide cuántos pasajes literales comparten: 1.0 = pasajes casi idénticos.
    """
    ga, gb = grams(words(nz(a or '')), 5), grams(words(nz(b or '')), 5)
    if len(ga) < min_gramas or len(gb) < min_gramas:
        return 0.0
    inter = len(ga & gb)
    if inter < min_gramas:
        return 0.0
    return inter / min(len(ga), len(gb))


def _contextos_mismo_hecho(a: str, b: str, umbral: float = 0.55,
                           min_gramas: int = 6) -> bool:
    """True si dos textos de contexto comparten pasajes del mismo hecho.

    Comparación por solapamiento de 5-gramas (orden-sensible): confirma que es
    el mismo hecho contado por dos notas, no solo palabras clave en común.
    """
    return _solapamiento_contexto(a, b, min_gramas) >= umbral


# Solapamiento de contexto que autoriza a un grupo a adoptar el subtema de
# otro aunque la redacción difiera: pasajes casi idénticos (no boilerplate
# parcial). Calibrado: mismo hecho real ≈0.83, boilerplate compartido ≈0.62.
SOLAPAMIENTO_CTX_FUERTE = 0.75


def _puede_adoptar_canon(gi: dict, si: str, gj: dict, sj: str,
                         umbral: int = 80) -> bool:
    """True si el grupo gi puede adoptar el subtema de gj (mismo hecho).

    La unión por señales débiles no basta para renombrar: se exige evidencia
    fuerte y directa entre la pareja — subtemas ya similares, titulares casi
    duplicados, o pasajes de contexto casi idénticos. Caso real Unisimón:
    «La Universidad de Atalaya» no adopta «Investigación sobre Carnaval 2027».
    """
    from rapidfuzz import fuzz
    if _subtemas_mismo_hecho(si, sj):
        return True
    ti, tj = nz(gi.get('titulo')), nz(gj.get('titulo'))
    if ti and tj and fuzz.token_set_ratio(ti, tj) >= umbral:
        wi = {w for w in words(ti) if w not in GENERIC_TITULO}
        wj = {w for w in words(tj) if w not in GENERIC_TITULO}
        if len(wi & wj) >= 2:
            return True
    if _solapamiento_contexto(gi.get('contexto_marca') or '',
                              gj.get('contexto_marca') or '') >= SOLAPAMIENTO_CTX_FUERTE:
        return True
    return False


def _lugares_rotulo(s: str) -> set:
    """v4.89: lugares que nombra un rótulo, normalizados: un lugar conocido
    (geografía) o la palabra con mayúscula que sigue a «en» («…en Chía»)."""
    ws = str(s or '').split()
    out = set()
    for i, w in enumerate(ws):
        w2 = w.strip('.,;:()«»"\'')
        if not w2:
            continue
        if _es_geografia(w2) or (i and nz(ws[i - 1]) == 'en' and w2[:1].isupper()):
            out.add(nz(w2))
    return out - CONECT


def _subtemas_mismo_hecho(a: str, b: str, umbral: float = 0.82) -> bool:
    """True si dos subtemas describen el mismo hecho (no solo el mismo asunto)."""
    from rapidfuzz import fuzz
    na, nb = nz(a), nz(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    # v4.89: un rótulo que nombra un LUGAR que el otro no trae no es el mismo
    # hecho («Becas de enfermería en Medellín» frente a «Becas para
    # estudiantes de enfermería» o «…en Cartagena»): el mismo molde en otra
    # ciudad es otra noticia. Los nombres de persona no cuentan aquí
    # («Fallecimiento de Navarro Wolff» = «…de Antonio Navarro Wolff»).
    la, lb = _lugares_rotulo(a), _lugares_rotulo(b)
    if (la - set(nb.split())) or (lb - set(na.split())):
        return False
    ca, cb = _contenido_discriminante(a), _contenido_discriminante(b)
    if not ca or not cb:
        return fuzz.token_sort_ratio(na, nb) >= umbral * 100
    inter = ca & cb
    union = ca | cb
    jac = len(inter) / max(1, len(union))
    diferencia = ca ^ cb
    contenida = ca <= cb or cb <= ca
    misma_bolsa = len(diferencia) <= 2 and len(inter) >= 2
    if fuzz.token_sort_ratio(na, nb) >= umbral * 100:
        return True
    if contenida and misma_bolsa:
        return True
    if jac >= 0.55 and len(inter) >= 2:
        return True
    if fuzz.token_set_ratio(na, nb) >= 88 and len(inter) >= 2:
        return True
    return False


def canonizar_subtemas(etiquetas: Dict[int, dict], umbral: float = 0.82) -> int:
    """Unifica variantes inequívocas y conserva un texto canónico.

    No basta con que dos cadenas se parezcan: ``Obras en Sincelejo`` y
    ``Obras en Montería`` no son el mismo hecho. Se permite similitud alta o
    contención de tokens cuando la diferencia es pequeña y no introduce una
    ciudad/entidad distinta. El representante es el más frecuente y, en empate,
    el más corto.
    """
    conteo = Counter(nz(e.get('sub_tema')) for e in etiquetas.values() if e.get('sub_tema'))
    if len(conteo) <= 1:
        return 0
    representantes = []
    asignacion = {}
    forma = {nz(e.get('sub_tema')): str(e.get('sub_tema') or '') for e in etiquetas.values()}

    def _nombres(k):
        # v4.89: lugares y nombres propios del rótulo (mayúscula fuera del
        # inicio, o un lugar conocido).
        ws = str(forma.get(k) or '').split()
        return {nz(w) for i, w in enumerate(ws)
                if (i and w[:1].isupper()) or _es_geografia(w)} - CONECT

    for texto, _frecuencia in conteo.most_common():
        destino = None
        for rep in representantes:
            # v4.89: una variante que nombra un lugar o persona que el canon
            # no trae no se reduce a él («Becas de enfermería en Medellín»
            # no pasa a «Becas para estudiantes de enfermería»).
            if _nombres(texto) - set(rep.split()):
                continue
            if _subtemas_mismo_hecho(texto, rep, umbral=umbral):
                destino = rep
                break
        if destino is None:
            representantes.append(texto)
            destino = texto
        asignacion[texto] = destino

    originales = {nz(e.get('sub_tema')): e.get('sub_tema') for e in etiquetas.values()}
    cambios = 0
    for e in etiquetas.values():
        clave = nz(e.get('sub_tema'))
        destino = asignacion.get(clave, clave)
        if destino != clave:
            e['sub_tema'] = originales.get(destino, destino).strip()
            cambios += 1
    return cambios


# ---------------------------------------------------------------------------
# v4.18: reparación de etiquetas ajenas (cruce del modelo entre grupos).
# El etiquetador trabaja por lotes y a veces le pega a un grupo el subtema de
# OTRO grupo del lote («La Universidad de Atalaya» -> «Investigación sobre
# Carnaval 2027»; «La IA y la reconversión laboral» -> «Medicina multimodal y
# personalizada»). Ninguna unificación determinista lo produce: hay que
# detectarlo por coherencia. Criterio: el subtema comparte >=2 palabras
# distintivas (no genéricas) con el TITULAR de otro grupo y <=1 con el
# contenido propio (título+texto+contexto). Ante la duda no se toca nada.
# El grupo afectado vuelve a un rótulo honesto derivado de su propio titular.
# v4.21: interjecciones con las que arrancan muchos titulares y que nunca deben
# quedar en un subtema («¡Atención! …», «Última hora: …»).
_INTERJECCION_TITULAR = re.compile(
    r'^(atenci[oó]n|[úu]ltima hora|urgente|en vivo|lo [úu]ltimo|'
    r'de [úu]ltimo minuto|[úu]ltimo minuto|breaking|exclusivo|exclusiva|'
    r'atentos?)\s*[:!¡,.\-–—]?\s*', re.I)
# Verbo de habla/información en 3a persona del singular: tras recortar un
# titular largo, lo que sigue al verbo es el asunto («…revela detalles del
# nacimiento…» → «detalles del nacimiento…»).
_VERBO_INFO_SING = {
    'revela', 'devela', 'cuenta', 'detalla', 'narra', 'explica', 'anuncia',
    'presenta', 'confirma', 'asegura', 'dice', 'afirma', 'relata', 'describe',
    'muestra', 'entrega', 'revelan', 'cuentan', 'detallan',
}
_CITA_ENVOLVENTE = re.compile(r'^\s*["\'«»“”].*["\'«»“”]\s*$')
_PREP_INICIAL = {
    'para', 'por', 'de', 'del', 'en', 'y', 'e', 'o', 'con', 'sin', 'sobre',
    'entre', 'hacia', 'desde', 'hasta', 'que',
}
# Preposiciones y artículos que nunca pueden abrir un SUBTEMA: un rótulo
# nominal no empieza con circunstancia («Tras la partida…») ni con artículo
# tras recortar («…tuvo un papel…» → «un papel…»). Incluye _PREP_INICIAL
# más las que faltaban ahí (tras, ante, bajo, durante, según, contra, a, al);
# 'segun' va sin tilde porque la comparación usa nz().
_PREP_INICIO_ETIQUETA = _PREP_INICIAL | {
    'tras', 'ante', 'bajo', 'durante', 'segun', 'contra', 'a', 'al',
}
_ART_INICIAL = {'el', 'la', 'los', 'las', 'un', 'una', 'unos', 'unas'}


def _empieza_con_verbo(pals) -> bool:
    """True si la primera palabra es verbo conjugado (misma regla que validar)."""
    if not pals:
        return False
    prim = nz(pals[0])
    nexo2 = len(pals) > 1 and nz(pals[1]) in PREP_FIN
    return bool(prim in _VERBOS_IRREGULARES or _preterito_acentuado(pals[0]) or
                (not nexo2 and (prim in VERBOS1 or
                                (len(prim) > 4 and RE_VERBO.search(prim)))))


def _es_frase_destacada(ultimo: str, primero: str) -> bool:
    """True si el segmento tras ':' parece frase destacada y el previo, el hecho.

    v4.21: «Lina Tejeiro revela detalles del nacimiento de su hijo Gael:
    Septiembre era el momento perfecto» — el destacado es corto y sin clase
    de evento; el hecho es sustancialmente más largo y sí tiene clase.
    Sin esta regla, dos titulares casi idénticos (con y sin comillas) tomaban
    segmentos distintos y quedaban con subtema inconsistente.
    """
    wu, wp = ultimo.split(), primero.split()
    return (len(wu) <= 6 and len(wp) >= 2 * len(wu)
            and not _clases_de_texto(ultimo) and bool(_clases_de_texto(primero)))


def _subtema_desde_titulo(titulo: str) -> str:
    """Rótulo de emergencia a partir del propio titular (nunca inventado).

    v4.21: además del recorte honesto, limpia marcas de titular-noticia que
    nunca pertenecen a una etiqueta: interjecciones («¡Atención!»), signos
    «¡!¿?» en los bordes y comillas envolventes. Si el segmento tras los dos
    puntos es una cita («…: "Septiembre era el momento perfecto"»), el hecho
    está en el segmento previo y se prefiere ese. Tras recortar a 7 palabras
    también se quitan verbos iniciales («revela detalles…» → «detalles…»).
    """
    t = sq(titulo or '').strip()
    if not t:
        return ''
    # v4.21: titular-pregunta («¿Cuántos años tiene…? Inició en la radio…»):
    # las oraciones-pregunta no aportan el hecho; se eliminan y se conserva
    # el contenido declarativo.
    if '?' in t or '¿' in t:
        t = re.sub(r'¿[^?¿]*\?', ' ', t)
        t = t.replace('¿', ' ').replace('?', ' ')
        t = re.sub(r'\s+', ' ', t).strip(' .')
        if not t:
            return ''
    # Titular en dos partes («…: así fue el ascenso político de X»): el hecho
    # suele estar después de los dos puntos… salvo que ese segmento sea una
    # cita destacada; entonces el hecho está antes («Lina Tejeiro revela…:
    # "Septiembre era el momento perfecto"»).
    if ':' in t:
        segs = [s.strip() for s in t.split(':') if s.strip()]
        if segs:
            ultimo = segs[-1]
            if _CITA_ENVOLVENTE.match(ultimo):
                previos = [s for s in segs[:-1]
                           if not _CITA_ENVOLVENTE.match(s)]
                t = previos[0] if previos else ultimo
            elif len(segs) > 1 and _es_frase_destacada(ultimo, segs[0]):
                t = segs[0]
            elif _es_subtema_sin_hecho(ultimo) or _COLA_LLAMADO.match(ultimo):
                # v4.63: la cola tras ':' es una llamada («conozca cuándo
                # será») o una lista de nombres, no el hecho: el hecho
                # está en el segmento previo, no en la invitación a leer.
                t = segs[0]
            else:
                t = ultimo
    t = t.strip('"\'«»“”').strip()
    t = re.sub(r'^[¡!¿?]+', '', t).strip()
    t = _INTERJECCION_TITULAR.sub('', t).strip()
    t = re.sub(r'[¡!¿?]+$', '', t).strip()
    if not t:
        return ''
    t = re.sub(r'^(as[ií]\s+fue\s+el|as[ií]\s+fue\s+la|esto\s+es\s+lo\s+que)\s+',
               '', t, flags=re.I).strip()
    t = re.sub(r'^(el|la|los|las|un|una)\s+', '', t, flags=re.I).strip()
    _nom = _nominalizar_titular(t)
    if _nom:
        t = _nom
    pals = t.split()
    if len(pals) > 7:
        # v4.72: antes de recortar, se quitan las colas que no son el hecho:
        # la atribución («…, advierte la Fundación Santa Fe») y la segunda
        # oración coordinada («…baja 15 % y crece la lista de espera»: el
        # hecho es la primera). Recortar a las últimas 7 palabras dejaba
        # «Mama de la Fundación Santa Fe» o «Lista de espera».
        t2 = _COLA_ATRIBUCION.sub('', t).strip(' ,.;')
        p2 = t2.split()
        if len(p2) > 7:
            for m in re.finditer(r'\s(?:y|e)\s+(\w+)(?:\s+(\w+))?', t2):
                if (_verbo_finito(m.group(1)) or (m.group(2) and _verbo_finito(m.group(2))
                                                  and nz(m.group(1)) in _PRONOMBRE_INICIAL)) \
                        and len(t2[:m.start()].split()) >= 3:
                    p2 = t2[:m.start()].split()
                    break
        if len(p2) > 7:
            # Cola «de/del + Nombre Propio» (la entidad que hace el hecho).
            t3 = re.sub(r'\s+(?:de|del)\s+(?:la\s+|el\s+|los\s+|las\s+)?'
                        r'(?:[A-ZÁÉÍÓÚÑ][\wáéíóúñü]+\s*){1,5}$', '', ' '.join(p2)).strip()
            if 3 <= len(t3.split()) < len(p2):
                p2 = t3.split()
        pals = p2 if 3 <= len(p2) <= 7 else pals
    if len(pals) > 7:
        # Titular largo sin dos puntos: el asunto distintivo suele ir al
        # final («…el VIII Congreso Internacional de … Psicológica»).
        pals = pals[-7:]
    # Un rótulo nominal nunca empieza con preposición, artículo ni verbo:
    # tras recortar (o en titulares cortos) se quitan los encabezados
    # funcionales («Tuvo un papel…» → «Papel…»; «Tras la partida…» →
    # «Partida…»). Vale para cualquier longitud, no solo tras recortar.
    while len(pals) > 1 and (nz(pals[0]) in _PREP_INICIO_ETIQUETA
                             or nz(pals[0]) in _ART_INICIAL
                             or nz(pals[0]) in _VERBO_INFO_SING
                             or _empieza_con_verbo(pals)):
        pals = pals[1:]
    t = ' '.join(pals)
    if t and t == t.upper() and any(c.isalpha() for c in t):
        # Conserva siglas (IA, PAE); nexos y resto a frase normal: primera
        # palabra con mayúscula inicial, las demás en minúsculas.
        stop = {'Y', 'O', 'E', 'DE', 'LA', 'EL', 'EN', 'LOS', 'LAS', 'DEL', 'AL',
                'UN', 'UNA', 'UNO', 'CON', 'POR', 'PARA', 'QUE', 'SE', 'SU'}
        pals_m = []
        for i, w in enumerate(t.split()):
            if w.isupper() and 2 <= len(w) <= 4 and w not in stop:
                pals_m.append(w)  # sigla
            elif i == 0:
                pals_m.append(w.capitalize())
            elif _es_geografia(w):
                # v4.89: un lugar conocido conserva su mayúscula («…EN
                # CARTAGENA» -> «…en Cartagena»): en minúscula ya no cuenta
                # como nombre propio y la guarda de lugar no lo ve.
                pals_m.append(w.capitalize())
            else:
                pals_m.append(w.lower())
        t = ' '.join(pals_m)
    if t and _es_subtema_sin_hecho(t):
        # El recorte quedó sin hecho (llamada o solo nombres): no se
        # exporta una cola de llamado como subtema.
        return ''
    if t:
        t = t[0].upper() + t[1:]
    # v1.34: sin comas, puntos, pronombre inicial ni «sujeto + verbo».
    if t and _problemas_forma_subtema(t):
        t = _reparar_forma_subtema(t)
    return t

_PALABRAS_PREGUNTA = frozenset({
    'que', 'cual', 'cuales', 'como', 'cuando', 'donde', 'quien',
    'quienes', 'cuanto', 'cuanta', 'cuantos', 'cuantas', 'porque',
})


def _palabras_distintivas(fuentes, max_n=5):
    """Palabras de contenido en orden de aparición, sin repetir tallo.

    Filtra conectores, artículos, verbos finitos, dígitos, nombres de
    persona frecuentes y palabras de pregunta. Base de los terminales
    específicos de subtema y tema (v1.18/v1.14).
    """
    pals, vistos = [], set()
    for fuente in fuentes:
        for w in sq(fuente or '').split():
            nw = nz(w)
            if (not nw or nw in CONECT or nw in ARTICULOS
                    or nw in _PALABRAS_PREGUNTA or w.isdigit()
                    or nw in NOMBRES_PERSONA_FREQ
                    or _parece_verbo_finito(w)):
                continue
            if nw in vistos:
                continue
            vistos.add(nw)
            pals.append(w.strip('.,;:!?¿¡"\'«»“”()[]'))
            if len(pals) >= max_n:
                return pals
    return pals


def _recasar_con_textos(rotulo: str, textos=()) -> str:
    """v4.89: devuelve a los nombres propios la mayúscula que traen en el
    cuerpo de la nota. Un rótulo sacado de un titular en MAYÚSCULAS quedaba
    en minúsculas («…en cartagena», «…en chía»): así ya no contaba como
    lugar o persona y la guarda de nombre propio dejaba pasarlo a la nota de
    otra ciudad. Solo cambia una palabra que en el texto aparece más veces
    con mayúscula (fuera del inicio de oración) que en minúscula."""
    s = str(rotulo or '')
    if not s or not textos:
        return s
    cap, low, forma = Counter(), Counter(), {}
    for tx in textos:
        for m in re.finditer(r'(^|[.!?…]\s+|\s)([A-Za-zÁÉÍÓÚÜÑáéíóúüñ]{3,})', str(tx or '')):
            w = m.group(2)
            k = nz(w)
            if w.isupper():
                continue              # texto en MAYÚSCULAS: sin señal
            if w[0].isupper():
                if m.group(1).strip() or m.start() == 0:
                    continue          # inicio de oración: no dice nada
                cap[k] += 1
                forma.setdefault(k, w)
            else:
                low[k] += 1
    out = []
    for i, w in enumerate(s.split()):
        k = nz(w)
        # Minúscula que el texto escribe con mayúscula, o sigla aparente
        # («CHÍA») que el texto escribe como nombre («Chía»).
        if i and k not in CONECT and cap[k] > low[k] and (
                w[:1].islower() or (w.isupper() and len(w) >= 3)):
            out.append(forma[k])
        else:
            out.append(w)
    return ' '.join(out)


def _subtema_especifico(titulo: str, textos=()) -> str:
    """Igual que `_subtema_especifico_base`, con la mayúscula de los nombres
    propios recuperada del texto de la nota (v4.89)."""
    r = _subtema_especifico_base(titulo, textos)
    return _recasar_con_textos(r, [titulo] + list(textos or [])) if r else r


def _subtema_especifico_base(titulo: str, textos=()) -> str:
    """Subtema específico garantizado: nunca '' ni 'Hecho informativo'.

    v1.18/v1.14 (regla del usuario): 'Hecho informativo' no es un tema
    ni un subtema aceptado. Cadena: (1) rótulo del propio titular;
    (2) si el titular no da (vacío, solo preguntas, cola sin hecho),
    rótulo de la primera oración con hecho del cuerpo/contexto/resumen
    que no sea trozo verbatim del titular; (3) terminal de palabras
    distintivas. El terminal absoluto (sin texto en ningún campo)
    describe el estado y no es un cajón genérico.
    """
    t = str(titulo or '')
    cand = _subtema_desde_titulo(t)
    # Sec v1.23 / Def v1.20: un rótulo sin hecho (p. ej. solo lugar +
    # fecha) no es un específico válido ni desde el titular: si se
    # devolviera aquí, la puerta final lo volvería a marcar y el
    # fallback caería en bucle sobre el mismo rótulo.
    if cand and not _es_subtema_sin_hecho(cand):
        return cand
    for texto in (textos or []):
        for oracion in re.split(r'(?<=[.!?…])\s+', quitar_entradilla(sq(texto or ''))):
            oracion = oracion.strip(' .')
            if not oracion:
                continue
            cand = _subtema_desde_titulo(oracion)
            if cand and not _subtema_copia_titular(cand, t) \
                    and not _es_subtema_sin_hecho(cand):
                return cand
    pals = _palabras_distintivas(list(textos or []) + [t])
    if not pals:
        return 'Contenido sin texto disponible'
    frase = ' '.join(pals)
    return frase[0].upper() + frase[1:]


def _tema_especifico_terminal(subtemas, titulos, contextos) -> str:
    """Tema específico terminal a partir de la evidencia disponible.

    Nunca reproduce el titular: si la frase terminal es copia o prefijo
    de un titular y no es una frase natural, cae al terminal absoluto.
    """
    pals = _palabras_distintivas(
        [sq(s) for s in (subtemas or []) if sq(s)]
        + [sq(s) for s in (titulos or []) if sq(s)]
        + [sq(c)[:400] for c in (contextos or []) if c], max_n=2)
    if len(pals) >= 2:
        frase = _capitalizar_etiqueta('%s de %s' % (pals[0], pals[1]))
    elif len(pals) == 1:
        frase = _capitalizar_etiqueta(pals[0])
    else:
        return 'Contenido sin texto disponible'
    if (titulos and _tema_copia_o_prefijo_titulo(frase, titulos)
            and not tema_frase_natural(frase, titulos=titulos)):
        return 'Contenido sin texto disponible'
    return frase


def _etiqueta_ajena(g: dict, subtema: str, grupos: Sequence[dict]) -> bool:
    """True si `subtema` describe mejor el titular de OTRO grupo que el propio."""
    ws = _contenido_discriminante(subtema) - GENERICO_NO_UNEN
    if len(ws) < 2:
        return False
    propio = _contenido_discriminante(' '.join([
        str(g.get('titulo') or ''),
        ' '.join(str(x or '') for x in (g.get('titulos_alt') or [])),
        str(g.get('texto') or ''),
        str(g.get('contexto') or g.get('contexto_marca') or ''),
    ]))
    if len(ws & propio) > 1:
        return False
    for h in grupos:
        if h.get('grupo') == g.get('grupo'):
            continue
        wh = _contenido_discriminante(str(h.get('titulo') or '')) - GENERICO_NO_UNEN
        if len(ws & wh) >= 2:
            return True
    return False


def reparar_subtemas_ajenos(grupos: Sequence[dict],
                            etiquetas: Dict[int, dict]) -> int:
    """Repara etiquetas cruzadas del modelo (v4.18).

    Corre tras todas las unificaciones de subtema y antes del voto de tono
    por subtema, para que el voto no use subtemas ajenos. Solo actúa con
    evidencia fuerte (>=2 palabras distintivas con el titular ajeno y <=1 con
    el propio); ante la duda, separar = no tocar.
    """
    cambios = 0
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or not (e.get('sub_tema') or '').strip():
            continue
        if _etiqueta_ajena(g, e['sub_tema'], grupos):
            e['sub_tema'] = _subtema_especifico(
                g.get('titulo'),
                [g.get('contexto') or g.get('contexto_marca') or '',
                 g.get('texto') or ''])
            cambios += 1
    return cambios


# ============================================================================
# v4.35: guarda de fidelidad de etiquetas (el subtema corresponde a LA noticia).
#
# Intención del usuario (2026-09-29): «El subtema debe corresponder al título
# y/o cuerpoes, no debe haber agrupación forzada. Puede haber noticias
# específicas sin un tema o subtema similar a otros y se debe respetar esa
# especificidad.»
#
# Caso real que la motiva (2026-09-28): el subtema «Designación de Vélez en
# Colpensiones» apareció en noticias cuyo título y resumen no mencionaban a
# Vélez: la unificación por similitud de título impuso el subtema mayoritario
# del bloque sin verificar que el nombre existiera en cada noticia.
#
# Regla: un subtema (o tema) no puede afirmar un nombre propio que el título
# o el cuerpo de ESA fila no contiene. La marca y sus alias están exentos
# (son el sujeto del dossier); los voceros no: son personas y nombrarlos
# exige evidencia textual.
# ============================================================================
def _nombres_propios_en_etiqueta(etiqueta: str, brand: str = '',
                                 aliases: Sequence[str] = ()) -> List[str]:
    """Palabras con mayúscula inicial dentro de la etiqueta (excluida la
    primera palabra y la marca/alias): candidatos a nombre propio."""
    s = str(etiqueta or '').strip()
    if not s:
        return []
    excl = {nz(w) for x in [brand, *(aliases or [])] for w in str(x or '').split()}
    excl.add(nz(brand))
    out = []
    for i, tok in enumerate(re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ']+", s)):
        if i == 0 or not tok[0].isupper():
            continue
        nzt = nz(tok)
        if not nzt or nzt in excl:
            continue
        if tok.isupper() and len(tok) > 4:
            # Mayúsculas sostenidas largas: énfasis tipográfico, no nombre.
            continue
        out.append(nzt)
    return list(dict.fromkeys(out))


def _etiqueta_fiel_a_texto(etiqueta: str, titulo: str, texto: str,
                           brand: str = '',
                           aliases: Sequence[str] = ()) -> bool:
    """True si cada nombre propio de la etiqueta aparece en el título o el
    cuerpo de la noticia. Sin nombres propios, siempre es fiel.

    El cotejo es insensible a singular/plural (raíz): «Tipos de Pensión» es
    fiel si el texto habla de «pensiones»; lo que se exige es el concepto,
    no la forma exacta. Un apellido como «Vélez» solo calza si aparece tal
    cual en el texto.
    """
    nombres = _nombres_propios_en_etiqueta(etiqueta, brand, aliases)
    if not nombres:
        return True
    hay = nz(str(titulo or '') + ' ' + str(texto or ''))
    raices = {raiz(w) for w in re.findall(r'[a-z0-9]+', hay)}
    # «Pa'lante» normalizado son dos palabras: se busca cada una.
    return all(raiz(p) in raices for n in nombres for p in n.split())


def _emparentado(a: str, b: str) -> bool:
    """Cotejo tolerante a la familia morfológica (verbo/sustantivo:
    «fortalece» ~ «fortalecimiento» comparten la raíz «fortalec»): el
    stemmer del módulo solo quita plurales, así que exigir igualdad exacta
    rechazaría generalizaciones legítimas."""
    if a == b:
        return True
    k = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        k += 1
    return k >= 6


def _asunto_fiel_a_texto(etiqueta: str, titulo: str, texto: str,
                         brand: str = '',
                         aliases: Sequence[str] = ()) -> bool:
    """True si el ASUNTO de la etiqueta aparece en el título/cuerpo de ESTA
    noticia: al menos 2 stems distintivos de la etiqueta (o todos, si
    tiene menos de 2) están en el texto. La marca y sus alias no cuentan
    (son el sujeto del dossier, no el asunto) y los genéricos tampoco.
    Sin stems distintivos no hay nada que falsar: fiel, como antes.

    Solo la usa la guarda final por fila (`aplicar_guarda_fidelidad_subtema`):
    es el último recurso antes de volcar, y solo RECHAZA etiquetas, nunca
    crea una unión. Por eso NO se usa en `_elegir_canon_fiel`: un canon de
    bloque es una generalización legítima («Fortalecimiento del PAE en
    Soledad» para variantes del mismo hecho) y no debe exigírsele la misma
    literalidad que a la etiqueta final de una fila.

    Caso real Unisimón 2026-10-27: «Diplomado para formación de
    cuidadores» impuesto a la noticia de la Cátedra América Latina y
    «Innovación educativa en colegios públicos» impuesto a EcoFest 2026.
    Ambas pasaban el cotejo de nombres propios (no contienen ninguno);
    este cotejo las rechaza (cero stems distintivos en común con su
    noticia).
    """
    marca = _contenido_discriminante(' '.join([brand or ''] + list(aliases or [])))
    dist = (_contenido_discriminante(etiqueta) - GENERICO_NO_UNEN) - marca
    if not dist:
        return True
    hay = _contenido_discriminante(str(titulo or '') + ' ' + str(texto or ''))
    presentes = sum(1 for d in dist if any(_emparentado(d, t) for t in hay))
    return presentes >= min(2, len(dist))


def _anclaje_titulo(etiqueta: str, titulo: str,
                    brand: str = '',
                    aliases: Sequence[str] = ()) -> bool:
    """True si el asunto de la etiqueta está anclado en el TITULAR: al
    menos 1 stem distintivo de la etiqueta aparece en el título (mismo
    cotejo tolerante que `_asunto_fiel_a_texto`, pero en el titular y con
    umbral 1). Solo se usa como desempate en `_elegir_canon_fiel`, nunca
    como filtro de fidelidad."""
    marca = _contenido_discriminante(' '.join([brand or ''] + list(aliases or [])))
    dist = (_contenido_discriminante(etiqueta) - GENERICO_NO_UNEN) - marca
    if not dist:
        return False
    hay = _contenido_discriminante(str(titulo or ''))
    return any(any(_emparentado(d, t) for t in hay) for d in dist)


def _elegir_canon_fiel(valores: Sequence[str],
                       textos: Sequence[Tuple[str, str]],
                       brand: str = '',
                       aliases: Sequence[str] = ()) -> str:
    """Canon de un bloque: el más frecuente (empate: el más largo) que sea
    fiel al título/cuerpo de TODAS las filas del bloque. Si ninguno lo es,
    devuelve '': el bloque no se unifica y cada noticia conserva su
    especificidad (v4.35: sin agrupación forzada).

    v4.59: en el desempate, antes del largo, se prefiere el candidato
    anclado en MÁS titulares del bloque (`_anclaje_titulo`): el canon debe
    describir el hecho compartido tal como lo titulan las noticias, no un
    aspecto lateral que solo aparece en los cuerpos. Caso real Comfenalco
    2026-10-27: «Galardón a concesionaria vial» (anclado en los 2 titulares:
    reconocimiento/galardones + vial) gana a «Organización de encuentro
    empresarial» (anclado en 1: solo el primer titular menciona el
    encuentro; el segundo no), aunque este sea más largo."""
    frec = Counter(nz(v) for v in valores if nz(v))
    if not frec:
        return ''
    forma: Dict[str, str] = {}
    for v in valores:
        k = nz(v)
        if k and k not in forma:
            forma[k] = str(v)
    anclaje = {k: sum(1 for t, _x in textos
                      if _anclaje_titulo(forma[k], t, brand, aliases))
               for k in frec}
    orden = sorted(frec, key=lambda k: (-frec[k], -anclaje[k],
                                        -len(k.split()), -len(k)))
    for k in orden:
        s = forma[k]
        if all(_etiqueta_fiel_a_texto(s, t, x, brand, aliases)
               for t, x in textos):
            return s
    return ''


def _conservar_rotulo_original(sub: str, nuevo: str, tit: str, txt: str,
                               brand: str = '', aliases: Sequence[str] = ()) -> bool:
    """v1.28: True si conviene conservar el rótulo del modelo aunque la guarda
    de fidelidad lo haya rechazado: el reemplazo derivado del titular sale
    peor (copia del titular o empieza con verbo) y el original sí tiene
    relación con la nota (sus nombres propios están en ella y al menos una
    palabra distintiva aparece). Caso real: «Críticas por informe sobre
    líderes» se cambiaba por «Cuestionan a Iris Marín por informe
    incompleto». Los rótulos de OTRA noticia (cero palabras en común) se
    siguen rechazando."""
    if not sub or not nuevo:
        return False
    malos = {'copia_titular', 'verbo_inicial', 'preposicion_inicial', 'subtema_sin_hecho'}
    problemas = {p.split('(')[0] for p in validar(nuevo, 'Neutro', [tit])}
    if not (problemas & malos):
        return False
    if validar(sub, 'Neutro', [tit]) and {p.split('(')[0] for p in validar(sub, 'Neutro', [tit])} & malos:
        return False
    if not _etiqueta_fiel_a_texto(sub, tit, txt, brand, aliases):
        return False
    marca = _contenido_discriminante(' '.join([brand or ''] + list(aliases or [])))
    dist = (_contenido_discriminante(sub) - GENERICO_NO_UNEN) - marca
    hay = _contenido_discriminante(str(tit or '') + ' ' + str(txt or ''))
    return any(any(_emparentado(d, t) for t in hay) for d in dist)


def aplicar_guarda_fidelidad_subtema(rows: List[dict], mapa: Dict[int, int],
                                     etiquetas: Dict[int, dict], km: dict,
                                     brand: str = '',
                                     aliases: Sequence[str] = ()) -> Dict[int, str]:
    """Red de seguridad final (v4.35): recorre cada fila y verifica que el
    subtema heredado de su grupo sea fiel a SU título y SU cuerpo. Si no lo
    es, la fila conserva su especificidad con un rótulo derivado de su propio
    titular (determinista, fiel por construcción).

    v4.50: además del nombre propio ausente, se exige el asunto: los stems
    distintivos de la etiqueta deben aparecer en el título/cuerpo de ESA
    fila (`_asunto_fiel_a_texto`). Caso real Unisimón 2026-10-27: «Diplomado
    para formación de cuidadores» en la noticia de la Cátedra América Latina
    y «Innovación educativa en colegios públicos» en EcoFest 2026.

    Devuelve {índice_fila: subtema} para aplicar en volcar_analisis_en_filas.
    Corre al final del pipeline, tras todas las unificaciones.
    """
    ajustes: Dict[int, str] = {}
    for i, row in enumerate(rows):
        if row.get('is_duplicate'):
            continue
        gid = mapa.get(i)
        e = etiquetas.get(gid) or {} if gid else {}
        sub = (e.get('sub_tema') or '').strip()
        if not sub:
            continue
        tit = _titulo_fila(row, km)
        txt = _texto_fila(row, km)
        if not _etiqueta_fiel_a_texto(sub, tit, txt, brand, aliases) \
                or not _asunto_fiel_a_texto(sub, tit, txt, brand, aliases):
            nuevo = _subtema_especifico(tit, [txt])
            if _conservar_rotulo_original(sub, nuevo, tit, txt, brand, aliases):
                continue
            if nuevo and nz(nuevo) != nz(sub):
                ajustes[i] = nuevo
    return ajustes


def aplicar_fidelidad_final_subtema(rows, mapa, etiquetas, ajustes_subtema,
                                    km, brand='', aliases=()):
    """Red de seguridad FINAL (v1.13/v1.9, 2026-10-31): ningún Subtema_IA
    llega al Excel si no corresponde a SU fila.

    Reaplica, sobre el subtema FINAL de cada fila (etiqueta de grupo o
    ajuste por fila vigente), el mismo cotejo de la guarda v4.35/v4.50
    (nombre propio + asunto: stems distintivos en título/cuerpo de ESA
    fila). Hacía falta porque esa guarda corre ANTES de la puerta
    anti-copia y del pase título-final, y esos dos reescriben subtemas
    sin volver a verificar fidelidad por fila: el título-final impone
    el canon del bloque sin guarda, y la reformulación anti-copia es por
    grupo. Si el subtema final no es fiel, la fila recupera su
    especificidad con un rótulo específico derivado de su propio
    titular y cuerpo. Solo toca el subtema por fila: nunca el tono, el
    tema ni la etiqueta del grupo. Por eso NO rompe la regla título
    idéntico = mismo subtema cuando el canon sí corresponde a cada
    fila; solo separa la fila cuyo cuerpo prueba otro hecho distinto.
    Devuelve el dict de ajustes actualizado.
    """
    ajustes = dict(ajustes_subtema or {})
    for i, row in enumerate(rows):
        if row.get('is_duplicate'):
            continue
        gid = mapa.get(i)
        # gid=0 es un id válido (el motor real numera desde 1, pero no se
        # asume): solo None significa "sin grupo". El `if gid` de la guarda
        # original lo trataría como ausente y saltaría la fila.
        # v1.42: un grupo sin etiqueta no tumba la corrida.
        e = (etiquetas.get(gid) if gid is not None else None) or {}
        if i in ajustes and nz(ajustes[i]):
            sub = ajustes[i]
        else:
            sub = (e.get('sub_tema') or '').strip()
        tit = _titulo_fila(row, km)
        txt = _texto_fila(row, km)
        if not sub or nz(sub) == 'hecho informativo':
            # v1.18/v1.14: el marcador viejo no se conserva: la fila
            # recupera su especificidad desde su propio titular/cuerpo.
            ajustes[i] = _subtema_especifico(tit, [txt])
            continue
        if not _etiqueta_fiel_a_texto(sub, tit, txt, brand, aliases) \
                or not _asunto_fiel_a_texto(sub, tit, txt, brand, aliases):
            nuevo = _subtema_especifico(tit, [txt])
            if _conservar_rotulo_original(sub, nuevo, tit, txt, brand, aliases):
                continue
            if nz(nuevo) != nz(sub):
                ajustes[i] = nuevo
    return ajustes


def unificar_rotulos_finales(rows, mapa, etiquetas, ajustes_subtema, km,
                             brand='', aliases=(), voceros=()):
    """Unificación FINAL de rótulos (v1.24/v1.28, 2026-11-02).

    Cierra la fuga que dejaba variantes del mismo hecho en el Excel:
    los pases por fila (guarda de fidelidad, puerta anti-copia,
    fidelidad final) escriben ajustes que la canonización por grupo
    nunca vuelve a unificar, porque solo ve etiquetas. Corre después
    de la fidelidad final y antes de volcar, y solo une filas de
    grupos DISTINTOS cuando sus rótulos finales son el mismo hecho:

      (a) `_subtemas_mismo_hecho` (variantes de nombre: 'Fallecimiento
          de Navarro Wolff' ≡ 'Fallecimiento de Antonio Navarro Wolff');
      (b) mismo evento + mismo lugar en el rótulo (≥2 tokens de
          contenido compartidos) MÁS un ancla distintiva compartida en
          los titulares (p. ej. 'Villa Nueva' para los dos rótulos de
          desplazamiento en Nuquí).

    El canon es el más frecuente; en empate, el de más tokens de
    contenido (el nombre completo gana). Solo escribe ajustes para
    las filas que cambian; nunca fusiona ángulos distintos (muerte vs
    reacciones vs trayectoria no comparten hecho ni ancla) y nunca
    toca filas duplicadas. Devuelve el dict de ajustes actualizado.
    """
    ajustes = dict(ajustes_subtema or {})
    finales = {}
    for i, row in enumerate(rows):
        if row.get('is_duplicate'):
            continue
        lab = (ajustes.get(i) or '').strip()
        if not lab:
            gid = mapa.get(i)
            lab = str((etiquetas.get(gid) or {}).get('sub_tema') or '').strip() \
                if gid is not None else ''
        if lab:
            finales[i] = lab
    if len(set(nz(v) for v in finales.values())) <= 1:
        return ajustes
    toks_marca = _tokens_marca(brand, aliases, voceros)
    disc = {i: _contenido_discriminante(lab) for i, lab in finales.items()}

    def _anclas_titulo(tit):
        toks = words(nz(tit or ''))
        big, uni = set(), set()
        for a, b in zip(toks, toks[1:]):
            if (len(a) >= 3 and len(b) >= 3 and a.isalpha() and b.isalpha()
                    and a not in CONECT and a not in FILLER and a not in MARCO
                    and b not in CONECT and b not in FILLER and b not in MARCO
                    and a not in GENERIC_TITULO and b not in GENERIC_TITULO
                    and a not in toks_marca and b not in toks_marca):
                big.add((a, b))
        for w in toks:
            if (len(w) >= 5 and w.isalpha() and w not in CONECT
                    and w not in FILLER and w not in MARCO
                    and w not in GENERIC_TITULO and w not in toks_marca):
                uni.add(w)
        return big, uni

    anclas = {}
    for i in finales:
        try:
            tit = _titulo_fila(rows[i], km)
        except Exception:
            tit = ''
        anclas[i] = _anclas_titulo(tit)

    por_token = {}
    for i, toks in disc.items():
        for t in toks:
            por_token.setdefault(t, []).append(i)
    parejas = set()
    for lst in por_token.values():
        for a_pos in range(len(lst)):
            for b_pos in range(a_pos + 1, len(lst)):
                x, y = lst[a_pos], lst[b_pos]
                parejas.add((x, y) if x < y else (y, x))

    par = {i: i for i in finales}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    def uni(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            par[max(ra, rb)] = min(ra, rb)

    for i, j in sorted(parejas):
        if find(i) == find(j):
            continue
        gi, gj = mapa.get(i), mapa.get(j)
        if gi is not None and gi == gj:
            continue
        li, lj = finales[i], finales[j]
        if _subtemas_mismo_hecho(li, lj):
            uni(i, j)
            continue
        ca, cb = disc[i], disc[j]
        if len(ca & cb) < 2:
            continue
        compartidos = ca | cb
        big_i, uni_i = anclas[i]
        big_j, uni_j = anclas[j]
        ancla_big = any(a not in compartidos and b not in compartidos
                        for a, b in (big_i & big_j))
        ancla_uni = any(w not in compartidos for w in (uni_i & uni_j))
        if ancla_big or ancla_uni:
            # v4.89: mismo molde de titular en otro lugar o con otra persona
            # (también con titulares en MAYÚSCULAS: los nombres salen de la
            # primera oración del cuerpo) no es el mismo hecho.
            if conflicto_entre_bloques(
                    [_titulo_fila(rows[i], km)], _texto_fila(rows[i], km)[:3000],
                    [_titulo_fila(rows[j], km)], _texto_fila(rows[j], km)[:3000], toks_marca):
                continue
            uni(i, j)

    buckets = {}
    for i in finales:
        buckets.setdefault(find(i), []).append(i)
    for miembros in buckets.values():
        if len(miembros) < 2:
            continue
        conteo = Counter(nz(finales[k]) for k in miembros)
        if len(conteo) <= 1:
            continue

        def _clave(s):
            return (conteo[s], len(_contenido_discriminante(s)))

        canon_norm = max(conteo, key=_clave)
        canon_orig = Counter(finales[k] for k in miembros
                             if nz(finales[k]) == canon_norm).most_common(1)[0][0]
        for k in miembros:
            if nz(finales[k]) != canon_norm:
                ajustes[k] = canon_orig
    return ajustes


# ============================================================================
# v4.21: el subtema nunca es el titular (reparación determinista).
#
# Cuando el modelo devuelve el titular tal cual como subtema, o usa una cita
# o una pregunta como etiqueta, la reparación es mecánica y no necesita una
# llamada LLM: se deriva un rótulo honesto del propio titular. Esto ahorra
# llamadas y evita que la vuelta de reparación «arregle» etiquetas buenas.
# ============================================================================
# Problemas de validar() con reparación mecánica obvia.
_PROBLEMAS_MECANICOS = {'copia_titular', 'caracter_marcador', 'subtema_sin_hecho'}


def _subtema_envuelto_en_cita(s: str) -> bool:
    """True si TODO el subtema es una cita («"Septiembre era el momento…"»).

    Una cita parcial dentro de una etiqueta nominal («Lanzamiento del álbum
    'Arriba La L'») sí es informativa y no se toca.
    """
    return bool(_CITA_ENVOLVENTE.match(str(s or '').strip()))


def _recorte_tras_verbo(nuevo: str, titulo: str) -> bool:
    """v4.88: True si `nuevo` es un trozo literal del titular que empieza
    justo después de un pretérito con tilde que se le quitó («Inició en la
    radio a los 20» -> «Radio a los 20»). Sigue siendo copia del titular
    (regla v4.67): lo redacta la vuelta LLM de reparación."""
    crudo = re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]+", str(titulo or ''))
    b = [nz(w) for w in crudo]
    a = nz(nuevo).split()
    if not a or len(a) >= len(b):
        return False
    for k in range(1, len(b) - len(a) + 1):
        if b[k:k + len(a)] != a:
            continue
        j = k - 1
        while j >= 0 and (b[j] in _ART_INICIAL or b[j] in _PREP_INICIO_ETIQUETA):
            j -= 1
        if j >= 0 and _preterito_acentuado(crudo[j]):
            return True
    return False


def reparar_subtema_determinista(sub_tema: str, titulo: str) -> str:
    """Repara sin LLM un subtema copiado del titular, cita o pregunta.

    Devuelve el rótulo nuevo (validado) o '' si el caso no es mecánico y debe
    resolverlo la vuelta LLM de reparación.
    """
    s = str(sub_tema or '').strip()
    t = str(titulo or '').strip()
    if not s or not t:
        return ''
    # v4.34: identidad total con el titular es mecánica (aunque el titular
    # parezca etiqueta válida: el subtema jamás es el titular idéntico).
    identico = nz(s) == nz(t)
    mecanico = (
        _subtema_envuelto_en_cita(s)
        or s.rstrip().endswith('?')
        or identico
        or _es_subtema_sin_hecho(s)
        or (_subtema_copia_titular(s, t) and not _es_etiqueta_valida(s))
    )
    if not mecanico:
        # v4.34: cita parcial («Anuncio de "paz total" en pensiones»): se
        # quitan las comillas conservando las palabras; si el resultado
        # valida limpio (y no es el titular), es la reparación.
        s_sin = re.sub(r'\s+', ' ', re.sub(r'["\'«»“”‘’]', '', s)).strip()
        if s_sin and s_sin != s and nz(s_sin) != nz(t):
            pr = validar(s_sin, 'Neutro', [t])
            if not [x for x in pr if not x.startswith('revisar_anclaje')]:
                return s_sin
        return ''
    nuevo = _subtema_desde_titulo(t)
    if not nuevo:
        return ''
    # v4.34: solo en el caso de identidad, si la derivación es idéntica al
    # titular (titular nominal corto), no hay reformulación honesta posible
    # sin LLM: se deja a la vuelta de reparación («Si dice copia_titular,
    # reformula»). En los demás casos (cita, pregunta) la derivación del
    # titular sí es la reparación aunque coincida con él.
    if identico and nz(nuevo) == nz(t):
        return ''
    # v4.88: las reglas de forma restauradas de v4.71 quitan el verbo
    # inicial del recorte («Inició en la radio a los 20» -> «Radio a los
    # 20»). Si lo que queda es un trozo literal del titular, sigue siendo
    # copia (regla v4.67): lo redacta la vuelta LLM de reparación.
    if _recorte_tras_verbo(nuevo, t):
        return ''
    pr = validar(nuevo, 'Neutro', [t])
    if [x for x in pr if not x.startswith('revisar_anclaje')]:
        return ''
    return nuevo


# ============================================================================
# v4.20: mismo hecho por ancla de persona + evento compatible.
#
# El modelo redacta el mismo hecho con paráfrasis que ninguna comparación de
# cadenas une («Hospitalización por complicaciones pulmonares» vs «Estado de
# salud de Yamid Amat»; «"Septiembre era el momento perfecto"» como subtema
# de una noticia del nacimiento de Gael). La evidencia fuerte aquí es otra y
# es general/paramétrica (no atada a ningún cliente): el MISMO nombre propio
# —paciente o persona, DETECTADO en el texto, no configurado— más palabras de
# evento compatibles (las clases de dominio de v4.20).
#
# Reglas (todas deben cumplirse):
#  1. Ancla compartida: el mismo nombre propio en ambos grupos. Si los dos
#     subtemas nombran personas distintas («Yamid Amat» vs «Lina Tejeiro»),
#     no se unen aunque compartan clase de evento. Se admite referencia
#     cruzada (la madre en un subtema, el hijo en el otro, ambos nombrados en
#     los titulares: mismo episodio de atención).
#  2. Evento compatible: alguna clase de evento en común entre (subtema ∪
#     titular) de ambos. Sin clase común no hay unión («Edad y trayectoria
#     de Yamid Amat», «Vargas se pronuncia sobre Yamid», «Información sobre
#     el EPOC» quedan separados: son otro asunto).
#  3. Paráfrasis, no otro hecho: las firmas de evento de los subtemas
#     comparten contenido y difieren en a lo sumo 1 token; una condición o
#     enfermedad distinta veta la unión («hospitalizado por fiebre» no es
#     «nacimiento»). Los subtemas degenerados (una cita, sin ancla ni evento:
#     «"Septiembre era el momento perfecto"») adoptan el canon si cumplen 1
#     y 2, porque no afirman un hecho competing.
# La marca/alias/voceros nunca son ancla (son el cliente, no el paciente) y
# la geografía tampoco.
# ============================================================================
_ANCLA_MULTI_PAT = re.compile(
    r'\b([A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}(?:\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,})+)\b')
_ANCLA_UNO_PAT = re.compile(r'\b([A-ZÁÉÍÓÚÑ][a-záéíóúñ]{3,})\b')
_ANCLA_DESCARTA = {
    'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio', 'agosto',
    'septiembre', 'octubre', 'noviembre', 'diciembre',
    'lunes', 'martes', 'miercoles', 'jueves', 'viernes', 'sabado', 'domingo',
    'clinica', 'hospital', 'fundacion', 'universidad', 'doctor', 'doctora',
    'presidente', 'presidenta', 'ministro', 'ministra', 'alcalde', 'alcaldesa',
    'gobernador', 'director', 'directora', 'noticiero', 'noticieros',
    'estado', 'estados',
}


def _tokens_marca(brand: str, aliases: Sequence[str],
                  voceros: Sequence[str] = ()) -> set:
    toks = set()
    for x in [brand] + list(aliases or []) + list(voceros or []):
        toks.update(w for w in words(x) if len(w) >= 3)
    return toks


# Tokens que vetan un ancla: si el "nombre propio" contiene vocabulario de
# evento («Salud» en «Sistema de Salud Colombiano») o genéricos, no es una
# persona y no puede anclar un hecho (v4.20).
def _ancla_vetada(toks: tuple) -> bool:
    for t in toks:
        if raiz(t) in _CLASE_DE:
            return True
        if t in GENERICO_NO_UNEN or t in MODIFICADOR_GENERICO_NO_UNE:
            return True
    return False


# Nombre propio largo con conectores en minúscula («Así Vamos en Salud»,
# «Universidad de los Andes»): si contiene vocabulario de evento, ninguno de
# sus tokens puede ser ancla de persona (v4.20). El patrón básico de anclas
# solo ve «Así Vamos» porque «en» va en minúscula; este lo ve completo.
_ORG_PAT = re.compile(
    r'\b([A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}'
    r'(?:\s+(?:de|del|en|y|e)\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,})+)\b')


def _anclas_en(texto: str, tokens_marca: set,
               solo_subtema: bool = False) -> set:
    """Nombres propios candidatos como tuplas de tokens normalizados."""
    t = texto or ''
    # Veto organizacional: tokens de un nombre con conectores que contiene
    # vocabulario de evento («asi», «vamos» en «Así Vamos en Salud»).
    veto_org = set()
    for m in _ORG_PAT.finditer(t):
        toks = tuple(x for x in words(m.group(1)) if len(x) >= 3)
        if any(raiz(x) in _CLASE_DE for x in toks):
            veto_org.update(toks)
    anclas = set()
    for m in _ANCLA_MULTI_PAT.finditer(t):
        toks = tuple(t for t in words(m.group(1)) if len(t) >= 3)
        if len(toks) < 2:
            continue
        if any(t in tokens_marca for t in toks):
            continue
        if all(_es_geografia(t) for t in toks):
            continue
        if _ancla_vetada(toks):
            continue
        if any(x in veto_org for x in toks):
            continue
        anclas.add(toks)
    if solo_subtema:
        # Ancla de un token solo si va en el subtema («Gael», «Yamid»): en
        # titulares suelta es demasiado ruidosa.
        for m in _ANCLA_UNO_PAT.finditer(t):
            wt = words(m.group(1))
            if not wt:
                continue
            tok = wt[0]
            if (tok in tokens_marca or _es_geografia(tok)
                    or tok in _ANCLA_DESCARTA or _ancla_vetada((tok,))):
                continue
            anclas.add((tok,))
    return anclas


def _ancla_compartida(a: tuple, b: tuple) -> bool:
    if a == b:
        return True
    if len(a) == 1 and a[0] in b:
        return True
    if len(b) == 1 and b[0] in a:
        return True
    return False


def _clases_de_texto(texto: str) -> set:
    """Clases de evento presentes en el texto (unigramas + bigramas)."""
    toks = [w for w in words(texto or '') if len(w) >= 3]
    r = [raiz(w) for w in toks]
    sal = set()
    for k in range(len(r) - 1):
        cid = _BIGRAM_CLASE.get((r[k], r[k + 1]))
        if cid:
            sal.add(cid)
    for t in r:
        cid = _CLASE_DE.get(t)
        if cid:
            sal.add(cid)
    return sal


def _sig_evento_sub(subtema: str, anclas: set, tokens_marca: set) -> set:
    """Firma de evento del subtema: contenido menos anclas, marca y
    geografía, normalizado por clase de evento."""
    ancla_toks = set()
    for a in anclas:
        ancla_toks.update(a)
    toks = [w for w in words(subtema or '')
            if w not in CONECT and w not in FILLER and w not in MARCO
            and len(w) >= 3 and not _es_geografia(w)
            and w not in ancla_toks and w not in tokens_marca]
    r = [raiz(w) for w in toks]
    sal = set()
    usados = set()
    for k in range(len(r) - 1):
        cid = _BIGRAM_CLASE.get((r[k], r[k + 1]))
        if cid:
            sal.add(cid)
            usados.add(k)
            usados.add(k + 1)
    for k, t in enumerate(r):
        if k in usados:
            continue
        sal.add(_CLASE_DE.get(t, t))
    return sal


def _hecho_compatible_por_ancla(fi: dict, fj: dict) -> bool:
    """True si dos grupos son el mismo hecho por ancla + evento (v4.20)."""
    ai_sub, aj_sub = fi['a_sub'], fj['a_sub']
    # 1. Ancla compartida.
    if ai_sub and aj_sub:
        # Los dos subtemas nombran persona: deben coincidir, o estar
        # cruz-referenciados (madre/hijo nombrados en los titulares).
        directa = any(_ancla_compartida(a, b) for a in ai_sub for b in aj_sub)
        cruzada = (all(any(_ancla_compartida(a, b) for b in fj['a_all'])
                       for a in ai_sub)
                   and all(any(_ancla_compartida(b, a) for a in fi['a_all'])
                           for b in aj_sub))
        if not (directa or cruzada):
            return False
    else:
        # Al menos un lado es degenerado (cita sin ancla): el ancla
        # compartida debe estar nombrada en el subtema del otro lado.
        ok = False
        for a in fi['a_all']:
            for b in fj['a_all']:
                if not _ancla_compartida(a, b):
                    continue
                toks = set(a) | set(b)
                if toks <= fi['toks_sub'] or toks <= fj['toks_sub']:
                    ok = True
                    break
            if ok:
                break
        if not ok:
            return False
    # 2. Evento compatible: alguna clase en común.
    if not (fi['clases_all'] & fj['clases_all']):
        return False
    # 3. Paráfrasis, no otro hecho (los degenerados no afirman hecho propio).
    if fi['degenerado'] or fj['degenerado']:
        return True
    si, sj = fi['sig'], fj['sig']
    if not (si & sj):
        return False
    diff = si ^ sj
    if len(diff) > 1:
        return False
    if diff & _CONDICION_NO_EVENTO:
        return False
    return True


def unificar_hecho_por_ancla(grupos: Sequence[dict], etiquetas: Dict[int, dict],
                             brand: str, aliases: Sequence[str],
                             voceros: Sequence[str] = ()) -> int:
    """Une grupos que son el mismo hecho por ancla de persona + evento (v4.20).

    Corre tras reparar_subtemas_ajenos y antes del voto de tono: el voto y las
    guardas trabajan ya sobre subtemas unificados. El canon del hecho es el
    subtema más frecuente (empate: con ancla nombrada, luego el más largo).
    """
    tokens_marca = _tokens_marca(brand, aliases, voceros)
    n = len(grupos)
    if n < 2:
        return 0
    infos = []
    for g in grupos:
        gid = g.get('grupo')
        e = etiquetas.get(gid) or {}
        sub_orig = str(e.get('sub_tema') or '')
        sub = nz(sub_orig)
        tit = str(g.get('titulo') or '')
        # Los anclas se detectan sobre el texto ORIGINAL (con mayúsculas):
        # nz() normaliza a minúsculas y el patrón de nombres propios no
        # calzaría nunca (bug v4.20: a_sub quedaba siempre vacío).
        a_sub = _anclas_en(sub_orig, tokens_marca, solo_subtema=True)
        a_all = (_anclas_en(sub_orig, tokens_marca)
                 | _anclas_en(tit, tokens_marca))
        sig = _sig_evento_sub(sub, a_sub, tokens_marca)
        clases_sub = _clases_de_texto(sub)
        infos.append({
            'gid': gid,
            'sub': sub,
            'sub_orig': sub_orig,
            'a_sub': a_sub,
            'a_all': a_all,
            'toks_sub': set(words(sub)),
            'sig': sig,
            'clases_all': clases_sub | _clases_de_texto(tit),
            'degenerado': (not a_sub) and not clases_sub,
        })
    par = list(range(n))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    def uni(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            par[max(ra, rb)] = min(ra, rb)

    for i in range(n):
        if not infos[i]['sub']:
            continue
        for j in range(i + 1, n):
            if not infos[j]['sub'] or find(i) == find(j):
                continue
            if _hecho_compatible_por_ancla(infos[i], infos[j]):
                uni(i, j)

    cambios = 0
    buckets = {}
    for i in range(n):
        buckets.setdefault(find(i), []).append(i)
    for miembros in buckets.values():
        if len(miembros) < 2:
            continue
        conteo = Counter(infos[k]['sub'] for k in miembros)
        # Canon: más frecuente (comparación normalizada); en empate, el que
        # nombra el ancla y luego el más largo (más específico, v4.15/v4.18).
        # Se escribe la forma ORIGINAL más frecuente del canon, nunca la
        # normalizada en minúsculas.
        def _clave(s):
            k0 = next(k for k in miembros if infos[k]['sub'] == s)
            con_ancla = 1 if infos[k0]['a_sub'] else 0
            return (conteo[s], con_ancla, len(s.split()), len(s))
        canon_norm = max(conteo, key=_clave)
        canon_orig = Counter(infos[k]['sub_orig'] for k in miembros
                             if infos[k]['sub'] == canon_norm).most_common(1)[0][0]
        for k in miembros:
            gid = infos[k]['gid']
            e = etiquetas.get(gid)
            if e and str(e.get('sub_tema') or '') != canon_orig:
                e['sub_tema'] = canon_orig
                cambios += 1
    return cambios


def unificar_subtemas_noticias_similares(grupos: Sequence[dict], etiquetas: Dict[int, dict],
                                         umbral: int = 80, brand: str = '',
                                         aliases: Sequence[str] = ()) -> int:
    """Si dos grupos siguen separados pero son el mismo hecho, comparten subtema.

    v4.35: el canon debe ser fiel al título/cuerpo de TODOS los grupos del
    bloque (_elegir_canon_fiel). Si ningún candidato lo es, el bloque no se
    unifica: cada noticia conserva su especificidad (sin agrupación forzada).
    """
    from rapidfuzz import fuzz
    n = len(grupos)
    if n < 2:
        return 0
    par = list(range(n))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    # v4.89: guarda de nombre propio entre BLOQUES (mismo molde de titular
    # con otro lugar o persona no es el mismo hecho): sin ella, una nota
    # puente unía «Becas… en Cartagena» con «Becas… en Medellín».
    excl = _tokens_marca(brand, aliases)
    miembros_de = {k: [k] for k in range(n)}

    def _tits(ms):
        return [t for m in ms for t in [str(grupos[m].get('titulo') or '')]
                + [str(x) for x in (grupos[m].get('titulos_alt') or [])]]

    def _txt(ms):
        return ' '.join(str(grupos[m].get('texto') or '')[:3000] for m in ms[:6])

    def uni(a, b):
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        if conflicto_entre_bloques(_tits(miembros_de[ra]), _txt(miembros_de[ra]),
                                   _tits(miembros_de[rb]), _txt(miembros_de[rb]), excl):
            return
        nueva, vieja = min(ra, rb), max(ra, rb)
        par[vieja] = nueva
        miembros_de[nueva] = miembros_de[nueva] + miembros_de.pop(vieja)

    for i in range(n):
        ei = etiquetas.get(grupos[i]['grupo'], {})
        for j in range(i + 1, n):
            ej = etiquetas.get(grupos[j]['grupo'], {})
            if _subtemas_mismo_hecho(ei.get('sub_tema', ''), ej.get('sub_tema', '')):
                uni(i, j)
                continue
            ti, tj = nz(grupos[i].get('titulo')), nz(grupos[j].get('titulo'))
            if not ti or not tj:
                continue
            if fuzz.token_set_ratio(ti, tj) < umbral:
                # Mismo hecho con titular distinto: lo confirma el contexto de
                # marca (pasajes citados compartidos), no palabras clave sueltas.
                if _contextos_mismo_hecho(grupos[i].get('contexto_marca') or '',
                                         grupos[j].get('contexto_marca') or ''):
                    uni(i, j)
                continue
            wi = set(w for w in words(ti) if w not in GENERIC_TITULO)
            wj = set(w for w in words(tj) if w not in GENERIC_TITULO)
            if len(wi & wj) >= 2:
                uni(i, j)

    cambios = 0
    buckets = defaultdict(list)
    for i in range(n):
        buckets[find(i)].append(i)
    for miembros in buckets.values():
        if len(miembros) < 2:
            continue
        validos = [(etiquetas.get(grupos[k]['grupo'], {}).get('sub_tema') or '')
                   for k in miembros]
        validos = [s for s in validos if s]
        if not validos:
            continue
        # v4.35: canon fiel a todos los grupos del bloque (título + texto de
        # cada grupo). '' = ningún candidato es fiel a todos: no se unifica.
        textos_bloque = [(str(grupos[k].get('titulo') or ''),
                          str(grupos[k].get('texto') or ''))
                         for k in miembros]
        canon = _elegir_canon_fiel(validos, textos_bloque, brand, aliases)
        if not canon:
            continue
        # Quiénes ya llevan el canon (antes de reescribir): solo se adopta el
        # canon si hay evidencia FUERTE de mismo hecho con alguno de ellos.
        # La unión por señales débiles no autoriza a renombrar. Caso real
        # Unisimón: «La Universidad de Atalaya» absorbida por «Investigación
        # sobre Carnaval 2027». Ante la duda, separar.
        holders = [m for m in miembros
                   if nz((etiquetas.get(grupos[m]['grupo']) or {}).get('sub_tema')) == nz(canon)]
        for k in miembros:
            gid = grupos[k]['grupo']
            e = etiquetas.get(gid)
            sk = (e or {}).get('sub_tema') or ''
            if not (e and sk and nz(sk) != nz(canon)):
                continue
            if any(_puede_adoptar_canon(grupos[k], sk, grupos[m], canon, umbral)
                   for m in holders if m != k):
                e['sub_tema'] = canon
                cambios += 1
    return cambios


# Palabras de fecha que no sirven como puente entre titulares: los títulos
# de noticieros («Noticias del 26 de septiembre») comparten fechas con
# noticias específicas sin ser el mismo hecho.
_FECHA_TITULO = set(
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre "
    "noviembre diciembre lunes martes miercoles jueves viernes sabado "
    "domingo".split())


def _puente_titulos(a: set, b: set) -> int:
    """Palabras de contenido compartidas que sí distinguen hechos (sin
    fechas ni números)."""
    return len((a & b) - _FECHA_TITULO -
               {w for w in (a & b) if w and w[0].isdigit()})


def unificar_etiquetas_titulos_similares(rows: List[dict], mapa: Dict[int, int],
                                         etiquetas: Dict[int, dict],
                                         temas: Dict[int, str], km: dict,
                                         umbral: int = 80,
                                         incluir_tema: bool = True,
                                         brand: str = '',
                                         aliases: Sequence[str] = (),
                                         estricta: bool = False) -> int:
    """Garantía final de la regla del usuario (v4.31): título igual o similar
    ⇒ misma noticia ⇒ mismo tono, tema y subtema.

    v4.35: el canon de subtema debe ser fiel al título/cuerpo de TODAS
    las filas del bloque (_elegir_canon_fiel). Si ningún candidato lo es, el
    subtema no se unifica en el bloque: cada noticia conserva su
    especificidad (sin agrupación forzada; caso real 2026-09-28: «Designación
    de Vélez en Colpensiones» impuesto a noticias que no mencionaban a Vélez).
    El tema sigue por mayoría simple (taxonomía del cliente).

    Las unificaciones anteriores comparan REPRESENTANTES de grupo. Cuando un
    grupo grande absorbe por cuerpo/contexto un titular casi idéntico al de
    otro grupo, el par nunca se ve a nivel de representantes y las etiquetas
    divergen (caso real Colpensiones 2026-09-28: «Gobierno avanza en ruta para
    garantizar el pago de pensiones» quedó dentro de un grupo de 50 cuyo
    representante era otro titular, mientras «Gobierno avanza en soluciones
    para cumplir con el pago de las pensiones de final de año» quedó en otro
    grupo: terminaron con distinto tono, tema y subtema).

    Este pase corre al FINAL del pipeline (tras guardas de tono, temas y PKL)
    y une a nivel de FILA, así nada posterior puede volver a separarlas.
    Señal (la de `unificar_subtemas_noticias_similares` + banda «empiezan
    igual»):
      - token_set_ratio >= `umbral` (80) y >= 2 palabras de contenido en
        común, o
      - token_set_ratio >= 70 y >= 3 palabras de contenido en común.
    Las palabras de fecha (números, meses, días) no cuentan como puente:
    inflan token_set en títulos cortos genéricos («Noticias del 26 de
    septiembre» vs «Esto es lo que cambia con la reforma pensional: Casa Blu
    del 26 de septiembre»: 81.6 solo por {26, septiembre} → no se unen; son
    noticias distintas). La banda 70–80 exige 3 palabras para no unir
    noticias distintas que solo comparten el arranque («De la Espriella
    nombra a Beatriz Vélez…» vs «De la Espriella pide renuncia al
    presidente…»: 69.7 y 2 palabras → no se unen; «Director de
    Colpensiones» vs «Relevo en Colpensiones»: 1 palabra en común → no se
    unen).

    v4.50: tampoco cuentan como puente la marca/alias (el sujeto del
    dossier, no el asunto: «Universidad Simón Bolívar realiza cátedra»
    vs «...ponen en marcha diplomado para formar a 70 cuidadores»
    compartían SOLO la marca y se unían por la banda 70–80) ni las
    palabras omnipresentes en el lote (df > max(8, 12% de los titulares),
    misma regla OMNI de construir_grupos: «barranquilla» unía EcoFest
    2026 con «Más ciencia, tecnología, emprendimiento»).

    Elección por frecuencia de FILA (el bloque mayoritario del hecho conserva
    su etiqueta: cambio mínimo); en empate, la etiqueta MÁS LARGA (criterio
    v4.15). El tono no se toca si alguna fila del hecho es Negativo (un
    señalamiento deliberado no se borra por voto) y el empate de tono va a
    Neutro (criterio de `unificar_tono_mismo_hecho`). Las filas del mismo
    grupo ya comparten etiqueta, así que solo se evalúan pares de grupos
    distintos (exacto y poda el caso patológico).
    """
    from rapidfuzz import fuzz
    idx_validos = [i for i, r in enumerate(rows)
                   if not r.get('is_duplicate') and sq(_titulo_fila(r, km))]
    n = len(idx_validos)
    if n < 2:
        return 0
    titulos = [sq(_titulo_fila(rows[i], km)) for i in idx_validos]
    cont = [set(w for w in words(t) if w not in GENERIC_TITULO)
            for t in titulos]
    gid_de = [mapa.get(i) for i in idx_validos]
    # v4.50: la marca/alias y las palabras omnipresentes del lote NO son
    # puente entre titulares. En un dossier de una sola marca, casi todo
    # titular contiene la marca: contar «universidad simón bolívar» como
    # 3 palabras de puente unía hechos distintos («...realiza cátedra»
    # con «...diplomado para formar a 70 cuidadores»: token_set 75.8 +
    # puente 3). Igual para la ciudad omnipresente («barranquilla» en
    # 38/173 titulares unía EcoFest 2026 con «Más ciencia, tecnología,
    # emprendimiento»: token_set 70.6 + puente 3). Misma regla OMNI que
    # construir_grupos: df > max(8, 12% del lote).
    marca_toks = _tokens_marca(brand, aliases)
    # v4.60: el df omnipresente se cuenta sobre TITULARES DISTINTOS, no
    # sobre filas (misma razón que en construir_grupos: las copias
    # expandidas inflaban el df y «Unión Vial Camino del Pacífico» pasaba
    # de 5 titulares distintos a 10 filas, superando el corte 8 y perdiendo
    # su puente en la corrida real, aunque la prueba con IDs únicos sí unía
    # el par).
    _df = Counter()
    _tit_vistos = set()
    for t, ws in zip(titulos, cont):
        if t in _tit_vistos:
            continue
        _tit_vistos.add(t)
        _df.update(ws)
    _omni = {w for w, c in _df.items() if c > max(8, int(len(_tit_vistos) * 0.12))}
    puente_ws = [ws - _omni - marca_toks for ws in cont]
    # Índice invertido: pares que comparten >= 2 palabras DISTINTIVAS y
    # pertenecen a grupos distintos.
    inv: Dict[str, List[int]] = defaultdict(list)
    for k, ws in enumerate(puente_ws):
        for w in ws:
            inv[w].append(k)
    par = list(range(n))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    # v4.89: guarda de nombre propio entre BLOQUES. La guarda por par no
    # basta: un titular en MAYÚSCULAS no trae nombres propios y servía de
    # puente entre «…becas en Cartagena» y «…becas en Medellín».
    _miem = {k: [k] for k in range(n)}

    def _bloque(ms):
        return ([titulos[x] for x in ms[:15]],
                ' '.join(_texto_fila(rows[idx_validos[x]], km)[:3000] for x in ms[:6]))

    def uni(a, b):
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        ta, xa = _bloque(_miem[ra])
        tb, xb = _bloque(_miem[rb])
        if conflicto_entre_bloques(ta, xa, tb, xb, marca_toks):
            return
        nueva, vieja = min(ra, rb), max(ra, rb)
        par[vieja] = nueva
        _miem[nueva] = _miem[nueva] + _miem.pop(vieja)

    for k in range(n):
        conteo: Dict[int, int] = defaultdict(int)
        gk = gid_de[k]
        for w in puente_ws[k]:
            for j in inv[w]:
                if j > k and gid_de[j] != gk:
                    conteo[j] += 1
        for j, inter in conteo.items():
            if inter < 2:
                continue
            puente = _puente_titulos(puente_ws[k], puente_ws[j])
            if puente < 2:
                continue
            # v4.87 (restaurado de v4.71): mismo molde de titular con otro
            # lugar/persona no es la misma noticia.
            if _conflicto_nombre_propio(
                    titulos[k], _texto_fila(rows[idx_validos[k]], km),
                    titulos[j], _texto_fila(rows[idx_validos[j]], km), marca_toks):
                continue
            if estricta:
                # v1.31: solo títulos iguales o muy parecidos (ratio /
                # token_sort sobre el titular completo; token_set no, porque
                # un titular corto contenido en otro largo daría 100).
                if max(fuzz.ratio(nz(titulos[k]), nz(titulos[j])),
                       fuzz.token_sort_ratio(nz(titulos[k]), nz(titulos[j]))) \
                        >= UMBRAL_EVIDENCIA_TITULO * 100:
                    uni(k, j)
                continue
            s = fuzz.token_set_ratio(titulos[k], titulos[j], score_cutoff=70)
            if (s >= umbral) or (s >= 70 and puente >= 3):
                uni(k, j)
            elif puente >= 5:
                # v4.59: mismo hecho con redacción distinta en la cola del
                # titular. El corte 70 dejaba fuera pares que comparten
                # sujeto + verbo (5 palabras distintivas) pero difieren en
                # el resto («Unión Vial Camino del Pacífico recibe doble
                # reconocimiento en Encuentro de Líderes Empresariales» vs
                # «...recibe dos galardones por su labor social»: puente 5
                # y token_set 67.9 → no se unían y quedaban con subtemas
                # distintos). Con puente >= 5 y token_set >= 60 se agrupan
                # sin abrir la puerta a los casos v4.50 (allí el puente
                # tras excluir marca/omnipresentes era 0). El 60 evita el
                # extremo contrario: 5 palabras en común en titulares muy
                # largos y por lo demás distintos no bastan.
                s2 = fuzz.token_set_ratio(titulos[k], titulos[j])
                if s2 >= 60:
                    uni(k, j)

    # v4.62: misma historia de riesgo con sinónimos (ancla de cuerpo).
    # Pase a nivel de FILA, independiente del puente de títulos: dos
    # filas con el mismo riesgo + grupo + ancla se unen aunque sus
    # titulares no compartan palabras (sinónimos: intimidación/acoso/
    # engaño/secuestro/trata). El canon del bloque sigue exigiendo
    # fidelidad a todas las filas (_elegir_canon_fiel), así que una
    # unión por ancla no puede imponer un subtema ajeno.
    for k in range(n if not estricta else 0):
        for j in range(k + 1, n):
            if gid_de[j] == gid_de[k] or find(k) == find(j):
                continue
            if _misma_historia_riesgo(
                    titulos[k], _texto_fila(rows[idx_validos[k]], km),
                    titulos[j], _texto_fila(rows[idx_validos[j]], km)):
                uni(k, j)

    def _elegir(vals):
        c = Counter(vals)
        top = c.most_common()
        me = top[0][1]
        cand = [v for v, q in top if q == me]
        return max(cand, key=lambda s: (len(s.split()), len(s)))

    cambios = 0
    buckets: Dict[int, List[int]] = defaultdict(list)
    for k in range(n):
        buckets[find(k)].append(k)
    for miembros in buckets.values():
        if len(miembros) < 2:
            continue
        filas = [idx_validos[k] for k in miembros]
        gids = [gid_de[k] for k in miembros]
        tonos, tems, subs = [], [], []
        tipos_bloque, gens_bloque = [], []
        for i, gid in zip(filas, gids):
            e = etiquetas.get(gid) or {}
            tonos.append(e.get('tono') or 'Neutro')
            if incluir_tema:
                tems.append(temas.get(gid) or '')
            subs.append(e.get('sub_tema') or '')
            if e.get('tipo') in TIPOS_VALIDOS:
                tipos_bloque.append(e['tipo'])
            if e.get('genero') in GENEROS_VALIDOS:
                gens_bloque.append(e['genero'])
        tems = [t for t in tems if t]
        subs = [s for s in subs if s]
        # v4.35: el canon de SUBTEMA debe ser fiel al título/cuerpo de TODAS
        # las filas del bloque; si ningún candidato lo es, el subtema no se
        # unifica (cada noticia conserva su especificidad). El TEMA sigue por
        # mayoría simple: es la taxonomía cerrada del cliente y una clase
        # genérica («Afiliación y Cotización») categoriza bien noticias que no
        # contienen la palabra literal.
        textos_bloque = [(_titulo_fila(rows[i], km), _texto_fila(rows[i], km))
                         for i in filas]
        canon_sub = _elegir_canon_fiel(subs, textos_bloque, brand, aliases) \
            if subs else ''
        canon_tema = _elegir(tems) if tems else ''
        canon_tono = ''
        cton = Counter(t for t in tonos if t in TONOS)
        if cton and not any(t == 'Negativo' for t in tonos):
            top = cton.most_common()
            canon_tono = (top[0][0] if len(top) == 1 or top[0][1] > top[1][1]
                          else 'Neutro')
        for gid in set(gids):
            if gid is None:
                continue
            e = etiquetas.setdefault(gid, {})
            if canon_sub and e.get('sub_tema') != canon_sub:
                e['sub_tema'] = canon_sub
                cambios += 1
            if canon_tema and temas.get(gid) != canon_tema:
                temas[gid] = canon_tema
                cambios += 1
            if canon_tono and e.get('tono') != canon_tono:
                e['tono'] = canon_tono
                cambios += 1
            # v1.6: mismo bloque de títulos similares -> mismo TIPO y GÉNERO
            # (por mayoría; empate -> default). Solo si el bloque trae valores
            # (sin flag, no hay valores y esto no hace nada).
            for _campo, _vals, _defecto in (('tipo', tipos_bloque, TIPO_DEFECTO),
                                            ('genero', gens_bloque, GENERO_DEFECTO)):
                if not _vals:
                    continue
                _ct = Counter(_vals)
                _tt = _ct.most_common()
                _canon = (_tt[0][0] if len(_tt) == 1 or _tt[0][1] > _tt[1][1]
                          else _defecto)
                if e.get(_campo) != _canon:
                    e[_campo] = _canon
                    cambios += 1
    return cambios



def unificar_subtema_titulo_final(rows: List[dict], mapa: Dict[int, int],
                                   etiquetas: Dict[int, dict],
                                   ajustes_subtema: Dict[int, str],
                                   km: dict, brand: str = '',
                                   aliases: Sequence[str] = (),
                                   estricta: bool = False) -> int:
    """Pase FINAL determinista (v1.10): mismo Título => mismo Subtema_IA.

    Regla del usuario (2026-10-31, caso real: dos notas con el título
    idéntico «Restricciones en Cúcuta por Halloween: la Alcaldía expidió
    un nuevo decreto que prohíbe las caravanas y fija un horario especial
    para motocicletas» quedaron con subtemas levemente distintos): cuando
    el texto de la columna Título es igual, o levemente igual, el subtema
    debe ser el mismo. Corre DESPUÉS de la puerta final anti-copia y
    ANTES de volcar, así nada posterior puede volver a separarlas. Es
    determinista (sin LLM) y solo toca el subtema: tono, tema, TIPO y
    GÉNERO quedan como están.

    Por qué hacía falta pese a la garantía v4.31: `unificar_etiquetas_
    titulos_similares` une por título, pero su canon de subtema tiene
    guarda de fidelidad v4.35 (si ningún candidato es fiel al título Y
    cuerpo de TODAS las filas del bloque, no unifica), y después la
    guarda de fidelidad por fila y la puerta final anti-copia vuelven a
    separar subtemas por fila/grupo (la reformulación LLM por grupo no
    es determinista entre grupos). Este pase cierra esas tres vías: el
    canon es el más frecuente del bloque (empate: el más largo, como
    v4.15), sin guarda de fidelidad, y se escribe tanto en las etiquetas
    de grupo como en los ajustes por fila que volcar aplica (así ni un
    ajuste previo ni un grupo distinto lo rompen).

    Bloques: (1) título normalizado idéntico (palabras de `words()`,
    sin acentos/puntuación/mayúsculas) siempre se une, sin exigir
    puente (un título corto y omnipresente también debe unirse si es
    idéntico); (2) títulos levemente iguales con la misma señal que
    v4.31/v4.50/v4.59 (token_set >= 80 con >= 2 palabras puente, o
    >= 70 con >= 3, o puente >= 5 con token_set >= 60; marca/alias y
    palabras omnipresentes del lote no cuentan como puente). A
    diferencia de v4.31, aquí NO se exige que las filas sean de grupos
    distintos: dos filas del mismo grupo con ajustes por fila distintos
    también deben quedar con el mismo subtema si su título es igual o
    similar. Las filas duplicadas (is_duplicate) no entran al bloque
    (su subtema lo pone volcar). Si un bloque no trae ningún subtema
    (todos vacíos), no se toca. Devuelve el número de filas cuyo
    subtema final cambió.
    """
    from rapidfuzz import fuzz
    if ajustes_subtema is None:
        ajustes_subtema = {}
    idx_validos = [i for i, r in enumerate(rows)
                   if not r.get('is_duplicate') and sq(_titulo_fila(r, km))]
    n = len(idx_validos)
    if n < 2:
        return 0
    titulos = [sq(_titulo_fila(rows[i], km)) for i in idx_validos]
    cont = [set(w for w in words(t) if w not in GENERIC_TITULO)
            for t in titulos]
    gid_de = [mapa.get(i) for i in idx_validos]
    marca_toks = _tokens_marca(brand, aliases)
    _df = Counter()
    _tit_vistos = set()
    for t, ws in zip(titulos, cont):
        if t in _tit_vistos:
            continue
        _tit_vistos.add(t)
        _df.update(ws)
    _omni = {w for w, c in _df.items() if c > max(8, int(len(_tit_vistos) * 0.12))}
    puente_ws = [ws - _omni - marca_toks for ws in cont]
    par = list(range(n))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    # v4.89: guarda de nombre propio entre BLOQUES. La guarda por par no
    # basta: un titular en MAYÚSCULAS no trae nombres propios y servía de
    # puente entre «…becas en Cartagena» y «…becas en Medellín».
    _miem = {k: [k] for k in range(n)}

    def _bloque(ms):
        return ([titulos[x] for x in ms[:15]],
                ' '.join(_texto_fila(rows[idx_validos[x]], km)[:3000] for x in ms[:6]))

    def uni(a, b):
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        ta, xa = _bloque(_miem[ra])
        tb, xb = _bloque(_miem[rb])
        if conflicto_entre_bloques(ta, xa, tb, xb, marca_toks):
            return
        nueva, vieja = min(ra, rb), max(ra, rb)
        par[vieja] = nueva
        _miem[nueva] = _miem[nueva] + _miem.pop(vieja)

    # (1) Título normalizado idéntico: unión incondicional.
    por_clave: Dict[str, int] = {}
    for k, t in enumerate(titulos):
        clave = ' '.join(words(t))
        if not clave:
            continue
        if clave in por_clave:
            uni(por_clave[clave], k)
        else:
            por_clave[clave] = k
    # (2) Títulos levemente iguales: misma señal que v4.31/v4.50/v4.59.
    inv: Dict[str, List[int]] = defaultdict(list)
    for k, ws in enumerate(puente_ws):
        for w in ws:
            inv[w].append(k)
    for k in range(n):
        conteo: Dict[int, int] = defaultdict(int)
        for w in puente_ws[k]:
            for j in inv[w]:
                if j > k:
                    conteo[j] += 1
        for j, inter in conteo.items():
            if inter < 2:
                continue
            puente = _puente_titulos(puente_ws[k], puente_ws[j])
            if puente < 2:
                continue
            # v4.87 (restaurado de v4.71): mismo molde de titular con otro
            # lugar/persona no es la misma noticia.
            if _conflicto_nombre_propio(
                    titulos[k], _texto_fila(rows[idx_validos[k]], km),
                    titulos[j], _texto_fila(rows[idx_validos[j]], km), marca_toks):
                continue
            if estricta:
                # v1.31: solo títulos iguales o muy parecidos.
                if max(fuzz.ratio(nz(titulos[k]), nz(titulos[j])),
                       fuzz.token_sort_ratio(nz(titulos[k]), nz(titulos[j]))) \
                        >= UMBRAL_EVIDENCIA_TITULO * 100:
                    uni(k, j)
                continue
            s = fuzz.token_set_ratio(titulos[k], titulos[j], score_cutoff=70)
            if (s >= 80) or (s >= 70 and puente >= 3):
                uni(k, j)
            elif puente >= 5:
                s2 = fuzz.token_set_ratio(titulos[k], titulos[j])
                if s2 >= 60:
                    uni(k, j)

    def _sub_final(i):
        if i in ajustes_subtema and nz(ajustes_subtema[i]):
            return ajustes_subtema[i]
        gid = mapa.get(i)
        return (etiquetas.get(gid) or {}).get('sub_tema') or ''

    cambios = 0
    buckets: Dict[int, List[int]] = defaultdict(list)
    for k in range(n):
        buckets[find(k)].append(k)
    for miembros in buckets.values():
        if len(miembros) < 2:
            continue
        filas = [idx_validos[k] for k in miembros]
        gids = [gid_de[k] for k in miembros]
        actuales = [_sub_final(i) for i in filas]
        vals = [s for s in actuales if nz(s) and nz(s) != '-']
        if not vals:
            continue
        c = Counter(vals)
        top = c.most_common()
        me = top[0][1]
        cand = [v for v, q in top if q == me]
        canon = max(cand, key=lambda s: (len(s.split()), len(s)))
        for gid in set(gids):
            if gid is None:
                continue
            e = etiquetas.setdefault(gid, {})
            if e.get('sub_tema') != canon:
                e['sub_tema'] = canon
        for i, act in zip(filas, actuales):
            if act != canon:
                ajustes_subtema[i] = canon
                cambios += 1
    return cambios


def _sanitizar_fusiones(fusiones, n):
    """Limpia la respuesta del modelo: >=2 índices distintos por grupo y sin
    repetir un índice en dos grupos (mapeo determinista).

    Tolera índices 0-based o 1-based: si el mínimo es 0 y el máximo < n se
    interpretan como 0-based; si están en [1, n], como 1-based. Sin esto, una
    respuesta 0-based se descartaba en silencio y no se fusionaba nada.
    """
    limpias = []
    usados = set()
    for f in fusiones or []:
        crudos = []
        for x in f or []:
            try:
                crudos.append(int(x))
            except Exception:
                continue
        if not crudos:
            continue
        if min(crudos) >= 1 and max(crudos) <= n:
            idxs = [c - 1 for c in crudos]
        elif min(crudos) >= 0 and max(crudos) < n:
            idxs = list(crudos)
        else:
            continue
        unicos = []
        for i in idxs:
            if i not in unicos and i not in usados:
                unicos.append(i)
        if len(unicos) >= 2:
            limpias.append(unicos)
            usados.update(unicos)
    return limpias


def _canonico_de_fusion(idxs, textos, conteo):
    """Representante del grupo fusionado: el más frecuente; en empate, el MÁS
    LARGO (más específico). El empate corto-elegido degradaba la especificidad
    del subtema («Conversatorio» ganaba a «Participación en el conversatorio
    de salud mental»). Devuelve el texto original (verbatim) del elegido."""
    mejor = None
    for i in idxs:
        t = textos[i]
        clave = (conteo.get(nz(t), 0), len(t))
        if mejor is None or clave > mejor[0]:
            mejor = (clave, t)
    return mejor[1]


def unificar_subtemas_llm(cfg, grupos, etiquetas, uso=None):
    """Pase final (1 sola llamada LLM): fusiona subtemas que son el mismo
    asunto aunque la redaccion difiera entre lotes.

    Los lotes de etiquetado corren en paralelo sin verse entre si y la
    canonizacion determinista solo caza variantes de redaccion parecida
    («Inauguración del laboratorio» vs «Inaguración del laboratorio»), no
    parafrasis («Apertura del laboratorio»). Esta pasada recibe la lista
    completa de subtemas unicos y pide al modelo agrupar solo los que son
    EXACTAMENTE el mismo hecho/asunto. Conservadora por diseño: ante la
    duda no fusiona (un tema incorrecto es peor que dos subtemas pequenos);
    en empate de frecuencia conserva el subtema MAS especifico (el mas
    largo), y no fusiona si algún miembro es Negativo (v4.62: Positivo /
    Neutro sí se fusionan y el voto final reconcilia el tono después).
    Si la llamada falla, no rompe el pipeline: devuelve 0.
    """
    vistos = {}
    for e in etiquetas.values():
        s = (e.get('sub_tema') or '').strip()
        if s and nz(s) not in vistos:
            vistos[nz(s)] = s
    textos = list(vistos.values())
    if len(textos) <= 1:
        return 0
    # Un titular corto de ejemplo por subtema, para desambiguar.
    gid_por_sub = {}
    for gid, e in etiquetas.items():
        k = nz(e.get('sub_tema'))
        if k and k not in gid_por_sub:
            gid_por_sub[k] = gid
    grupo_por_gid = {g.get('grupo'): g for g in grupos}
    lineas = []
    for i, t in enumerate(textos, 1):
        g = grupo_por_gid.get(gid_por_sub.get(nz(t))) or {}
        tit = str(g.get('titulo') or '')[:110].strip()
        lineas.append('%d. «%s»%s' % (i, t, ' — ej.: «%s»' % tit if tit else ''))
    mensajes = [
        {'role': 'system',
         'content': 'Unificas nombres de subtemas de un dossier de prensa. Solo agrupas '
                    'los que describen EXACTAMENTE el mismo hecho o asunto específico. '
                    'Respondes únicamente en JSON.'},
        {'role': 'user',
         'content': (
             'SUBTEMAS:\n' + '\n'.join(lineas) + '\n\n'
             'Reglas:\n'
             '1. Fusiona SOLO los que describen exactamente el mismo hecho o asunto '
             'específico (p. ej. «Inauguración del laboratorio» y «Apertura del laboratorio»).\n'
             '2. ANTE LA DUDA, NO FUSIONES: es preferible dejar dos subtemas separados '
             'que unir dos asuntos distintos.\n'
             '3. No fusiones por palabras genéricas (prevención, impacto, crisis, jóvenes, '
             'mujeres) ni porque mencionen la misma marca, persona o ciudad.\n'
             '4. Si difieren en ciudad, persona, fecha, entidad o alcance, NO los fusiones.\n'
             'Responde {"fusiones": [[i, j], ...]} con los números de la lista (empezando '
             'en 1) que sí son el mismo asunto. Si ninguno, {"fusiones": []}.')},
    ]
    try:
        data = _json_loose(llamar_llm(cfg, mensajes, json_mode=True,
                                      max_tokens=2000, uso=uso)) or {}
    except Exception:
        return 0
    fusiones = _sanitizar_fusiones(data.get('fusiones'), len(textos))
    if not fusiones:
        return 0
    conteo = Counter(nz(e.get('sub_tema')) for e in etiquetas.values()
                     if e.get('sub_tema'))
    cambios = 0
    for idxs in fusiones:
        miembros = {nz(textos[i]) for i in idxs}
        # v4.62: el veto total por tono distinto creaba un bloqueo
        # circular en Unsimón 2026-10-29: la misma historia salía
        # Positivo en unas notas y Neutro en otras, así que la fusión
        # LLM nunca ocurría y el voto final por subtema (que corre
        # DESPUÉS y sí reconcilia el tono) nunca veía un subtema común.
        # Se mantiene solo el veto que protege un señalamiento real:
        # si algún miembro es Negativo, no se fusiona. Positivo/Neutro
        # se reconcilian después por voto, como ya hace el pipeline.
        tonos = {((etiquetas.get(g) or {}).get('tono') or 'Neutro')
                 for g, e in etiquetas.items() if nz(e.get('sub_tema')) in miembros}
        if 'Negativo' in tonos:
            continue
        canon = _canonico_de_fusion(idxs, textos, conteo)
        canon_k = nz(canon)
        for e in etiquetas.values():
            k = nz(e.get('sub_tema'))
            if k in miembros and k != canon_k:
                e['sub_tema'] = canon
                cambios += 1
    if cambios:
        _ULTIMO_RESUMEN['subtemas_unificados_llm'] = cambios
    return cambios


# ============================================================================
# v1.29 (2026-11-02): COHERENCIA POR HECHO.
#
# Problema reportado: noticias iguales o similares quedaban con subtemas
# distintos (y a veces con tono distinto), y algunos subtemas no tenían
# relación con la noticia. Causas encontradas:
#   1. Los lotes de etiquetado corren en paralelo y no se ven entre sí, y la
#      unificación LLM previa solo veía la LISTA de subtemas (sin la
#      noticia), con veto total ante cualquier Negativo.
#   2. Los pases finales por fila (fidelidad, anti-copia, título-final)
#      reescriben subtemas DESPUÉS de que el tono ya se había unificado, así
#      que el mismo subtema final podía salir con tonos distintos.
# Solución en dos piezas:
#   * `consolidar_hechos_llm`: el modelo ve TODAS las noticias (titular +
#     entrada + subtema propuesto) y agrupa las que cuentan el mismo hecho
#     con un único subtema. Cada fusión se valida en código: el subtema
#     elegido debe ser fiel (nombres propios + asunto) al titular/cuerpo de
#     CADA noticia del hecho; si no, no se agrupa (agrupar con lógica, no
#     agrupar por agrupar). También corrige subtemas que no corresponden a
#     su noticia, solo si el actual falla el cotejo de fidelidad.
#   * `garantizar_coherencia_hecho`: último pase antes de volcar. Misma
#     noticia (mismo grupo, mismo hecho consolidado o mismo titular) =>
#     mismo subtema, si existe un rótulo fiel a todas; y mismo subtema
#     final => mismo tono (mayoría por número de notas; empate => Neutro).
# ============================================================================
TAM_BLOQUE_CONSOLIDACION = 140


def _fuentes_grupo(g: dict, solo_contexto: bool = False) -> Tuple[str, str]:
    """(titulares, cuerpo+contexto) de un grupo para los cotejos de fidelidad.

    v1.30: con `solo_contexto=True` (validación de AGRUPACIONES) el cotejo
    es contra el titular y el Contexto analizado, no contra todo el cuerpo:
    dos noticias solo se agrupan si el subtema común corresponde a lo que
    dice el Contexto analizado de cada una (pedido del usuario
    2026-11-02). Sin Contexto analizado se usa el cuerpo."""
    tit = ' '.join([str(g.get('titulo') or '')] + [str(t) for t in (g.get('titulos_alt') or [])])
    ctx = ' '.join([str(g.get('contexto_marca') or ''), str(g.get('contexto') or '')]).strip()
    if solo_contexto and ctx:
        return tit, ctx
    txt = ' '.join([str(g.get('texto') or ''), ctx])
    return tit, txt


def _rotulo_fiel(s: str, tit: str, txt: str, brand: str = '',
                 aliases: Sequence[str] = ()) -> bool:
    """Nombres propios y asunto del rótulo presentes en la noticia."""
    return (_etiqueta_fiel_a_texto(s, tit, txt, brand, aliases)
            and _asunto_fiel_a_texto(s, tit, txt, brand, aliases))


def _rotulo_bien_formado(s: str, titulos: Sequence[str]) -> bool:
    """Sin problemas duros de `validar` frente a ninguno de los titulares."""
    s = str(s or '').strip()
    if not s:
        return False
    for t in (titulos or ['']):
        pr = validar(s, 'Neutro', [t])
        if any(not p.startswith('revisar_anclaje') for p in pr):
            return False
    return True


def _orden_por_afinidad(grupos: Sequence[dict], etiquetas: Dict[int, dict]) -> List[dict]:
    """Ordena los grupos para que las noticias parecidas queden contiguas
    (y así en el mismo bloque de consolidación cuando hay muchos grupos).
    Recorrido en anchura sobre un grafo de palabras distintivas compartidas
    (subtema + titular)."""
    toks = {}
    for g in grupos:
        e = etiquetas.get(g['grupo']) or {}
        toks[g['grupo']] = (_contenido_discriminante(
            '%s %s' % (e.get('sub_tema') or '', g.get('titulo') or ''))
            - GENERICO_NO_UNEN)
    por_tok = defaultdict(list)
    for gid, ts in toks.items():
        for t in ts:
            por_tok[t].append(gid)
    vecinos = defaultdict(Counter)
    for lst in por_tok.values():
        if len(lst) > 40:  # palabra omnipresente: no es puente
            continue
        for a in lst:
            for b in lst:
                if a != b:
                    vecinos[a][b] += 1
    por_id = {g['grupo']: g for g in grupos}
    vistos, orden = set(), []
    for g in grupos:
        if g['grupo'] in vistos:
            continue
        cola = [g['grupo']]
        vistos.add(g['grupo'])
        while cola:
            x = cola.pop(0)
            orden.append(por_id[x])
            for y, _n in vecinos[x].most_common():
                if y not in vistos:
                    vistos.add(y)
                    cola.append(y)
    return orden


def prompt_consolidacion(cfg: dict, bloque: Sequence[dict],
                         etiquetas: Dict[int, dict]) -> List[dict]:
    lineas = []
    for g in bloque:
        e = etiquetas.get(g['grupo']) or {}
        ctx = sq(g.get('contexto_marca') or g.get('contexto') or g.get('texto') or '')[:320]
        lineas.append('id=%d | SUBTEMA PROPUESTO: «%s» | TITULAR: %s | CONTEXTO ANALIZADO: %s'
                      % (g['grupo'], e.get('sub_tema') or '', sq(g.get('titulo') or '')[:200],
                         ctx))
    marca = cfg.get('brand') or 'la entidad'
    voceros = ', '.join(cfg.get('voceros') or []) or 'no definido'
    guia = (cfg.get('guia_subtema') or '').strip()
    sistema = (
        'Eres editor jefe de un monitoreo de medios en Colombia para %s (voceros: %s). '
        'Revisas los subtemas de un dossier completo para que sean COHERENTES: la misma '
        'noticia o el mismo hecho lleva exactamente el mismo subtema, y cada subtema '
        'describe de verdad su noticia. Respondes solo JSON.' % (marca, voceros))
    usuario = (
        'NOTICIAS DEL DOSSIER (cada id es un grupo de notas):\n' + '\n'.join(lineas) + '\n\n'
        'TAREA\n'
        '1. Agrupa los ids que cuentan el MISMO HECHO: el mismo anuncio, decisión, obra, '
        'evento, incidente, polémica o declaración, aunque lo cuenten medios distintos, con '
        'otras palabras o con otro ángulo del MISMO hecho (anuncio, detalles, reacciones a ese hecho).\n'
        '   Solo agrupa si el CONTEXTO ANALIZADO de cada noticia confirma que es el mismo hecho; '
        'no basta con que los subtemas o titulares se parezcan.\n'
        '2. Es normal que muchas noticias queden SOLAS (un hecho con un solo id): no fuerces '
        'agrupaciones. NO agrupes hechos distintos que solo comparten la entidad, el alcalde, el vocero, '
        'la ciudad, el sector o una palabra genérica (seguridad, movilidad, salud, obras). '
        'Dos anuncios distintos del mismo alcalde son dos hechos. Ante la duda, NO agrupes.\n'
        '3. Para cada hecho escribe UN subtema de 3 a 5 palabras, frase nominal, que '
        'sirva para TODAS sus noticias: si uno de los propuestos ya lo hace, reutilízalo '
        'tal cual. No copies el titular, no empieces con verbo ni preposición, no uses '
        'rótulos vacíos (Gestión del alcalde, Noticias de Bogotá, Alcaldía de Bogotá).\n'
        '4. Si un subtema propuesto NO describe su noticia (habla de otro asunto), '
        'corrígelo con el hecho principal de esa noticia.\n'
        '5. Todos los ids deben aparecer exactamente una vez (un hecho puede tener un solo id).\n'
        + ('6. GUÍA DEL CLIENTE PARA EL SUBTEMA (prevalece sobre el punto 3; hechos distintos '
           'del mismo tema pueden llevar el mismo subtema): %s\n' % guia if guia else '')
        + '\nResponde {"hechos":[{"ids":[<id>,...],"sub_tema":"..."}]}')
    return [{'role': 'system', 'content': sistema}, {'role': 'user', 'content': usuario}]


def _aplicar_hecho_consolidado(ids: Sequence[int], propuesta: str,
                               por_id: Dict[int, dict], etiquetas: Dict[int, dict],
                               brand: str, aliases: Sequence[str],
                               clave_hecho: str) -> int:
    """Aplica un hecho devuelto por el modelo, validado en código.
    Devuelve cuántos grupos cambiaron de subtema."""
    ids = [i for i in ids if i in por_id and i in etiquetas]
    if not ids:
        return 0
    fuentes = {i: _fuentes_grupo(por_id[i], solo_contexto=len(ids) > 1) for i in ids}
    titulos = [str(por_id[i].get('titulo') or '') for i in ids]
    propuesta = re.sub(r'\s+', ' ', str(propuesta or '')).strip(' .«»"\'')
    cambios = 0
    if len(ids) == 1:
        gid = ids[0]
        e = etiquetas[gid]
        e['hecho'] = clave_hecho
        actual = (e.get('sub_tema') or '').strip()
        tit, txt = fuentes[gid]
        # Corrección de un subtema ajeno: solo si el actual NO es fiel a su
        # noticia y la propuesta sí lo es.
        if (propuesta and nz(propuesta) != nz(actual)
                and actual and not _rotulo_fiel(actual, tit, txt, brand, aliases)
                and _rotulo_fiel(propuesta, tit, txt, brand, aliases)
                and _rotulo_bien_formado(propuesta, titulos)):
            e['sub_tema'] = propuesta
            cambios += 1
        return cambios
    # Candidatos: la propuesta del modelo y luego los subtemas actuales del
    # hecho (más notas primero). Gana el primero bien formado y fiel a TODAS
    # las noticias del hecho; si ninguno lo es, no se agrupa.
    peso = Counter()
    forma = {}
    for i in ids:
        s = (etiquetas[i].get('sub_tema') or '').strip()
        if s:
            peso[nz(s)] += int(por_id[i].get('n') or 1)
            forma.setdefault(nz(s), s)
    candidatos = ([propuesta] if propuesta else []) + \
        [forma[k] for k, _n in sorted(peso.items(), key=lambda kv: (-kv[1], -len(kv[0])))]
    canon = ''
    for c in candidatos:
        if _rotulo_bien_formado(c, titulos) and all(
                _rotulo_fiel(c, t, x, brand, aliases) for t, x in fuentes.values()):
            canon = c
            break
    if not canon:
        # Sin rótulo fiel a todas: no se agrupan; cada grupo es su propio hecho.
        for i in ids:
            etiquetas[i]['hecho'] = '%s_%d' % (clave_hecho, i)
        return 0
    for i in ids:
        e = etiquetas[i]
        e['hecho'] = clave_hecho
        if nz(e.get('sub_tema') or '') != nz(canon):
            e['sub_tema'] = canon
            cambios += 1
    return cambios


# ============================================================================
# v1.31 (2026-11-02): AGRUPACIÓN ESTRICTA POR EVIDENCIA.
# Regla del usuario: dos noticias comparten subtema SOLO si son iguales o
# muy parecidas: título igual o similar, Contexto analizado similar, o
# CuerpoEs igual o similar. No se agrupa por tema ni por parecido del
# rótulo; las notas que no se parecen a otras conservan su subtema.
# ============================================================================
UMBRAL_EVIDENCIA_TITULO = 0.85    # ratio / token_sort sobre palabras de contenido
UMBRAL_EVIDENCIA_CONTEXTO = 0.50  # solapamiento de 5-gramas del Contexto analizado
UMBRAL_EVIDENCIA_CUERPO = 0.50    # solapamiento de 5-gramas del cuerpo


def grafo_evidencia_grupos(grupos: Sequence[dict], excluir=()) -> Dict[int, set]:
    """Aristas entre grupos con evidencia de ser la misma noticia o una muy
    parecida: título (cualquiera de sus titulares) igual o similar con >=2
    palabras de contenido en común, o Contexto analizado / cuerpo con
    pasajes literales compartidos. Devuelve {grupo: {grupos vecinos}}."""
    from rapidfuzz import fuzz
    ids = [g['grupo'] for g in grupos]
    vec = {i: set() for i in ids}
    if len(grupos) < 2:
        return vec
    por_g = {g['grupo']: g for g in grupos}

    def _txt_g(g):
        return ' '.join([' '.join(g.get('titulos_alt') or []), str(g.get('texto') or ''),
                         str(g.get('contexto') or '')])

    def _tits_g(g):
        return [str(g.get('titulo') or '')] + [str(t) for t in (g.get('titulos_alt') or [])]
    tits, ctit = {}, {}
    for g in grupos:
        ts = [str(g.get('titulo') or '')] + [str(t) for t in (g.get('titulos_alt') or [])]
        tits[g['grupo']] = []
        ctit[g['grupo']] = set()
        for t in ts:
            ws = [w for w in words(t) if w not in GENERIC_TITULO]
            if ws:
                tits[g['grupo']].append(' '.join(ws))
                ctit[g['grupo']].update(ws)
    # Índice por palabra de título para no comparar todos contra todos.
    por_w = defaultdict(set)
    for gid, ws in ctit.items():
        for w in ws:
            por_w[w].add(gid)
    for gid in ids:
        cand = set()
        for w in ctit[gid]:
            cand |= por_w[w]
        for o in cand:
            if o <= gid or len(ctit[gid] & ctit[o]) < 2:
                continue
            ok = any(max(fuzz.ratio(a, b), fuzz.token_sort_ratio(a, b)) / 100.0
                     >= UMBRAL_EVIDENCIA_TITULO
                     for a in tits[gid] for b in tits[o])
            if ok and conflicto_entre_bloques(
                    _tits_g(por_g[gid]), _txt_g(por_g[gid]),
                    _tits_g(por_g[o]), _txt_g(por_g[o]), excluir):
                ok = False  # v4.71/v4.72: mismo molde, otro lugar/persona
            if ok:
                vec[gid].add(o)
                vec[o].add(gid)
    # Contexto analizado y cuerpo: 5-gramas con índice invertido.
    for campo, umbral in (('contexto', UMBRAL_EVIDENCIA_CONTEXTO),
                          ('texto', UMBRAL_EVIDENCIA_CUERPO)):
        gr = {}
        for g in grupos:
            src = g.get('contexto_marca') or g.get('contexto') if campo == 'contexto' else g.get('texto')
            gr[g['grupo']] = grams(words(nz(src or '')), 5)
        inv = defaultdict(set)
        for gid, gs in gr.items():
            for x in gs:
                inv[x].add(gid)
        for gid, gs in gr.items():
            if len(gs) < 6:
                continue
            hits = Counter()
            for x in gs:
                for o in inv[x]:
                    if o != gid:
                        hits[o] += 1
            for o, inter in hits.items():
                den = min(len(gs), len(gr[o]))
                if den >= 6 and inter >= 6 and inter / den >= umbral:
                    if o in vec[gid]:
                        continue
                    if conflicto_entre_bloques(
                            _tits_g(por_g[gid]), _txt_g(por_g[gid]),
                            _tits_g(por_g[o]), _txt_g(por_g[o]), excluir):
                        continue  # v4.71/v4.72: mismo molde, otro lugar/persona
                    vec[gid].add(o)
                    vec[o].add(gid)
    return vec


def componentes_evidencia(vec: Dict[int, set], grupos: Optional[Sequence[dict]] = None,
                          excluir=()) -> List[List[int]]:
    """Componentes conexas (>=2 grupos) del grafo de evidencia.

    v4.72: con `grupos`, una arista no une dos componentes si sus bloques
    chocan por nombre propio (`conflicto_entre_bloques`): sin esto, un
    grupo puente encadenaba noticias del mismo molde en lugares distintos."""
    if grupos:
        por_g = {g['grupo']: g for g in grupos}
        par = {g: g for g in vec}

        def find(x):
            while par[x] != x:
                par[x] = par[par[x]]
                x = par[x]
            return x
        miembros = {g: [g] for g in vec}

        def _tits(ms):
            return [t for m in ms for t in [str((por_g.get(m) or {}).get('titulo') or '')]
                    + [str(x) for x in ((por_g.get(m) or {}).get('titulos_alt') or [])]]

        def _txt(ms):
            return ' '.join(' '.join([str((por_g.get(m) or {}).get('texto') or '')[:3000],
                                      str((por_g.get(m) or {}).get('contexto') or '')[:2000]])
                            for m in ms[:8])
        for a in sorted(vec):
            for b in sorted(vec[a]):
                ra, rb = find(a), find(b)
                if ra == rb:
                    continue
                if conflicto_entre_bloques(_tits(miembros[ra]), _txt(miembros[ra]),
                                           _tits(miembros[rb]), _txt(miembros[rb]), excluir):
                    continue
                nueva, vieja = min(ra, rb), max(ra, rb)
                par[vieja] = nueva
                miembros[nueva] = miembros[nueva] + miembros.pop(vieja)
        return [sorted(ms) for _r, ms in sorted(miembros.items()) if len(ms) > 1]
    vistos, comps = set(), []
    for gid in sorted(vec):
        if gid in vistos or not vec[gid]:
            continue
        pila, comp = [gid], []
        vistos.add(gid)
        while pila:
            x = pila.pop()
            comp.append(x)
            for y in vec[x]:
                if y not in vistos:
                    vistos.add(y)
                    pila.append(y)
        comps.append(sorted(comp))
    return comps


def consolidar_por_evidencia(cfg: dict, grupos: Sequence[dict], etiquetas: Dict[int, dict],
                             uso: Optional[dict] = None,
                             workers: int = WORKERS_DEFECTO) -> int:
    """Consolidación estricta (v1.31). Solo los grupos con evidencia de ser
    la misma noticia (ver `grafo_evidencia_grupos`) se evalúan para
    compartir subtema; el resto queda solo, sin llamada al modelo.

    Por cada componente con evidencia: si uno de sus subtemas es bien
    formado y fiel al titular + Contexto analizado de TODOS, se adopta
    sin LLM (rápido y determinista). Si no, una llamada pequeña al modelo
    solo con ese componente decide qué notas son la misma noticia y su
    subtema común, validado igual. Cada grupo queda con su clave de hecho
    (para el tono por noticia). Devuelve grupos con subtema cambiado."""
    grupos = [g for g in grupos if g.get('grupo') in etiquetas]
    por_id = {g['grupo']: g for g in grupos}
    brand = cfg.get('brand') or ''
    aliases = list(cfg.get('aliases') or [])
    for g in grupos:
        etiquetas[g['grupo']]['hecho'] = 'g%d' % g['grupo']
    # v4.87: guarda de nombre propio (mismo molde, otro lugar/persona) en
    # el grafo y entre componentes, restaurada de v4.72.
    _excl_ev = _tokens_marca(brand, aliases, cfg.get('voceros') or [])
    comps = componentes_evidencia(grafo_evidencia_grupos(grupos, excluir=_excl_ev),
                                  grupos=grupos, excluir=_excl_ev)
    cambios = 0
    pendientes = []
    for n, comp in enumerate(comps, 1):
        clave = 'e%d' % n
        fuentes = {i: _fuentes_grupo(por_id[i], solo_contexto=True) for i in comp}
        titulos = [str(por_id[i].get('titulo') or '') for i in comp]
        peso, forma = Counter(), {}
        for i in comp:
            s_ = (etiquetas[i].get('sub_tema') or '').strip()
            if s_:
                peso[nz(s_)] += int(por_id[i].get('n') or 1)
                forma.setdefault(nz(s_), s_)
        canon = ''
        for k, _n in sorted(peso.items(), key=lambda kv: (-kv[1], -len(kv[0]))):
            c = forma[k]
            if _rotulo_bien_formado(c, titulos) and all(
                    _rotulo_fiel(c, t, x, brand, aliases) for t, x in fuentes.values()):
                canon = c
                break
        if canon:
            for i in comp:
                etiquetas[i]['hecho'] = clave
                if nz(etiquetas[i].get('sub_tema') or '') != nz(canon):
                    etiquetas[i]['sub_tema'] = canon
                    cambios += 1
        else:
            pendientes.append((clave, comp))
    if pendientes:
        def _trabajo(item):
            clave, comp = item
            bloque = [por_id[i] for i in comp]
            try:
                txt = llamar_llm(cfg, prompt_consolidacion(cfg, bloque, etiquetas),
                                 json_mode=True, max_tokens=1500, uso=uso)
                return item, (_json_loose(txt) or {})
            except Exception:
                return item, None
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
            respuestas = list(ex.map(_trabajo, pendientes))
        for (clave, comp), data in respuestas:
            if not isinstance(data, dict):
                continue
            usados = set()
            for k, h in enumerate(data.get('hechos') or []):
                if not isinstance(h, dict):
                    continue
                ids = []
                for x in h.get('ids') or []:
                    try:
                        x = int(x)
                    except Exception:
                        continue
                    if x in comp and x not in usados and x not in ids:
                        ids.append(x)
                if len(ids) < 2:
                    continue  # en modo estricto no se corrigen notas sueltas
                usados.update(ids)
                cambios += _aplicar_hecho_consolidado(
                    ids, h.get('sub_tema') or '', por_id, etiquetas, brand, aliases,
                    '%s_%d' % (clave, k))
    if cambios:
        _ULTIMO_RESUMEN['subtemas_consolidados_por_evidencia'] = cambios
    _ULTIMO_RESUMEN['componentes_evidencia'] = len(comps)
    return cambios


def consolidar_hechos_llm(cfg: dict, grupos: Sequence[dict], etiquetas: Dict[int, dict],
                          uso: Optional[dict] = None, workers: int = WORKERS_DEFECTO,
                          tam_bloque: int = TAM_BLOQUE_CONSOLIDACION) -> Optional[int]:
    """Consolidación de subtemas por hecho con la noticia a la vista.

    Devuelve el número de grupos cuyo subtema cambió, o None si ninguna
    llamada al modelo respondió (el llamador usa entonces la unificación
    anterior por lista de subtemas)."""
    grupos = [g for g in grupos if g.get('grupo') in etiquetas]
    if len(grupos) <= 1:
        return 0
    brand = cfg.get('brand') or ''
    aliases = list(cfg.get('aliases') or [])
    por_id = {g['grupo']: g for g in grupos}
    orden = _orden_por_afinidad(grupos, etiquetas)
    bloques = [orden[i:i + tam_bloque] for i in range(0, len(orden), tam_bloque)]

    def _trabajo(bloque):
        try:
            txt = llamar_llm(cfg, prompt_consolidacion(cfg, bloque, etiquetas),
                             json_mode=True, max_tokens=6000, uso=uso)
            return bloque, (_json_loose(txt) or {})
        except Exception:
            return bloque, None

    if len(bloques) > 1:
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
            respuestas = list(ex.map(_trabajo, bloques))
    else:
        respuestas = [_trabajo(bloques[0])]
    if all(r is None for _b, r in respuestas):
        return None
    cambios = 0
    n_hecho = 0
    for bloque, data in respuestas:
        if not isinstance(data, dict):
            continue
        validos = {g['grupo'] for g in bloque}
        usados = set()
        for h in data.get('hechos') or []:
            if not isinstance(h, dict):
                continue
            ids = []
            for x in h.get('ids') or []:
                try:
                    x = int(x)
                except Exception:
                    continue
                if x in validos and x not in usados and x not in ids:
                    ids.append(x)
            if not ids:
                continue
            usados.update(ids)
            n_hecho += 1
            cambios += _aplicar_hecho_consolidado(
                ids, h.get('sub_tema') or '', por_id, etiquetas, brand, aliases,
                'h%d' % n_hecho)
    if cambios:
        _ULTIMO_RESUMEN['subtemas_consolidados_por_hecho'] = cambios
    return cambios


def _desempate_tono(empatados, texto: str, brand: str = '',
                    aliases: Sequence[str] = (), voceros: Sequence[str] = ()) -> str:
    """v1.31: desempate de tono dentro de la MISMA noticia con la evidencia
    del texto: Positivo/Neutro => Positivo si la marca o su vocero ejecuta
    una gestión y no hay crítica dirigida; Negativo/Neutro => Negativo si
    hay crítica dirigida a la marca o sus voceros; otro caso => Neutro."""
    emp = set(empatados)
    if not brand and not aliases and not voceros:
        return 'Neutro'
    blancos = _con_voceros(aliases, voceros)
    actores = [nz(x) for x in [brand] + blancos if x and len(nz(x)) >= 4]
    critica = _marca_blanco_de_critica(texto, brand, blancos)
    if emp == {'Positivo', 'Neutro'} and not critica and _marca_sujeto_de_gestion(texto, actores):
        return 'Positivo'
    if emp == {'Negativo', 'Neutro'} and critica:
        return 'Negativo'
    return 'Neutro'


def unificar_por_asunto_titular(rows, mapa, etiquetas, ajustes_subtema, km,
                                brand='', aliases=(), voceros=()):
    """v1.33 (agrupación estricta): un solo subtema por ASUNTO o evento grande.

    Regla del usuario 2026-11-02 («cobertura de una muerte o un evento
    grande: un solo subtema para todas las notas»), calibrada con 132 notas
    etiquetadas a mano: el asunto es una frase distintiva de 2 palabras de
    contenido (sin marca, fechas, cifras ni genéricos) que se repite en los
    TITULARES de al menos 3 notas distintas («navarro wolff», «pico placa»,
    «plan retorno»). Las notas que comparten una de esas frases forman un
    bloque; cada nota toma el subtema más frecuente del bloque que sea bien
    formado y fiel a su titular + Contexto analizado + inicio del cuerpo. Si
    ninguno lo es, la nota conserva el suyo (no se fuerza). En la repetición:
    Navarro Wolff 19 -> 6 subtemas, pico y placa 7 -> 4, sin mezclas nuevas.
    Devuelve el dict de ajustes actualizado."""
    ajustes = dict(ajustes_subtema or {})
    filas = [i for i, r in enumerate(rows) if not r.get('is_duplicate') and mapa.get(i) is not None]
    if len(filas) < 3:
        return ajustes
    marca = _tokens_marca(brand, aliases, voceros)

    def _toks(t):
        return [w for w in words(nz(t)) if w not in GENERIC_TITULO and w not in CONECT
                and w not in marca and w not in _FECHA_TITULO and not w.isdigit() and len(w) >= 3]

    def _big(t):
        ws = _toks(t)
        return {(a, b) for a, b in zip(ws, ws[1:])}
    tit = {i: _titulo_fila(rows[i], km) for i in filas}
    df = Counter(b for t in dict.fromkeys(tit.values()) for b in _big(t))
    claves = {b for b, c in df.items() if c >= 3}
    if not claves:
        return ajustes
    par = {i: i for i in filas}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x
    # v4.87 (restaurado de v4.71): una frase repetida («casos dengue»,
    # «pico placa») no une notas del mismo molde en otro lugar o con otra
    # persona (ver _conflicto_nombre_propio): «Pico y placa en Bogotá» y
    # «Pico y placa en Medellín» son asuntos distintos.
    miembros_b = defaultdict(list)
    for i in filas:
        for b in _big(tit[i]) & claves:
            for j in miembros_b[b]:
                if find(i) == find(j):
                    continue
                if _conflicto_nombre_propio(tit[i], _texto_fila(rows[i], km),
                                            tit[j], _texto_fila(rows[j], km), marca):
                    continue
                ra, rb = find(i), find(j)
                par[max(ra, rb)] = min(ra, rb)
            miembros_b[b].append(i)

    def _final(i):
        return (ajustes.get(i) or '').strip() or \
            str((etiquetas.get(mapa.get(i)) or {}).get('sub_tema') or '').strip()

    def _fuente(i):
        c = str(rows[i].get('Contexto analizado') or '').strip()
        c = '' if c == '-' else c
        return '%s %s' % (c, _texto_fila(rows[i], km)[:1500])
    comp = defaultdict(list)
    for i in filas:
        comp[find(i)].append(i)
    for ms in comp.values():
        if len(ms) < 2:
            continue
        cnt = Counter(_final(i) for i in ms if _final(i))
        orden = sorted(cnt, key=lambda c: (-cnt[c], -len(c.split()), c))
        for i in ms:
            for c in orden:
                if _rotulo_bien_formado(c, [tit[i]]) and _rotulo_fiel(c, tit[i], _fuente(i), brand, aliases):
                    if nz(c) != nz(_final(i)):
                        ajustes[i] = c
                    break
    return ajustes


def unificar_variantes_rotulo_estricto(rows, mapa, etiquetas, ajustes_subtema, km,
                                       brand='', aliases=()):
    """v1.33 (agrupación estricta): une VARIANTES del mismo rótulo
    («Fallecimiento de Antonio Navarro» = «Fallecimiento de Antonio Navarro
    Wolff» = «Muerte de Antonio Navarro Wolff»), que la v1.31 dejaba
    separadas al apagar la canonización. Solo une rótulos que
    `_subtemas_mismo_hecho` considera el mismo hecho, y el rótulo elegido
    (el de más notas) debe ser bien formado y fiel al titular + Contexto
    analizado de CADA nota que lo recibe; si no lo es para una nota, esa
    nota conserva el suyo. Devuelve el dict de ajustes actualizado."""
    ajustes = dict(ajustes_subtema or {})
    finales = {}
    for i, row in enumerate(rows):
        if row.get('is_duplicate') or mapa.get(i) is None:
            continue
        lab = (ajustes.get(i) or '').strip() or \
            str((etiquetas.get(mapa.get(i)) or {}).get('sub_tema') or '').strip()
        if lab:
            finales[i] = lab
    forma, peso = {}, Counter()
    for i, lab in finales.items():
        forma.setdefault(nz(lab), lab)
        peso[nz(lab)] += 1
    claves = sorted(forma)
    if len(claves) < 2:
        return ajustes
    par = {k: k for k in claves}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x
    for a_i in range(len(claves)):
        for b_i in range(a_i + 1, len(claves)):
            a, b = claves[a_i], claves[b_i]
            if find(a) != find(b) and _subtemas_mismo_hecho(forma[a], forma[b]):
                par[find(b)] = find(a)
    comp = defaultdict(list)
    for k in claves:
        comp[find(k)].append(k)

    def _ctx(i):
        c = str(rows[i].get('Contexto analizado') or '').strip()
        return c if c and c != '-' else _texto_fila(rows[i], km)
    for ks in comp.values():
        if len(ks) < 2:
            continue
        orden = sorted(ks, key=lambda k: (-peso[k], -len(k.split()), k))
        filas = [i for i, lab in finales.items() if nz(lab) in ks]
        for i in filas:
            tit = _titulo_fila(rows[i], km)
            for k in orden:
                c = forma[k]
                if _rotulo_bien_formado(c, [tit]) and _rotulo_fiel(c, tit, _ctx(i), brand, aliases):
                    if nz(c) != nz(finales[i]):
                        ajustes[i] = c
                    break
    return ajustes


def sanear_subtemas_finales(rows, mapa, etiquetas, ajustes_subtema, km):
    """v1.34: revisión FINAL de forma, justo antes de exportar. Ningún
    Subtema_IA sale con comas o puntos, con pronombre inicial, como oración
    «sujeto + verbo» ni como copia de su titular. Para la fila con mala
    forma se prueba, en orden: el subtema que el modelo dio a su grupo, el
    más frecuente del grupo, el rótulo reparado y un respaldo nuevo del
    titular/cuerpo; gana el primero sin problemas. Si ninguno sirve, se usa
    el rótulo reparado (sin comas ni puntos) o, en último caso, las
    palabras distintivas. Devuelve el dict de ajustes actualizado."""
    ajustes = dict(ajustes_subtema or {})
    duros = {'puntuacion', 'inicio_pronombre', 'clausula_verbal', 'copia_titular',
             'verbo_inicial', 'preposicion_inicial', 'subtema_sin_hecho', 'caracter_marcador',
             'inicio_numero', 'inicio_guion'}
    por_grupo = defaultdict(list)
    for i, row in enumerate(rows):
        if not row.get('is_duplicate') and mapa.get(i) is not None:
            por_grupo[mapa[i]].append(i)

    def _final(i):
        return (ajustes.get(i) or '').strip() or \
            str((etiquetas.get(mapa.get(i)) or {}).get('sub_tema') or '').strip()

    def _malo(c, tit):
        if not c:
            return True
        return bool({x.split('(')[0] for x in validar(c, 'Neutro', [tit])} & duros)
    for gid, filas in por_grupo.items():
        grupo_lab = str((etiquetas.get(gid) or {}).get('sub_tema') or '').strip()
        frecuentes = [c for c, _n in Counter(_final(i) for i in filas).most_common()]
        for i in filas:
            tit = _titulo_fila(rows[i], km)
            actual = _final(i)
            if not _malo(actual, tit):
                continue
            txt = _texto_fila(rows[i], km)
            candidatos = [grupo_lab] + frecuentes + [
                _reparar_forma_subtema(actual), _subtema_especifico(tit, [txt])]
            # v4.71: el reemplazo también debe corresponder a ESTA fila
            # (nombres propios presentes en su título/cuerpo).
            elegido = next((c for c in candidatos if c and not _malo(c, tit)
                            and _etiqueta_fiel_a_texto(c, tit, txt)), '')
            if not elegido:
                elegido = _reparar_forma_subtema(actual) or \
                    ' '.join(_palabras_distintivas([txt, tit])).capitalize()
            if elegido and nz(elegido) != nz(actual):
                ajustes[i] = elegido
    return ajustes


def garantizar_coherencia_hecho(rows: List[dict], mapa: Dict[int, int],
                                etiquetas: Dict[int, dict],
                                ajustes_subtema: Optional[Dict[int, str]], km: dict,
                                brand: str = '', aliases: Sequence[str] = (),
                                voceros: Sequence[str] = (), tono_por_nota: bool = False
                                ) -> Tuple[Dict[int, str], int, int]:
    """Garantía FINAL (v1.29): misma noticia => mismo subtema y mismo tono.

    1. Subtema: une filas del mismo grupo, del mismo hecho consolidado o con
       el mismo titular (normalizado). Dentro de cada bloque, si hay varios
       rótulos, gana el más frecuente que sea bien formado y fiel a TODAS las
       filas del bloque. Si ninguno lo es (el bloque mezcla hechos), cada
       fila toma el rótulo más frecuente del bloque que sí le sea fiel.
    2. Tono: los grupos que comparten un subtema final (o un hecho
       consolidado) quedan con un solo tono: el de más notas; empate =>
       Neutro si está entre los empatados (regla de prudencia).

    Devuelve (ajustes, filas_con_subtema_cambiado, grupos_con_tono_cambiado).
    """
    ajustes = dict(ajustes_subtema or {})
    filas = [i for i, r in enumerate(rows) if not r.get('is_duplicate') and mapa.get(i) is not None]
    if not filas:
        return ajustes, 0, 0

    def _final(i):
        s = (ajustes.get(i) or '').strip()
        if not s:
            s = str((etiquetas.get(mapa.get(i)) or {}).get('sub_tema') or '').strip()
        return s

    finales = {i: _final(i) for i in filas}
    tit = {i: _titulo_fila(rows[i], km) for i in filas}
    # v1.30: el rótulo común de un bloque se coteja contra el Contexto
    # analizado de cada fila (sin él, contra el cuerpo).
    def _ctx_fila(i):
        c = str(rows[i].get('Contexto analizado') or '').strip()
        return c if c and c != '-' else _texto_fila(rows[i], km)
    txt = {i: _ctx_fila(i) for i in filas}

    par = {i: i for i in filas}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    def uni(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            par[max(ra, rb)] = min(ra, rb)

    primero = {}
    for i in filas:
        gid = mapa.get(i)
        claves = [('g', gid)]
        hecho = (etiquetas.get(gid) or {}).get('hecho')
        if hecho:
            claves.append(('h', hecho))
        nt = nz(tit[i])
        if len([w for w in nt.split() if w not in GENERIC_TITULO]) >= 3:
            claves.append(('t', nt))
        for c in claves:
            if c in primero:
                uni(i, primero[c])
            else:
                primero[c] = i

    bloques = defaultdict(list)
    for i in filas:
        bloques[find(i)].append(i)

    cambios_sub = 0
    for miembros in bloques.values():
        conteo = Counter(nz(finales[i]) for i in miembros if finales[i])
        if len(conteo) <= 1:
            continue
        forma = {}
        for i in miembros:
            if finales[i]:
                forma.setdefault(nz(finales[i]), finales[i])
        # Textos distintos del bloque (las réplicas no cuentan dos veces).
        distintas = {}
        for i in miembros:
            distintas.setdefault((nz(tit[i]), nz(txt[i])[:400]), i)
        reps = list(distintas.values())
        anclaje = {k: sum(1 for i in reps if _anclaje_titulo(forma[k], tit[i], brand, aliases))
                   for k in conteo}
        orden = sorted(conteo, key=lambda k: (-conteo[k], -anclaje[k], -len(k.split())))
        canon = ''
        for k in orden:
            c = forma[k]
            if _rotulo_bien_formado(c, [tit[i] for i in reps]) and all(
                    _rotulo_fiel(c, tit[i], txt[i], brand, aliases) for i in reps):
                canon = c
                break
        for i in miembros:
            nuevo = canon
            if not nuevo:
                for k in orden:
                    c = forma[k]
                    if _rotulo_fiel(c, tit[i], txt[i], brand, aliases) \
                            and _rotulo_bien_formado(c, [tit[i]]):
                        nuevo = c
                        break
            if nuevo and nz(nuevo) != nz(finales[i]):
                ajustes[i] = nuevo
                finales[i] = nuevo
                cambios_sub += 1

    if tono_por_nota:
        # v4.95: mismo hecho, mismo subtema; el tono de cada nota es suyo.
        return ajustes, cambios_sub, 0
    # --- tono: un subtema final (o un hecho) = un tono ---
    gids = sorted({mapa[i] for i in filas})
    pg = {g: g for g in gids}

    def find_g(x):
        while pg[x] != x:
            pg[x] = pg[pg[x]]
            x = pg[x]
        return x

    primero_g = {}
    for i in filas:
        gid = mapa[i]
        # v1.30: con consolidación, el tono se unifica por HECHO (misma
        # noticia), no por rótulo: el subtema es el tema («Metro de
        # Bogotá») y dos noticias distintas del mismo tema pueden tener
        # tonos distintos. Sin consolidación (fallo del modelo), se
        # conserva la unificación por subtema.
        hecho = (etiquetas.get(gid) or {}).get('hecho')
        if hecho:
            claves = [('h', hecho)]
        else:
            claves = [('s', nz(finales[i]))] if finales[i] else []
        if nz(_titulo_fila(rows[i], km)) and len(nz(_titulo_fila(rows[i], km)).split()) >= 4:
            claves.append(('t', nz(_titulo_fila(rows[i], km))))
        for c in claves:
            if c in primero_g:
                ra, rb = find_g(gid), find_g(primero_g[c])
                if ra != rb:
                    pg[max(ra, rb)] = min(ra, rb)
            else:
                primero_g[c] = gid
    notas = Counter(mapa[i] for i in filas)
    comp = defaultdict(list)
    for g in gids:
        comp[find_g(g)].append(g)
    cambios_tono = 0
    for miembros in comp.values():
        # v1.30: la misma noticia lleva el mismo TIPO (mayoría clara por
        # número de notas; en empate no se toca). GÉNERO no: es la forma
        # de cada pieza (una columna y una noticia del mismo hecho).
        if len(miembros) > 1:
            vt = Counter()
            for g in miembros:
                t = (etiquetas.get(g) or {}).get('tipo')
                if t:
                    vt[t] += notas[g]
            top_t = vt.most_common(2)
            if len(top_t) == 2 and top_t[0][1] > top_t[1][1]:
                for g in miembros:
                    e = etiquetas.get(g)
                    if e is not None and e.get('tipo'):
                        e['tipo'] = top_t[0][0]
        tonos = {g: (etiquetas.get(g) or {}).get('tono') for g in miembros}
        votos = Counter()
        for g, t in tonos.items():
            if t in TONOS:
                votos[t] += notas[g]
        if len(votos) <= 1:
            continue
        top = votos.most_common()
        empatados = [t for t, n in top if n == top[0][1]]
        if len(empatados) == 1:
            ganador = empatados[0]
        else:
            # v1.31: el empate se decide con la evidencia del propio texto
            # de la noticia, no siempre a Neutro: Positivo/Neutro => Positivo
            # si la marca o su vocero ejecuta una gestión y no hay crítica
            # dirigida; Negativo/Neutro => Negativo si hay crítica dirigida a
            # la marca o sus voceros. Cualquier otro empate => Neutro.
            filas_c = [i for i in filas if mapa[i] in set(miembros)]
            texto_c = ' . '.join(dict.fromkeys(
                '%s. %s' % (tit[i], txt[i]) for i in filas_c))
            ganador = _desempate_tono(empatados, texto_c, brand, aliases, voceros)
        for g in miembros:
            e = etiquetas.get(g)
            if e is not None and e.get('tono') != ganador:
                e['tono'] = ganador
                cambios_tono += 1
    return ajustes, cambios_sub, cambios_tono


def elegir_cubos(cfg: dict, pendientes: Sequence[dict], tax: dict,
                 permitir_nuevos: bool = True) -> Dict[int, str]:
    """El modelo elige dentro de la lista cerrada (o propone un cubo nuevo especifico)."""
    out: Dict[int, str] = {}
    if not pendientes:
        return out
    try:
        txt = llamar_llm(cfg, [{'role': 'system',
                                'content': 'Clasificas notas en cubos tematicos cerrados. Respondes en JSON.'},
                               {'role': 'user', 'content': prompt_cubos(pendientes, tax, permitir_nuevos)}])
        data = _json_loose(txt) or {}
    except Exception:
        data = {}
    for r in data.get('resultados', []) or []:
        try:
            gid = int(r.get('id'))
        except Exception:
            continue
        c = cubo_valido(r.get('cubo'), tax, permitir_nuevos)
        if c:
            out[gid] = c
    return out


# ============================================================================
# 7. Asignacion final de Tema
# ============================================================================
def _mismo_cubo(a: str, b: str) -> bool:
    """Dos nombres de cubo son el mismo si son casi iguales o si uno es el otro con un añadido.

    Caso real: 'Prevencion del suicidio' y 'Prevencion del suicidio en Barranquilla' son el mismo
    cubo, y la similitud por token_sort no llega al umbral porque la segunda agrega palabras.
    """
    from rapidfuzz import fuzz
    if fuzz.token_sort_ratio(nz(a), nz(b)) >= 90:
        return True
    ta, tb = set(nz(a).split()), set(nz(b).split())
    chico, grande = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return chico <= grande and len(chico) >= 2 and 0 < len(grande) - len(chico) <= 3


def canonizar_cubos(temas: Dict[int, str], tax: dict) -> int:
    """Unifica cubos NUEVOS que son variantes del mismo nombre. Los de la lista del cliente no se tocan."""
    en_lista = {nz(t) for t in tax['temas']}
    conteo = Counter(t for t in temas.values() if nz(t) not in en_lista)
    if len(conteo) <= 1:
        return 0
    reps, canon = [], {}
    for nombre, _n in conteo.most_common():
        destino = next((r for r in reps if _mismo_cubo(nombre, r)), None)
        if destino is None:
            reps.append(nombre)
            canon[nombre] = nombre
        else:
            canon[nombre] = destino
    cambios = 0
    for k, v in list(temas.items()):
        nuevo = canon.get(v, v)
        if nz(nuevo) != nz(v):
            temas[k] = nuevo
            cambios += 1
    return cambios


def derivar_reglas(cubos: Sequence[str]) -> List[dict]:
    """Convierte una lista de cubos en reglas lexicas para el primer pase determinista.

    Cada cubo aporta su nombre completo y sus palabras de contenido como claves exactas. Las reglas
    se ordenan del cubo mas especifico (mas palabras) al mas general, para que gane el que mas
    describe el hecho.
    """
    reglas = []
    for nombre in cubos:
        toks = [t for t in nz(nombre).split() if t]
        claves = [nz(nombre)]
        for t in toks:
            if (_es_geografia(t) or len(t) < 4 or t in CONECT or t in FILLER or
                    t in MARCO or t in claves):
                continue
            claves.append(t)
        if len(claves) > 1:
            reglas.append({'tema': nombre, 'claves': claves})
    reglas.sort(key=lambda r: -len(nz(r['tema']).split()))
    return reglas


def _muestreo_grupos(grupos: Sequence[dict], etiquetas: Dict[int, dict], por_bloque: int = 35,
                     max_bloques: int = 12) -> List[List[str]]:
    lineas = []
    for g in grupos:
        st_ = (etiquetas.get(g['grupo']) or {}).get('sub_tema') or ''
        lineas.append('- Subtema: %s | Titular: %s | Evidencia: %s' %
                      (st_[:100], sq(g['titulo'])[:110],
                       sq(g.get('contexto_marca') or g.get('contexto') or g.get('texto', ''))[:350]))
    if len(lineas) > por_bloque * max_bloques:
        paso = max(1, len(lineas) // (por_bloque * max_bloques))
        lineas = lineas[::paso]
    return [lineas[i:i + por_bloque] for i in range(0, len(lineas), por_bloque)]


def proponer_taxonomia(cfg: dict, grupos: List[dict], etiquetas: Dict[int, dict],
                       objetivo: int = 16, progress: Optional[Callable] = None) -> dict:
    """Construye la lista de Temas A PARTIR DEL CONTENIDO del archivo, sin lista fija.

    Los clientes son muy distintos (universidades, sector publico, privado, marcas), asi que los
    cubos se proponen leyendo los hechos del propio dossier: primero por bloques y despues con una
    consolidacion que elimina duplicados y solapamientos.
    """
    if progress:
        progress(93, 'Proponiendo la lista de Temas a partir del archivo…')
    bloques = _muestreo_grupos(grupos, etiquetas)
    propuestas: List[str] = []
    for bloque in bloques:
        msgs = [{'role': 'system', 'content':
                 'Eres analista de medios en Colombia. Agrupas hechos en cubos tematicos. Respondes en JSON.'},
                {'role': 'user', 'content':
                 'Estos son hechos de un dossier de prensa:\n\n' + '\n'.join(bloque) +
                 '\n\nPropón entre 10 y 14 CUBOS TEMATICOS que agrupen los SUBTEMAS anteriores.\n'
                 'El SUBTEMA es la fuente principal para definir cada cubo. Usa Titular y Evidencia '
                 'solo para comprobar que los subtemas pertenecen al mismo asunto y no mezclar hechos '
                 'distintos. No copies ningún subtema como nombre de cubo.\n'
                 'Reglas: nombres de 2 a 5 palabras; macrotemas específicos de ESTOS subtemas; '
                 'relacionados con la evidencia; sin solaparse entre sí; sin contar el nombre de la marca; '
                 'nada de "Otros", "Varios", "General" ni "Informacion".\n'
                 'Responde solo JSON: {"cubos":["Cubo uno","Cubo dos"]}'}]
        try:
            data = _json_loose(llamar_llm(cfg, msgs)) or {}
        except Exception:
            data = {}
        for c in data.get('cubos', []) or []:
            v = cubo_valido(c, {'temas': propuestas}, permitir_nuevos=True)
    if not propuestas:
        return taxonomia_por_nombre('Gobierno territorial')

    # --- consolidacion final: una sola lista sin solapamientos ---
    msgs = [{'role': 'system', 'content':
             'Eres analista de medios en Colombia. Consolidas listas de cubos tematicos en JSON.'},
            {'role': 'user', 'content':
             'Estos cubos fueron propuestos por varios analistas para el mismo dossier:\n\n'
             + '\n'.join('- %s' % p for p in propuestas) +
             '\n\nDevuelve la LISTA FINAL de %d cubos (puede ser menos si no hay materia): sin '
             'duplicados, sin solaparse, de 2 a 5 palabras, especificos, y sin "Otros" ni genericos.\n'
             'Responde solo JSON: {"cubos":["..."]}' % objetivo}]
    try:
        data = _json_loose(llamar_llm(cfg, msgs)) or {}
    except Exception:
        data = {}
    finales: List[str] = []
    for c in data.get('cubos', []) or propuestas:
        if not isinstance(c, str):
            continue
        v = cubo_valido(c, {'temas': finales}, permitir_nuevos=True)
        if v and not any(_mismo_cubo(v, f) for f in finales):
            finales.append(v)
    if len(finales) < 3:
        finales = propuestas[:max(3, objetivo)]
    tax = {'nota': 'Cubos generados automaticamente a partir del contenido de este archivo.',
           'temas': finales, 'reglas': derivar_reglas(finales)}
    if progress:
        progress(94, 'Lista de Temas generada: %d cubos' % len(finales))
    return tax


def _tema_distinto_de_subtema(tema: str, sub_tema: str) -> bool:
    """Tema más general que el subtema: no igual, no casi igual, no copia el hecho.

    Un subconjunto propio de tokens (p. ej. «Alimentación escolar» frente a
    «Inicio de clases con alimentación escolar») SÍ es más general y se acepta.
    """
    from rapidfuzz import fuzz
    t = nz(tema)
    s = nz(sub_tema)
    if not t or not s:
        return False
    if t == s:
        return False
    tw = [w for w in t.split() if w not in CONECT]
    sw = [w for w in s.split() if w not in CONECT]
    if not tw or set(tw) == set(sw):
        return False
    if s in t:
        return False
    if abs(len(tw) - len(sw)) <= 1 and fuzz.token_sort_ratio(t, s) >= 88:
        return False
    if len(tw) >= len(sw) and fuzz.token_set_ratio(t, s) >= 90:
        return False
    return True


def _tallo_lexico(t: str) -> str:
    t = raiz(t)
    for suf in ('tud', 'nil', 'dad', 'cion', 'sion'):
        if len(t) > len(suf) + 3 and t.endswith(suf):
            return t[:-len(suf)]
    return t


def _tokens_relacionados(a: str, b: str) -> bool:
    a, b = raiz(a), raiz(b)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 4 and len(b) >= 4 and (a in b or b in a):
        return True
    ta, tb = _tallo_lexico(a), _tallo_lexico(b)
    return bool(ta) and ta == tb and len(ta) >= 4


def _tema_es_relevante(tema: str, sub_tema: str, contexto: str = '') -> bool:
    """Valida relación con subtema/evidencia sin copiar el subtema.

    El subtema es la señal principal. CuerpoEs, Título y Contexto analizado
    confirman que el cubo describe el mismo hecho o una familia válida.
    """
    if not _tema_distinto_de_subtema(tema, sub_tema):
        return False
    tema_tokens = {raiz(t) for t in words(tema) if t not in CONECT and len(t) >= 3}
    if not tema_tokens:
        return False
    sub_tokens = {raiz(t) for t in words(sub_tema) if t not in CONECT and len(t) >= 3}
    contexto_tokens = {raiz(t) for t in words(contexto) if t not in CONECT and len(t) >= 3}

    def hay_afines(src):
        return any(_tokens_relacionados(x, y) for x in tema_tokens for y in src)

    if hay_afines(sub_tokens):
        return True
    return hay_afines(contexto_tokens)


def _prefijo_comun_largo(a: str, b: str, minimo: int = 6) -> bool:
    """Afinidad morfológica relajada: 'suicidio' ~ 'suicidología'.

    Solo se usa en el guard anti-agrupamiento-forzado, donde el criterio
    léxico estricto fragmentaría familias legítimas con variantes
    morfológicas del mismo asunto.
    """
    a, b = nz(a), nz(b)
    if len(a) < minimo or len(b) < minimo:
        return False
    i = 0
    while i < len(a) and i < len(b) and a[i] == b[i]:
        i += 1
    return i >= minimo


def _stems_entidad(cfg: dict) -> set:
    """Stems de la marca, sus alias y voceros: dicen QUIÉN, no el asunto.

    En un dossier de Unisimón, 'unisimon' aparece en titulares de asuntos
    distintos y no puede usarse para unir familias de temas.
    """
    partes = [str(cfg.get('brand') or '')]
    partes += [str(a) for a in (cfg.get('aliases') or [])]
    partes += [str(v) for v in (cfg.get('voceros') or [])]
    return {raiz(w) for w in words(' '.join(partes)) if len(w) >= 3}


def _tema_relevante_para_miembro(tema: str, sub_tema: str, evidencia: str = '') -> bool:
    """El tema describe a ESTA noticia (no al agregado de la familia).

    Comparación exacta sobre tokens canonizados y distintivos: evita
    fragmentar familias legítimas ('suicidio'/'suicidología' canonizan al
    mismo stem) sin dejar pasar agrupamientos forzados. Un tema basado en
    un genérico ('prevención') no basta para retener a un miembro.
    """
    if not _tema_distinto_de_subtema(tema, sub_tema):
        return False

    def toks(texto: str) -> set:
        return {_EQUIV_STEMS.get(raiz(t), raiz(t))
                for t in words(texto)
                if t not in CONECT and len(t) >= 3
                and t not in GENERICO_NO_UNEN
                and t not in MODIFICADOR_GENERICO_NO_UNE}

    tema_tokens = toks(tema)
    if not tema_tokens:
        return False
    if tema_tokens & toks(sub_tema):
        return True
    return bool(tema_tokens & toks(evidencia))


def cluster_familias_subtema(items: Sequence[dict],
                           excluir_stems: Optional[set] = None) -> List[List[dict]]:
    """Une subtemas afines de ESTE lote (asunto compartido, hechos distintos).

    Comparación EXACTA sobre stems canonizados: `_EQUIV_STEMS` une
    'suicidología' con 'suicidio', 'criminalidad' con 'criminología',
    'educativo' con 'educación', 'juvenil' con 'joven'. La afinidad por
    prefijo se descartó porque generaba uniones sorpresa.

    Reglas:
    - A1: mismo hecho (subtemas casi idénticos) o 2+ stems distintivos
      compartidos en los núcleos.
    - A2: un único stem compartido en ambos núcleos, solo si es raro en el
      lote (df_nucleo<=3) y no es demográfico: 'joven' no une suicidio
      juvenil con desempleo juvenil.
    - B: 2+ stems distintivos compartidos en la evidencia (titulares y
      contexto).

    No cuentan para unir: stems omnipresentes en el lote, genéricos
    ('congreso', 'internacional'...), modificadores genéricos ('prevención',
    'desafío'...), marca/alias/voceros (dicen QUIÉN, no el asunto) ni
    atributos demográficos por sí solos.
    """
    items = [it for it in items if it and it.get('sub_tema')]
    if not items:
        return []
    excluir_stems = set(excluir_stems or [])
    n = len(items)
    disc_sub, disc_evi = [], []
    df = Counter()
    df_nucleo = Counter()
    for it in items:
        ds = _contenido_discriminante(it['sub_tema'])
        de = _contenido_discriminante(it.get('evidencia') or it['sub_tema'])
        disc_sub.append(ds)
        disc_evi.append(de)
        df.update(ds | de)
        df_nucleo.update(ds)
    # Un stem que aparece en muchos items del lote no distingue asuntos
    # (en un dossier de IA, "inteligencia artificial" no une nada).
    limite_df = max(3, int(n * 0.15))

    def dist(s: set) -> set:
        return {t for t in s
                if df[t] <= limite_df
                and t not in GENERICO_NO_UNEN
                and t not in MODIFICADOR_GENERICO_NO_UNE
                and t not in excluir_stems}

    def misma_familia(i: int, j: int) -> bool:
        a, b = items[i]['sub_tema'], items[j]['sub_tema']
        if _subtemas_mismo_hecho(a, b):
            return True
        comunes = dist(disc_sub[i]) & dist(disc_sub[j])
        # Los demográficos no unen por sí solos (pero sí acompañan).
        comunes = {t for t in comunes if t not in ATRIBUTO_DEMOGRAFICO}
        if len(comunes) >= 2:
            return True
        if len(comunes) == 1:
            return df_nucleo[next(iter(comunes))] <= 3
        return False

    def evidencia_comun(i: int, j: int) -> bool:
        return len(dist(disc_evi[i]) & dist(disc_evi[j])) >= 2

    par = list(range(n))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    for i in range(n):
        for j in range(i + 1, n):
            if misma_familia(i, j) or evidencia_comun(i, j):
                ra, rb = find(i), find(j)
                if ra != rb:
                    par[max(ra, rb)] = min(ra, rb)

    buckets = defaultdict(list)
    for i in range(n):
        buckets[find(i)].append(i)
    return [[items[k] for k in idxs] for idxs in buckets.values()]


def _sin_articulo_inicial(frase: str) -> str:
    toks = sq(frase).split()
    if toks and nz(toks[0]) in ARTICULOS:
        return ' '.join(toks[1:])
    return sq(frase)


def _complemento_nominal_tras_verbo(frase: str) -> str:
    """Si la fuente es una cláusula, conserva el SN objeto completo. No recorta el objeto."""
    toks = sq(frase).split()
    for i, t in enumerate(toks):
        if not _parece_verbo_finito(t):
            continue
        rest = toks[i + 1:]
        if rest and nz(rest[0]) in ARTICULOS | {'y', 'e', 'o'}:
            rest = rest[1:]
        if len(rest) < TEMA_MIN_PAL:
            continue
        cand = _capitalizar_etiqueta(' '.join(rest))
        if tema_frase_natural(cand):
            return cand
    return ''


def _generar_candidatos_frase(frase: str) -> List[str]:
    """Solo frases nominales completas. Prohibido ventanas que suelten el núcleo o el objeto."""
    frase = sq(frase)
    if not frase:
        return []
    out, vistos = [], set()

    def add(s: str) -> None:
        s = _capitalizar_etiqueta(_sin_articulo_inicial(s))
        k = nz(s)
        if s and k not in vistos and tema_frase_natural(s):
            vistos.add(k)
            out.append(s)

    base = _quitar_cola_lugar(_quitar_marco_inicial(frase))
    add(base)
    recortado = _quitar_ultimo_pp(base)
    # Solo si el recorte conserva un complemento preposicional. Si no, es un
    # fragmento tipo "Congreso iberoamericano" (se cayó "de suicidología").
    if recortado != base and any(nz(t) in PREP_SINTAXIS for t in recortado.split()):
        add(recortado)
    add(_complemento_nominal_tras_verbo(base) or _complemento_nominal_tras_verbo(frase))
    return out


def _score_tema_candidato(cand: str, subtemas: Sequence[str]) -> float:
    w = cand.split()
    toks = [nz(t) for t in w]
    contenido = [t for t in toks if t not in CONECT and t not in ARTICULOS]
    nexos = [t for t in toks if t in PREP_SINTAXIS]
    score = 0.0
    if 3 <= len(w) <= 5:
        score += 6
    elif len(w) == 2:
        score += 2
    elif len(w) == 6:
        score += 4
    if nexos:
        score += 3
    if any(_es_adjetivo_tematico(x) for x in w[1:]):
        score += 4
    elif len(contenido) == 2 and toks and toks[0] in ADJ_PRENOMINAL:
        score += 3
    cov = 0.0
    ct = {raiz(t) for t in contenido if len(t) >= 3}
    for s in subtemas:
        st = {raiz(t) for t in words(s) if t not in CONECT and len(t) >= 3}
        if any(_tokens_relacionados(a, b) for a in ct for b in st):
            cov += 1
        cov += 0.2 * sum(1 for a in ct for b in st if _tokens_relacionados(a, b))
    score += cov * 3
    for i, (t, ow) in enumerate(zip(toks, w)):
        if _es_geografia(t) or (i > 0 and _token_es_lugar(ow)):
            score -= 3
    if toks and toks[0] in {nz(x) for x in _MARCO_HEAD}:
        score -= 4
    score -= 2 * len(problemas_calidad_tema(cand))
    return score


def _hit_stems(stems: set, needles: Sequence[str]) -> bool:
    for n in needles:
        rn = raiz(n)
        if any(_tokens_relacionados(s, rn) or s.startswith(rn) or rn.startswith(s)
               for s in stems if s):
            return True
    return False


# (stems requeridos, stems extra opcionales, stems prohibidos, frase temática)
# El título es EVIDENCIA de stems, nunca una cadena a recortar.
_REGLAS_TEMA_SEGURO = (
    (['suicid'], None, None, 'Prevención del suicidio'),
    (['nutricion', 'alimentacion'], ['escolar', 'pae'], None, 'Alimentación escolar'),
    (['pae'], None, ['sancion', 'retraso', 'demora', 'procuradur'], 'Alimentación escolar'),
    (['campus'], ['universitari'], None, 'Creación de nuevos campus universitarios'),
    (['sede'], ['universitari'], None, 'Inauguración de nuevas sedes universitarias'),
    (['inauguracion', 'inaugur'], ['sede'], None, 'Inauguración de sede'),
    (['criminolog'], None, None, 'Congreso internacional de criminología'),
    (['medio', 'medios'], ['crisi'], None, 'Medios en crisis'),
    (['ecolog'], ['estudiantil', 'estudiante'], None,
     'Participación estudiantil en iniciativas ecológicas'),
    (['criminalidad', 'crimen'], ['inteligencia', 'ia'], None,
     'Criminalidad e inteligencia artificial'),
    (['robotic'], ['concurso', 'competencia', 'olimpiada'], None, 'Concurso de robótica'),
    (['acreditacion'], None, None, 'Acreditación universitaria'),
    (['graduacion'], None, None, 'Formación técnica'),
    (['empleo', 'desempleo'], ['joven', 'juventud', 'juvenil'], None, 'Empleo juvenil'),
    (['empleo'], ['estudiar', 'estudio', 'formacion'], None, 'Formación y empleo'),
    (['juventud'], ['desempleo', 'empleo'], None, 'Empleo juvenil'),
    (['manejo'], ['obra', 'ambiental', 'cienaga'], None, 'Obras de manejo ambiental'),
    (['salud'], ['ayuda', 'atencion', 'cuidado'], None, 'Atención en salud pública'),
    (['muerte', 'fallec', 'muere'], None, None, 'Salud y prevención'),
    (['reunion', 'encuentro'], ['experto', 'especialista'], None,
     'Encuentro académico de especialistas'),
    (['obra'], ['vial', 'carretera', 'via', 'infraestructur'], None, 'Obras viales'),
    (['obra'], ['alcalde', 'municipi', 'anuncia'], None, 'Obras de infraestructura'),
    (['huevo'], ['hurto', 'robo', 'roban', 'granja', 'avicol'], None, 'Hurto de alimentos'),
    (['hurto', 'robo', 'roban'], None, None, 'Hurto y seguridad'),
    (['captura', 'alias', 'operativ'], None, None, 'Operativos de seguridad'),
    (['fallo', 'judicial', 'tribunal'], None, None, 'Decisiones judiciales'),
    (['gestion'], ['alcaldia', 'municipi', 'informe'], None, 'Gestión municipal'),
)


def _frase_segura_desde_familia(subtemas: Sequence[str], titulos: Sequence[str],
                                contextos: Optional[Sequence[str]] = None) -> str:
    """Frase nominal temática derivada del SIGNIFICADO (stems). Nunca un recorte del titular."""
    textos = [sq(x) for x in list(subtemas) + list(titulos or []) +
              [sq(c)[:400] for c in (contextos or []) if c] if sq(x)]
    stems = {raiz(w) for w in words(' '.join(textos)) if len(w) >= 3}
    for need, extra, forbid, frase in _REGLAS_TEMA_SEGURO:
        if not _hit_stems(stems, need):
            continue
        if extra and not _hit_stems(stems, extra):
            continue
        if forbid and _hit_stems(stems, forbid):
            continue
        if not tema_frase_natural(frase):
            continue
        if subtemas and any(not _tema_distinto_de_subtema(frase, s) for s in subtemas if s):
            continue
        return frase
    return ''


def _np_completa_desde_fuente(frase: str, titulos: Optional[Sequence[str]] = None) -> str:
    """Frase nominal completa derivada de un SUBTEMA (síntesis), nunca recorte de titular.

    `titulos` solo sirven para RECHAZAR un candidato que copie el titular.
    Puede devolver '' si no hay materia — el llamador cae a `_tema_minimo_no_vacio`.
    """
    s = sq(frase)
    if not s:
        return ''
    malos = {nz(x) for x in TEMAS_EJEMPLO_MALOS}

    def ok(cand: str, vago: bool = False) -> bool:
        cand = sq(cand)
        if not _tema_util(cand) or nz(cand) in malos:
            return False
        if _tema_copia_o_prefijo_titulo(cand, titulos) and not _es_etiqueta_tematica_canonica(cand):
            return False
        return tema_frase_natural(cand, permitir_vago=vago, titulos=titulos)

    cap = _capitalizar_etiqueta(_sin_articulo_inicial(s))
    if ok(cap):
        return cap
    if ok(cap, vago=True):
        return cap
    comp = _complemento_nominal_tras_verbo(s)
    if ok(comp):
        return comp
    if ok(comp, vago=True):
        return comp

    toks = s.split()
    while toks and nz(toks[0]) in ARTICULOS:
        toks = toks[1:]
    while toks and _parece_verbo_finito(toks[0]):
        toks = toks[1:]
        while toks and nz(toks[0]) in ARTICULOS | {'y', 'e', 'o'}:
            toks = toks[1:]
    while toks and nz(toks[-1]) in PREP_FIN:
        toks = toks[:-1]
    if not toks:
        return ''

    n = len(toks)
    for vago in (False, True):
        for length in range(min(TEMA_MAX_PAL, n), TEMA_MIN_PAL - 1, -1):
            for i in range(0, n - length + 1):
                if _parece_verbo_finito(toks[i]):
                    continue
                cand = _capitalizar_etiqueta(
                    _sin_articulo_inicial(' '.join(toks[i:i + length])))
                if ok(cand, vago=vago):
                    return cand

    skip_num = {'mil', 'millon', 'millones', 'ciento', 'cien'}
    contenido = []
    for t in toks:
        nt = nz(t)
        if (nt in CONECT or nt in ARTICULOS or nt in SIGLAS_PROHIBIDAS
                or nt in NOMBRES_PERSONA_FREQ or nt in skip_num):
            continue
        if _parece_verbo_finito(t) or t.isdigit():
            continue
        contenido.append(t)
    if len(contenido) >= 2:
        a, b = contenido[0], contenido[1]
        if _es_adjetivo_tematico(b) or nz(a) in ADJ_PRENOMINAL:
            cand = _capitalizar_etiqueta('%s %s' % (a, b))
        else:
            cand = _capitalizar_etiqueta('%s de %s' % (a, b))
        if ok(cand) or ok(cand, vago=True):
            return cand
        if _tema_util(cand) and nz(cand) not in malos and not _parece_verbo_finito(a) and not _parece_verbo_finito(b):
            return cand
    nominales = [t for t in toks if not _parece_verbo_finito(t) and not t.isdigit()
                 and nz(t) not in skip_num]
    if len(nominales) >= TEMA_MIN_PAL:
        cand = _capitalizar_etiqueta(' '.join(nominales[:min(TEMA_MAX_PAL, len(nominales))]))
        if ok(cand) or ok(cand, vago=True):
            return cand
    if contenido:
        cand = _capitalizar_etiqueta(contenido[0])
        if ok(cand, vago=True):
            return cand
    return ''


def _tema_minimo_no_vacio(subtemas: Sequence[str],
                          titulos: Optional[Sequence[str]] = None,
                          contextos: Optional[Sequence[str]] = None) -> str:
    """Último recurso temático no vacío. Nunca recorta el titular ni devuelve ''."""
    titulos = [sq(t) for t in (titulos or []) if sq(t)]
    subtemas = [sq(s) for s in (subtemas or []) if sq(s)]
    seguro = _frase_segura_desde_familia(subtemas, titulos, contextos)
    if _tema_util(seguro):
        return seguro
    for sub in subtemas:
        if _tema_copia_o_prefijo_titulo(sub, titulos) and not _es_etiqueta_tematica_canonica(sub):
            continue
        np = _np_completa_desde_fuente(sub, titulos=titulos)
        if _tema_util(np) and not (
                _tema_copia_o_prefijo_titulo(np, titulos)
                and not _es_etiqueta_tematica_canonica(np)):
            return np
    # X de Y desde dos sustantivos del SUBTEMA (significado), no title[:N].
    for sub in subtemas:
        contenido = []
        for t in sq(sub).split():
            nt = nz(t)
            if (nt in CONECT or nt in ARTICULOS or _parece_verbo_finito(t)
                    or t.isdigit() or nt in NOMBRES_PERSONA_FREQ):
                continue
            contenido.append(t)
        if len(contenido) >= 2:
            a, b = contenido[0], contenido[1]
            if _es_adjetivo_tematico(b) or nz(a) in ADJ_PRENOMINAL:
                cruzado = _capitalizar_etiqueta('%s %s' % (a, b))
            else:
                cruzado = _capitalizar_etiqueta('%s de %s' % (a, b))
            if (_tema_util(cruzado)
                    and not (_tema_copia_o_prefijo_titulo(cruzado, titulos)
                             and not _es_etiqueta_tematica_canonica(cruzado))):
                return cruzado
    for sub in subtemas:
        cap = _capitalizar_etiqueta(_sin_articulo_inicial(sub))
        if (_tema_util(cap)
                and not (_tema_copia_o_prefijo_titulo(cap, titulos)
                         and not _es_etiqueta_tematica_canonica(cap))):
            return cap
    return _tema_especifico_terminal(subtemas, titulos, contextos)


def generalizar_tema_desde_subtemas(subtemas: Sequence[str], titulos: Optional[Sequence[str]] = None,
                                    contextos: Optional[Sequence[str]] = None) -> str:
    """Nombre más general: frase nominal temática. Título = evidencia, nunca title[:N]."""
    subtemas = [sq(s) for s in (subtemas or []) if sq(s)]
    titulos = [sq(t) for t in (titulos or []) if sq(t)]
    evidencia = ' '.join(list(subtemas) + list(titulos) +
                         [sq(c)[:400] for c in (contextos or []) if c])
    seguro = _frase_segura_desde_familia(subtemas, titulos, contextos)
    if seguro:
        return seguro

    def aceptable(cand: str, exigir_distinto: bool = True) -> bool:
        if not _tema_util(cand):
            return False
        if _tema_copia_o_prefijo_titulo(cand, titulos) and not _es_etiqueta_tematica_canonica(cand):
            return False
        if not tema_frase_natural(cand, titulos=titulos):
            return False
        if exigir_distinto and subtemas and any(
                not _tema_distinto_de_subtema(cand, s) for s in subtemas if s):
            return False
        return True

    candidatos: List[str] = []
    for fuente in list(subtemas):  # nunca recortar el titular
        for cand in _generar_candidatos_frase(fuente):
            if not aceptable(cand):
                continue
            if not cubo_valido(cand, {'temas': []}, True):
                continue
            if subtemas and not any(_tema_es_relevante(cand, s, evidencia) for s in subtemas):
                continue
            candidatos.append(cand)
    if candidatos:
        return max(candidatos, key=lambda c: (_score_tema_candidato(c, subtemas), -len(c.split())))
    relajados = []
    for fuente in list(subtemas):
        np = _np_completa_desde_fuente(fuente, titulos=titulos)
        if _tema_util(np) and aceptable(np, exigir_distinto=False):
            relajados.append(np)
    if relajados:
        distintos = [c for c in relajados
                     if not subtemas or all(_tema_distinto_de_subtema(c, s)
                                            for s in subtemas if s)]
        con_gate_dist = [c for c in distintos if tema_frase_natural(c, titulos=titulos)]
        con_gate_all = [c for c in relajados if tema_frase_natural(c, titulos=titulos)]
        pool = con_gate_dist or con_gate_all or distintos or relajados
        return max(pool, key=lambda c: (_score_tema_candidato(c, subtemas),
                                        -len(c.split())))
    return _tema_minimo_no_vacio(subtemas, titulos, contextos)


# Flags cosméticos que la reparación de inicio preposicional puede ignorar:
# quitar "Para"/"De" del inicio no los introduce; suelen ser falsos positivos
# del gate ("Carnaval 2027": el -al confunde al detector de adjetivos).
_COSMETICOS_REPARACION = {'mash_keywords', 'empieza_por_adjetivo'}


def _reparar_inicio_preposicional(tema: str, titulos: Optional[Sequence[str]] = None) -> str:
    """"Para Carnaval 2027" → "Carnaval 2027"; "De cuidado territorial" → "Cuidado territorial".

    Quita el sintagma preposicional inicial solo si lo que queda es un tema
    válido por sí mismo. Si no, devuelve '' y el llamador sigue su ruta normal.
    """
    toks = sq(tema).split()
    i = 0
    while i < len(toks) and nz(toks[i]) in PREP_INICIO_TEMA:
        i += 1
    if i == 0 or i >= len(toks):
        return ''
    cand = _capitalizar_etiqueta(' '.join(toks[i:]))
    if not _tema_util(cand):
        return ''
    problemas = problemas_calidad_tema(cand, titulos=titulos)
    # Quitar el SP inicial no puede crear un "mash" ni un arranque adjetival
    # nuevos: si solo quedan esos flags cosméticos (p. ej. "Carnaval 2027",
    # donde el -al de "carnaval" confunde al detector de adjetivos), se acepta.
    if any(p not in _COSMETICOS_REPARACION for p in problemas):
        return ''
    if _tema_copia_o_prefijo_titulo(cand, titulos or []):
        return ''
    return cand


def _asegurar_tema_texto(tema, subtemas=None, titulos=None, contextos=None) -> str:
    """Nunca vacío ni prefijo del titular. Gate rechaza → repara o fallback de significado."""
    t = sq(tema)
    titulos = list(titulos or [])
    reparado = _reparar_inicio_preposicional(t, titulos)
    if reparado:
        return reparado
    if (_tema_util(t) and tema_frase_natural(t, titulos=titulos)
            and not (_tema_copia_o_prefijo_titulo(t, titulos)
                     and not _es_etiqueta_tematica_canonica(t))):
        return t
    nuevo = generalizar_tema_desde_subtemas(subtemas or [], titulos, contextos)
    if (_tema_util(nuevo) and tema_frase_natural(nuevo, titulos=titulos)
            and not (_tema_copia_o_prefijo_titulo(nuevo, titulos)
                     and not _es_etiqueta_tematica_canonica(nuevo))):
        return nuevo
    if (_tema_util(nuevo) and tema_frase_natural(nuevo, permitir_vago=True, titulos=titulos)
            and not (_tema_copia_o_prefijo_titulo(nuevo, titulos)
                     and not _es_etiqueta_tematica_canonica(nuevo))):
        return nuevo
    minimo = _tema_minimo_no_vacio(subtemas or [], titulos, contextos)
    if _tema_util(minimo) and not (
            _tema_copia_o_prefijo_titulo(minimo, titulos)
            and not _es_etiqueta_tematica_canonica(minimo)):
        return minimo
    if _tema_util(t) and not _tema_copia_o_prefijo_titulo(t, titulos):
        return t
    return minimo


def _mejor_candidato_tema(subtemas: Sequence[str], titulos: Sequence[str],
                          contextos: Sequence[str], candidatos: Sequence[str]) -> Optional[str]:
    if not candidatos:
        return None
    from rapidfuzz import fuzz
    evidencia = ' '.join(list(subtemas) + list(titulos or []) +
                         [str(c)[:300] for c in (contextos or [])])
    best, score = None, 0
    for c in candidatos:
        if nz(c) in CUBO_PROHIBIDO or nz(c) in ROTULO_GEN:
            continue
        if not tema_frase_natural(c, titulos=titulos):
            continue
        if _tema_copia_o_prefijo_titulo(c, titulos) and not _es_etiqueta_tematica_canonica(c):
            continue
        if any(not _tema_distinto_de_subtema(c, s) for s in subtemas if s):
            continue
        if not any(_tema_es_relevante(c, s, evidencia) for s in subtemas if s):
            continue
        sc = fuzz.token_set_ratio(nz(c), nz(evidencia))
        if sc > score:
            best, score = c, sc
    return best if best and score >= 45 else None


def prompt_temas_familias(familias: Sequence[dict]) -> str:
    bloques = []
    for f in familias:
        bloques.append(
            'FAMILIA id=%d\nSUBTEMAS:\n%s\nTITULARES:\n%s\nCONTEXTOS:\n%s' % (
                f['id'],
                '\n'.join('- %s' % s for s in f.get('subtemas') or []),
                '\n'.join('- %s' % t for t in (f.get('titulos') or [])[:6]),
                # El contexto (párrafos reales) desambigua mejor que los
                # subtemas solos: el tema debe corresponder a la noticia.
                '\n'.join('- %s' % sq(c)[:400]
                          for c in (f.get('contextos') or [])[:2]),
            )
        )
    buenos = ', '.join('"%s"' % x for x in TEMAS_EJEMPLO_BUENOS)
    malos = ', '.join('"%s"' % x for x in TEMAS_EJEMPLO_MALOS)
    return (
        'Nombras UN TEMA por familia de SUBTEMAS del lote del día.\n'
        'El TEMA debe ser estrictamente MÁS GENERAL que cada uno de los subtemas: '
        'abstrae el asunto común, no repitas ni parafrasees un subtema. '
        'Si la familia tiene un solo subtema, nombra su gran asunto '
        '(p. ej. subtema "Conversatorio sobre Alzheimer" → tema "Salud y bienestar").\n'
        'ESTILO: escribe como un analista senior, no como un robot: español natural, '
        'sobrio y preciso. Prefiere lo concreto ("Empleo juvenil") a lo abstracto '
        '("Fortalecimiento de la empleabilidad juvenil"). Si dudas entre dos opciones, '
        'elige la más corta y clara.\n'
        '%s\n'
        'BIEN (imita esta calidad): %s.\n'
        'MAL (se rechaza siempre): %s.\n'
        'Prohibido recortar la frase y dejar un fragmento, unir keywords, usar siglas sueltas '
        '(escribe "inteligencia artificial", no "IA"), verbos, nombres de persona o rótulos vacíos.\n'
        'Prohibido copiar el titular o usar las primeras palabras del titular como tema.\n'
        '%d a %d palabras. No copies un subtema. Sin "Otros" ni "General".\n'
        'Responde SOLO JSON: {"resultados":[{"id":<familia>,"tema":"..."}]}\n\n'
        % (REGLAS_TEMA, buenos, malos, TEMA_MIN_PAL, TEMA_MAX_PAL)
        + '\n\n'.join(bloques)
    )


def prompt_reparacion_tema(fallos: Sequence[dict]) -> str:
    """Segunda (y última) pasada: reescribe temas que el validador rechazó."""
    detalle = []
    for f in fallos:
        detalle.append(
            'FAMILIA id=%d\nTEMA RECHAZADO: "%s"\nPROBLEMAS: %s\nSUBTEMAS:\n%s\nTITULARES:\n%s'
            % (f['id'], f.get('tema') or '', '; '.join(f.get('problemas') or ['invalido']),
               '\n'.join('- %s' % s for s in f.get('subtemas') or []),
               '\n'.join('- %s' % t for t in (f.get('titulos') or [])[:6]))
        )
    buenos = ', '.join('"%s"' % x for x in TEMAS_EJEMPLO_BUENOS[:6])
    return (
        'Reescribe SOLO estos temas. El resultado debe ser una frase nominal española COMPLETA,\n'
        'un nivel más general que los subtemas, lista para Power BI, con estilo de analista senior:\n'
        'español natural, sobrio y preciso; lo concreto antes que lo abstracto.\n'
        'Ejemplos válidos: %s.\n'
        'No reutilices el texto rechazado. No recortes el núcleo ni el objeto.\n'
        'No copies el titular ni uses las primeras palabras del titular como tema.\n'
        'Si la familia habla de suicidio, usa "Prevención del suicidio".\n'
        'Si habla de IA, escribe "inteligencia artificial", nunca "IA".\n\n'
        % buenos
        + '\n\n'.join(detalle)
        + '\n\nResponde SOLO JSON: {"resultados":[{"id":<familia>,"tema":"..."}]}'
    )


def _aceptar_tema_familia(nombre: Optional[str], fam: dict) -> Optional[str]:
    titulos = fam.get('titulos') or []
    nombre = cubo_valido(nombre, {'temas': []}, True)
    if not nombre or not tema_frase_natural(nombre, titulos=titulos):
        return None
    if _tema_copia_o_prefijo_titulo(nombre, titulos) and not _es_etiqueta_tematica_canonica(nombre):
        return None
    subs = [s for s in (fam.get('subtemas') or []) if s]
    if any(not _tema_distinto_de_subtema(nombre, s) for s in subs):
        return None
    evidencia = ' '.join(subs + list(titulos))
    if subs and not all(_tema_es_relevante(nombre, s, evidencia) for s in subs[:4]):
        return None
    return nombre


def _propuestas_tema_llm(txt: str, familias: Sequence[dict]) -> Tuple[Dict[int, str], Dict[int, str]]:
    """Devuelve (aceptados, crudos) para poder reparar lo que el gate tumba."""
    data = _json_loose(txt) or {}
    aceptados: Dict[int, str] = {}
    crudos: Dict[int, str] = {}
    for r in data.get('resultados', []) or []:
        try:
            fid = int(r.get('id'))
        except Exception:
            continue
        fam = next((f for f in familias if f['id'] == fid), None)
        if not fam:
            continue
        crudo = sq(r.get('tema'))
        if crudo:
            crudos[fid] = crudo
        aceptado = _aceptar_tema_familia(crudo, fam)
        if aceptado:
            aceptados[fid] = aceptado
    return aceptados, crudos


def nombrar_familias_tema(cfg: dict, familias: Sequence[dict],
                          candidatos: Optional[Sequence[str]] = None,
                          uso: Optional[dict] = None) -> Dict[int, str]:
    """Nombra cada familia: LLM → gate → una reparación → frase segura. Nunca basura."""
    out: Dict[int, str] = {}
    if not familias:
        return out
    sys_tema = (
        'Eres un analista senior de medios en Colombia con excelente redacción. '
        'Escribes UN tema por familia: una frase nominal española clara, sobria y '
        'COMPLETA — la que pondrías en un dashboard ejecutivo. Nada de jerga, '
        'nada de fragmentos, nada de adornos burocráticos. JSON.'
    )
    if cfg.get('api_key'):
        crudos: Dict[int, str] = {}
        try:
            txt = llamar_llm(cfg, [
                {'role': 'system', 'content': sys_tema},
                {'role': 'user', 'content': prompt_temas_familias(familias)},
            ], uso=uso)
            aceptados, crudos = _propuestas_tema_llm(txt, familias)
            out.update(aceptados)
        except Exception:
            pass
        fallos = []
        for fam in familias:
            if fam['id'] in out:
                continue
            rechazado = crudos.get(fam['id'], '')
            fallos.append({
                'id': fam['id'],
                'tema': rechazado,
                'problemas': problemas_calidad_tema(rechazado) or ['no_supero_el_gate'],
                'subtemas': fam.get('subtemas') or [],
                'titulos': fam.get('titulos') or [],
            })
        if fallos:
            try:
                txt = llamar_llm(cfg, [
                    {'role': 'system', 'content': sys_tema},
                    {'role': 'user', 'content': prompt_reparacion_tema(fallos)},
                ], uso=uso)
                aceptados, _ = _propuestas_tema_llm(txt, familias)
                out.update(aceptados)
            except Exception:
                pass
    for fam in familias:
        tits = fam.get('titulos') or []
        if fam['id'] in out and tema_frase_natural(out[fam['id']], titulos=tits):
            continue
        cand = _mejor_candidato_tema(fam.get('subtemas') or [], tits,
                                     fam.get('contextos') or [], candidatos or [])
        if cand and tema_frase_natural(cand, titulos=tits):
            out[fam['id']] = cand
            continue
        seguro = generalizar_tema_desde_subtemas(
            fam.get('subtemas') or [], fam.get('titulos'), fam.get('contextos'))
        if seguro and tema_frase_natural(seguro, titulos=tits):
            out[fam['id']] = seguro
        elif cand and tema_frase_natural(cand, permitir_vago=True, titulos=tits):
            out[fam['id']] = cand
        else:
            # Rechazo del gate ≠ vacío: fallback temático, nunca title[:N].
            out[fam['id']] = _asegurar_tema_texto(
                seguro or cand or '',
                fam.get('subtemas') or [],
                fam.get('titulos'),
                fam.get('contextos'),
            )
    return out


def forzar_un_tema_por_subtema(temas: Dict[int, str], etiquetas: Dict[int, dict]) -> int:
    """Invariante: un subtema canónico ⇒ exactamente un tema en el lote."""
    por_sub = defaultdict(list)
    for gid, e in etiquetas.items():
        if gid not in temas:
            continue
        por_sub[nz(e.get('sub_tema'))].append(gid)
    cambios = 0
    for gids in por_sub.values():
        usados = [temas[g] for g in gids if temas.get(g)]
        if len({nz(t) for t in usados}) <= 1:
            continue
        ganador_nz = Counter(nz(t) for t in usados).most_common(1)[0][0]
        display = next(t for t in usados if nz(t) == ganador_nz)
        for g in gids:
            if nz(temas.get(g, '')) != ganador_nz:
                temas[g] = display
                cambios += 1
    return cambios


def fusionar_temas_casi_identicos(temas: Dict[int, str], origen: Dict[int, str],
                                  etiquetas: Dict[int, dict],
                                  umbral: int = 90) -> int:
    """Fusiona temas con nombre casi idéntico ('Impacto de educación' ~
    'Impacto de inteligencia artificial en educación').

    El clustering agrupa por asunto; cuando dos familias vecinas quedaron
    separadas pero el LLM les dio el mismo nombre con otra redacción, se
    unifican. Gana el nombre de la familia más grande; en empate, el más
    corto (más general). Conservador: no toca CUBO_PROHIBIDO ni fusiones
    que violen que el tema sea más general que los subtemas absorbidos.
    """
    from rapidfuzz import fuzz
    nombres = sorted({nz(t) for t in temas.values() if nz(t) and nz(t) not in CUBO_PROHIBIDO})
    if len(nombres) < 2:
        return 0
    par = {t: t for t in nombres}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    for i in range(len(nombres)):
        for j in range(i + 1, len(nombres)):
            a, b = nombres[i], nombres[j]
            if a == b:
                continue
            if fuzz.token_set_ratio(a, b) >= umbral:
                ra, rb = find(a), find(b)
                if ra != rb:
                    par[max(ra, rb)] = min(ra, rb)
    buckets = defaultdict(list)
    for t in nombres:
        buckets[find(t)].append(t)
    cambios = 0
    for grupo in buckets.values():
        if len(grupo) < 2:
            continue
        miembros = [g for g in temas if nz(temas[g]) in set(grupo)]
        conteo = Counter(nz(temas[g]) for g in miembros)
        # Gana la familia más grande; empate → nombre más corto (más general).
        ganador_nz = sorted(grupo, key=lambda t: (-conteo[t], len(t.split()), t))[0]
        display = next(temas[g] for g in miembros if nz(temas[g]) == ganador_nz)
        perdedores = [g for g in miembros if nz(temas[g]) != ganador_nz]
        # No absorber si el ganador no es más general que algún subtema ajeno.
        ok = True
        for g in perdedores:
            s = (etiquetas.get(g) or {}).get('sub_tema') or ''
            if s and not _tema_distinto_de_subtema(display, s):
                ok = False
                break
        if not ok:
            continue
        for g in perdedores:
            temas[g] = display
            origen[g] = 'fusion_tema:%s' % ganador_nz
            cambios += 1
    return cambios


def _confianza_jev(answer: dict) -> float:
    if not isinstance(answer, dict):
        return 0.0
    for k in ('confidence', 'confianza', 'score', 'probability'):
        try:
            v = float(answer.get(k))
            if v > 1:
                v = v / 100.0
            return max(0.0, min(1.0, v))
        except (TypeError, ValueError):
            continue
    if any(k in answer for k in ('boolean', 'choice', 'value')):
        return 0.8
    return 0.0


def _bool_jev(answer: dict) -> Optional[bool]:
    if not isinstance(answer, dict):
        return None
    if 'boolean' in answer:
        return bool(answer.get('boolean'))
    ch = str(answer.get('choice') or answer.get('value') or '').strip().lower()
    if ch in ('true', 'si', 'sí', 'yes', '1'):
        return True
    if ch in ('false', 'no', '0'):
        return False
    return None


def _tema_con_jev(cfg: dict, tema: str, sub_tema: str, titulo: str,
                  contexto: str) -> Optional[dict]:
    """Corrector Jev del TEMA (boolean/choice). No genera subtemas ni toca el tono."""
    api_key = (cfg.get('typesafe_api_key') or '').strip()
    if not api_key:
        return None
    payload = {
        'model': cfg.get('typesafe_model') or 'jev-latest',
        'state': {
            'tema': tema,
            'subtema': sub_tema,
            'titular': sq(titulo or '')[:500],
            'contexto': sq(contexto or '')[:4000],
        },
        'questions': {
            'cubre': {
                'type': 'boolean',
                'instructions': (
                    '¿El TEMA es una frase nominal española COMPLETA, apta para Power BI, '
                    'que cubre el SUBTEMA y el titular? False si es un fragmento, verbo, '
                    'nombre de persona, sigla suelta (IA), pila de adjetivos, mash de '
                    'keywords o rótulo vacío (Reunión de expertos, Ayuda en salud).'
                ),
            },
            'demasiado_especifico': {
                'type': 'boolean',
                'instructions': (
                    '¿El TEMA es demasiado específico o casi igual al SUBTEMA? '
                    'True si copia el hecho, nombra a una persona o no es más general.'
                ),
            },
        },
    }
    try:
        response = requests.post(
            cfg.get('typesafe_url') or JEV_URL_DEFECTO,
            headers={'Authorization': 'Bearer %s' % api_key, 'Content-Type': 'application/json'},
            json=payload,
            timeout=int(cfg.get('typesafe_timeout', 60)),
        )
        if response.status_code != 200:
            raise RuntimeError('HTTP %s: %s' % (response.status_code, response.text[:250]))
        answers = response.json().get('answers') or {}
        cubre_a = answers.get('cubre') or {}
        spec_a = answers.get('demasiado_especifico') or {}
        return {
            'cubre': _bool_jev(cubre_a),
            'demasiado_especifico': _bool_jev(spec_a),
            'confianza_cubre': _confianza_jev(cubre_a),
            'confianza_especifico': _confianza_jev(spec_a),
        }
    except Exception as exc:
        _ULTIMO_RESUMEN.setdefault('errores_jev', []).append(str(exc)[:200])
        return None


def corregir_temas_con_jev(cfg: dict, grupos: Sequence[dict], etiquetas: Dict[int, dict],
                           temas: Dict[int, str], workers: int = WORKERS_DEFECTO) -> List[int]:
    """Alta confianza ⇒ corrige el tema. Baja confianza ⇒ deja y marca revisión.

    Jev no genera subtemas y no reemplaza el pipeline de tono.
    """
    if not (cfg.get('typesafe_api_key') or '').strip():
        return []
    por_sub = {}
    por_gid = {g['grupo']: g for g in grupos}
    for g in grupos:
        e = etiquetas.get(g['grupo']) or {}
        clave = nz(e.get('sub_tema'))
        if clave and clave not in por_sub:
            por_sub[clave] = g['grupo']
    # v1.12/v1.8 (2026-10-31): la verificación Jev de temas también era
    # secuencial (una llamada por subtema distinto). Se precalcula en
    # paralelo con las mismas entradas (tema tras el relleno determinista)
    # y el bucle de abajo aplica los resultados en el mismo orden y con
    # la misma lógica; si un pre-cálculo falta, se llama en línea.
    _ver_pre = {}
    if (cfg.get('typesafe_api_key') or '').strip():
        def _verificar(_gid):
            try:
                _g0 = por_gid.get(_gid) or {}
                _e0 = etiquetas.get(_gid) or {}
                _t0 = temas.get(_gid)
                if not _tema_util(_t0):
                    _t0 = _asegurar_tema_texto(
                        '', [_e0.get('sub_tema', '')], [_g0.get('titulo')],
                        [_g0.get('contexto') or _g0.get('texto')])
                if not tema_frase_natural(_t0, titulos=[_g0.get('titulo')]):
                    return _gid, (False, None)
                return _gid, (True, _tema_con_jev(
                    cfg, _t0, _e0.get('sub_tema', ''), _g0.get('titulo'),
                    _g0.get('contexto') or _g0.get('texto')))
            except Exception:
                return _gid, (None, None)
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as _ex:
            for _fut in as_completed(
                    [ _ex.submit(_verificar, _gid) for _gid in por_sub.values() ]):
                try:
                    _gid, _val = _fut.result()
                    _ver_pre[_gid] = _val
                except Exception:
                    pass
    umbral = float(cfg.get('jev_confianza_min', 0.75) or 0.75)
    revisar, corregidos = [], []
    for gid in por_sub.values():
        tema = temas.get(gid)
        e = etiquetas.get(gid) or {}
        g = por_gid.get(gid) or {}
        if not _tema_util(tema):
            lleno = _asegurar_tema_texto(
                '', [e.get('sub_tema', '')], [g.get('titulo')],
                [g.get('contexto') or g.get('texto')])
            temas[gid] = lleno
            tema = lleno
        # Ver precalculado en paralelo (o llamada original si falta).
        _pre = _ver_pre.get(gid)
        if _pre is None:
            _natural = tema_frase_natural(tema, titulos=[g.get('titulo')])
            ver = (_tema_con_jev(cfg, tema, e.get('sub_tema', ''), g.get('titulo'),
                                 g.get('contexto') or g.get('texto'))
                   if _natural else None)
        elif _pre[0] is False:
            _natural, ver = False, None
        else:
            _natural, ver = True, _pre[1]
        if not _natural:
            malo, conf = True, 1.0
            ver = None
        else:
            if not ver:
                if not _tema_util(temas.get(gid)):
                    temas[gid] = _asegurar_tema_texto(
                        temas.get(gid), [e.get('sub_tema', '')], [g.get('titulo')],
                        [g.get('contexto') or g.get('texto')])
                continue
            cubre, spec = ver.get('cubre'), ver.get('demasiado_especifico')
            conf = max(ver.get('confianza_cubre') or 0.0, ver.get('confianza_especifico') or 0.0)
            malo = (cubre is False) or (spec is True)
        if not malo:
            continue
        if conf < umbral:
            if not _tema_util(temas.get(gid)):
                temas[gid] = _asegurar_tema_texto(
                    temas.get(gid), [e.get('sub_tema', '')], [g.get('titulo')],
                    [g.get('contexto') or g.get('texto')])
            revisar.append(gid)
            continue
        nuevo = generalizar_tema_desde_subtemas(
            [e.get('sub_tema', '')], [g.get('titulo')], [g.get('contexto') or g.get('texto')])
        if (nuevo and tema_frase_natural(nuevo, titulos=[g.get('titulo')])
                and _tema_distinto_de_subtema(nuevo, e.get('sub_tema', ''))):
            clave = nz(e.get('sub_tema'))
            for g2 in grupos:
                e2 = etiquetas.get(g2['grupo']) or {}
                if nz(e2.get('sub_tema')) == clave:
                    temas[g2['grupo']] = nuevo
            corregidos.append(gid)
        else:
            if not _tema_util(temas.get(gid)):
                temas[gid] = _asegurar_tema_texto(
                    nuevo or temas.get(gid), [e.get('sub_tema', '')],
                    [g.get('titulo')], [g.get('contexto') or g.get('texto')])
            revisar.append(gid)
    if revisar:
        _ULTIMO_RESUMEN['temas_para_revision'] = revisar
    if corregidos:
        _ULTIMO_RESUMEN['temas_corregidos_por_jev'] = corregidos
    return corregidos


def asignar_temas(cfg: dict, grupos: List[dict], etiquetas: Dict[int, dict], tax: dict,
                  progress: Optional[Callable] = None,
                  uso: Optional[dict] = None) -> Tuple[Dict[int, str], Dict[int, str]]:
    """Asigna temas BOTTOM-UP en este lote: un subtema canónico ⇒ un tema.

    `tax['temas']` solo aporta nombres candidatos (opcional). No hay memoria
    entre corridas ni clasificación independiente por fila o por grupo.
    """
    temas, origen = {}, {}
    if not grupos:
        return temas, origen
    if progress:
        progress(93, 'Agrupando subtemas del lote en temas…')
    candidatos = [t for t in list((tax or {}).get('temas') or [])
                  if nz(t) not in CUBO_PROHIBIDO]
    por_sub = defaultdict(list)
    meta_sub: Dict[str, dict] = {}
    for g in grupos:
        e = etiquetas.get(g['grupo']) or {}
        sub = e.get('sub_tema') or ''
        clave = nz(sub)
        por_sub[clave].append(g['grupo'])
        if clave not in meta_sub:
            meta_sub[clave] = {'sub_tema': sub, 'titulos': [], 'contextos': []}
        meta_sub[clave]['titulos'].append(g.get('titulo') or '')
        meta_sub[clave]['contextos'].append(
            '%s\n%s' % (g.get('contexto') or '', g.get('texto') or ''))

    items = []
    for clave, meta in meta_sub.items():
        if not clave:
            continue
        items.append({
            'sub_tema': meta['sub_tema'],
            'evidencia': ' '.join([meta['sub_tema']] + meta['titulos'][:4]),
            'clave': clave,
        })
    familias_items = cluster_familias_subtema(items,
                                              excluir_stems=_stems_entidad(cfg or {}))
    familias = []
    for i, miembros in enumerate(familias_items, 1):
        subs, titulos, contextos, gids = [], [], [], []
        for it in miembros:
            m = meta_sub[it['clave']]
            subs.append(m['sub_tema'])
            titulos.extend(m['titulos'])
            contextos.extend(m['contextos'])
            gids.extend(por_sub[it['clave']])
        familias.append({
            'id': i, 'subtemas': subs, 'titulos': titulos,
            'contextos': contextos, 'gids': gids,
        })
    nombres = nombrar_familias_tema(cfg or {}, familias, candidatos=candidatos, uso=uso)
    grupo_por_id = {g['grupo']: g for g in grupos}
    # Sin agrupamiento forzado: el tema de la familia solo se asigna a los
    # miembros que sí describe; los demás se nombran como singletons, con
    # tema propio generado desde SU subtema/titular/contexto.
    sueltos: List[dict] = []
    for fam in familias:
        nombre = nombres.get(fam['id']) or generalizar_tema_desde_subtemas(
            fam['subtemas'], fam['titulos'], fam['contextos'])
        if not nombre or not tema_frase_natural(nombre, titulos=fam['titulos']):
            nombre = generalizar_tema_desde_subtemas(
                fam['subtemas'], fam['titulos'], fam['contextos'])
        # Rechazo del gate ≠ vacío: nunca se descarta dejando la etiqueta en blanco.
        nombre = _asegurar_tema_texto(
            nombre, fam['subtemas'], fam['titulos'], fam['contextos'])
        # Sin agrupamiento forzado: el tema de la familia se asigna a cada
        # miembro solo si describe SU noticia (verificado contra su subtema
        # y su evidencia). El miembro ajeno se nombra aparte con tema
        # propio: el tema debe corresponder con el subtema y la noticia.
        for gid in fam['gids']:
            e = etiquetas.get(gid) or {}
            s = e.get('sub_tema') or ''
            g = grupo_por_id.get(gid) or {}
            ev = ' '.join([s, g.get('titulo') or '', g.get('contexto') or '',
                           g.get('texto') or ''])
            if _tema_relevante_para_miembro(nombre, s, ev):
                temas[gid] = nombre
                origen[gid] = 'familia:%d' % fam['id']
                continue
            sueltos.append({
                'id': 900000 + len(sueltos),
                'gid': gid,
                'subtemas': [s],
                'titulos': [g.get('titulo') or ''],
                'contextos': [g.get('contexto') or g.get('texto') or ''],
            })
        continue
    if sueltos:
        # Una sola pasada (un solo llamado LLM si hay api_key) para todos.
        nombres_sueltos = nombrar_familias_tema(cfg or {}, sueltos,
                                                candidatos=candidatos, uso=uso)
        for fam_uno in sueltos:
            gid = fam_uno['gid']
            tit = fam_uno['titulos']
            ctx = fam_uno['contextos']
            sub = fam_uno['subtemas']
            propio = nombres_sueltos.get(fam_uno['id']) or ''
            if not propio or not tema_frase_natural(propio, titulos=tit):
                propio = generalizar_tema_desde_subtemas(sub, tit, ctx)
            propio = _asegurar_tema_texto(
                propio if _tema_util(propio) else '', sub, tit, ctx)
            temas[gid] = propio
            origen[gid] = 'tema_propio_sin_agrupar'

    for gid, e in etiquetas.items():
        t = temas.get(gid)
        s = e.get('sub_tema') or ''
        g = next((x for x in grupos if x['grupo'] == gid), {})
        if t and (not tema_frase_natural(t, titulos=[g.get('titulo')])
                  or not _tema_distinto_de_subtema(t, s)):
            nuevo = generalizar_tema_desde_subtemas(
                [s], [g.get('titulo')], [g.get('contexto') or g.get('texto')])
            temas[gid] = _asegurar_tema_texto(
                nuevo if _tema_util(nuevo) else t,
                [s], [g.get('titulo')], [g.get('contexto') or g.get('texto')])
            origen[gid] = 'guarda_generalidad'
        elif not _tema_util(t):
            temas[gid] = _asegurar_tema_texto(
                t, [s], [g.get('titulo')], [g.get('contexto') or g.get('texto')])
            origen[gid] = 'fallback_lote'

    # Último recurso: si el tema sigue sin ser más general que el subtema
    # (p. ej. familia de un solo miembro donde el determinista se rinde y
    # repite el subtema), se pide UNA generalización dirigida al LLM.
    pendientes = []
    for gid, e in etiquetas.items():
        t = temas.get(gid)
        s = e.get('sub_tema') or ''
        if t and s and not _tema_distinto_de_subtema(t, s):
            g = next((x for x in grupos if x['grupo'] == gid), {})
            pendientes.append({
                'id': gid, 'tema': t, 'subtemas': [s],
                'titulos': [g.get('titulo') or ''],
                'problemas': ['tema_igual_o_parafrasis_del_subtema'],
            })
    if pendientes and (cfg or {}).get('api_key'):
        try:
            txt = llamar_llm(cfg, [
                {'role': 'system',
                 'content': ('Eres analista de medios en Colombia. Generalizas etiquetas: '
                             'el TEMA debe abarcar el subtema como categoría amplia, '
                             'nunca repetirlo ni parafrasearlo. JSON.')},
                {'role': 'user', 'content': prompt_reparacion_tema(pendientes)},
            ], uso=uso)
            fams = [{'id': p['id'], 'subtemas': p['subtemas'],
                     'titulos': p['titulos']} for p in pendientes]
            aceptados, _ = _propuestas_tema_llm(txt, fams)
            for gid, nuevo in aceptados.items():
                temas[gid] = nuevo
                origen[gid] = 'llm_generaliza'
        except Exception:
            pass

    cambios = forzar_un_tema_por_subtema(temas, etiquetas)
    cambios += fusionar_temas_casi_identicos(temas, origen, etiquetas)
    _ULTIMO_RESUMEN['cubos_nuevos'] = sorted(set(temas.values()) - set(candidatos))
    _ULTIMO_RESUMEN['temas_por_llm'] = sum(1 for v in origen.values() if v == 'llm')
    _ULTIMO_RESUMEN['temas_por_regla'] = sum(1 for v in origen.values() if str(v).startswith('regla'))
    _ULTIMO_RESUMEN['familias_tema'] = len(familias)
    _ULTIMO_RESUMEN['temas_unificados_por_subtema'] = cambios
    if progress:
        progress(94, 'Temas del lote: %d familias' % len(familias))
    return temas, origen


def _texto_para_pkl(grupo: dict, rows: List[dict]) -> str:
    """Texto que ve el PKL: contexto de marca, o título + cuerpo del grupo."""
    idxs = grupo.get('idxs') or []
    if idxs:
        ctx = str(rows[idxs[0]].get('Contexto analizado') or '').strip()
        if ctx and ctx not in ('-', 'nan', 'None'):
            return ctx
    for key in ('contexto', 'texto', 'titulo'):
        val = str(grupo.get(key) or '').strip()
        if val and val not in ('-', 'nan', 'None'):
            return val[:800]
    return ''


def aplicar_pkl_del_cliente(
    grupos: List[dict],
    rows: List[dict],
    etiquetas: Dict[int, dict],
    temas: Dict[int, str],
    origen: Dict[int, str],
    tone_model=None,
    theme_model=None,
) -> Dict[str, int]:
    """Aplica PKL de tono y/o tema. Gana sobre LLM/lote. Nunca toca el subtema.

    Las clases del PKL de tema NO se pasan por el quality-gate del lote
    (`tema_frase_natural`, `forzar_un_tema_por_subtema`, `_asegurar_tema_texto`):
    ese gate nombra frases libres; el PKL trae las clases del cliente.
    """
    applied = {'tono': 0, 'tema': 0}
    if tone_model is None and theme_model is None:
        return applied
    from pkl_classifier import _safe_predict, format_theme_label, map_tone_label
    for g in grupos:
        gid = g['grupo']
        e = etiquetas.setdefault(gid, {})
        ctx = _texto_para_pkl(g, rows)
        if tone_model is not None:
            p_tone = map_tone_label(_safe_predict(tone_model, [ctx], 'tono')[0])
            if p_tone:
                e['tono'] = p_tone
                applied['tono'] += 1
        if theme_model is not None:
            p_theme = format_theme_label(_safe_predict(theme_model, [ctx], 'tema')[0])
            if p_theme:
                temas[gid] = p_theme
                origen[gid] = 'pkl'
                applied['tema'] += 1
    return applied


def reparar_copias_finales(cfg: dict, grupos: Sequence[dict],
                           etiquetas: Dict[int, dict], rows: List[dict],
                           mapa: Dict[int, int], km: dict,
                           ajustes_subtema: Optional[Dict[int, str]] = None,
                           uso: Optional[dict] = None) -> Dict[int, str]:
    """Puerta final anti-copia (fix 2026-10-28), ANTES de volcar.

    Hasta v4.60, `validar()` solo corría en la vuelta de reparación del
    etiquetado: todo lo que llegaba después (canonizaciones, unificaciones,
    guarda de fidelidad, `_subtema_desde_titulo`) podía exportar un
    subtema-título sin que nadie lo volviera a mirar. Esta puerta revisa
    las etiquetas de grupo Y los ajustes por fila con el veto de
    casi-identidad, quita el sufijo del medio (columna Medio del dossier)
    y, si hay copia, pide REFORMULACIÓN al modelo desde título+texto
    (nunca una derivación del título). Si la reformulación falla o sigue
    siendo copia, el grupo cae a un rótulo específico derivado de su
    propio texto (nunca 'Hecho informativo') y el ajuste por fila
    se retira (la fila hereda la etiqueta de grupo ya reparada): nunca se
    exporta un subtema-título. Los tonos no se tocan en esta puerta.
    """
    ajustes = dict(ajustes_subtema or {})
    grupo_por_id = {g.get('grupo'): g for g in grupos}
    _haiku_mode = (cfg or {}).get('motor') == 'haiku'
    if _haiku_mode:
        import motor_haiku as _mh
        _permit = _mh.rotulos_permitidos_de(
            cfg.get('guia_subtema') or '',
            [str((r or {}).get('subtema') or '') for r in (cfg.get('subtemas_fijos') or [])
             if isinstance(r, dict)])

        def _forma_haiku(s, tit, ctx):
            return [] if _mh._simple(s) in _permit else _mh.problemas_subtema(s, tit, ctx)
    # Medios por grupo / por fila, desde la columna Medio del dossier.
    medios_grupo: Dict[int, set] = defaultdict(set)
    for _i, _gid in (mapa or {}).items():
        if not _gid:
            continue
        _m = ''
        try:
            _m = str(rows[_i].get(km.get('medio', 'Medio')) or
                     rows[_i].get('Medio') or '').strip()
        except Exception:
            _m = ''
        if _m:
            medios_grupo[_gid].add(_m)
    # 1. Detectar copias SOBRE EL ORIGINAL, antes de quitar el medio:
    # el medio es metadata, no contenido del hecho, y quitarlo primero
    # bajaría la cobertura (5 palabras de contenido -> 3) y haría pasar
    # por parcial legítimo lo que es el título con su medio.
    # 2. Detectar copias en grupos y en ajustes por fila.
    fallos_grupo = []
    for _g in grupos:
        _gid = _g.get('grupo')
        _e = etiquetas.get(_gid) or {}
        _s = _e.get('sub_tema') or ''
        if not _s:
            continue
        _pr = validar(_s, _e.get('tono') or 'Neutro',
                       [_g.get('titulo') or ''])
        # La puerta también ataja rótulos con forma inválida (verbo o
        # preposición inicial): si llegan aquí, van a la misma reformulación.
        _base = [x.split('(')[0] for x in _pr]
        _mal = [x for x in ('copia_titular', 'subtema_sin_hecho',
                             'verbo_inicial', 'preposicion_inicial', 'puntuacion',
                             'inicio_pronombre', 'clausula_verbal') if x in _base]
        if _haiku_mode:
            # Clausifier: en modo Haiku también entra el validador de forma
            # del motor (verbo inicial en cualquier forma, extracto, 3-7).
            _mal += _forma_haiku(_s, _g.get('titulo') or '',
                                          _g.get('contexto_marca') or '')
        if _mal and _es_nombre_de_tema(_s):
            # 2026-11-09: el nombre propio de un programa, plan u operación
            # («Plan Motos y Vehículos en Engativá», «Jóvenes a la E») ES el
            # subtema aunque aparezca en el titular o sea corto: no se repara.
            _mal = []
        if _mal:
            # v4.63: una llamada o lista de nombres tampoco se exporta,
            # aunque no copie el titular: va a la misma reformulación.
            fallos_grupo.append({'grupo': _gid, 'titulo': _g.get('titulo') or '',
                                 'texto': _g.get('texto') or '',
                                 'sub_tema': _s, 'problemas': _mal})
    fallos_fila = []
    for _i, _s in ajustes.items():
        if not _s:
            continue
        _tit = _titulo_fila(rows[_i], km) if _i < len(rows) else ''
        _txt = _texto_fila(rows[_i], km) if _i < len(rows) else ''
        _prf = validar(_s, 'Neutro', [_tit])
        _basef = [x.split('(')[0] for x in _prf]
        _malf = [x for x in ('copia_titular', 'subtema_sin_hecho',
                              'verbo_inicial', 'preposicion_inicial', 'puntuacion',
                              'inicio_pronombre', 'clausula_verbal') if x in _basef]
        if _haiku_mode:
            _malf += _forma_haiku(_s, _tit, rows[_i].get('Contexto analizado') or ''
                                           if _i < len(rows) else '')
        if _malf and _es_nombre_de_tema(_s):
            _malf = []
        if _malf:
            fallos_fila.append({'grupo': 900000 + _i, 'titulo': _tit,
                                'texto': _txt, 'sub_tema': _s,
                                'problemas': _malf,
                                '_fila': _i})
    if not fallos_grupo and not fallos_fila:
        # Sin copias: igualmente quitar el sufijo del medio de todas las
        # etiquetas (un subtema válido nunca lleva el medio).
        for _gid, _e in (etiquetas or {}).items():
            _s = _e.get('sub_tema') or ''
            _nuevo = _quitar_sufijo_medio(
                _s, list(medios_grupo.get(_gid, set())))
            if _nuevo and _nuevo != _s:
                _e['sub_tema'] = _nuevo
        for _i, _s in list(ajustes.items()):
            _m = ''
            try:
                _m = str(rows[_i].get(km.get('medio', 'Medio')) or
                         rows[_i].get('Medio') or '').strip()
            except Exception:
                _m = ''
            _nuevo = _quitar_sufijo_medio(_s, [_m] if _m else [])
            if _nuevo and _nuevo != _s:
                ajustes[_i] = _nuevo
        return ajustes
    # Quitar el sufijo del medio solo de las etiquetas que NO son copia:
    # las que sí lo son van a reformulación, no a un recorte.
    _fallo_gids = {_f['grupo'] for _f in fallos_grupo}
    _fallo_filas = {_f['_fila'] for _f in fallos_fila}
    for _gid, _e in (etiquetas or {}).items():
        if _gid in _fallo_gids:
            continue
        _s = _e.get('sub_tema') or ''
        _nuevo = _quitar_sufijo_medio(_s, list(medios_grupo.get(_gid, set())))
        if _nuevo and _nuevo != _s:
            _e['sub_tema'] = _nuevo
    for _i, _s in list(ajustes.items()):
        if _i in _fallo_filas:
            continue
        _m = ''
        try:
            _m = str(rows[_i].get(km.get('medio', 'Medio')) or
                     rows[_i].get('Medio') or '').strip()
        except Exception:
            _m = ''
        _nuevo = _quitar_sufijo_medio(_s, [_m] if _m else [])
        if _nuevo and _nuevo != _s:
            ajustes[_i] = _nuevo
    # 3. Reformulación LLM (una llamada por trozo de 12, como la reparación
    # del etiquetado). Sin api_key no se intenta: se va directo al fallback.
    reparados: Dict[int, str] = {}
    if (cfg or {}).get('api_key'):
        for _trozo in [fallos_grupo[i:i + 12] for i in range(0, len(fallos_grupo), 12)] + \
                      [fallos_fila[i:i + 12] for i in range(0, len(fallos_fila), 12)]:
            try:
                _txt = llamar_llm(cfg, [{'role': 'system',
                                         'content': prompt_sistema(cfg)},
                                        {'role': 'user',
                                         'content': prompt_reparacion(_trozo)}],
                                  uso=uso)
                _corr = _normaliza_label(_json_loose(_txt),
                                         [f['grupo'] for f in _trozo])
            except Exception:
                _corr = {}
            for _fid, _v in _corr.items():
                if _v.get('sub_tema'):
                    reparados[_fid] = _v['sub_tema']
    elif _haiku_mode:
        # Equivalente Haiku de la reformulación LLM: una llamada query()
        # sin herramientas solo con los rótulos marcados.
        _pedido = [dict(f, id=f['grupo'],
                        texto=(grupo_por_id.get(f['grupo']) or {}).get('contexto_marca')
                        or f.get('texto') or '') for f in fallos_grupo + fallos_fila]
        for _k, _v in _mh.reformular_subtemas(_pedido).items():
            try:
                reparados[int(_k)] = _v
            except ValueError:
                pass
        _ULTIMO_RESUMEN['haiku_reformulacion'] = dict(_mh.REFORMULACION)
    reparados_ok = 0
    sin_reparar = 0
    for _f in fallos_grupo:
        _gid = _f['grupo']
        _nuevo = reparados.get(_gid)
        _prn = validar(_nuevo, 'Neutro', [_f['titulo']]) if _nuevo else []
        _base_n = [x.split('(')[0] for x in _prn]
        if _nuevo and 'copia_titular' not in _base_n \
                and 'subtema_sin_hecho' not in _base_n \
                and 'verbo_inicial' not in _base_n \
                and 'preposicion_inicial' not in _base_n:
            etiquetas[_gid]['sub_tema'] = _nuevo
            reparados_ok += 1
        else:
            _resp = _subtema_especifico(_f['titulo'], [_f.get('texto') or ''])
            # 2026-11-09: el respaldo sale de recortar el titular o el texto.
            # Si el recorte queda peor que el rótulo original (empieza con
            # verbo, trae un verbo conjugado o es otro extracto), se conserva
            # el original: nunca se cambia un rótulo por uno peor.
            _base_r = [x.split('(')[0] for x in validar(_resp, 'Neutro', [_f['titulo']])] if _resp else ['vacio']
            _resp_malo = any(x in _base_r for x in ('vacio', 'copia_titular', 'subtema_sin_hecho',
                                                    'verbo_inicial', 'preposicion_inicial',
                                                    'clausula_verbal', 'inicio_pronombre'))
            if not _resp_malo and _haiku_mode:
                _resp_malo = bool(_forma_haiku(_resp, _f['titulo'],
                                               (grupo_por_id.get(_gid) or {}).get('contexto_marca') or ''))
            if _resp_malo:
                # v1.42: se conserva el original, pero nunca con el nombre
                # del medio pegado («… - CAMBIO COLOMBIA»).
                _resp = _quitar_sufijo_medio(
                    _f['sub_tema'], list(medios_grupo.get(_gid, set()))) or _f['sub_tema']
            etiquetas[_gid]['sub_tema'] = _resp
            sin_reparar += 1
    for _f in fallos_fila:
        _i = _f['_fila']
        _nuevo = reparados.get(_f['grupo'])
        _prn = validar(_nuevo, 'Neutro', [_f['titulo']]) if _nuevo else []
        _base_n = [x.split('(')[0] for x in _prn]
        if _nuevo and 'copia_titular' not in _base_n \
                and 'subtema_sin_hecho' not in _base_n \
                and 'verbo_inicial' not in _base_n \
                and 'preposicion_inicial' not in _base_n:
            ajustes[_i] = _nuevo
            reparados_ok += 1
        else:
            ajustes.pop(_i, None)
            sin_reparar += 1
    _ULTIMO_RESUMEN['subtemas_copia_final_reparados'] = reparados_ok
    _ULTIMO_RESUMEN['subtemas_copia_final_sin_reparar'] = sin_reparar
    return ajustes


def _texto_fijo_fila(row: dict, km: dict) -> str:
    rk = km.get('resumen', 'Resumen - Aclaracion')
    partes = [_titulo_fila(row, km), row.get(rk), row.get('Resumen - Aclaracion'),
              row.get('CuerpoEs'), row.get('Contexto analizado')]
    return ' '.join(str(p) for p in partes if p and str(p).strip() not in ('', '-'))


def garantizar_subtemas_fijos_filas(rows: List[dict], km: dict, reglas,
                                    mapa: Optional[dict] = None) -> int:
    """v1.32 (regla del cliente): garantía ÚLTIMA de los subtemas fijos del
    perfil («alerta temprana» => «Alertas Defensoría del Pueblo»), sobre las
    filas ya volcadas y después de la unificación por noticia, el evaluador
    y la guarda de forma, que podían dejar variantes como «Alerta temprana
    sobre Rovira, San Antonio y Roncesvalles». Aplica si la frase va seguida
    en el titular, el Resumen, el CuerpoEs, el Contexto analizado o en el
    propio Subtema_IA, y a las filas de la MISMA noticia (mismo grupo o mismo
    titular). Devuelve cuántas filas cambiaron."""
    limpias = [(str(r.get('contiene') or '').strip(), str(r.get('subtema') or '').strip(), r)
               for r in (reglas or []) if isinstance(r, dict)]
    limpias = [(c, s_, r) for c, s_, r in limpias if c and s_]
    if not limpias:
        return 0
    destino: Dict[int, str] = {}
    for i, row in enumerate(rows):
        if row.get('is_duplicate'):
            continue
        texto = _texto_fijo_fila(row, km)
        actual = str(row.get('Subtema_IA') or '')
        for contiene, subtema, regla in limpias:
            if regla_fija_aplica(regla, texto, actual, [_titulo_fila(row, km)]):
                destino[i] = subtema
                break
    if not destino:
        return 0
    # Misma noticia: mismo grupo o mismo titular.
    por_clave: Dict[str, str] = {}
    for i, sub in destino.items():
        gid = (mapa or {}).get(i)
        if gid is not None:
            por_clave.setdefault('g:%s' % gid, sub)
        por_clave.setdefault('t:' + nz(_titulo_fila(rows[i], km)), sub)
    cambios = 0
    for i, row in enumerate(rows):
        if row.get('is_duplicate'):
            continue
        gid = (mapa or {}).get(i)
        sub = destino.get(i) or (por_clave.get('g:%s' % gid) if gid is not None else None) \
            or por_clave.get('t:' + nz(_titulo_fila(row, km)))
        if sub and str(row.get('Subtema_IA') or '') != sub:
            row['Subtema_IA'] = sub
            cambios += 1
    return cambios


# ============================================================================
# v1.33 (regla del cliente: notas iguales o similares => mismo subtema):
# la MISMA nota publicada en la edición impresa y en la web del mismo medio
# («Vanguardia» / «Vanguardia.com»), con otro titular y otro arranque, pero
# con el mismo pasaje del cliente palabra por palabra («En Colombia,
# organismos como la Defensoría del Pueblo advierten que alrededor de 2,5
# millones de personas…»). Los pases anteriores comparaban titular y el
# COMIENZO del texto; este compara pasajes compartidos del Contexto analizado.
# ============================================================================
_SUFIJOS_MEDIO = re.compile(r'(?:\s*(?:\.|punto)\s*(?:com|co|net|org|tv|info|news))+$')
SHINGLE_MISMA_NOTA = 6        # palabras por fragmento
MIN_COMPARTIDOS_MISMO_MEDIO = 12   # ≈ 17 palabras seguidas en común
MIN_COMPARTIDOS_OTRO_MEDIO = 30    # ≈ 35 palabras seguidas en común
MAX_DF_FRAGMENTO = 6          # fragmentos en más notas: plantilla del medio


def familia_medio(medio: str) -> str:
    """«Vanguardia», «Vanguardia.com», «www.vanguardia.com» => «vanguardia»."""
    m = str(medio or '').strip().lower()
    m = re.sub(r'^(?:https?://)?(?:www\.)?', '', m)
    m = _SUFIJOS_MEDIO.sub('', m)
    return re.sub(r'[^a-z0-9ñ]+', '', nz(m))


def _fragmentos_misma_nota(row: dict, km: dict) -> set:
    c = str(row.get('Contexto analizado') or '').strip()
    if not c or c == '-':
        c = str(row.get(km.get('resumen', 'Resumen - Aclaracion')) or row.get('Resumen - Aclaracion') or '')
    w = nz(c).split()
    k = SHINGLE_MISMA_NOTA
    return {' '.join(w[i:i + k]) for i in range(max(0, len(w) - k + 1))}


def _viola_forma_absoluta(s: str) -> bool:
    """v4.88 (regla del usuario): un Subtema_IA nunca lleva comas (salvo la
    coma decimal de una cifra: «$42,7 billones»), nunca
    empieza con número, guion o viñeta, ni con verbo."""
    s = str(s or '').strip()
    w = s.split()
    return (not w or bool(_COMA_TEXTO.search(s)) or bool(_INICIO_GUION.match(s)) or s[:1].isdigit()
            or _empieza_con_verbo(w))


def _limpiar_forma_absoluta(s: str) -> str:
    """Arreglo mecánico sin inventar palabras: une las comas («Entrega de
    becas, en Cali» -> «Entrega de becas en Cali») y quita guiones, cifras
    y verbos del inicio («15 becas…» -> «Becas…»). '' si no queda una frase
    de al menos 2 palabras."""
    s = _INICIO_GUION.sub('', str(s or '')).strip()
    s = re.sub(r'\s*(?:(?<!\d),|,(?!\d))\s*', ' ', s).strip(' .;:')
    w = s.split()
    while len(w) > 2 and (_TOKEN_NUMERO.match(w[0]) or _empieza_con_verbo(w)
                          or nz(w[0]) in _ART_INICIAL or nz(w[0]) in _PREP_INICIO_ETIQUETA):
        w = w[1:]
        while w and _INICIO_GUION.match(w[0]):
            w = w[1:]
    if len(w) < 2 or _TOKEN_NUMERO.match(w[0]) or _empieza_con_verbo(w):
        return ''
    c = ' '.join(w)
    return c[0].upper() + c[1:]


def un_tema_por_subtema_filas(rows: List[dict]) -> int:
    """v4.89 (regla del usuario): sobre las filas que se exportan, el mismo
    Subtema_IA lleva el mismo Tema_IA, también con PKL de tema. Gana el
    tema más frecuente entre esas filas (con PKL, una clase del modelo: nunca
    se inventa un tema); en empate, el de la primera fila. Corre al final,
    cuando los subtemas ya quedaron definitivos. Devuelve filas cambiadas."""
    por_sub: Dict[str, List[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        if r.get('is_duplicate'):
            continue
        k = nz(str(r.get('Subtema_IA') or ''))
        if k and str(r.get('Subtema_IA') or '').strip() != '-':
            por_sub[k].append(i)
    cambios = 0
    for idxs in por_sub.values():
        temas = [str(rows[i].get('Tema_IA') or '').strip() for i in idxs]
        c = Counter(t for t in temas if t and t != '-')
        if len(c) < 2:
            continue
        mejor = max(c.values())
        ganador = next(t for t in temas if c.get(t) == mejor)
        for i in idxs:
            if str(rows[i].get('Tema_IA') or '').strip() not in ('', '-') \
                    and rows[i].get('Tema_IA') != ganador:
                rows[i]['Tema_IA'] = ganador
                cambios += 1
    return cambios


def garantizar_forma_subtemas(rows: List[dict], km: dict, fijos=()) -> int:
    """v4.88: garantía FINAL de forma sobre las filas que se exportan (regla
    del usuario): ningún Subtema_IA lleva comas ni empieza con verbo, número
    o guion. Se decide por RÓTULO (todas las filas con el mismo subtema
    reciben el mismo arreglo, así no se parte una noticia): primero el
    rótulo con las comas unidas y el inicio limpio, si no el reparado por
    `_reparar_forma_subtema`; solo si ninguno sirve, un respaldo del titular
    y el cuerpo de la primera fila. Los subtemas fijos del perfil no se
    tocan. Devuelve cuántas filas cambiaron."""
    fijos_n = {nz(f) for f in (fijos or []) if f}
    por_rotulo: Dict[str, List[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        lab = str(r.get('Subtema_IA') or '').strip()
        if lab and lab != '-' and nz(lab) not in fijos_n and _viola_forma_absoluta(lab):
            por_rotulo[lab].append(i)
    cambios = 0
    for lab, filas in por_rotulo.items():
        nuevo = ''
        for c in (_limpiar_forma_absoluta(lab), _reparar_forma_subtema(lab)):
            if c and not _viola_forma_absoluta(c):
                nuevo = c
                break
        if not nuevo:
            r0 = rows[filas[0]]
            tit = _titulo_fila(r0, km)
            c = _subtema_especifico(tit, [_texto_fila(r0, km)])
            c = c if c and not _viola_forma_absoluta(c) else _limpiar_forma_absoluta(c)
            nuevo = c if c and not _viola_forma_absoluta(c) else ''
        if not nuevo:
            # Último recurso: el rótulo sin comas ni guiones aunque quede corto.
            nuevo = re.sub(r'\s*(?:(?<!\d),|,(?!\d))\s*', ' ', _INICIO_GUION.sub('', lab)).strip()
            nuevo = re.sub(r'^[\d.,:%°ºª$#/()\[\]\s-]+', '', nuevo).strip() or nuevo
            nuevo = nuevo[:1].upper() + nuevo[1:]
        for i in filas:
            if rows[i].get('Subtema_IA') != nuevo:
                rows[i]['Subtema_IA'] = nuevo
                cambios += 1
    return cambios


def unificar_forma_subtemas(rows: List[dict]) -> int:
    """Portado de Secretaría v1.44 (sin la regla del «en Bogotá», propia del
    Distrito): último pase de forma sobre las filas volcadas. Un mismo
    rótulo escrito con otras mayúsculas o tildes es el mismo subtema
    («Alerta ambiental fase 1» / «Alerta ambiental Fase 1» salían como dos
    subtemas en el informe). Gana la forma de una corrección manual, si la
    hay, y si no la más repetida. Devuelve cuántas filas cambiaron."""
    cambios = 0
    vivas = [r for r in rows if not r.get('is_duplicate')
             and str(r.get('Subtema_IA') or '').strip() not in ('', '-')]
    formas: Dict[str, Counter] = defaultdict(Counter)
    manual: Dict[str, str] = {}
    for r in vivas:
        sub = str(r.get('Subtema_IA') or '').strip()
        k = nz(sub)
        formas[k][sub] += 1
        if r.get('_correccion_manual'):
            manual.setdefault(k, sub)
    for r in vivas:
        sub = str(r.get('Subtema_IA') or '').strip()
        k = nz(sub)
        if len(formas[k]) < 2:
            continue
        ganador = manual.get(k) or max(formas[k].items(), key=lambda kv: (
            kv[1], sum(1 for ch in kv[0] if ch.isupper()), -len(kv[0])))[0]
        if sub != ganador:
            r['Subtema_IA'] = ganador
            cambios += 1
    return cambios


def unificar_misma_nota_final(rows: List[dict], km: dict, fijos=()) -> int:
    """Une el subtema de filas que son la MISMA nota por pasaje compartido:
    ≥ MIN_COMPARTIDOS_MISMO_MEDIO fragmentos de 6 palabras en común si son
    del mismo medio (impreso y web), ≥ MIN_COMPARTIDOS_OTRO_MEDIO si son de
    medios distintos (la misma nota reproducida). Los fragmentos que
    aparecen en muchas notas (plantillas) no cuentan. El rótulo común es,
    en este orden: el de una corrección manual o regla política, un rótulo
    fijo del perfil, el de más notas y, en empate, el de la nota con más
    texto. Solo cambia el subtema. Devuelve cuántas filas cambiaron."""
    idx = [i for i, r in enumerate(rows) if not r.get('is_duplicate')
           and str(r.get('Subtema_IA') or '').strip() not in ('', '-')]
    if len(idx) < 2:
        return 0
    frag = {i: _fragmentos_misma_nota(rows[i], km) for i in idx}
    df = Counter(f for i in idx for f in frag[i])
    frag = {i: {f for f in fs if df[f] <= MAX_DF_FRAGMENTO} for i, fs in frag.items()}
    mk = km.get('medio', 'Medio')
    fam = {i: familia_medio(rows[i].get(mk) or rows[i].get('Medio')) for i in idx}
    par = {i: i for i in idx}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x
    for a_i, a in enumerate(idx):
        if not frag[a]:
            continue
        for b in idx[a_i + 1:]:
            if not frag[b] or find(a) == find(b):
                continue
            comunes = len(frag[a] & frag[b])
            umbral = MIN_COMPARTIDOS_MISMO_MEDIO if (fam[a] and fam[a] == fam[b]) \
                else MIN_COMPARTIDOS_OTRO_MEDIO
            if comunes >= umbral:
                par[find(b)] = find(a)
    comp = defaultdict(list)
    for i in idx:
        comp[find(i)].append(i)
    fijos_n = {nz(f) for f in (fijos or []) if f}
    cambios = 0
    for miembros in comp.values():
        labs = {nz(rows[i]['Subtema_IA']) for i in miembros}
        if len(labs) < 2:
            continue
        manual = [i for i in miembros if rows[i].get('_correccion_manual') or rows[i].get('_subtema_politico')]
        fijo = [i for i in miembros if nz(rows[i]['Subtema_IA']) in fijos_n]
        if manual:
            elegido = rows[manual[0]]['Subtema_IA']
        elif fijo:
            elegido = rows[fijo[0]]['Subtema_IA']
        else:
            peso = Counter(nz(rows[i]['Subtema_IA']) for i in miembros)
            largo = {}
            for i in miembros:
                k = nz(rows[i]['Subtema_IA'])
                largo[k] = max(largo.get(k, 0), len(str(rows[i].get('Contexto analizado') or '')))
            mejor = max(peso, key=lambda k: (peso[k], largo[k], k))
            elegido = next(rows[i]['Subtema_IA'] for i in miembros if nz(rows[i]['Subtema_IA']) == mejor)
        for i in miembros:
            if rows[i].get('_correccion_manual') or rows[i].get('_subtema_politico'):
                continue
            if rows[i]['Subtema_IA'] != elegido:
                rows[i]['Subtema_IA'] = elegido
                cambios += 1
    return cambios


def unificar_variantes_final_filas(rows: List[dict], km: dict, brand: str = '', aliases=(),
                                   fijos=()) -> int:
    """v1.32: une, sobre las filas ya volcadas, VARIANTES del mismo rótulo
    que los pases finales dejaron separadas («Evacuación de civiles en
    Catatumbo» = «Evacuación de civiles y menores en Catatumbo»). Mismo
    criterio que unificar_variantes_rotulo_estricto: solo rótulos que
    `_subtemas_mismo_hecho` toma por el mismo hecho; el rótulo elegido (el
    de más notas) debe ser bien formado y fiel al titular + Contexto de CADA
    nota que lo recibe. Los rótulos fijos del perfil no entran. Corre antes
    del evaluador de agrupación, que puede volver a separar lo que decidió
    separar. Devuelve cuántas filas cambiaron."""
    fijos_n = {nz(f) for f in (fijos or []) if f}
    finales = {}
    for i, row in enumerate(rows):
        lab = str(row.get('Subtema_IA') or '').strip()
        if row.get('is_duplicate') or not lab or lab == '-' or nz(lab) in fijos_n:
            continue
        finales[i] = lab
    forma, peso = {}, Counter()
    for lab in finales.values():
        forma.setdefault(nz(lab), lab)
        peso[nz(lab)] += 1
    claves = sorted(forma)
    if len(claves) < 2:
        return 0
    par = {k: k for k in claves}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x
    for a_i in range(len(claves)):
        for b_i in range(a_i + 1, len(claves)):
            a, b = claves[a_i], claves[b_i]
            if find(a) != find(b) and _subtemas_mismo_hecho(forma[a], forma[b]):
                par[find(b)] = find(a)
    comp = defaultdict(list)
    for k in claves:
        comp[find(k)].append(k)

    def _ctx(i):
        c = str(rows[i].get('Contexto analizado') or '').strip()
        return c if c and c != '-' else _texto_fila(rows[i], km)
    cambios = 0
    for ks in comp.values():
        if len(ks) < 2:
            continue
        orden = sorted(ks, key=lambda k: (-peso[k], -len(k.split()), k))
        for i in [i for i, lab in finales.items() if nz(lab) in ks]:
            tit = _titulo_fila(rows[i], km)
            for k in orden:
                c = forma[k]
                if _rotulo_bien_formado(c, [tit]) and _rotulo_fiel(c, tit, _ctx(i), brand, aliases):
                    if nz(c) != nz(finales[i]):
                        rows[i]['Subtema_IA'] = c
                        cambios += 1
                    break
    return cambios


def anclar_subtemas_hoja(rows: List[dict], km: dict, referencias: list,
                         mapa: Optional[dict] = None) -> int:
    """v1.30: una noticia del dossier que es la MISMA noticia que una de la
    hoja de notas analizadas (mismo TÍTULO o casi, o mismo RESUMEN) retoma
    su TEMA como Subtema_IA. Solo cambian la fila que coincide y las de su
    misma noticia en esta corrida (mismo grupo de `mapa` o mismo titular):
    nada se contagia por compartir un subtema automático. El tono no se
    toca. Devuelve cuántas filas cambiaron."""
    import memoria_cliente
    if not referencias:
        return 0
    rk = km.get('resumen', 'Resumen - Aclaracion')
    previo: Dict[int, dict] = {}
    for i, row in enumerate(rows):
        if row.get('is_duplicate'):
            continue
        textos = [row.get(rk), row.get('Resumen - Aclaracion'), _texto_fila(row, km)]
        ref = memoria_cliente.buscar_referencia(
            referencias, _titulo_fila(row, km), [str(t) for t in textos if t])
        if ref:
            previo[i] = ref
    if not previo:
        return 0
    por_noticia: Dict[str, List[int]] = defaultdict(list)
    for i, row in enumerate(rows):
        if row.get('is_duplicate'):
            continue
        gid = (mapa or {}).get(i)
        por_noticia[('g:%s' % gid) if gid is not None
                    else ('t:' + nz(_titulo_fila(row, km)))].append(i)
    cambios = 0
    for idxs in por_noticia.values():
        vistos = {nz(previo[i]['subtema']): previo[i] for i in idxs if i in previo}
        if not vistos:
            continue
        unico = next(iter(vistos.values())) if len(vistos) == 1 else None
        for i in idxs:
            ref = previo.get(i, unico)
            if ref and str(rows[i].get('Subtema_IA') or '') != ref['subtema']:
                rows[i]['Subtema_IA'] = ref['subtema']
                cambios += 1
    return cambios


def volcar_analisis_en_filas(rows: List[dict], mapa: Dict[int, int],
                             etiquetas: Dict[int, dict], temas: Dict[int, str],
                             preservar_tema: bool = False,
                             incluir_tema: bool = True,
                             ajustes_subtema: Optional[Dict[int, str]] = None,
                             km: Optional[dict] = None) -> List[dict]:
    """Propaga etiqueta de GRUPO. No reasigna tema por fila.

    `ajustes_subtema` (v4.35): {índice_fila: subtema} de la guarda de
    fidelidad; esas filas conservan su especificidad en vez del subtema
    heredado del grupo.

    `preservar_tema=True` (PKL de tema): solo rellena si la celda quedó vacía.
    No reescribe clases del cliente con el gate de frases del lote.
    `incluir_tema=False` (v4.8): deja Tema_IA vacío y omite el fallback, porque
    la columna no se exporta.

    v4.30: el fallback de Tema_IA (`_asegurar_tema_texto`) se calcula UNA vez
    por grupo —con el título representante—, no por fila: dos noticias del
    mismo grupo no pueden quedar con distinto Tema_IA por usar cada una su
    propio titular.
    """
    # v1.29: `km` faltaba como parámetro y el respaldo de subtema vacío
    # fallaba con NameError.
    km = km or {}
    # --- tema final por grupo (una sola vez por grupo) ---
    tema_por_grupo: Dict[int, str] = {}
    if incluir_tema:
        filas_por_grupo: Dict[int, List[int]] = defaultdict(list)
        for _i, _gid in mapa.items():
            if _gid:
                filas_por_grupo[_gid].append(_i)
        for _gid, _idxs in filas_por_grupo.items():
            _t = temas.get(_gid) or ''
            _rep = rows[min(_idxs)]
            _rep_titulo = _titulo_fila(_rep, {})
            _falta = not _tema_util(_t)
            _copia = _tema_copia_o_prefijo_titulo(_t, [_rep_titulo])
            if _falta or (_copia and not preservar_tema):
                _t = _asegurar_tema_texto(
                    _t,
                    [str((etiquetas.get(_gid) or {}).get('sub_tema') or '')],
                    [_rep_titulo],
                    [_rep.get('Contexto analizado') or _rep.get('CuerpoEs') or ''],
                )
            tema_por_grupo[_gid] = _t

    for i, row in enumerate(rows):
        if row.get('is_duplicate'):
            row['Tono_IA'] = 'Duplicada'
            row['Tema_IA'] = '-' if incluir_tema else ''
            row['Subtema_IA'] = '-'
            row['TIPO'] = '-'
            row['GÉNERO'] = '-'
            continue
        gid = mapa.get(i)
        e = etiquetas.get(gid, {}) if gid else {}
        row['Tono_IA'] = e.get('tono') or 'Neutro'
        row['Tema_IA'] = tema_por_grupo.get(gid, '') if incluir_tema else ''
        # v4.35: la guarda de fidelidad puede darle a la fila su subtema
        # propio (especificidad) en vez del heredado del grupo.
        # v1.18/v1.14: nunca 'Hecho informativo' ni vacío: si el rótulo
        # heredado o el ajuste falta (o trae el marcador viejo), se deriva
        # uno específico de la propia fila.
        _s = ajustes_subtema.get(i) if ajustes_subtema else None
        if not _s:
            _s = e.get('sub_tema') or ''
        if not _s or _s == 'Hecho informativo':
            _s = _subtema_especifico(
                _titulo_fila(row, km),
                [row.get('Contexto analizado') or '',
                 _texto_fila(row, km),
                 row.get('Resumen - Aclaracion') or ''])
        row['Subtema_IA'] = _s
        row['TIPO'] = e.get('tipo') or ''
        row['GÉNERO'] = e.get('genero') or ''
    return rows


# ============================================================================
# 8. Entrada compatible con el pipeline
# ============================================================================
# ============================================================================
# v1.5 (nuevos repos): subtemas fijos del perfil — mecanismo GENÉRICO.
# El perfil puede fijar un subtema exacto cuando el título/contexto del
# grupo contiene una frase (p. ej. Defensoría: "alerta temprana" ->
# "Alertas Defensoría del Pueblo"). El motor no conoce ningún cliente: lee
# la lista del perfil, compara por raíces (tolerante a singular/plural y
# mayúsculas/acentos) y fija el subtema verbatim. Así la regla vale aunque
# el LLM devuelva variantes, y como el subtema queda unificado antes de
# asignar_temas, forzar_un_tema_por_subtema unifica también el Tema_IA.
# ============================================================================
def _frase_contigua(frase: str, texto: str) -> bool:
    """True si las palabras de `frase` aparecen seguidas en `texto`
    (tolerante a singular/plural y mayúsculas/acentos)."""
    f = [raiz(w) for w in words(frase)]
    t = [raiz(w) for w in words(texto)]
    n = len(f)
    return bool(n) and any(t[i:i + n] == f for i in range(len(t) - n + 1))


def aplicar_subtemas_fijos(grupos, etiquetas, reglas, estricta=False):
    """Fija subtemas por frase del perfil. Devuelve nº de grupos cambiados.

    v1.28 (agrupación estricta, regla del usuario 2026-11-02): la frase debe
    ir SEGUIDA («alerta temprana» / «alertas tempranas») en el titular, el
    Resumen - Aclaracion, el CuerpoEs o el Contexto analizado del grupo, o en
    el subtema que ya le dio el modelo. (La v1.27 exigía titular o subtema y
    dejaba fuera notas cuyo cuerpo sí habla de la alerta; antes de la v1.27
    bastaba con que "alerta" y "temprana" aparecieran sueltas.)"""
    limpias = []
    for r in (reglas or []):
        if not isinstance(r, dict):
            continue
        contiene = str(r.get("contiene") or "").strip()
        subtema = str(r.get("subtema") or "").strip()
        if contiene and subtema:
            limpias.append((contiene, subtema, r))
    if not limpias or not grupos:
        return 0
    cambios = 0
    for g in grupos:
        gid = g.get("grupo")
        if gid not in etiquetas:
            continue
        texto = " ".join([
            str(g.get("titulo") or ""),
            " ".join(g.get("titulos_alt") or []),
            str(g.get("texto") or ""),
            str(g.get("contexto") or ""),
            str(g.get("contexto_marca") or ""),
        ])
        tallos = {raiz(w) for w in words(texto)}
        titulos = [str(g.get("titulo") or "")] + [str(t) for t in (g.get("titulos_alt") or [])]
        actual = str(etiquetas[gid].get("sub_tema") or "")
        for contiene, subtema, regla in limpias:
            pide = {raiz(w) for w in words(contiene)}
            if regla.get('modo'):
                aplica = regla_fija_aplica(regla, texto, actual, titulos)
            elif estricta:
                aplica = (any(_frase_contigua(contiene, t) for t in titulos)
                          or _frase_contigua(contiene, texto)
                          or _frase_contigua(contiene, actual)
                          or nz(actual) == nz(subtema))
            else:
                aplica = bool(pide) and pide <= tallos
            if aplica:
                if etiquetas[gid].get("sub_tema") != subtema:
                    etiquetas[gid]["sub_tema"] = subtema
                    cambios += 1
                break
    return cambios


def aplicar_subtemas_fijos_final(rows, ajustes_subtema, km, reglas):
    """v1.28 (regla del usuario 2026-11-02): garantía FINAL por fila de los
    subtemas fijos del perfil. Si el titular, el Resumen - Aclaracion o el
    CuerpoEs de la fila dicen la frase seguida («alerta temprana» /
    «alertas tempranas»), el subtema es el fijo, aunque un pase anterior
    (fidelidad, anti-copia, unificación) lo haya cambiado. Devuelve el dict
    de ajustes actualizado."""
    ajustes = dict(ajustes_subtema or {})
    limpias = [(str(r.get('contiene') or '').strip(), str(r.get('subtema') or '').strip(), r)
               for r in (reglas or []) if isinstance(r, dict)]
    limpias = [(c, s_, r) for c, s_, r in limpias if c and s_]
    if not limpias:
        return ajustes
    for i, row in enumerate(rows):
        if row.get('is_duplicate'):
            continue
        texto = ' '.join([_titulo_fila(row, km), str(row.get('Resumen - Aclaracion') or ''),
                          str(row.get('CuerpoEs') or ''), _texto_fila(row, km)])
        for contiene, subtema, regla in limpias:
            if regla_fija_aplica(regla, texto, titulos=[_titulo_fila(row, km)]):
                ajustes[i] = subtema
                break
    return ajustes


def _etiquetar_con_haiku(cfg: dict, grupos: List[dict], candidatos_tax: Sequence[str],
                         incluir_tema: bool, progreso: Callable[[int, str], None],
                         memoria: Optional[dict] = None):
    """Etiquetado de grupos con el agente Claude Haiku (motor_haiku.py).

    Devuelve (etiquetas {gid: {'sub_tema','tono'}}, temas {gid: tema}, info).
    Es el reemplazo de `etiquetar_grupos` en modo haiku: todo lo demás del
    analizador (guardas deterministas, unificaciones, volcado) corre igual.
    """
    import motor_haiku
    criterio_texto = (cfg.get('criterio_texto') or '').strip()         or str(CRITERIOS_TONO.get(cfg.get('criterio') or '', '') or '')
    items = [{'id': str(g['grupo']), 'titulo': g.get('titulo') or '',
              'contexto': g.get('contexto_modelo') or g.get('contexto_marca') or g.get('contexto')
              or g.get('texto') or ''}
             for g in grupos]
    # Memoria del cliente: las noticias ya clasificadas con esta misma
    # configuración entran resueltas y no se envían al agente.
    for it, g in zip(items, grupos):
        previa = (memoria or {}).get(g.get('clave_memoria') or '')
        if previa:
            it['previa'] = previa
    res = motor_haiku.clasificar_con_haiku(
        items, cfg.get('brand') or '', (cfg.get('aliases') or []) + (cfg.get('relacionados') or []),
        cfg.get('voceros') or [],
        criterio_texto=criterio_texto, incluir_tema=incluir_tema,
        taxonomia=list(candidatos_tax or []) or None, progreso_cb=progreso,
        guia_subtema=cfg.get('guia_subtema') or '',
        # v4.74: «solo subtema»: el agente no analiza el tono (más rápido).
        tono_pkl=cfg.get('columnas_ia') == 'subtema' or bool(cfg.get('_tono_pkl')),
        auditor_tono=False, paralelo=int(cfg.get('paralelo') or 0),
        rotulos_permitidos=[str((r or {}).get('subtema') or '')
                            for r in ((cfg.get('subtemas_fijos') or [])
                                      + (cfg.get('rotulos_fijos') or [])) if isinstance(r, dict)])
    if res.get('error') and not res.get('etiquetas'):
        raise RuntimeError('El motor Claude Haiku falló: %s' % res['error'])
    etiquetas: Dict[int, dict] = {}
    temas: Dict[int, str] = {}
    for g in grupos:
        e = (res.get('etiquetas') or {}).get(str(g['grupo'])) or {}
        tono = e.get('tono') if e.get('tono') in TONOS else 'Neutro'
        etiquetas[g['grupo']] = {'sub_tema': sq(e.get('subtema') or ''), 'tono': tono}
        if incluir_tema and e.get('tema'):
            temas[g['grupo']] = sq(e['tema'])
    res['modelo'] = motor_haiku.MODELO_HAIKU
    return etiquetas, temas, res


# Rótulos que escribió el modelo en esta corrida (el pase por noticia los prefiere).
_ROTULOS_LLM: set = set()

# ============================================================================
# Una noticia = un subtema, un tono y un tema (portado de API_2_Grill v4.72).
# Pase FINAL sobre las filas ya volcadas: las noticias iguales o realmente
# similares (mismo titular comparable, mismo CuerpoEs, pasaje literal compartido
# o texto muy parecido) llevan un solo subtema, elegido entre los de sus filas y
# cotejado contra la noticia completa. Nunca une dos notas del mismo molde que
# nombran un lugar o una persona distintos.
# ============================================================================

_TAM_CACHE_TEXTO = 50000

_ENTRADILLA = re.compile(
    r'^\s*(?:[A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ .]{2,40}(?:,\s*[^()\n]{0,30})?\s*\([^)]{2,40}\)\s*[.:\-–—]?'
    r'|(?i:redacci[oó]n|por)\s+[A-ZÁÉÍÓÚÑa-záéíóúñ ]{2,30}\s*[\-–—|:])\s*')

def quitar_entradilla(texto: str) -> str:
    return _ENTRADILLA.sub('', str(texto or ''), count=1)


def _primera_oracion(texto: str) -> str:
    t = quitar_entradilla(sq(str(texto or '')[:600]))
    return re.split(r'(?<=[.!?])\s+', t)[0] if t else ''


def _nombres_propios_titular(titulo: str) -> set:
    return set(_nombres_propios_titular_fs(str(titulo or '')))


@lru_cache(maxsize=_TAM_CACHE_TEXTO)
def _nombres_propios_titular_fs(titulo: str) -> frozenset:
    """Palabras con mayúscula inicial del titular, salvo la primera (v4.71).

    Normalizadas con nz(); sin conectores ni palabras de 1-2 letras. Sirven
    para detectar dos titulares del mismo molde con lugares o personas
    distintos («…en Cartagena» / «…en Medellín»). Si el titular viene todo
    en mayúsculas no hay señal y se devuelve vacío."""
    t = str(titulo or '')
    letras = [c for c in t if c.isalpha()]
    if letras and sum(c.isupper() for c in letras) > 0.6 * len(letras):
        return set()
    toks = re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]+", t)
    # Titular en «Title Case» (casi todas las palabras con mayúscula): la
    # mayúscula no distingue nombres propios; sin señal.
    largas = [w for w in toks if len(w) >= 4]
    if largas and sum(w[0].isupper() for w in largas) > 0.6 * len(largas):
        return set()
    out = set()
    for k, w in enumerate(toks):
        if k == 0 or not w[0].isupper():
            continue
        n = nz(w)
        if len(n) >= 3 and n not in CONECT:
            out.add(n)
    return frozenset(out)


@lru_cache(maxsize=_TAM_CACHE_TEXTO)
def _tokens_texto(t: str) -> frozenset:
    return frozenset(words(t))


def _conflicto_nombre_propio(tit_a: str, txt_a: str, tit_b: str, txt_b: str,
                             excluir=()) -> bool:
    """v4.71: dos notas con titulares del mismo molde que nombran, cada una,
    un lugar o una persona que NO aparece en ninguna parte de la otra nota
    («…becas en Cartagena» / «…becas en Medellín», «Entrega de colegio en
    Bosa» / «…en Usme») son el mismo TIPO de hecho, no la misma noticia:
    no comparten subtema ni tono por parecido del titular. La misma noticia
    reescrita por otro medio nombra los mismos lugares y personas, así que
    esta guarda no la separa. `excluir`: tokens de marca/alias/voceros."""
    ex = {nz(x) for x in (excluir or ())}
    pa = _nombres_propios_titular(tit_a) - ex
    pb = _nombres_propios_titular(tit_b) - ex
    if not pa or not pb:
        return False
    ta = _tokens_texto('%s %s' % (tit_a or '', txt_a or ''))
    tb = _tokens_texto('%s %s' % (tit_b or '', txt_b or ''))
    return bool(pa - tb) and bool(pb - ta)


def conflicto_entre_bloques(tits_a: Sequence[str], txt_a: str,
                            tits_b: Sequence[str], txt_b: str, excluir=()) -> bool:
    """v4.72: `_conflicto_nombre_propio` entre dos BLOQUES de notas (grupos
    o noticias). Hay conflicto si un titular de un bloque y uno del otro son
    del MISMO MOLDE (titulares parecidos sin contar sus nombres propios) y
    cada uno nombra un lugar o persona ausente en todo el otro bloque.

    Comparar solo el titular representante no bastaba: si el de un bloque
    no nombra el lugar («…sede de urgencias en el norte de Bogotá»), el
    molde «…en Chía» / «…en Usaquén» pasaba como la misma noticia. Dos
    titulares que no se parecen («Alertan por intimidaciones cerca de
    Unisimón» / «Policía y Gaula blindan universidades») no son un molde:
    su relación la deciden el cuerpo y el contexto, no esta guarda."""
    from rapidfuzz import fuzz
    ta = list(dict.fromkeys(str(t or '') for t in tits_a if str(t or '').strip()))[:15]
    tb = list(dict.fromkeys(str(t or '') for t in tits_b if str(t or '').strip()))[:15]
    if not ta or not tb:
        return False
    ex = {nz(x) for x in (excluir or ())}
    # Titular sin nombres propios útiles (en mayúsculas sostenidas, o solo
    # con la marca): los de la primera oración del cuerpo del bloque.
    lead_a = _nombres_propios_titular(_primera_oracion(txt_a)) - ex
    lead_b = _nombres_propios_titular(_primera_oracion(txt_b)) - ex
    props_a = {t: (_nombres_propios_titular(t) - ex) or lead_a for t in ta}
    props_b = {t: (_nombres_propios_titular(t) - ex) or lead_b for t in tb}
    if not any(props_a.values()) or not any(props_b.values()):
        return False
    toks_a = _tokens_texto(' '.join(ta) + ' ' + str(txt_a or ''))
    toks_b = _tokens_texto(' '.join(tb) + ' ' + str(txt_b or ''))

    def molde(t, props):
        return ' '.join(w for w in words(_titulo_sin_cola(t))
                        if w not in GENERIC_TITULO and w not in props and w not in ex)
    for a in ta:
        pa = props_a[a] - toks_b
        if not pa:
            continue
        ma = molde(a, props_a[a])
        for b in tb:
            pb = props_b[b] - toks_a
            if not pb:
                continue
            mb = molde(b, props_b[b])
            if ma and mb and max(fuzz.token_set_ratio(ma, mb), fuzz.ratio(ma, mb)) >= 60:
                return True
    return False


_COLA_LLAMADO = re.compile(
    r'^\s*(lo\s+que\s+(dijo|dice|respondi[oó]|cont[oó]|explic[oó]|se\s+sabe|debe\s+saber|hay\s+que\s+saber)'
    r'|esto\s+(se\s+sabe|dijo|es\s+lo\s+que)|detalles|todos\s+los\s+detalles'
    r'|as[ií]\s+lo\s+dijo|qu[eé]\s+se\s+sabe|las\s+claves'
    # v4.72: más colas de servicio que no son el hecho («…: requisitos»,
    # «…: así funciona la campaña», «…: fechas y horarios»).
    r'|requisitos|fechas|horarios|precios|cifras|claves|paso\s+a\s+paso'
    r'|as[ií]\s+funciona|c[oó]mo\s+(inscribirse|participar|acceder|funciona|aplicar)'
    r'|qu[eé]\s+pas[oó]|videos?|fotos|en\s+vivo|minuto\s+a\s+minuto)\b',
    re.I)

def _titulo_sin_cola(titulo: str) -> str:
    """Titular sin la cola de llamado tras «:» (v4.71). Si todo el titular
    es cola, se devuelve tal cual."""
    t = str(titulo or '')
    if ':' not in t:
        return t
    segs = t.split(':')
    while len(segs) > 1 and _COLA_LLAMADO.match(segs[-1].strip(' "\'«»“”')):
        segs = segs[:-1]
    out = ':'.join(segs).strip()
    return out or t


SIM_NOTICIA_FINAL = 0.50

SIM_NOTICIA_PROMEDIO = 0.35
SIM_PISO_PASAJE = 0.20      # parecido mínimo del texto para unir por pasaje literal

PASAJE_PALABRAS = 8

_PREFIJO_TITULAR = re.compile(
    r'^\s*(?:video|videos|fotos?|galer[ií]a|audio|podcast|en\s+vivo|[uú]ltima\s+hora|'
    r'urgente|atenci[oó]n|exclusiva?|opini[oó]n|entrevista|columna|editorial|'
    r'en\s+directo|minuto\s+a\s+minuto|live)\s*[|:–—-]+\s*', re.I)

_PROBLEMAS_FORMA_DUROS = {
    'vacio', 'caracter_marcador', 'corto', 'largo', 'termina_preposicion', 'verbo_inicial',
    'preposicion_inicial', 'rotulo_generico', 'subtema_sin_hecho', 'marco_vacio',
    'puntuacion', 'inicio_pronombre', 'clausula_verbal', 'tono_invalido',
}

def titulo_comparable(titulo: str, medios: Sequence[str] = ()) -> str:
    """Titular normalizado para reconocer la misma noticia entre medios:
    sin comillas envolventes, sin prefijo de formato («VIDEO |», «EN
    VIVO:»), sin sufijo del medio («… - El Tiempo»), sin cola de llamado
    («…: esto se sabe») y sin mayúsculas ni tildes."""
    t = sq(str(titulo or '')).strip().strip('"\'«»“”').strip()
    for _ in range(2):
        t2 = _PREFIJO_TITULAR.sub('', t).strip().strip('"\'«»“”').strip()
        if t2 == t:
            break
        t = t2
    t = _quitar_sufijo_medio(t, medios)
    t = _titulo_sin_cola(t)
    return nz(t)


def _forma_dura(c: str, titulo: str) -> set:
    return {p.split('(')[0] for p in validar(c, 'Neutro', [titulo])} & _PROBLEMAS_FORMA_DUROS


def _es_copia(c: str, titulo: str) -> bool:
    return 'copia_titular' in {p.split('(')[0] for p in validar(c, 'Neutro', [titulo])}


def _fiel_a_noticia(c: str, titulos: str, texto: str, brand: str,
                    aliases: Sequence[str], estricto: bool) -> bool:
    """Fidelidad contra la noticia completa. Estricto: nombres propios +
    asunto (2 stems distintivos). Laxo: nombres propios + 1 stem distintivo
    (paráfrasis del modelo: «Disminución de donantes de órganos» para «la
    donación de órganos cayó 15 %»)."""
    if not _etiqueta_fiel_a_texto(c, titulos, texto, brand, aliases):
        return False
    marca = _contenido_discriminante(' '.join([brand or ''] + list(aliases or [])))
    dist = (_contenido_discriminante(c) - GENERICO_NO_UNEN) - marca
    if not dist:
        return True
    hay = _contenido_discriminante(str(titulos or '') + ' ' + str(texto or ''))
    presentes = sum(1 for d in dist if any(_emparentado(d, t) for t in hay))
    if estricto:
        # Al menos 2 stems (o todos si son menos) y el 60 % de ellos: dos
        # palabras sueltas («aumento», «salud») no hacen que «Aumento de
        # consultas por ansiedad en jóvenes» describa una alerta de dengue.
        return presentes >= max(min(2, len(dist)), -(-3 * len(dist) // 5))
    return presentes >= 1


def noticias_por_evidencia(rows: List[dict], mapa: Dict[int, int],
                           etiquetas: Dict[int, dict], km: dict,
                           brand: str = '', aliases: Sequence[str] = (),
                           voceros: Sequence[str] = ()) -> List[List[int]]:
    """Paso 1 del pase v4.72: componentes de filas que son la misma noticia."""
    filas = [i for i, r in enumerate(rows)
             if not r.get('is_duplicate') and mapa.get(i) is not None]
    if not filas:
        return []
    medios = sorted({str(rows[i].get(km.get('medio', 'Medio')) or rows[i].get('Medio') or '').strip()
                     for i in filas} - {''}, key=len, reverse=True)
    excl = _tokens_marca(brand, aliases, voceros)
    par = {i: i for i in filas}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    def uni(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            par[max(ra, rb)] = min(ra, rb)

    tit = {i: _titulo_fila(rows[i], km) for i in filas}
    cuerpo = {i: _texto_fila(rows[i], km) for i in filas}
    ctx = {}
    for i in filas:
        c = str(rows[i].get('Contexto analizado') or '').strip()
        ctx[i] = '' if c in ('', '-') else c
    primero = {}
    for i in filas:
        gid = mapa[i]
        claves = [('g', gid)]
        hecho = str((etiquetas.get(gid) or {}).get('hecho') or '')
        # Hechos consolidados por evidencia o por el modelo validado (no la
        # clave por defecto 'g<id>' de cada grupo).
        if hecho and not re.fullmatch(r'g\d+', hecho):
            claves.append(('h', hecho))
        tc = titulo_comparable(tit[i], medios)
        if len([w for w in tc.split() if w not in GENERIC_TITULO and w not in excl]) >= 3:
            claves.append(('t', tc))
        nb = nz(cuerpo[i])
        if len(nb) >= 120:
            claves.append(('b', hashlib.md5(nb.encode('utf-8')).hexdigest()))
        for c in claves:
            if c in primero:
                uni(i, primero[c])
            else:
                primero[c] = i

    # Pasajes literales compartidos: dos medios que reescriben el mismo cable
    # conservan frases enteras (cifras, declaraciones) aunque el coseno del
    # texto completo sea bajo por resumir oraciones distintas. Un pasaje de
    # PASAJE_PALABRAS palabras (sin la marca) con 4+ palabras de contenido
    # une si trae una cifra o si son dos pasajes distintos. Mismo veto de
    # nombre propio entre bloques.
    # 2026-11-09 (caso «Jardín Olarte»): el pie fijo del medio («Pulzo.com se
    # escribe con Z», «El artículo fue curado por… Portal Bogotá») también es
    # un pasaje literal compartido y unía notas que no tienen nada que ver.
    # Dos guardas: los pasajes entre notas del MISMO medio no cuentan (la
    # misma nota republicada ya se une por titular o por cuerpo), y dos notas
    # solo se unen por pasaje si además sus textos se parecen
    # (coseno >= SIM_PISO_PASAJE). Nunca se agrupa porque sí.
    S_txt = None
    pos_txt = {i: k for k, i in enumerate(filas)}
    medio_de = {i: nz(str(rows[i].get(km.get('medio', 'Medio')) or rows[i].get('Medio') or ''))
                for i in filas}
    if len(filas) > 1:
        S_txt = matriz_similitud([texto_noticia(tit[i], cuerpo[i], ctx[i]) for i in filas],
                                 excluir=tokens_marca(brand, aliases, voceros))
        excl_n = {nz(x) for x in excl}
        idx_pasaje = defaultdict(set)
        for i in filas:
            ws = [w for w in words(nz(quitar_entradilla(cuerpo[i]))) if w not in excl_n]
            vistos = set()
            for k in range(0, max(0, len(ws) - PASAJE_PALABRAS + 1)):
                g = tuple(ws[k:k + PASAJE_PALABRAS])
                if g in vistos:
                    continue
                vistos.add(g)
                if sum(1 for w in g if w not in CONECT and w not in GENERIC_TITULO
                       and not w.isdigit()) >= 4:
                    idx_pasaje[g].add(i)
        comparten = defaultdict(lambda: [0, False])
        for g, ids in idx_pasaje.items():
            if len(ids) < 2:
                continue
            # Un representante por bloque ya unido (las réplicas no suman).
            por_raiz = {}
            for x in sorted(ids):
                por_raiz.setdefault(find(x), x)
            if len(por_raiz) < 2 or len(por_raiz) > 30:
                continue
            cifra = any(w.isdigit() for w in g)
            ids = sorted(por_raiz.values())
            for a in range(len(ids)):
                for b in range(a + 1, len(ids)):
                    if medio_de[ids[a]] and medio_de[ids[a]] == medio_de[ids[b]]:
                        continue        # pie o plantilla del mismo medio
                    c = comparten[(ids[a], ids[b])]
                    c[0] += 1
                    c[1] = c[1] or cifra
        miembros_p = defaultdict(list)
        for i in filas:
            miembros_p[find(i)].append(i)
        for (i, j), (n_g, cifra) in sorted(comparten.items(), key=lambda kv: -kv[1][0]):
            # Pasajes solapados de una misma frase cuentan como uno: se
            # piden 4 n-gramas más para que sean «dos pasajes».
            if not (cifra or n_g >= PASAJE_PALABRAS // 2 + 4):
                continue
            ri, rj = find(i), find(j)
            if ri == rj:
                continue
            if float(S_txt[pos_txt[i], pos_txt[j]]) < SIM_PISO_PASAJE:
                continue                # comparten una frase, no la noticia
            bi, bj = miembros_p[ri], miembros_p[rj]
            if conflicto_entre_bloques([tit[a] for a in bi[:12]], ' '.join(cuerpo[a][:3000] for a in bi[:6]),
                                       [tit[b] for b in bj[:12]], ' '.join(cuerpo[b][:3000] for b in bj[:6]),
                                       excl):
                continue
            uni(i, j)
            r = find(i)
            miembros_p[r] = bi + bj
            miembros_p.pop(rj if r == ri else ri, None)

    # Similitud textual entre bloques (enlace promedio, sin encadenar).
    if len(filas) > 1:
        import numpy as np
        S = S_txt
        pos = pos_txt
        ai, bi_ = np.where(np.triu(S, 1) >= SIM_NOTICIA_FINAL)
        pares = [(float(S[a, b]), filas[a], filas[b]) for a, b in zip(ai, bi_)]
        pares.sort(reverse=True)
        miembros_de = defaultdict(list)
        for i in filas:
            miembros_de[find(i)].append(i)
        # Representantes por titular distinto (las réplicas no cambian el
        # cotejo de nombres propios y lo harían cuadrático).
        def _reps(bloque):
            vistos, out = set(), []
            for a in bloque:
                k = nz(tit[a])
                if k not in vistos:
                    vistos.add(k)
                    out.append(a)
            return out[:12]
        for _s, i, j in pares:
            ri, rj = find(i), find(j)
            if ri == rj:
                continue
            bi, bj = miembros_de[ri], miembros_de[rj]
            ia = [pos[a] for a in bi]
            ja = [pos[b] for b in bj]
            prom = float(S[np.ix_(ia, ja)].mean())
            if prom < SIM_NOTICIA_PROMEDIO:
                continue
            conflicto = conflicto_entre_bloques(
                [tit[a] for a in _reps(bi)], ' '.join(cuerpo[a][:3000] for a in _reps(bi)[:6]),
                [tit[b] for b in _reps(bj)], ' '.join(cuerpo[b][:3000] for b in _reps(bj)[:6]),
                excl)
            if conflicto:
                continue
            uni(i, j)
            raiz_n = find(i)
            otra = rj if raiz_n == ri else ri
            miembros_de[raiz_n] = bi + bj if raiz_n == ri else bj + bi
            miembros_de.pop(otra, None)
    bloques = defaultdict(list)
    for i in filas:
        bloques[find(i)].append(i)
    return sorted(bloques.values(), key=lambda v: (-len(v), v[0]))


_LUGAR_TITULAR = re.compile(
    r'\ben\s+((?:el|la|los|las)\s+)?([A-ZÁÉÍÓÚÑ][\wáéíóúñü]+(?:\s+(?:de\s+|del\s+)?[A-ZÁÉÍÓÚÑ][\wáéíóúñü]+){0,2})')

def _especificar_con_lugar(rotulo: str, titulos: Sequence[str], otros_toks,
                           excluir=()) -> str:
    """«Apertura de sede de urgencias» + titular «…en Chía» -> «Apertura de
    sede de urgencias en Chía», si el lugar no aparece en la otra noticia.
    Devuelve '' si no hay un lugar distintivo en los titulares."""
    rot = str(rotulo or '').strip()
    if not rot:
        return ''
    ex = {nz(x) for x in (excluir or ())}
    for t in titulos or []:
        for m in _LUGAR_TITULAR.finditer(_titulo_sin_cola(str(t or ''))):
            lugar = m.group(2).strip()
            toks = [w for w in words(lugar) if w not in CONECT]
            if not toks or any(w in ex for w in toks) or any(w in otros_toks for w in toks):
                continue
            if nz(lugar) in nz(rot):
                return ''
            nuevo = '%s en %s' % (rot, lugar)
            if len(nuevo.split()) <= MAX_PAL:
                return nuevo
    return ''


def agrupar_noticias_filas(rows: List[dict], km: dict, brand: str = '',
                           aliases: Sequence[str] = (), voceros: Sequence[str] = ()
                           ) -> Dict[int, int]:
    """v4.72: {índice de fila: id de noticia} para las filas no duplicadas,
    con el mismo criterio del flujo con IA (grupos por evidencia +
    `noticias_por_evidencia`). Lo usa el modo solo PKL para que la misma
    noticia reciba un solo tono y un solo tema."""
    voceros = expandir_voceros(list(voceros or []))
    _grupos, mapa = construir_grupos(rows, km, estricta=True,
                                     excluir_similitud=tokens_marca(brand, aliases, voceros))
    noticias = noticias_por_evidencia(rows, mapa, {}, km, brand, aliases, voceros)
    return {i: ('noticia', n) for n, miembros in enumerate(noticias) for i in miembros}


def unificar_por_noticia(rows: List[dict], mapa: Dict[int, int],
                         etiquetas: Dict[int, dict], km: dict,
                         originales: Optional[Dict[int, str]] = None,
                         brand: str = '', aliases: Sequence[str] = (),
                         voceros: Sequence[str] = (),
                         incluir_tema: bool = True, preservar_tema: bool = False,
                         estricta: bool = True, rotulos_compartidos: Sequence[str] = (),
                         tono_por_nota: bool = False) -> Dict[str, int]:
    """Pase final v4.72 (ver bloque). Trabaja sobre Subtema_IA, Tono_IA,
    Tema_IA y TIPO de las filas ya volcadas. Devuelve estadísticas."""
    stats = {'noticias': 0, 'noticias_multifila': 0, 'subtema': 0, 'tono': 0, 'tema': 0,
             'separadas': 0}
    originales = originales or {}
    noticias = noticias_por_evidencia(rows, mapa, etiquetas, km, brand, aliases, voceros)
    stats['noticias'] = len(noticias)
    stats['noticias_multifila'] = sum(1 for n in noticias if len(n) > 1)
    if not noticias:
        return stats
    excl = _tokens_marca(brand, aliases, voceros)
    compartidos = {nz(x) for x in (rotulos_compartidos or ()) if nz(x)}
    marca_stems = _contenido_discriminante(' '.join([brand or ''] + list(aliases or [])))

    # Huella léxica de cada noticia (stems distintivos + prefijos de 6
    # letras, el mismo cotejo de `_emparentado` en O(1)) para detectar un
    # rótulo AJENO: el que describe mejor a otra noticia del dossier.
    huellas = []
    for miembros in noticias:
        txt_n = ' '.join(dict.fromkeys(
            '%s %s %s' % (_titulo_fila(rows[i], km),
                          str(rows[i].get('Contexto analizado') or '').strip(' -'),
                          _texto_fila(rows[i], km)[:4000]) for i in miembros[:20]))
        hay = _contenido_discriminante(txt_n)
        huellas.append((hay, {t[:6] for t in hay if len(t) >= 6}))

    def _presentes(dist, huella):
        hay, pref = huella
        return sum(1 for d in dist if d in hay or (len(d) >= 6 and d[:6] in pref))

    def _ajeno(c, n_propia):
        """True si el rótulo es fiel (estricto) a otra noticia y no a esta."""
        dist = (_contenido_discriminante(c) - GENERICO_NO_UNEN) - marca_stems
        if len(dist) < 2:
            return False
        minimo = max(2, -(-3 * len(dist) // 5))
        if _presentes(dist, huellas[n_propia]) >= minimo:
            return False
        return any(_presentes(dist, h) >= minimo
                   for m, h in enumerate(huellas) if m != n_propia)

    def _fuente(miembros):
        tits = list(dict.fromkeys(_titulo_fila(rows[i], km) for i in miembros))
        textos = list(dict.fromkeys(
            ' '.join([str(rows[i].get('Contexto analizado') or '').strip(' -'),
                      _texto_fila(rows[i], km)]) for i in miembros))
        return tits, ' '.join(tits), ' '.join(textos)[:30000]

    def _candidatos(miembros):
        peso, forma, propio = Counter(), {}, set()
        for i in miembros:
            s = str(rows[i].get('Subtema_IA') or '').strip()
            if s and s != '-':
                peso[nz(s)] += 1
                forma.setdefault(nz(s), s)
        for gid in dict.fromkeys(mapa[i] for i in miembros):
            n_g = sum(1 for i in miembros if mapa[i] == gid)
            for s in (originales.get(gid), (etiquetas.get(gid) or {}).get('sub_tema')):
                s = str(s or '').strip()
                if s and nz(s) in _ROTULOS_LLM:
                    # Lo que el modelo escribió para el grupo cuenta como
                    # media nota por fila (no puede ganarle a una mayoría
                    # clara, pero sí desempata y entra como candidato).
                    peso[nz(s)] += 0.5 * n_g
                    forma.setdefault(nz(s), s)
                    propio.add(nz(s))
        return peso, forma, propio

    def _elegir(miembros, excluir_rotulos=(), n_propia=None, _respaldo=False):
        peso, forma, propio = _candidatos(miembros)
        tits, tit_txt, texto = _fuente(miembros)
        if _respaldo:
            # Ningún candidato bien formado y fiel: rótulos de emergencia
            # desde los titulares y el cuerpo de la propia noticia.
            for t in tits[:4]:
                d = _subtema_especifico(t, [_texto_fila(rows[miembros[0]], km)])
                if d and nz(d) not in peso:
                    peso[nz(d)] = 0.1
                    forma[nz(d)] = d
        mejor, clave_mejor = '', None
        for k, w in peso.items():
            if k in excluir_rotulos:
                continue
            c = forma[k]
            # Solo la marca (o genéricos) no es un subtema: no dice qué pasó.
            sin_asunto = not ((_contenido_discriminante(c) - GENERICO_NO_UNEN) - marca_stems)
            mala_forma = sin_asunto or bool(_forma_dura(c, tits[0] if tits else ''))
            fiel_laxo = _fiel_a_noticia(c, tit_txt, texto, brand, aliases, estricto=False)
            fiel = fiel_laxo and _fiel_a_noticia(c, tit_txt, texto, brand, aliases, estricto=True)
            # La fidelidad laxa (paráfrasis) solo vale para lo que el modelo
            # escribió leyendo ESTA noticia; un rótulo que llegó de otra
            # noticia por una unificación debe ser fiel en sentido estricto.
            fiel_ok = fiel or (fiel_laxo and k in propio
                               and not (n_propia is not None and _ajeno(c, n_propia)))
            copias = sum(1 for t in tits if _es_copia(c, t))
            anclaje = sum(1 for t in tits if _anclaje_titulo(c, t, brand, aliases))
            n_pal = len(c.split())
            clave = (k in compartidos, not mala_forma, fiel_ok, copias == 0,
                     k in propio, fiel, -copias, w, anclaje, -abs(n_pal - 5), -len(c))
            if clave_mejor is None or clave > clave_mejor:
                mejor, clave_mejor = c, clave
        if not _respaldo and (clave_mejor is None or not (clave_mejor[1] and clave_mejor[2])):
            alt, clave_alt = _elegir(miembros, excluir_rotulos, n_propia, _respaldo=True)
            if clave_alt is not None and (clave_mejor is None or clave_alt > clave_mejor):
                return alt, clave_alt
        return mejor, clave_mejor

    # --- 2. un subtema por noticia ---
    elegido = {}
    for n, miembros in enumerate(noticias):
        actuales = {nz(str(rows[i].get('Subtema_IA') or '')) for i in miembros}
        canon, clave = _elegir(miembros, n_propia=n)
        if not canon:
            continue
        elegido[n] = canon
        if len(actuales) <= 1 and nz(canon) in actuales:
            continue
        for i in miembros:
            if nz(str(rows[i].get('Subtema_IA') or '')) != nz(canon):
                rows[i]['Subtema_IA'] = canon
                stats['subtema'] += 1

    # --- 3. noticias distintas no comparten rótulo si son del mismo molde
    # en otro lugar o con otra persona (solo agrupación estricta) ---
    if estricta and len(noticias) > 1:
        por_rot = defaultdict(list)
        for n, c in elegido.items():
            por_rot[nz(c)].append(n)
        for k, ns in por_rot.items():
            if len(ns) < 2 or k in compartidos:
                continue
            rep = {n: ([_titulo_fila(rows[i], km) for i in noticias[n]],
                       ' '.join(_texto_fila(rows[i], km) for i in noticias[n][:5]))
                   for n in ns}
            # Cada noticia que choca con otra del mismo rótulo busca su
            # rótulo propio (bien formado y fiel); la que no tiene uno
            # conserva el compartido.
            chocan = [n for n in ns if any(
                conflicto_entre_bloques(rep[n][0], rep[n][1], rep[m][0], rep[m][1], excl)
                for m in ns if m != n)]
            usados = set(por_rot)
            for n in sorted(chocan, key=lambda n: len(noticias[n])):
                alt, clave = _elegir(noticias[n], excluir_rotulos={k}, n_propia=n)
                if not (alt and clave and clave[1] and clave[2]) or nz(alt) in usados:
                    # Sin rótulo propio: el compartido se especifica con el
                    # lugar que distingue a esta noticia («Apertura de sede
                    # de urgencias» -> «… en Chía»).
                    otros_toks = _tokens_texto(' '.join(
                        ' '.join(rep[m][0]) + ' ' + rep[m][1] for m in ns if m != n))
                    alt = _especificar_con_lugar(elegido[n], rep[n][0], otros_toks, excl)
                if alt and nz(alt) != k and nz(alt) not in usados:
                    usados.add(nz(alt))
                    elegido[n] = alt
                    for i in noticias[n]:
                        rows[i]['Subtema_IA'] = alt
                        stats['separadas'] += 1

    # --- 4. un tono por noticia y por subtema compartido ---
    par = list(range(len(noticias)))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    primero = {}
    for n, miembros in enumerate(noticias):
        for i in miembros:
            k = nz(str(rows[i].get('Subtema_IA') or ''))
            if not k or tono_por_nota:
                continue        # v4.95: el subtema es el hecho; el tono va por noticia
            if k in primero:
                ra, rb = find(n), find(primero[k])
                if ra != rb:
                    par[max(ra, rb)] = min(ra, rb)
            else:
                primero[k] = n
    comp = defaultdict(list)
    for n in range(len(noticias)):
        comp[find(n)].extend(noticias[n])
    if tono_por_nota:
        # Solo votan juntas las notas que dicen lo mismo de la marca.
        partes = [p for ms in comp.values() for p in bloques_mismo_pasaje(rows, ms, mapa, km)]
        comp = dict(enumerate(partes))
    for miembros in comp.values():
        votos = Counter(rows[i].get('Tono_IA') for i in miembros if rows[i].get('Tono_IA') in TONOS)
        if len(votos) > 1:
            top = votos.most_common()
            empatados = [t for t, c in top if c == top[0][1]]
            if len(empatados) == 1:
                ganador = empatados[0]
            else:
                texto = ' . '.join(dict.fromkeys(
                    '%s. %s' % (_titulo_fila(rows[i], km),
                                str(rows[i].get('Contexto analizado') or '').strip(' -')
                                or _texto_fila(rows[i], km)[:1500])
                    for i in miembros))
                ganador = _desempate_tono(empatados, texto, brand, aliases, voceros)
            for i in miembros:
                if rows[i].get('Tono_IA') != ganador:
                    rows[i]['Tono_IA'] = ganador
                    stats['tono'] += 1
        tipos = Counter(rows[i].get('TIPO') for i in miembros if rows[i].get('TIPO') not in ('', '-', None))
        top_t = tipos.most_common(2)
        if len(top_t) == 2 and top_t[0][1] > top_t[1][1]:
            for i in miembros:
                if rows[i].get('TIPO') not in ('', '-', None):
                    rows[i]['TIPO'] = top_t[0][0]

    # --- 5. un tema por subtema (sin PKL de tema); con PKL de tema, un tema
    # por noticia (la clase del PKL más frecuente entre sus filas) ---
    if incluir_tema and preservar_tema:
        for miembros in noticias:
            c = Counter(str(rows[i].get('Tema_IA') or '') for i in miembros
                        if str(rows[i].get('Tema_IA') or '').strip(' -'))
            if len(c) > 1:
                ganador = c.most_common(1)[0][0]
                for i in miembros:
                    if str(rows[i].get('Tema_IA') or '') != ganador:
                        rows[i]['Tema_IA'] = ganador
                        stats['tema'] += 1
    if incluir_tema and not preservar_tema:
        por_sub = defaultdict(list)
        for miembros in noticias:
            for i in miembros:
                k = nz(str(rows[i].get('Subtema_IA') or ''))
                if k:
                    por_sub[k].append(i)
        for idxs in por_sub.values():
            c = Counter(str(rows[i].get('Tema_IA') or '') for i in idxs
                        if str(rows[i].get('Tema_IA') or '').strip(' -'))
            if len(c) > 1:
                ganador = c.most_common(1)[0][0]
                for i in idxs:
                    if str(rows[i].get('Tema_IA') or '') != ganador:
                        rows[i]['Tema_IA'] = ganador
                        stats['tema'] += 1
    return stats



def _para_revisar_y_memoria(rows, grupos, km, cfg, brand, aliases, info_haiku, incluir_tema,
                            theme_model, mem, mem_huella, extra) -> None:
    """Modo Haiku, al final de la corrida: arma la lista «para revisar» de la
    interfaz y guarda la memoria del cliente con las etiquetas FINALES."""
    import motor_haiku as _mh
    id_col = km.get('idnoticia', 'ID Noticia')
    primera: Dict[str, int] = {}
    for g in grupos:
        i = next((i for i in g.get('idxs', []) if not rows[i].get('is_duplicate')), None)
        if i is not None:
            primera[str(g['grupo'])] = i

    def item(gid, motivo, detalle=''):
        i = primera.get(str(gid))
        if i is None:
            return None
        r = rows[i]
        return {'motivo': motivo, 'id': str(r.get(id_col) or ''), 'titulo': _titulo_fila(r, km),
                'tono': r.get('Tono_IA') or '', 'subtema': r.get('Subtema_IA') or '',
                'detalle': detalle}

    revisar = []
    for c in ((info_haiku.get('auditor_tono') or {}).get('cambios') or []):
        revisar.append(item(c.get('id'), 'Tono corregido por el auditor',
                            '%s → %s (%s). %s' % (c.get('de'), c.get('a'), c.get('rol'),
                                                  c.get('razon') or '')))
    for gid, motivos in (info_haiku.get('marcados') or {}).items():
        revisar.append(item(gid, 'Clasificación aceptada con observaciones',
                            '; '.join(map(str, motivos))))
    clasificados = set((info_haiku.get('etiquetas') or {}))
    terminos = _mh.terminos_cliente(brand, aliases, cfg.get('voceros') or [])
    for g in grupos:
        gid = str(g['grupo'])
        if gid not in clasificados:
            revisar.append(item(gid, 'Sin clasificar por el agente',
                                'Quedó con el respaldo determinista.'))
        i = primera.get(gid)
        if i is not None and not _mh.menciona_cliente(
                '%s %s' % (_titulo_fila(rows[i], km), rows[i].get('Contexto analizado') or ''),
                terminos):
            revisar.append(item(gid, 'Sin mención literal de la marca',
                                'El texto no nombra la marca, sus alias ni sus voceros.'))
    for sv in ((_ULTIMO_RESUMEN.get('subtemas_forma_final') or {}).get('sobrevivientes') or []):
        r = rows[sv['fila']]
        revisar.append({'motivo': 'Subtema con forma por revisar', 'id': str(r.get(id_col) or ''),
                        'titulo': _titulo_fila(r, km), 'tono': r.get('Tono_IA') or '',
                        'subtema': r.get('Subtema_IA') or '',
                        'detalle': 'Empieza con verbo o copia el título.'})
    _ULTIMO_RESUMEN['para_revisar'] = [x for x in revisar if x][:500]

    info_mem = {'activa': bool(cfg.get('memoria')), 'reutilizadas': int(info_haiku.get('reutilizadas') or 0),
                'guardadas': 0}
    if cfg.get('memoria') and mem_huella:
        import memoria_cliente
        con_tema = incluir_tema and theme_model is None
        nuevas = {}
        for g in grupos:
            i = primera.get(str(g['grupo']))
            if i is None or not g.get('clave_memoria'):
                continue
            r = rows[i]
            sub, tono = str(r.get('Subtema_IA') or '').strip(), r.get('Tono_IA')
            if not sub or sub == '-' or tono not in TONOS:
                continue
            e = {'tono': tono, 'subtema': sub}
            if con_tema:
                tema = str(r.get('Tema_IA') or '').strip()
                if not tema or tema == '-':
                    continue
                e['tema'] = tema
            nuevas[g['clave_memoria']] = e
        info_mem['guardadas'] = memoria_cliente.guardar(brand, mem_huella, nuevas, extra)
    _ULTIMO_RESUMEN['memoria'] = info_mem


def _avisos_por_revisar(rows: List[dict], km: dict, avisos_tono: Sequence[dict], theme_model=None) -> List[dict]:
    """Lista «para revisar» de lo que decidió un PKL: tonos corregidos o en duda
    por evidencia del texto, y temas con poca confianza."""
    id_col = km.get('idnoticia', 'ID Noticia')

    def item(i, motivo, detalle):
        r = rows[i]
        return {'motivo': motivo, 'id': str(r.get(id_col) or ''), 'titulo': _titulo_fila(r, km),
                'tono': r.get('Tono_IA') or '', 'subtema': r.get('Subtema_IA') or '', 'detalle': detalle}
    out = []
    for a in avisos_tono:
        cambio = a['a'] != a['de']
        out.append(item(a['fila'], 'Tono del PKL corregido por el texto' if cambio else 'Tono del PKL en duda',
                        '%s%s: «%s»' % ('%s → %s, ' % (a['de'], a['a']) if cambio else '', a['motivo'], a['oracion'])))
    if theme_model is not None:
        try:
            from pkl_classifier import dudas_de_tema
            out += [item(i, 'Tema del PKL en duda', d) for i, d in dudas_de_tema(rows, theme_model)]
        except Exception:  # noqa: BLE001 - un aviso nunca tumba la corrida
            pass
    return out


def guarda_final_forma_subtema(rows: List[dict], km: dict,
                               originales: Optional[Dict[int, str]] = None,
                               protegidos: Sequence[str] = ()) -> dict:
    """Clausifier (modo Haiku): guarda FINAL sobre las filas volcadas. Ningún
    Subtema_IA empieza con verbo ni copia el título. Intenta la reparación
    determinista de forma de Grill (sin inventar palabras); lo que no se
    puede reparar se reporta como sobreviviente en el resumen."""
    import motor_haiku as _mh

    def _malo(s, tit):
        return _mh.empieza_con_verbo(s) or bool(
            tit and _mh.es_copia(s, tit) in ('copia del título', 'casi igual al título',
                                             'extracto literal del título'))

    reparados, sobrevivientes = 0, []
    protegidos = {nz(p) for p in protegidos}
    cache: Dict[Tuple[str, str], str] = {}
    # Títulos de las filas que comparten cada subtema: un rótulo tampoco
    # puede ser el recorte del titular de OTRA fila del mismo subtema.
    titulos_por_sub: Dict[str, List[str]] = defaultdict(list)
    for row in rows:
        if not row.get('is_duplicate'):
            titulos_por_sub[str(row.get('Subtema_IA') or '').strip()].append(_titulo_fila(row, km))
    for i, row in enumerate(rows):
        s = str(row.get('Subtema_IA') or '').strip()
        if row.get('is_duplicate') or not s or s == '-' or nz(s) in protegidos:
            continue
        tit = _titulo_fila(row, km)
        otros = [t for t in titulos_por_sub.get(s, []) if t != tit]
        if not _malo(s, tit) and not any(_malo(s, t) for t in otros):
            continue
        tit = next((t for t in [tit] + otros if _malo(s, t)), tit)
        clave = (s, tit)
        if clave not in cache:
            nuevo = _reparar_forma_subtema(s)
            w = nuevo.split()
            while w and _mh.empieza_con_verbo(' '.join(w)):
                w = w[1:]
                while w and (nz(w[0]) in _ART_INICIAL or nz(w[0]) in _PREP_INICIO_ETIQUETA):
                    w = w[1:]
            nuevo = ' '.join(w)
            if nuevo:
                nuevo = nuevo[0].upper() + nuevo[1:]
            if len(w) < 2 or _malo(nuevo, tit):
                # Respaldo: el rótulo que Haiku le dio al grupo, si es válido.
                orig = str((originales or {}).get(i) or '').strip()
                nuevo = orig if (orig and not _malo(orig, tit)) else ''
            cache[clave] = nuevo
        if cache[clave]:
            row['Subtema_IA'] = cache[clave]
            reparados += 1
        else:
            sobrevivientes.append({'fila': i, 'subtema': s})
    return {'reparados': reparados, 'sobrevivientes': sobrevivientes}


def enrich_rows_with_ai(
    rows: List[dict],
    km: dict,
    brand: str,
    aliases: List[str],
    api_key: str,
    model: str = MODELO_DEFECTO,
    progress_callback: Optional[Callable[[int, str], None]] = None,
    tone_model=None,
    theme_model=None,
    extra: Optional[dict] = None,
) -> List[dict]:
    """Llena 'Contexto analizado', 'Tono_IA', 'Tema_IA' y 'Subtema_IA' con el motor de tono/tema/subtema."""
    extra = dict(extra or {})
    # v4.89 (restaurado de v4.71): cachés de texto limpias por corrida.
    limpiar_caches_texto()
    cfg = {
        'brand': brand,
        'aliases': list(aliases or []),
        'voceros': list(extra.get('voceros') or []),
        'criterio': extra.get('criterio') or list(CRITERIOS_TONO)[0],
        'criterio_texto': (extra.get('criterio_texto') or '').strip(),
        'guia_subtema': (extra.get('guia_subtema') or '').strip(),
        'subtemas_fijos': extra.get('subtemas_fijos') or [],
        # v4.95 (precision_marca.py): precisión de tono y subtema.
        'relacionados': [str(x) for x in (extra.get('terminos_relacionados') or [])],
        'rotulos_fijos': extra.get('rotulos_fijos') or [],
        'tono_por_lectura': bool(extra.get('tono_por_lectura', True)),
        'evidencia_sobre_pkl': bool(extra.get('evidencia_sobre_pkl', True)),
        'consolidar_hechos': bool(extra.get('consolidar_hechos', True)),
        'reglas_menciones': extra.get('reglas_menciones') or [],
        'detectar_foto_relacionado': bool(extra.get('detectar_foto_relacionado', False)),
        'clasificar_tipo_genero': bool(extra.get('clasificar_tipo_genero')),
        'tono_distrito_positivo': bool(extra.get('tono_distrito_positivo')),
        'agrupacion_estricta': bool(extra.get('agrupacion_estricta')),
        # Modo Haiku: auditor de tono (se puede apagar desde ai_config).
        # v4.74: con «solo subtema» no se analiza el tono (ni se audita).
        'columnas_ia': str(extra.get('columnas_ia') or 'ambas').strip().lower(),
        'auditor_tono': bool(extra.get('auditor_tono', True))
        and str(extra.get('columnas_ia') or 'ambas').strip().lower() != 'subtema',
        # Agilidad: agentes clasificadores en paralelo (0/1 = uno solo) y
        # memoria de clasificaciones previas del cliente.
        'paralelo': int(extra.get('paralelo', 4) or 0),
        'memoria': bool(extra.get('memoria', True)),
        'tono_alertas_tempranas': bool(extra.get('tono_alertas_tempranas')),
        'tono_labor_positiva': bool(extra.get('tono_labor_positiva')),
        'api_key': api_key,
        'typesafe_api_key': extra.get('typesafe_api_key') or '',
        'typesafe_model': extra.get('typesafe_model') or 'jev-latest',
        'typesafe_url': extra.get('typesafe_url') or JEV_URL_DEFECTO,
        'typesafe_timeout': int(extra.get('typesafe_timeout', 60)),
        'model': model or MODELO_DEFECTO,
        'base_url': extra.get('base_url') or BASE_URL_DEFECTO,
        'timeout': int(extra.get('timeout', 120)),
    }
    if extra.get('ejemplos'):
        # Casos ya revisados del cliente: llegan al clasificador, al auditor
        # y al evaluador con el criterio de tono.
        cfg['criterio_texto'] = '\n'.join(
            [cfg['criterio_texto'] or str(CRITERIOS_TONO.get(cfg['criterio'], '') or ''),
             'EJEMPLOS YA REVISADOS DE ESTE CLIENTE (fragmento -> tono / subtema: motivo). Compara cada '
             'nota con el más parecido:'] + ['- %s' % x for x in extra['ejemplos']])
    # v4.102: el modelo también sabe qué palabras son el cliente en esas notas.
    _alias_emp = ['En las notas de %s, «%s» es el CLIENTE.' % (r['empresa'], '» y «'.join(r['alias']))
                  for r in cfg['reglas_menciones'] if isinstance(r, dict) and r.get('empresa') and r.get('alias')]
    if _alias_emp:
        cfg['criterio_texto'] = '\n'.join(
            [cfg['criterio_texto'] or str(CRITERIOS_TONO.get(cfg['criterio'], '') or '')] + _alias_emp)
    cfg['guia_subtema'] = '\n'.join(
        x for x in (cfg['guia_subtema'], cfg['guia_subtema'] and REGLA_HECHOS,
                    guia_rotulos(cfg['rotulos_fijos'])) if x)
    # Marca + alias + entidades que cuentan como la marca (adscritas).
    alias_ctx = list(aliases or []) + cfg['relacionados']
    terminos_marca = [brand] + alias_ctx + cfg['voceros']
    modo_tax = extra.get('taxonomia')
    candidatos_tax: List[str] = []
    if isinstance(modo_tax, dict):
        candidatos_tax = list(modo_tax.get('temas') or [])
    elif modo_tax and not str(modo_tax).lower().startswith('autom'):
        candidatos_tax = list(taxonomia_por_nombre(modo_tax).get('temas') or [])
    candidatos_tax = [c for c in candidatos_tax if nz(c) not in CUBO_PROHIBIDO]
    tam_lote = int(extra.get('tam_lote') or TAM_LOTE_DEFECTO)
    workers = int(extra.get('workers') or WORKERS_DEFECTO)
    votos = int(extra.get('votos') or 2)
    umbral_titulo = int(extra.get('umbral_titulo') or UMBRAL_TITULO_DEFECTO)
    umbral_cuerpo = int(extra.get('umbral_cuerpo') or UMBRAL_CUERPO_DEFECTO)
    # v4.8: el cliente puede pedir solo tono + subtema. Con incluir_tema=False se
    # omite por completo la etapa de asignación de temas (asignar_temas,
    # corrección con Jev y PKL de tema) y el Excel sale sin la columna Tema_IA.
    incluir_tema = bool(extra.get('incluir_tema', True))
    # v4.13: el PKL de tema del cliente manda. La clasificación es local (sin
    # llamadas LLM ni demora), así que siempre se aplica aunque el checkbox
    # "Generar columna Tema_IA" venga desmarcado.
    if theme_model is not None:
        incluir_tema = True
    progreso = progress_callback or (lambda pct, msg: None)
    # Motor de clasificación: "openai" (por defecto, sin cambios) o "haiku"
    # (agente Claude Haiku, ver motor_haiku.py). En modo haiku no se usan
    # OpenAI, Jev ni PKL: sin api_key los pases que llamarían al LLM caen a
    # su camino determinista.
    motor = str(extra.get('motor') or 'openai').strip().lower()
    haiku = motor == 'haiku'
    info_haiku: dict = {}
    if haiku:
        cfg['api_key'] = ''
        cfg['typesafe_api_key'] = ''
        # v4.77: los PKL del cliente SÍ se aplican con Haiku: el PKL de tono
        # pone el Tono (Haiku no lo analiza), el de tema pone el Tema y Haiku
        # hace el Subtema (que nunca lo pone un PKL).
        incluir_tema = bool(extra.get('incluir_tema', True)) or theme_model is not None
    # v4.85: con PKL de tono el tono no lo pone el modelo (ni Haiku ni Luna).
    cfg['_tono_pkl'] = tone_model is not None

    # --- contexto de marca (funcion existente, se conserva para la columna de auditoria) ---
    cfg['motor'] = 'haiku' if haiku else 'openai'
    _ULTIMO_RESUMEN.pop('haiku_reformulacion', None)
    _ULTIMO_RESUMEN.pop('subtemas_forma_final', None)
    # Medición por etapa: `_etapa(nombre)` cierra el tramo que acaba de correr.
    _tiempos: Dict[str, float] = {}
    _reloj = [time.time()]

    def _etapa(nombre: str) -> None:
        ahora = time.time()
        _tiempos[nombre] = round(_tiempos.get(nombre, 0.0) + ahora - _reloj[0], 2)
        _reloj[0] = ahora

    _n_vivas = sum(1 for r in rows if not r.get('is_duplicate'))
    _n_dup = len(rows) - _n_vivas
    progreso(71, 'Paso 1 de 5 · Contexto de la marca: buscando en %d notas los pasajes donde '
                 'aparecen «%s», sus alias y voceros (sobre ese pasaje se mide el tono)…'
             % (_n_vivas, brand))
    CONTEXTO_CUERPO_CORTO['filas'] = 0
    for row in rows:
        if row.get('is_duplicate'):
            row['Contexto analizado'] = '-'
        else:
            ctx = _contexto_exacto_marca(
                _texto_fila(row, km), _titulo_fila(row, km), brand, alias_ctx,
                voceros=cfg.get('voceros') or [],
                tipo_medio=str(row.get(km.get('tipodemedio', 'Tipo de Medio'), '')
                               or ''))
            # v4.66: Contexto = título (si menciona marca/alias/vocero)
            # + extracto recortado a 3 oraciones, extendido a 4 cuando el
            # texto derivado es corto (<=60 palabras o <=370 caracteres).
            row['Contexto analizado'] = _contexto_con_titulo_y_extension(
                ctx, _titulo_fila(row, km), _texto_fila(row, km),
                brand, alias_ctx, cfg.get('voceros') or [])
            # v4.102: «centro hospitalario» cuenta solo en las filas de su empresa.
            row['Contexto analizado'] = contexto_con_alias_de_empresa(
                row['Contexto analizado'], row, km, cfg['reglas_menciones'])
    _ULTIMO_RESUMEN['contexto_cuerpo_menor_403'] = CONTEXTO_CUERPO_CORTO['filas']

    _etapa('Contexto de la marca')
    # --- agrupacion ---
    progreso(73, 'Paso 2 de 5 · Agrupando notas equivalentes: se comparan titulares, textos y '
                 'pasajes de las %d notas para unir solo las que son la MISMA noticia '
                 '(republicaciones, impreso y web, la misma nota en otro medio)%s…'
             % (_n_vivas, ('; %d duplicadas exactas ya heredan de su original' % _n_dup)
                if _n_dup else ''))
    grupos, mapa = construir_grupos(rows, km, umbral_titulo, umbral_cuerpo,
                                    estricta=bool(cfg.get('agrupacion_estricta')),
                                    excluir_similitud=tokens_marca(brand, aliases,
                                                                   cfg.get('voceros') or []))
    # v4.89 (restaurado de v4.73, Secretaría v1.47): la misma noticia
    # (CuerpoEs igual o muy parecido, con el veto de lugar/persona) en un solo
    # grupo ANTES de clasificar, también con agrupación estricta: el modelo la
    # ve completa una vez y le da un solo subtema. Se apaga con
    # agrupar_por_cuerpo: false en el perfil.
    _ULTIMO_RESUMEN.pop('grupos_fusionados_por_cuerpo', None)
    if cfg.get('agrupar_por_cuerpo', True):
        grupos, mapa, _fus = fusionar_grupos_por_noticia(
            rows, grupos, mapa, km, brand, aliases, cfg.get('voceros') or [])
        _ULTIMO_RESUMEN['grupos_fusionados_por_cuerpo'] = _fus
    for g in grupos:
        contexto = [str(rows[i].get('Contexto analizado') or '') for i in g.get('idxs', [])]
        g['contexto_marca'] = '\n\n'.join(dict.fromkeys(x for x in contexto if x and x != '-'))[:12000]
        # v4.95: el modelo ve todas las menciones de la marca, no solo las
        # pocas oraciones de la columna Contexto analizado.
        g['contexto_modelo'] = contexto_para_modelo(
            g['contexto_marca'], g.get('texto') or '', terminos_marca,
            primero=[x for r in cfg['reglas_menciones'] for x in (r.get('exige') or [])])
    _multi = [g for g in grupos if len(g.get('idxs') or []) > 1]
    _en_multi = sum(len(g['idxs']) for g in _multi)
    progreso(75, 'Agrupación lista: %d notas → %d noticias distintas (%d grupos reúnen %d notas '
                 'iguales o muy parecidas; %d notas van solas). Cada noticia se clasifica una vez.'
             % (_n_vivas, len(grupos), len(_multi), _en_multi, len(grupos) - len(_multi)))
    _etapa('Agrupación de notas equivalentes')

    # --- memoria del cliente (modo Haiku) ---
    _mem: Dict[str, dict] = {}
    _mem_huella = ''
    _ULTIMO_RESUMEN.pop('memoria', None)
    _ULTIMO_RESUMEN.pop('subtemas_de_la_hoja', None)
    _ULTIMO_RESUMEN.pop('subtemas_variantes_unidas_final', None)
    _ULTIMO_RESUMEN.pop('subtemas_misma_nota_unidos', None)
    _ULTIMO_RESUMEN.pop('subtemas_fijos_garantia_final', None)
    _ULTIMO_RESUMEN.pop('referencias_sheets_leidas', None)
    _ULTIMO_RESUMEN.pop('para_revisar', None)
    if haiku and cfg.get('memoria'):
        import memoria_cliente
        import motor_haiku as _mhm
        _mem_huella = memoria_cliente.huella({
            'brand': brand, 'aliases': sorted(aliases or []), 'voceros': cfg.get('voceros'),
            'criterio': (cfg.get('criterio_texto') or cfg.get('criterio')),
            'relacionados': cfg['relacionados'],
            'guia': cfg.get('guia_subtema'), 'fijos': cfg.get('subtemas_fijos'),
            'tema': bool(incluir_tema and theme_model is None), 'temas': candidatos_tax,
            'tono_pkl': tone_model is not None, 'tema_pkl': theme_model is not None,
            'flags': [cfg.get(k) for k in ('tono_distrito_positivo', 'tono_alertas_tempranas',
                                           'tono_labor_positiva', 'tono_solo_gestion',
                                           'agrupacion_estricta')],
            'instrucciones': hashlib.sha1(_mhm.SYSTEM_PROMPT.encode()).hexdigest(),
            'analizador': ANALYZER_BUILD})
        _mem = memoria_cliente.cargar(brand, _mem_huella, extra)
        for g in grupos:
            _ctx0 = next((str(rows[i].get('Contexto analizado') or '') for i in g.get('idxs', [])
                          if not rows[i].get('is_duplicate')), '')
            g['clave_memoria'] = memoria_cliente.clave(g.get('titulo') or '', _ctx0)

    # --- etiquetado ---
    # `uso` acumula tokens de TODAS las llamadas OpenAI de la corrida
    # (etiquetado + reparaciones + temas) para la tarjeta de costo aprox.
    uso = {'input': 0, 'output': 0, 'llamadas': 0}
    temas_haiku: Dict[int, str] = {}
    if haiku:
        etiquetas, temas_haiku, info_haiku = _etiquetar_con_haiku(
            cfg, grupos, candidatos_tax, incluir_tema and theme_model is None, progreso,
            memoria=_mem)
    else:
        etiquetas = etiquetar_grupos(cfg, grupos, progreso, tam_lote=tam_lote, workers=workers,
                                     votos=votos, uso=uso)
    _etapa('Clasificación (agente Haiku)' if haiku else 'Clasificación (Luna)')
    # Auditor de tono en un hilo aparte, a la vez que el evaluador de
    # agrupación: los dos esperan respuestas del modelo y no dependen entre sí.
    _aud_futuro = _aud_pool = None
    _rotulo_fijo = grupos_con_rotulo_fijo(etiquetas, cfg['rotulos_fijos'])
    # v4.95: donde las reglas por palabras clave darían otro tono, la nota va
    # al auditor; las reglas ya no pisan la lectura del modelo.
    _alarmas: Dict[int, str] = {}
    if cfg['tono_por_lectura'] and cfg['auditor_tono'] and tone_model is None:
        _alarmas = {g: t for g, t in sugerencias_tono(grupos, etiquetas, cfg).items()
                    if g not in _rotulo_fijo}
        # v4.99: «el sector frente a la marca» no es una gestión de la marca.
        for g in grupos:
            if (etiquetas.get(g['grupo']) or {}).get('tono') == 'Positivo' and g['grupo'] not in _rotulo_fijo \
                    and mencion_de_lugar(g.get('titulo') or '', [g.get('texto') or ''], terminos_marca):
                _alarmas[g['grupo']] = 'Neutro'
        # Una regla no puede pedir bajar a Neutro un reconocimiento a la marca.
        _alarmas = {g['grupo']: _alarmas[g['grupo']] for g in grupos if g['grupo'] in _alarmas and not (
            _alarmas[g['grupo']] == 'Neutro' and any(f([g.get('titulo') or '', g.get('texto') or ''], terminos_marca)
                                                    for f in (reconocimiento_explicito, accion_explicita)))}
    cfg['_alarmas_tono'] = _alarmas
    # v4.96: señales junto a la marca (reconocimiento, atención, resultado
    # propio, acusación sin respuesta). Solo piden la relectura: si el auditor
    # no responde, el tono queda como estaba.
    _senales: Dict[int, str] = {}
    if cfg['tono_por_lectura'] and cfg['auditor_tono'] and tone_model is None:
        for g in grupos:
            _t = (etiquetas.get(g['grupo']) or {}).get('tono')
            if _t in TONOS and g['grupo'] not in _rotulo_fijo:
                _m = senales_tono(
                    [g.get('titulo') or '', g.get('contexto_modelo') or '', g.get('texto') or ''],
                    terminos_marca, _t)
                if _m:
                    _senales[g['grupo']] = _m
    cfg['_senales_tono'] = _senales
    _ULTIMO_RESUMEN['senales_tono'] = len(_senales)
    if haiku and cfg.get('auditor_tono', True) and tone_model is None \
            and info_haiku.get('corrida') is not None:
        import motor_haiku as _mha
        _crit_aud = ((cfg.get('criterio_texto') or '').strip()
                     or str(CRITERIOS_TONO.get(cfg.get('criterio') or '', '') or ''))
        _aud_pool = ThreadPoolExecutor(max_workers=1)
        _aud_futuro = _aud_pool.submit(
            _mha.auditar_tono, brand, list(alias_ctx), cfg.get('voceros') or [], _crit_aud,
            corrida=info_haiku['corrida'], silencioso=True,
            alarmas={str(g): '; '.join(x for x in (
                _alarmas.get(g) and motivo_alarma(_alarmas[g]), _senales.get(g)) if x)
                for g in {**_alarmas, **_senales}})
    # v4.86: con OpenAI Luna, el mismo auditor de tono (prompt de Haiku),
    # también a la vez que el evaluador; los cambios se aplican después.
    _aud_luna = None
    _luna_aud = (not haiku) and tone_model is None and auditor_luna_activo(cfg)
    if _luna_aud:
        _aud_pool = ThreadPoolExecutor(max_workers=1)
        _aud_luna = _aud_pool.submit(auditar_tono_luna, cfg, grupos,
                                     {k: dict(v) for k, v in etiquetas.items()}, uso, workers)
    _lectura = cfg['tono_por_lectura'] and tone_model is None \
        and (_aud_futuro is not None or _aud_luna is not None)
    # Clausifier 2026-11-08: agente evaluador de agrupación (modo Haiku).
    # Grupos candidatos por Título / Resumen / texto / Contexto analizado
    # parecidos (rapidfuzz); el agente decide agrupar o separar ANTES de las
    # unificaciones deterministas, y `hacer_cumplir` lo garantiza al final.
    _eval_dec: List[dict] = []
    _eval_estado: dict = {}
    _ULTIMO_RESUMEN.pop('evaluador_agrupacion', None)
    _ULTIMO_RESUMEN.pop('auditor_tono_luna', None)
    # v4.86: el evaluador de agrupación también corre con OpenAI Luna.
    _luna_eval = (not haiku) and bool((cfg.get('api_key') or '').strip())
    if (haiku or _luna_eval) and cfg.get('evaluador_agrupacion', True):
        import evaluador_agrupacion as _ev
        progreso(76, 'Paso 4 de 5 · Evaluador de agrupación: revisando si las noticias parecidas '
                     'son de verdad la misma (si no, se separan) y auditando el tono…')
        _cands = _ev.construir_candidatos(rows, mapa, km, umbral_titulo, umbral_cuerpo)
        _eval_dec = _ev.evaluar(
            _cands, rows, mapa, etiquetas, km,
            cliente={'brand': brand, 'aliases': list(alias_ctx),
                     'voceros': cfg.get('voceros') or [],
                     'criterio_texto': ((cfg.get('criterio_texto') or '').strip()
                                        or str(CRITERIOS_TONO.get(cfg.get('criterio') or '', '') or ''))},
            llm_fn=None if haiku else (
                lambda _sys, _usr: llamar_llm(cfg, [{'role': 'system', 'content': _sys},
                                                    {'role': 'user', 'content': _usr}], uso=uso)),
            workers=workers)
        _ULTIMO_RESUMEN['evaluador_agrupacion'] = dict(_ev.ULTIMO, motor='haiku' if haiku else 'luna')
    if _aud_futuro is not None:
        # El tono auditado entra antes de aplicar las decisiones del evaluador.
        try:
            _aud = _aud_futuro.result()
        except Exception as _e:  # noqa: BLE001 - el auditor nunca tumba la corrida
            _aud = {'candidatos': 0, 'cambios': [], 'costo_usd': 0.0, 'aplicados': {},
                    'error': '%s: %s' % (type(_e).__name__, _e)}
        finally:
            _aud_pool.shutdown(wait=False)
        _por_id = {str(g['grupo']): g['grupo'] for g in grupos}
        for _fid, _tono in (_aud.get('aplicados') or {}).items():
            if _fid in _por_id and _tono in TONOS:
                etiquetas.setdefault(_por_id[_fid], {})['tono'] = _tono
        info_haiku['auditor_tono'] = _aud
        info_haiku['costo_usd'] = round(float(info_haiku.get('costo_usd') or 0.0)
                                        + float(_aud.get('costo_usd') or 0.0), 6)
    if _aud_luna is not None:
        try:
            _aud = _aud_luna.result()
        except Exception as _e:  # noqa: BLE001 - el auditor nunca tumba la corrida
            _aud = {'candidatos': 0, 'cambios': [], 'confirmados': 0,
                    'error': '%s: %s' % (type(_e).__name__, _e)}
        finally:
            _aud_pool.shutdown(wait=False)
        for _c in _aud.get('cambios') or []:
            _e_aud = etiquetas.setdefault(_c['grupo'], {})
            _e_aud['tono'] = _c['a']
            _e_aud['rol'] = _c['rol']
        _ULTIMO_RESUMEN['auditor_tono_luna'] = _aud
    if _lectura:
        # Las notas señaladas que el auditor no alcanzó a leer quedan con lo
        # que dice la regla, como antes.
        _leidas = {str(x) for x in (_aud.get('auditados') or [])}
        _por_regla = [g for g, t in _alarmas.items() if str(g) not in _leidas]
        for _g in _por_regla:
            etiquetas[_g]['tono'] = _alarmas[_g]
        _ULTIMO_RESUMEN['tono_por_lectura'] = {
            'alarmas': len(_alarmas), 'releidas': len(_alarmas) - len(_por_regla),
            'por_regla': len(_por_regla)}
    else:
        _ULTIMO_RESUMEN.pop('tono_por_lectura', None)
    if _eval_dec:
        _eval_estado = _ev.aplicar_inicial(_eval_dec, _cands, mapa, etiquetas, con_tono=not _lectura)
    # v4.95: un hecho = un subtema, aunque cambien el titular, el texto o el
    # agente que lo leyó. También con Haiku y con agrupación estricta.
    _hechos: Dict[int, str] = {}
    # La memoria guarda el subtema final: si no hay notas nuevas, ya están unidas.
    _todo_en_memoria = haiku and int(info_haiku.get('reutilizadas') or 0) >= len(grupos)
    _ULTIMO_RESUMEN.pop('hechos_consolidados', None)
    if cfg['consolidar_hechos'] and cfg['columnas_ia'] != 'tono' \
            and not _todo_en_memoria \
            and (info_haiku.get('etiquetas') if haiku else (cfg.get('api_key') or '').strip()):
        progreso(77, 'Paso 4 de 5 · Un subtema por hecho: buscando notas del mismo hecho contadas '
                     'con otras palabras…')
        if haiku:
            import motor_haiku as _mhc
            _mhc.CONSULTAS.clear()
            _consulta = _mhc.consulta_simple
        else:
            def _consulta(_s, _u):
                return llamar_llm(cfg, [{'role': 'system', 'content': _s},
                                        {'role': 'user', 'content': _u}], max_tokens=6000, uso=uso)
        _sep = separados_por_mayoria(_ev.pares_de_filas(_eval_estado), {
            i: g for i, g in mapa.items() if g and not rows[i].get('is_duplicate')}) if _eval_dec else []
        _hechos = consolidar_hechos(cfg, grupos, etiquetas, _consulta, separados=_sep,
                                    omitir=_rotulo_fijo, workers=workers)
        for _d in _eval_dec:
            _canon = {_hechos.get(mapa.get(u)) for u in _d['agrupar']}
            if _d['agrupar'] and len(_canon) == 1 and None not in _canon:
                _d['subtema_final'] = _canon.pop()
        for _u in list(_eval_estado.get('propios') or {}):
            if mapa.get(_u) in _hechos:
                _eval_estado['propios'][_u] = _hechos[mapa[_u]]
        _ULTIMO_RESUMEN['hechos_consolidados'] = {'hechos': len(set(_hechos.values())),
                                                  'grupos': len(_hechos)}
        if haiku:
            info_haiku['costo_usd'] = round(float(info_haiku.get('costo_usd') or 0.0)
                                            + sum(_mhc.CONSULTAS), 6)
    # Rótulos escritos por el modelo: los pases deterministas que siguen
    # pueden unir noticias, pero no cambiarlos por un recorte del texto.
    _del_modelo = {gid: (e or {}).get('sub_tema') or '' for gid, e in etiquetas.items()}
    _etapa('Evaluador de agrupación y auditor de tono'
           if (haiku or _luna_eval or _luna_aud) else 'Preparación')
    # Subtema que el etiquetador le dio a cada grupo, antes de las
    # unificaciones (lo usa el pase final por noticia).
    subtemas_originales = {gid: (e or {}).get('sub_tema') or ''
                           for gid, e in etiquetas.items()}
    _ROTULOS_LLM.clear()
    _ROTULOS_LLM.update(nz(sq(x)) for x in subtemas_originales.values() if x)
    estricta = bool(cfg.get('agrupacion_estricta'))
    if estricta:
        # v1.31: agrupación estricta. Sin unificaciones por parecido del
        # rótulo ni por ancla temática: solo comparten subtema los grupos
        # con título, Contexto analizado o cuerpo iguales o muy parecidos.
        cambios = extra_uni = extra_ancla = 0
        ajenos = reparar_subtemas_ajenos(grupos, etiquetas)
        if ajenos:
            _ULTIMO_RESUMEN['subtemas_ajenos_reparados'] = ajenos
        extra_llm = 0 if haiku else consolidar_por_evidencia(cfg, grupos, etiquetas, uso=uso, workers=workers)
    else:
        cambios = canonizar_subtemas(etiquetas)
        extra_uni = unificar_subtemas_noticias_similares(grupos, etiquetas,
                                                        brand=brand,
                                                        aliases=aliases)
        # v4.14: pase final entre lotes (1 llamada LLM): caza paráfrasis que la
        # canonización determinista no ve («Apertura…» vs «Inauguración…»).
        # Corre antes de las guardas de tono para que el voto por subtema use
        # los subtemas ya unificados.
        # v1.29: consolidación por hecho con la noticia a la vista (titular +
        # entrada), validada en código por fidelidad. Si el modelo no responde,
        # cae a la unificación anterior por lista de subtemas.
        extra_llm = 0 if haiku else consolidar_hechos_llm(cfg, grupos, etiquetas, uso=uso, workers=workers)
        if extra_llm is None:
            extra_llm = unificar_subtemas_llm(cfg, grupos, etiquetas, uso=uso)
        # v4.18: repara etiquetas cruzadas del modelo (el subtema de un grupo
        # describe la noticia de otro). Corre antes del voto de tono por subtema.
        ajenos = reparar_subtemas_ajenos(grupos, etiquetas)
        if ajenos:
            _ULTIMO_RESUMEN['subtemas_ajenos_reparados'] = ajenos
        # v4.20: mismo hecho por ancla de persona + evento compatible («Estado de
        # salud de Yamid Amat» = «Hospitalización de Yamid Amat» = «Yamid Amat en
        # UCI»; el nacimiento de Gael = el ingreso de Lina Tejeiro). Corre tras
        # las reparaciones y antes del voto de tono.
        extra_ancla = unificar_hecho_por_ancla(
            grupos, etiquetas, brand, aliases, voceros=cfg.get('voceros') or [])
        if extra_ancla:
            _ULTIMO_RESUMEN['subtemas_unificados_por_ancla'] = extra_ancla
    # v1.5: subtemas fijos del perfil (ver aplicar_subtemas_fijos). Antes de
    # tono y tema para que el voto por subtema y forzar_un_tema_por_subtema
    # trabajen ya con el subtema unificado.
    _etapa('Unificación de subtemas')
    fijos = aplicar_subtemas_fijos(grupos, etiquetas, cfg.get('subtemas_fijos'),
                                   estricta=bool(cfg.get('agrupacion_estricta')))
    if fijos and progress_callback:
        progreso(93, 'Sub-temas fijos del perfil: %d' % fijos)
    if (cambios or extra_uni or extra_llm or ajenos or extra_ancla) and progress_callback:
        progreso(93, 'Sub-temas unificados: %d' % (cambios + extra_uni + extra_llm + ajenos + extra_ancla))

    # Con PKL de tono el modelo del cliente es la autoridad: no se aplica la
    # guarda LLM (degradar Negativo / subir a Positivo) porque pisaría el PKL.
    # v4.95: con lectura + auditor tampoco: esas reglas ya entraron como
    # alarmas del auditor, y el tono es de cada nota, no del subtema.
    if tone_model is None and not _lectura:
        # El voto por hecho corre ANTES que las guardas deterministas: las
        # reglas de criterio del cliente (guarda positiva, tragedia, crítica
        # con respuesta...) tienen la última palabra y el voto no puede
        # deshacerlas. Caso real Unisimón: la guarda detectaba Positivo en
        # «La Universidad de Atalaya» y el voto posterior lo revertía a
        # Neutro por mayoría del subtema ajeno.
        unificados = unificar_tono_mismo_hecho(grupos, etiquetas, brand=brand,
                                               aliases=aliases,
                                               voceros=cfg.get('voceros') or [])
        if unificados:
            _ULTIMO_RESUMEN['tono_unificado_mismo_hecho'] = unificados
        corregidos = aplicar_guarda_tono(grupos, etiquetas, brand, aliases,
                                         voceros=cfg.get('voceros') or [])
        # Crítica con respuesta de la marca: la información se equilibra → Neutro.
        equilibrio = aplicar_regla_critica_con_respuesta(
            grupos, etiquetas, brand, aliases, voceros=cfg.get('voceros') or [])
        if equilibrio:
            _ULTIMO_RESUMEN['tono_critica_con_respuesta'] = equilibrio
            if progress_callback:
                progreso(93, 'Crítica con respuesta: %d Negativos pasaron a Neutro'
                         % len(equilibrio))
        # v4.16: el Negativo debe estar dirigido a la marca; la mención
        # incidental no sostiene un Negativo (caso fotomultas/Cotelco).
        sin_blanco = aplicar_regla_negativo_sin_blanco(
            grupos, etiquetas, brand, aliases, voceros=cfg.get('voceros') or [])
        if sin_blanco:
            _ULTIMO_RESUMEN['tono_negativo_sin_blanco'] = sin_blanco
            if progress_callback:
                progreso(93, 'Negativo sin blanco: %d pasaron a Neutro' % len(sin_blanco))
        positivos = aplicar_guarda_positiva(grupos, etiquetas, brand, aliases,
                                            voceros=cfg.get('voceros') or [])
        tragedia = aplicar_regla_tragedia(grupos, etiquetas, brand, aliases,
                                          voceros=cfg.get('voceros') or [])
        if tragedia:
            _ULTIMO_RESUMEN['tono_tragedia_a_neutro'] = tragedia
            if progress_callback:
                progreso(93, 'Regla tragedia: %d Positivos con experto citado pasaron a Neutro'
                         % len(tragedia))
        # v4.20: el Positivo también se evalúa hacia la marca: una mención
        # incidental en una noticia positiva no es un Positivo (espejo de la
        # regla v4.16 para el Negativo).
        incidental = aplicar_regla_positivo_incidental(
            grupos, etiquetas, brand, aliases, voceros=cfg.get('voceros') or [])
        if incidental:
            _ULTIMO_RESUMEN['tono_positivo_incidental'] = incidental
            if progress_callback:
                progreso(93, 'Positivo incidental: %d pasaron a Neutro' % len(incidental))
        # v4.20: los Neutros que bajaron las guardas deterministas son
        # "pegajosos": el voto final no puede revertirlos (crítica con
        # respuesta equilibrada, tragedia con experto de la casa, Negativo sin
        # blanco dirigido ni señalamiento real, Positivo incidental).
        for gid in (set(corregidos) | set(equilibrio) | set(sin_blanco)
                    | set(tragedia) | set(incidental)):
            e = etiquetas.get(gid)
            if e is not None:
                e.setdefault('flags', {})['neutro_pegajoso'] = True
        # v4.20: voto FINAL de tono dentro de cada subtema ya unificado.
        # Reconcilia las divisiones que las guardas dejan dentro del mismo
        # hecho («Estado de salud de Yamid Amat» 194 Positivo / 67 Neutro)
        # sin deshacer ninguna regla superior.
        voto_final = voto_final_tono_por_subtema(grupos, etiquetas)
        if voto_final:
            _ULTIMO_RESUMEN['tono_voto_final_por_subtema'] = voto_final
            if progress_callback:
                progreso(93, 'Tono final unificado por subtema: %d' % voto_final)
        if positivos:
            _ULTIMO_RESUMEN['tono_corregido_positivo'] = positivos
            _ULTIMO_RESUMEN['tono_subido_por_guarda'] = positivos
        if corregidos:
            _ULTIMO_RESUMEN['tono_corregido_por_guarda'] = corregidos
            if progress_callback:
                progreso(93, 'Guarda del tono: %d Negativos sin señalamiento pasaron a Neutro' % len(corregidos))

    # --- tema: PKL del cliente = clases del modelo; si no hay PKL, bottom-up de ESTE lote ---
    # v4.8: con incluir_tema=False se salta toda la etapa (ni LLM de temas, ni
    # Jev, ni PKL de tema). Ahorra las llamadas secuenciales de nombrar_familias_tema.
    temas: Dict[int, str] = {}
    origen: Dict[int, str] = {}
    if incluir_tema and haiku and theme_model is None:
        temas = dict(temas_haiku)
        origen = {gid: 'haiku' for gid in temas}
    elif incluir_tema and theme_model is None:
        tax_lote = {'temas': candidatos_tax, 'reglas': derivar_reglas(candidatos_tax) if candidatos_tax else []}
        temas, origen = asignar_temas(cfg, grupos, etiquetas, tax_lote, progreso, uso=uso)
        corregir_temas_con_jev(cfg, grupos, etiquetas, temas, workers=workers)

    # PKL gana sobre LLM/lote. NUNCA reemplaza el subtema. El gate de frases
    # del lote no reescribe las clases del cliente (antes las sustituía).
    pkl_counts = aplicar_pkl_del_cliente(
        grupos, rows, etiquetas, temas, origen,
        tone_model=tone_model, theme_model=theme_model if incluir_tema else None,
    )

    # v4.31: garantía final de la regla del usuario (título igual o similar ⇒
    # misma noticia ⇒ mismo tono, tema y subtema), a nivel de FILA. Corre al
    # final para que nada posterior vuelva a separarlas; cubre pestaña
    # estándar y personalizada, con PKL o sin PKL.
    # v4.35: con guarda de fidelidad (el canon debe corresponder al título y
    # cuerpo de cada fila del bloque).
    uni_tit = unificar_etiquetas_titulos_similares(
        rows, mapa, etiquetas, temas, km, incluir_tema=incluir_tema,
        brand=brand, aliases=aliases,
        estricta=bool(cfg.get('agrupacion_estricta')))
    if uni_tit:
        _ULTIMO_RESUMEN['etiquetas_unificadas_titulo_similar'] = uni_tit

    # v4.35: red de seguridad final — ningún Subtema_IA menciona un nombre
    # propio ausente en el título/cuerpo de ESA fila. v4.50: tampoco un
    # asunto ausente (stems distintivos de la etiqueta en título/cuerpo).
    # Las filas infieles conservan su especificidad (ajuste por fila, no
    # por grupo).
    ajustes_fieles = aplicar_guarda_fidelidad_subtema(
        rows, mapa, etiquetas, km, brand=brand, aliases=aliases)
    if ajustes_fieles:
        _ULTIMO_RESUMEN['subtemas_fidelidad_por_fila'] = len(ajustes_fieles)

    # Fix anti-copia 2026-10-28: puerta final antes de volcar. La guarda
    # anterior puede producir un subtema derivado del título; aquí se
    # reformula (o se retira) antes de que llegue al Excel.
    ajustes_fieles = reparar_copias_finales(
        cfg, grupos, etiquetas, rows, mapa, km,
        ajustes_subtema=ajustes_fieles, uso=uso)

    # v1.6: género por sección del dossier (solo si el perfil lo pide).
    if cfg.get('clasificar_tipo_genero'):
        aplicar_genero_por_seccion(rows, mapa, etiquetas, km)
        # v1.20: TIPO Ranking por título (solo desde Información general).
        aplicar_tipo_por_ranking(rows, mapa, etiquetas, km, brand, aliases)

    # v1.10: garantía FINAL y determinista (2026-10-31): mismo Título
    # (igual o levemente igual) => mismo Subtema_IA. Corre después de
    # la puerta final anti-copia y antes de volcar, así nada posterior
    # puede volver a separarlas. Sin LLM y sin guarda de fidelidad:
    # para el título, la regla es absoluta y solo toca el subtema.
    uni_sub_final = unificar_subtema_titulo_final(
        rows, mapa, etiquetas, ajustes_fieles, km, brand=brand, aliases=aliases,
        estricta=bool(cfg.get('agrupacion_estricta')))
    if uni_sub_final:
        _ULTIMO_RESUMEN['subtema_titulo_final_unificado'] = uni_sub_final

    # v1.12/v1.8 (2026-10-31): decretos sin crítica = Neutro. Corre al
    # final, después de toda canonización de tono, para que ningún voto
    # posterior lo devuelva a Negativo. Solo toca el tono, no el subtema.
    _bajados_decreto = [] if _lectura else aplicar_regla_decreto(grupos, etiquetas)
    if _bajados_decreto:
        _ULTIMO_RESUMEN['tono_decreto_neutralizado'] = _bajados_decreto

    # v1.20: tono del distrito (solo si el perfil lo pide). Corre justo
    # después del decreto y antes de la fidelidad final: Jev y el voto
    # final ya pasaron, así que nadie lo revierte; la fidelidad final
    # solo toca el subtema.
    _distrito = []
    if cfg.get('tono_distrito_positivo') and not _lectura:
        _distrito = aplicar_regla_distrito(
            grupos, etiquetas, brand, aliases,
            voceros=cfg.get('voceros') or [])
    if _distrito:
        _ULTIMO_RESUMEN['tono_distrito'] = _distrito

    # v1.24/v1.28 (2026-11-02): homónimo extranjero (ver
    # aplicar_regla_homonimo_extranjero). Corre después de Jev y junto
    # al decreto/distrito: una Defensoría de otro país no es el cliente.
    # v1.27 Defensoría: tono de las Alertas Tempranas (ver
    # aplicar_regla_alerta_temprana). Antes del homónimo extranjero, para
    # que la alerta de una Defensoría de otro país siga bajando a Neutro.
    if cfg.get('tono_labor_positiva') and not _lectura:
        _labor = aplicar_regla_labor_positiva(
            grupos, etiquetas, brand, aliases, voceros=cfg.get('voceros') or [])
        if _labor:
            _ULTIMO_RESUMEN['tono_labor_positiva'] = _labor
    if cfg.get('tono_alertas_tempranas') and not _lectura:
        _alertas = aplicar_regla_alerta_temprana(
            grupos, etiquetas, brand, aliases, voceros=cfg.get('voceros') or [])
        if _alertas:
            _ULTIMO_RESUMEN['tono_alertas_tempranas'] = _alertas

    _bajados_homonimo = 0 if _lectura else aplicar_regla_homonimo_extranjero(
        grupos, etiquetas, brand, aliases, voceros=cfg.get('voceros') or [])
    if _bajados_homonimo:
        _ULTIMO_RESUMEN['tono_homonimo_extranjero'] = _bajados_homonimo

    # v1.13/v1.9 (2026-10-31): fidelidad FINAL por fila (ver
    # aplicar_fidelidad_final_subtema). Es el último pase que toca el
    # subtema antes de volcar: nada posterior puede volver a imponer un
    # subtema ajeno a la fila.
    _previos_fieles = dict(ajustes_fieles)
    ajustes_fieles = aplicar_fidelidad_final_subtema(
        rows, mapa, etiquetas, ajustes_fieles, km, brand=brand, aliases=aliases)
    _nuevos_fieles = sum(1 for _i, _v in ajustes_fieles.items()
                         if _previos_fieles.get(_i) != _v)
    if _nuevos_fieles:
        _ULTIMO_RESUMEN['subtemas_fidelidad_final_corregidos'] = _nuevos_fieles

    # v1.24/v1.28 (2026-11-02): unificación FINAL de rótulos (ver
    # unificar_rotulos_finales). Corre después de la fidelidad final y
    # antes de volcar: cierra variantes del mismo hecho que los pases
    # por fila dejaron (Navarro con/sin nombre, Nuquí comunidad/indígenas).
    _previos_uni = dict(ajustes_fieles)
    if not cfg.get('agrupacion_estricta'):
        ajustes_fieles = unificar_rotulos_finales(
            rows, mapa, etiquetas, ajustes_fieles, km, brand=brand, aliases=aliases,
            voceros=cfg.get('voceros') or [])
    else:
        # v1.28 (de Secretaría v1.33): variantes del mismo rótulo y un solo
        # subtema por evento grande (frase distintiva repetida en titulares).
        ajustes_fieles = unificar_variantes_rotulo_estricto(
            rows, mapa, etiquetas, ajustes_fieles, km, brand=brand, aliases=aliases)
        ajustes_fieles = unificar_por_asunto_titular(
            rows, mapa, etiquetas, ajustes_fieles, km, brand=brand, aliases=aliases,
            voceros=cfg.get('voceros') or [])
        ajustes_fieles = unificar_variantes_rotulo_estricto(
            rows, mapa, etiquetas, ajustes_fieles, km, brand=brand, aliases=aliases)
    _nuevos_uni = sum(1 for _i, _v in ajustes_fieles.items()
                      if _previos_uni.get(_i) != _v)
    if _nuevos_uni:
        _ULTIMO_RESUMEN['subtemas_unificados_finales'] = _nuevos_uni

    # v1.28 Defensoría: subtemas fijos del perfil, garantía final por fila.
    if cfg.get('agrupacion_estricta') and cfg.get('subtemas_fijos'):
        ajustes_fieles = aplicar_subtemas_fijos_final(
            rows, ajustes_fieles, km, cfg.get('subtemas_fijos'))

    # v1.29 (2026-11-02): garantía FINAL de coherencia por hecho. Último
    # pase antes de volcar: misma noticia (mismo grupo, mismo hecho
    # consolidado o mismo titular) => mismo subtema, si hay un rótulo fiel
    # a todas; y mismo subtema final => mismo tono. Corre después de todas
    # las reglas de tono y de todos los pases por fila, así que nada
    # posterior vuelve a separar subtema ni tono.
    ajustes_fieles, _coh_sub, _coh_tono = garantizar_coherencia_hecho(
        rows, mapa, etiquetas, ajustes_fieles, km, brand=brand, aliases=aliases,
        voceros=cfg.get('voceros') or [], tono_por_nota=_lectura)
    if _coh_sub:
        _ULTIMO_RESUMEN['coherencia_subtema_por_hecho'] = _coh_sub
    if _coh_tono:
        _ULTIMO_RESUMEN['coherencia_tono_por_subtema'] = _coh_tono
    # v1.28 Defensoría: el subtema fijo tiene la última palabra (después de
    # la coherencia por hecho, que puede elegir otro rótulo para el bloque).
    if cfg.get('agrupacion_estricta') and cfg.get('subtemas_fijos'):
        ajustes_fieles = aplicar_subtemas_fijos_final(
            rows, ajustes_fieles, km, cfg.get('subtemas_fijos'))

    # v1.34: revisión final de forma (sin comas/puntos, sin pronombre
    # inicial, sin «sujeto + verbo», sin copia del titular).
    ajustes_fieles = sanear_subtemas_finales(rows, mapa, etiquetas, ajustes_fieles, km)

    _etapa('Reglas de tono, temas y fidelidad')
    volcar_analisis_en_filas(
        rows, mapa, etiquetas, temas,
        preservar_tema=(theme_model is not None) and incluir_tema,
        incluir_tema=incluir_tema,
        ajustes_subtema=ajustes_fieles,
        km=km,
    )

    # Garantía FINAL sobre las filas ya volcadas (portado de API_2_Grill
    # v4.72): la misma noticia (mismo grupo, titular, CuerpoEs o texto muy
    # similar) lleva un solo subtema, un solo tono y un solo tema.
    progreso(93, 'Paso 5 de 5 · Repaso final: la misma noticia lleva un solo subtema y un solo '
                 'tono; se revisa que cada subtema diga de qué trata la nota…')
    _por_noticia = unificar_por_noticia(
        rows, mapa, etiquetas, km, originales=subtemas_originales,
        brand=brand, aliases=aliases, voceros=cfg.get('voceros') or [],
        incluir_tema=incluir_tema,
        preservar_tema=(theme_model is not None) and incluir_tema,
        estricta=bool(cfg.get('agrupacion_estricta')) and not cfg.get('guia_subtema'),
        rotulos_compartidos=[(r or {}).get('subtema') for r in (cfg.get('subtemas_fijos') or [])
                             if isinstance(r, dict)], tono_por_nota=_lectura)
    _ULTIMO_RESUMEN['unificacion_por_noticia'] = _por_noticia
    # v1.32: variantes del mismo rótulo que quedaron separadas tras los pases
    # finales (antes del evaluador, que conserva sus «separar»).
    if cfg.get('agrupacion_estricta'):
        _var = unificar_variantes_final_filas(
            rows, km, brand=brand, aliases=aliases,
            fijos=[(r or {}).get('subtema') for r in (cfg.get('subtemas_fijos') or [])
                   if isinstance(r, dict)])
        if _var:
            _ULTIMO_RESUMEN['subtemas_variantes_unidas_final'] = _var
    # v1.33: la misma nota (impreso y web del mismo medio, o reproducida)
    # por pasaje compartido del Contexto analizado.
    _misma = unificar_misma_nota_final(
        rows, km, fijos=[(r or {}).get('subtema') for r in (cfg.get('subtemas_fijos') or [])
                         if isinstance(r, dict)])
    if _misma:
        _ULTIMO_RESUMEN['subtemas_misma_nota_unidos'] = _misma
    _ULTIMO_RESUMEN['rotulos_restituidos'] = restituir_rotulos(
        rows, mapa, km, _del_modelo, _hechos,
        noticias_por_evidencia(rows, mapa, {}, km, brand, aliases, cfg.get('voceros') or []),
        brand=brand, aliases=aliases)
    _protegidos = [s for s in set(_del_modelo.values()) if rotulo_valido(s)]
    if _eval_dec:
        # Clausifier: las decisiones del evaluador mandan sobre todas las
        # unificaciones deterministas anteriores (por grupo y por fila).
        _ULTIMO_RESUMEN['evaluador_agrupacion']['cumplimiento'] = _ev.hacer_cumplir(
            _eval_dec, _eval_estado, rows, mapa, con_tono=not _lectura)
    if haiku:
        # Clausifier: guarda final de forma del subtema (modo Haiku).
        _ULTIMO_RESUMEN['subtemas_forma_final'] = guarda_final_forma_subtema(
            rows, km, {i: (etiquetas.get(g) or {}).get('sub_tema') or '' for i, g in mapa.items() if g},
            protegidos=_protegidos)

    # v1.32: garantía ÚLTIMA de los subtemas fijos del perfil (alertas
    # tempranas), después del evaluador y de la guarda de forma.
    for _i, _g in mapa.items():
        if _g in _rotulo_fijo and not rows[_i].get('is_duplicate'):
            rows[_i]['Subtema_IA'] = _rotulo_fijo[_g]['subtema']
            if _rotulo_fijo[_g].get('tono') and tone_model is None:
                rows[_i]['Tono_IA'] = _rotulo_fijo[_g]['tono']
    _fijos_fin = garantizar_subtemas_fijos_filas(rows, km, cfg.get('subtemas_fijos'), mapa=mapa)
    if _fijos_fin:
        _ULTIMO_RESUMEN['subtemas_fijos_garantia_final'] = _fijos_fin
    # v4.88 (restaurado de v4.73, Secretaría v1.44): mismo rótulo con otras
    # mayúsculas o tildes = un solo subtema.
    _ULTIMO_RESUMEN.pop('subtemas_forma_unificada', None)
    _formas = unificar_forma_subtemas(rows)
    if _formas:
        _ULTIMO_RESUMEN['subtemas_forma_unificada'] = _formas
    # v1.30: subtemas ya publicados en la hoja de notas analizadas (TÍTULO,
    # RESUMEN, TEMA): la MISMA noticia retoma el TEMA de la hoja.
    _refs = (extra or {}).get('referencias_sheets')
    if isinstance(_refs, list) and _refs:
        _ULTIMO_RESUMEN['referencias_sheets_leidas'] = len(_refs)
        _ULTIMO_RESUMEN['subtemas_de_la_hoja'] = anclar_subtemas_hoja(rows, km, _refs, mapa=mapa)

    # v4.98 (regla del usuario): el nombre del subtema le sirve a la mayoría de
    # sus notas; no cambia qué notas van juntas.
    _ULTIMO_RESUMEN.pop('subtemas_renombrados_por_mayoria', None)
    _ULTIMO_RESUMEN.pop('subtemas_vecinos_unidos', None)
    if cfg['consolidar_hechos'] and cfg['columnas_ia'] != 'tono' and not cfg.get('subtemas_cerrados'):
        _consulta_nombre = None
        if haiku:
            import motor_haiku as _mhn
            _mhn.CONSULTAS.clear()
            _consulta_nombre = _mhn.consulta_simple
        elif (cfg.get('api_key') or '').strip():
            def _consulta_nombre(_s, _u):
                return llamar_llm(cfg, [{'role': 'system', 'content': _s}, {'role': 'user', 'content': _u}], uso=uso)
        _intocables = [
            (r or {}).get('subtema') or (r or {}).get('tema') or '' for r in
            list(cfg['subtemas_fijos']) + list(cfg['rotulos_fijos']) + list(_refs or []) if isinstance(r, dict)]
        import motor_haiku as _mhr
        _intocables += sorted(_mhr.rotulos_permitidos_de(cfg['guia_subtema']))
        # v4.99: los subtemas que se parecen se comparan otra vez, de a pares.
        # Lo que el evaluador separó sigue separado, si separó la mayoría de las
        # notas de los dos lados. v4.100: antes, la reacción va con su caso.
        _ULTIMO_RESUMEN.pop('reacciones_unidas_a_su_caso', None)
        _ULTIMO_RESUMEN.pop('notas_reubicadas', None)
        _rea = unir_reaccion_con_su_caso(rows, terminos_marca, _intocables)
        if _rea:
            _ULTIMO_RESUMEN['reacciones_unidas_a_su_caso'] = _rea
        if not _todo_en_memoria:
            _vec = unir_subtemas_vecinos(rows, km, cfg, _consulta_nombre, _intocables,
                                         separadas=_ev.pares_de_filas(_eval_estado) if _eval_dec else ())
            if _vec:
                _ULTIMO_RESUMEN['subtemas_vecinos_unidos'] = _vec
            # v4.101: lo que se coló en un caso ajeno vuelve a su subtema.
            _aje = reubicar_notas_ajenas(rows, km, cfg, _consulta_nombre, _intocables)
            if _aje:
                _ULTIMO_RESUMEN['notas_reubicadas'] = _aje
        _ren = nombrar_por_mayoria(rows, km, _consulta_nombre, brand, _intocables,
                                   aliases=list(aliases or []) + cfg['voceros'])
        if haiku:
            info_haiku['costo_usd'] = round(float(info_haiku.get('costo_usd') or 0.0) + sum(_mhn.CONSULTAS), 6)
        if _ren:
            _ULTIMO_RESUMEN['subtemas_renombrados_por_mayoria'] = _ren

    # v4.88 (regla del usuario): ningún subtema con comas ni empezando con
    # verbo, número o guion. Último pase sobre lo que se exporta.
    _ULTIMO_RESUMEN.pop('subtemas_forma_absoluta', None)
    _abs = garantizar_forma_subtemas(rows, km, [
        (r or {}).get('subtema') for r in cfg['subtemas_fijos'] + cfg['rotulos_fijos']
        if isinstance(r, dict)])
    if _abs:
        _ULTIMO_RESUMEN['subtemas_forma_absoluta'] = _abs
    _ULTIMO_RESUMEN.pop('reconocimientos_positivos', None)
    if tone_model is None and cfg['tono_por_lectura'] and cfg['columnas_ia'] != 'subtema':
        _rec = garantizar_reconocimiento(rows, km, terminos_marca, cfg['reglas_menciones'])
        if _rec:
            _ULTIMO_RESUMEN['reconocimientos_positivos'] = len(_rec)
    _ULTIMO_RESUMEN.pop('foto_relacionado', None)
    if cfg['detectar_foto_relacionado']:
        _ULTIMO_RESUMEN['foto_relacionado'] = aplicar_tipo_mencion(
            rows, km, terminos_marca, con_tema=incluir_tema and theme_model is None)
    _ULTIMO_RESUMEN.pop('reglas_menciones', None)
    if cfg['reglas_menciones']:
        _ULTIMO_RESUMEN['reglas_menciones'] = aplicar_reglas_menciones(
            rows, km, cfg['reglas_menciones'], con_tono=cfg['columnas_ia'] != 'subtema',
            con_tema=incluir_tema and theme_model is None)
    # v4.99: con PKL de tono no hay lectura ni auditor. El PKL decide, salvo
    # donde el texto dice literalmente otra cosa de la marca; cada cambio queda
    # en «Para revisar». Se apaga con evidencia_sobre_pkl: false en el perfil.
    _avisos: List[dict] = []
    _ULTIMO_RESUMEN.pop('evidencia_sobre_pkl', None)
    if tone_model is not None and cfg['evidencia_sobre_pkl'] and cfg['columnas_ia'] != 'subtema':
        _avisos = corregir_con_evidencia(rows, km, terminos_marca, cfg['reglas_menciones'])
        if _avisos:
            _ULTIMO_RESUMEN['evidencia_sobre_pkl'] = {
                'corregidas': sum(1 for a in _avisos if a['a'] != a['de']),
                'por_revisar': sum(1 for a in _avisos if a['a'] == a['de'])}
    # v4.89 (regla del usuario): con los subtemas ya definitivos, el mismo
    # subtema lleva el mismo tema, también con PKL de tema.
    _ULTIMO_RESUMEN.pop('tema_unificado_por_subtema', None)
    if incluir_tema:
        _tps = un_tema_por_subtema_filas(rows)
        if _tps:
            _ULTIMO_RESUMEN['tema_unificado_por_subtema'] = _tps

    _etapa('Pase final por noticia')
    if haiku:
        _para_revisar_y_memoria(rows, grupos, km, cfg, brand, aliases, info_haiku, incluir_tema,
                                theme_model, _mem, _mem_huella, extra)
    _por_mirar = _avisos_por_revisar(rows, km, _avisos, theme_model if incluir_tema else None)
    if _por_mirar:
        _ULTIMO_RESUMEN['para_revisar'] = (_por_mirar + (_ULTIMO_RESUMEN.get('para_revisar') or []))[:500]
    _ULTIMO_RESUMEN['tiempos'] = dict(_tiempos)
    temas_lote: List[str] = []
    vistos = set()
    for t in temas.values():
        k = nz(t)
        if t and k not in vistos:
            vistos.add(k)
            temas_lote.append(t)
    _ULTIMO_RESUMEN['taxonomia'] = temas_lote
    _ULTIMO_RESUMEN['analizador'] = ANALYZER_BUILD
    if not incluir_tema:
        # Sin etapa de temas: el resumen no reporta taxonomía del lote.
        _ULTIMO_RESUMEN['modo_taxonomia'] = 'omitido'
        _ULTIMO_RESUMEN['taxonomia_detalle'] = {
            'temas': [],
            'reglas': [],
            'nota': 'Etapa de temas omitida por configuración (solo tono + subtema).',
        }
    elif theme_model is not None:
        _ULTIMO_RESUMEN['modo_taxonomia'] = 'pkl'
        _ULTIMO_RESUMEN['temas_por_pkl'] = pkl_counts.get('tema', 0)
        _ULTIMO_RESUMEN['taxonomia_detalle'] = {
            'temas': temas_lote,
            'reglas': [],
            'nota': ('Temas clasificados con el modelo PKL del cliente. '
                     'Las etiquetas son las clases del modelo, no nombres inventados del lote.'),
        }
    else:
        _ULTIMO_RESUMEN['modo_taxonomia'] = 'lote'
        _ULTIMO_RESUMEN['taxonomia_detalle'] = {
            'temas': temas_lote,
            'reglas': [],
            'nota': ('Temas generados bottom-up a partir de los subtemas de este lote. '
                     'Sin memoria entre corridas.'),
        }
    if tone_model is not None:
        _ULTIMO_RESUMEN['tonos_por_pkl'] = pkl_counts.get('tono', 0)
    _ULTIMO_RESUMEN['votos_tono'] = votos
    _ULTIMO_RESUMEN['filas'] = len(rows)
    _ULTIMO_RESUMEN['duplicadas'] = sum(1 for r in rows if r.get('is_duplicate'))
    # Costo aproximado de IA para la tarjeta de resultados finales.
    costo, pin, pout = _costo_aprox_usd(model, uso)
    _ULTIMO_RESUMEN['uso_tokens'] = {'input': uso['input'], 'output': uso['output'],
                                     'llamadas': uso['llamadas']}
    _ULTIMO_RESUMEN['costo_aprox_usd'] = costo
    _ULTIMO_RESUMEN['costo_modelo'] = model
    _ULTIMO_RESUMEN['motor'] = 'haiku' if haiku else 'openai'
    _ULTIMO_RESUMEN.pop('haiku', None)
    if haiku:
        _ULTIMO_RESUMEN['costo_aprox_usd'] = round(float(info_haiku.get('costo_usd') or 0.0), 4)
        _ULTIMO_RESUMEN['costo_modelo'] = info_haiku.get('modelo') or 'claude-haiku'
        _ULTIMO_RESUMEN['haiku'] = {k: info_haiku.get(k) for k in (
            'costo_usd', 'turnos', 'filas', 'faltan', 'cambios_revision',
            'grupos_revision', 'subtype', 'error', 'rechazos', 'marcados',
            'auditor_tono', 'roles', 'agentes', 'reutilizadas')}
        _ref = _ULTIMO_RESUMEN.get('haiku_reformulacion') or {}
        _ULTIMO_RESUMEN['costo_aprox_usd'] = round(
            _ULTIMO_RESUMEN['costo_aprox_usd'] + float(_ref.get('costo_usd') or 0.0), 4)
        _ULTIMO_RESUMEN['costo_aprox_usd'] = round(
            _ULTIMO_RESUMEN['costo_aprox_usd'] + float(
                (_ULTIMO_RESUMEN.get('evaluador_agrupacion') or {}).get('costo_usd') or 0.0), 4)
    _ULTIMO_RESUMEN['costo_precios'] = {'input_por_millon': pin, 'output_por_millon': pout}
    if progress_callback:
        if incluir_tema:
            progreso(93, 'Etiquetado listo: %d grupos, %d temas del lote' % (len(grupos), len(temas_lote)))
        else:
            progreso(93, 'Etiquetado listo: %d grupos (solo tono + subtema)' % len(grupos))
    return rows

# ============================================================================
# 9b. Un hecho = un tono: reconcilia el tono entre grupos que comparten
# subtema canonizado (el mismo hecho contado por varios medios no puede
# salir Positivo en uno y Neutro en otro).
# ============================================================================
def unificar_tono_mismo_hecho(grupos: Sequence[dict],
                             etiquetas: Dict[int, dict],
                             brand: str = '', aliases: Sequence[str] = (),
                             voceros: Sequence[str] = ()) -> int:
    """Voto de tono por hecho. Empate → Neutro. Nunca crea un Negativo por
    voto: si algún grupo marcó Negativo (señalamiento), no se toca el hecho.

    Dos grupos con subtemas distintos pero con el MISMO contexto de marca
    (pasajes citados compartidos) votan juntos: es el mismo hecho contado
    por varios medios aunque el subtema haya salido con otra redacción.
    """
    por_sub: Dict[str, List[int]] = defaultdict(list)
    for g in grupos:
        e = etiquetas.get(g.get('grupo')) or {}
        # v1.30: con consolidación, por hecho (el subtema es el tema).
        s = ('h:' + e['hecho']) if e.get('hecho') else nz(e.get('sub_tema') or '')
        if s:
            por_sub[s].append(g.get('grupo'))
    hechos: List[List[int]] = [list(v) for v in por_sub.values()]
    # Union-find sobre los buckets: unir hechos cuyo contexto de marca sea
    # casi el mismo (bar estricto: 8+ 5-gramas compartidos, solapamiento 0.65).
    ctx = {}
    for g in grupos:
        ctx[g.get('grupo')] = g.get('contexto_marca') or ''
    par = list(range(len(hechos)))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    def uni(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            par[max(ra, rb)] = min(ra, rb)

    for i in range(len(hechos)):
        for j in range(i + 1, len(hechos)):
            if find(i) == find(j):
                continue
            ci = ' '.join(ctx.get(g, '') for g in hechos[i])
            cj = ' '.join(ctx.get(g, '') for g in hechos[j])
            if _contextos_mismo_hecho(ci, cj, umbral=0.65, min_gramas=10):
                uni(i, j)
    buckets = defaultdict(list)
    for i, gids in enumerate(hechos):
        buckets[find(i)].extend(gids)
    cambios = 0
    for gids in buckets.values():
        if len(gids) < 2:
            continue
        tonos = [(etiquetas.get(g) or {}).get('tono') for g in gids]
        if any(t == 'Negativo' for t in tonos):
            continue
        c = Counter(t for t in tonos if t in TONOS)
        if not c:
            continue
        top = c.most_common()
        if len(top) == 1 or top[0][1] > top[1][1]:
            ganador = top[0][0]
        else:
            # v1.31: empate => evidencia del texto (ver _desempate_tono).
            por_g = {g.get('grupo'): g for g in grupos}
            texto = ' . '.join('%s. %s' % ((por_g.get(x) or {}).get('titulo') or '',
                                          (por_g.get(x) or {}).get('contexto') or
                                          (por_g.get(x) or {}).get('texto') or '')
                               for x in gids)
            ganador = _desempate_tono([t for t, n in top if n == top[0][1]], texto,
                                      brand, aliases, voceros)
        for g in gids:
            if etiquetas[g].get('tono') != ganador:
                etiquetas[g]['tono'] = ganador
                cambios += 1
    return cambios


# ============================================================================
# 9. Guarda determinista del tono: "el tema negativo no es tono negativo"
# ============================================================================
# El modelo pequeno tiende a marcar Negativo todo hecho tragico (un robo, El Nino, una protesta,
# una cifra de suicidios). Esta guarda aplica en codigo la regla del criterio: Negativo SOLO si hay
# un señalamiento dirigido a la marca, a su vocero o a una empresa del sector.
# NOTA v4.22: «señalar» como verbo de habla («la Fundación señaló que…») NO
# es crítica: es el verbo más común para introducir declaraciones en prensa
# y ya está en HABLA_PAT como verbo de habla. Solo el sustantivo
# «señalamiento(s)» conserva sentido acusatorio inequívoco. Las formas
# verbales acusatorias con blanco explícito («señalaron a la Fundación»)
# las sigue cazando _marca_blanco_de_critica por construcción direccional.
# v1.31: \b al inicio: sin él, «atac» coincidía dentro de «contratación»
# (y «multa» dentro de «fotomultas»), y cualquier nota de contratación del
# distrito se trataba como crítica.
CRITICA_PAT = re.compile(
    r'\b(denunci|cuestion|sancion|critic|rechaz|exig|acusa|se[ñn]alamientos?|demand|investiga|irregular|'
    r'sobrecosto|corrup|incumpl|multa|reclam|responsabiliz|se le atribuye|'
    r'atac|esc[áa]ndal|crisis|fraude|malvers|despilfarr)', re.I)
VICTIMA_PAT = re.compile(
    r'(\brobo\b|roban|rob[oa]ron|hurto|atrac|asalt|accidente|\bmuert|fallec|herid|inundaci|'
    r'deslizamiento|incendio|sequ[ií]a|apag[oó]n|el ni[nñ]o|desempleo|suicid|\bprecio|alza|'
    r'aumento|protesta|delincuencia|homicid|violencia|aguas residuales en)', re.I)
BLANCO_EMPRESA = re.compile(r'(una empresa|una compa[nñ][ií]a|una firma|una industria|un frigor[ií]fico|'
                            r'una planta|un matadero|una av[ií]cola|la empresa|la compa[nñ][ií]a)', re.I)
NOMBRE_PROPIO = re.compile(r'(?<![.!?]\s)(?<![.!?])\b[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}')


# Marcadores de respuesta/descargo de la marca ante un señalamiento.
_RESPUESTA_PAT = re.compile(
    r'\b(respondi[óo]|responde|respuesta|descargo|pronunciamiento|comunicado|'
    r'versi[óo]n de|se defendi[óo]|defendi[óo]|neg[óo]|desminti[óo]|aclar[óo]|'
    r'rechaz[óo]\s+(?:las|los)\s+(?:acusaciones|se[ñn]alamientos|denuncias|cr[íi]ticas|cargos)|'
    r'cuestion[óo]\s+la\s+denuncia|en\s+respuesta\s+a)\b', re.I)


def _respuesta_marca(texto: str, actores: Sequence[str]) -> bool:
    """True si un actor de la marca aparece en una oración con marcadores de
    respuesta/descargo (respondió, descargo, pronunciamiento, versión de...).

    Se evalúa por oración para que un descargo al final de una frase no se
    confunda con el sujeto de la siguiente.
    """
    t = ctrl(texto)
    if not t:
        return False
    acts = [a for a in (actores or []) if a and len(a) >= 4]
    if not acts:
        return False
    for oracion in re.split(r'(?<=[.!?;:])\s+|\n+', t):
        n = nz(oracion)
        if not n or not _RESPUESTA_PAT.search(oracion):
            continue
        if any(a in n for a in acts):
            return True
    return False


def voto_final_tono_por_subtema(grupos: Sequence[dict],
                                etiquetas: Dict[int, dict]) -> int:
    """Voto final de tono dentro de cada subtema unificado (v4.20).

    Corre al final de la tubería, DESPUÉS de todas las guardas deterministas
    (positiva, crítica con respuesta, tragedia). Caso real: 268 noticias de
    «Estado de salud de Yamid Amat» quedaron 194 Positivo / 67 Neutro porque
    las guardas corren por noticia y pueden dividir el tono dentro del mismo
    hecho. Este voto reconcilia: si una mayoría clara (>=60%) del subtema
    comparte un tono, las minorías lo adoptan.

    No deshace las reglas superiores: respeta los Neutros pegajosos (una
    noticia que una guarda bajó de Negativo a Neutro por crítica con
    respuesta, o de Positivo a Neutro por tragedia con experto de la casa,
    lleva la marca y el voto no la toca), y nunca toca un Negativo.
    """
    cambios = 0
    por_sub = defaultdict(list)
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if e and e.get('hecho'):
            # v1.30: con consolidación, el voto es por hecho, no por tema.
            por_sub['h:' + e['hecho']].append(g.get('grupo'))
        elif e and (e.get('sub_tema') or '').strip():
            por_sub[e['sub_tema'].strip()].append(g.get('grupo'))
    for miembros in por_sub.values():
        if len(miembros) < 2:
            continue
        protegidos = {gid for gid in miembros
                      if (etiquetas[gid].get('flags') or {}).get('neutro_pegajoso')}
        votan = [etiquetas[gid]['tono'] for gid in miembros
                 if gid not in protegidos
                 and etiquetas[gid].get('tono') != 'Negativo']
        if not votan:
            continue
        c = Counter(votan)
        ganador, nvotos = c.most_common(1)[0]
        if nvotos < 0.6 * len(votan):
            continue
        for gid in miembros:
            if gid in protegidos:
                continue
            e = etiquetas[gid]
            if e.get('tono') == 'Negativo':
                continue
            if e.get('tono') != ganador:
                e['tono'] = ganador
                cambios += 1
    return cambios


def aplicar_regla_critica_con_respuesta(grupos: Sequence[dict],
                                       etiquetas: Dict[int, dict],
                                       brand: str, aliases: Sequence[str],
                                       voceros: Sequence[str] = ()) -> List[int]:
    """Crítica con respuesta de la marca = Neutro (la información se equilibra).

    Baja Negativo a Neutro cuando la nota trae el señalamiento dirigido Y la
    respuesta, descargo, pronunciamiento o versión de la marca/vocero. No toca
    Positivos ni críticas sin respuesta.
    """
    actores = [nz(x) for x in [brand] + list(aliases or []) + list(voceros or [])
               if x and len(nz(x)) >= 4]
    if not actores:
        return []
    bajados = []
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or e.get('tono') != 'Negativo':
            continue
        texto = '%s. %s' % (g.get('titulo', ''), g.get('contexto') or g.get('texto', ''))
        if _critica_dirigida(texto, brand, _con_voceros(aliases, voceros)) and _respuesta_marca(texto, actores):
            e['tono'] = 'Neutro'
            bajados.append(g.get('grupo'))
    return bajados


def _tema_negativo(texto: str) -> bool:
    return bool(VICTIMA_PAT.search(ctrl(texto)))


def _con_voceros(aliases: Sequence[str], voceros: Sequence[str] = ()) -> List[str]:
    """v1.30: formas que cuentan como blanco de una crítica: alias + voceros
    (y el vocero sin artículo: «el alcalde» -> «alcalde»), para que una
    crítica al alcalde Galán o al secretario Miguel Silva cuente como
    dirigida a la entidad. Antes solo contaban la marca y sus alias."""
    out = list(aliases or [])
    for v in voceros or []:
        v = str(v or '').strip()
        if not v:
            continue
        out.append(v)
        sin_art = re.sub(r'^(el|la|los|las)\s+', '', v, flags=re.I)
        if sin_art != v and len(sin_art) >= 4:
            out.append(sin_art)
    return list(dict.fromkeys(out))


def _critica_dirigida(texto: str, brand: str, aliases: Sequence[str]) -> bool:
    """True si el texto contiene un señalamiento con un blanco identificable (marca o nombre propio)."""
    t = ctrl(texto)
    if not t:
        return False
    nt = nz(t)
    marcas = [m for m in [brand] + list(aliases) if m and len(str(m)) > 3]
    for m in CRITICA_PAT.finditer(t):
        cerca = nt[max(0, m.start() - 60): m.end() + 90]
        if any(nz(x) and nz(x) in cerca for x in marcas):
            return True
        # el blanco tiene que estar pegado al verbo: si no, es una mencion incidental
        # ('la denuncia oportuna de la comunidad permitio recuperar...' NO es un señalamiento).
        ventana = t[m.end(): m.end() + 35]
        if BLANCO_EMPRESA.search(ventana) or NOMBRE_PROPIO.search(ventana):
            return True
    return False


# Verbos de acusación/señalamiento: solo en construcción direccional hacia la
# marca cuentan como crítica dirigida ("cuestionaron a Cotelco",
# "Cotelco fue sancionada"). Un sustantivo como 'multa' dentro de 'fotomultas'
# es el tema de la noticia, no un señalamiento contra la marca.
_VERBO_ACUSACION_PAT = (r'(denunci\w*|cuestion\w*|acus\w*|sancion\w*|critic\w*|'
                        r'atac\w*|señal\w*|censur\w*|reproch\w*|conden\w*|'
                        r'demand\w*|imput\w*)')


def _marca_blanco_de_critica(texto: str, brand: str, aliases: Sequence[str]) -> bool:
    """True si un verbo de acusación apunta a la marca/alias en construcción
    direccional ("cuestionaron a Cotelco", "Cotelco fue sancionada").

    A diferencia de `_critica_dirigida` (que acepta cualquier nombre propio
    como blanco y cualquier palabra del patrón cerca de la marca), aquí el
    blanco debe ser la marca y el señalamiento debe estar gramaticalmente
    dirigido a ella: el tono se evalúa hacia la marca, no hacia terceros ni
    hacia el tema de la noticia.
    """
    t = nz(texto)
    marcas = [nz(x) for x in [brand] + list(aliases or []) if x and len(nz(x)) >= 4]
    if not t or not marcas:
        return False
    mpat = '(?:' + '|'.join(re.escape(x) for x in marcas) + ')'
    verbo = _VERBO_ACUSACION_PAT
    patrones = [
        # "cuestionaron a Cotelco", "denuncias contra la marca"
        verbo + r'(?:\s+\w+){0,3}?\s+(?:a|al|contra|hacia)\s+(?:\w+\s+){0,2}?' + mpat,
        # "Cotelco fue sancionada"
        mpat + r'\s+(?:fue|fueron|ha sido|sería|será)\s+' + verbo,
    ]
    return any(re.search(p, t) for p in patrones)


# Predicados que delatan que un alias ambiguo («Santa Fe») se refiere a una
# entidad deportiva y no a la marca. Solo se usan para desambiguar la forma
# corta cuando el alias es subcadena del nombre de la marca; si el cliente ES
# el club, su alias no es ambiguo y esto no aplica.
_DEPORTE_PAT = re.compile(
    r'\b(partido|estadio|cancha|hinchada|golead\w*|campeonato|torneo|liga|'
    r'clasificaci\w+|descens\w+|empate|empat\w+|penal\w*|arbitr\w*|f[úu]tbol|'
    r'camp[ií]n|gol(es)?|jugad\w+|t[eé]cnico|alineaci\w+|derrota|victoria|'
    r'triunfo)\b', re.I)


def _forma_corta_ambigua(forma: str, formas: Sequence[str]) -> bool:
    """True si `forma` es subcadena de otra forma más larga («santa fe» en
    «fundación santa fe»): puede referirse a otra entidad con el mismo alias."""
    return any(b != forma and forma in b for b in formas)


def _menciones_resolubles(titulo: str, texto: str, formas: Sequence[str]) -> int:
    """Cuenta menciones de la marca resolviendo la forma más larga primero.

    Las menciones sueltas de la forma corta ambigua no cuentan cuando el
    texto mezcla entidades (aparece la forma larga: «Fundación Santa Fe» +
    el club «Santa Fe») o van con predicado deportivo: un alias compartido
    no fabrica protagonismo (caso real v4.20: dos Negativos por noticias del
    equipo de fútbol).
    """
    cuerpo = nz('%s\n%s' % (titulo or '', texto or ''))
    if not cuerpo:
        return 0
    pat = re.compile('(%s)' % '|'.join(re.escape(f) for f in formas))
    total = 0
    for m in pat.finditer(cuerpo):
        f = m.group(1)
        if _forma_corta_ambigua(f, formas):
            if any(b != f and f in b and b in cuerpo for b in formas):
                continue
            ventana = cuerpo[max(0, m.start() - 80): m.end() + 80]
            if _DEPORTE_PAT.search(ventana):
                continue
        total += 1
    return total


def _marca_protagonista(titulo: str, texto: str, actores: Sequence[str]) -> bool:
    """True si la marca protagoniza la noticia: aparece en el titular o tiene
    al menos dos menciones resolubles en el texto. Una mención incidental
    aislada no basta (criterio 'mención breve/sin protagonismo = Neutro'), y
    un alias ambiguo compartido con otra entidad no cuenta como protagonismo.
    """
    formas = sorted({a for a in actores if a}, key=len, reverse=True)
    if not formas:
        return False
    nt = nz(titulo or '')
    for f in formas:
        if f in nt:
            if _forma_corta_ambigua(f, formas) and _DEPORTE_PAT.search(nt):
                continue
            return True
    return _menciones_resolubles(titulo, texto, formas) >= 2


def aplicar_regla_negativo_sin_blanco(grupos: Sequence[dict], etiquetas: Dict[int, dict],
                                      brand: str, aliases: Sequence[str],
                                      voceros: Sequence[str] = ()) -> List[int]:
    """Calibra el Negativo: el sentimiento se evalúa hacia la marca.

    Baja Negativo a Neutro cuando el señalamiento no apunta a la marca/alias/
    vocero Y la marca no protagoniza la noticia (mención incidental). No toca
    tragedias con experto citado (regla aparte) ni críticas con respuesta de
    la marca (ya quedan en Neutro). Devuelve los grupos corregidos.
    """
    actores = [nz(x) for x in [brand] + list(aliases or []) + list(voceros or [])
               if x and len(nz(x)) >= 4]
    if not actores:
        return []
    bajados = []
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or e.get('tono') != 'Negativo':
            continue
        texto = '%s. %s' % (g.get('titulo', ''), g.get('contexto') or g.get('texto', ''))
        if _marca_blanco_de_critica(texto, brand, _con_voceros(aliases, voceros)):
            continue
        if _marca_protagonista(g.get('titulo', ''), texto, actores):
            continue
        e['tono'] = 'Neutro'
        bajados.append(g.get('grupo'))
    return bajados


def aplicar_regla_positivo_incidental(grupos: Sequence[dict], etiquetas: Dict[int, dict],
                                      brand: str, aliases: Sequence[str],
                                      voceros: Sequence[str] = ()) -> List[int]:
    """Calibra el Positivo: el sentimiento se evalúa hacia la marca.

    Baja Positivo a Neutro cuando la marca no protagoniza la noticia (mención
    incidental) Y no hay evidencia positiva sobre ella. Es el espejo de
    aplicar_regla_negativo_sin_blanco (v4.16): el LLM hereda el tono general
    de la noticia («mención en nota positiva ≠ positiva»). La guarda positiva
    ya valida la evidencia real sobre la marca; si ella no subiría este grupo
    desde Neutro, el Positivo es incidental. Casos reales v4.20 (Serena del
    Mar): la reapertura era del OTRO hospital; la predicción era de Mhoni
    Vidente. Devuelve los grupos corregidos.
    """
    actores = [nz(x) for x in [brand] + list(aliases or []) + list(voceros or [])
               if x and len(nz(x)) >= 4]
    if not actores:
        return []
    bajados = []
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or e.get('tono') != 'Positivo':
            continue
        titulo = g.get('titulo', '')
        texto = '%s. %s' % (titulo, g.get('contexto') or g.get('texto', ''))
        if _marca_protagonista(titulo, texto, actores):
            continue
        # v1.31: la marca (o su vocero) es SUJETO de una acción de gestión
        # («la Alcaldía de Bogotá presentó el diseño del parque», «el
        # alcalde Galán entregó…»): destaca su gestión => Positivo, aunque
        # sea una sola mención (criterio del usuario).
        if _marca_sujeto_de_gestion(texto, actores):
            continue
        # ¿La guarda positiva encontraría evidencia real sobre la marca en
        # este contenido? Se prueba sobre una copia en Neutro para reutilizar
        # toda su lógica (fuente experta, sede, participación, autoría...).
        copia_g = dict(g)
        copia_e = dict(e, tono='Neutro')
        copia_e.pop('flags', None)
        if aplicar_guarda_positiva([copia_g], {copia_g.get('grupo'): copia_e},
                                   brand, aliases, voceros):
            continue
        e['tono'] = 'Neutro'
        bajados.append(g.get('grupo'))
    return bajados


def aplicar_guarda_tono(grupos: Sequence[dict], etiquetas: Dict[int, dict],
                        brand: str, aliases: Sequence[str],
                        voceros: Sequence[str] = ()) -> List[int]:
    """Degrada a Neutro los Negativos que solo describen un hecho tragico, sin señalamiento dirigido.

    Devuelve la lista de grupos corregidos (para la auditoria de la interfaz).
    """
    corregidos = []
    for g in grupos:
        e = etiquetas.get(g['grupo'])
        if not e or e.get('tono') != 'Negativo':
            continue
        texto = '%s %s' % (g['titulo'], g.get('contexto') or g.get('texto', ''))
        if _tema_negativo(texto) and not _critica_dirigida(texto, brand, _con_voceros(aliases, voceros)):
            e['tono'] = 'Neutro'
            corregidos.append(g['grupo'])
    return corregidos


# Verbos de habla que marcan cita como fuente ("dijo el rector…", "señaló la vocera…").
# Se excluye "reveló": suele introducir hallazgos alarmantes, no voz experta.
HABLA_PAT = re.compile(
    r'\b(dijo|afirm[oó]|señal[oó]|advirti[oó]|consider[oó]|explic[oó]|asegur[oó]|'
    r'indic[oó]|destac[oó]|manifest[oó]|sostu?vo|sostiene|precis[oó]|coment[oó]|'
    r'expres[oó]|declar[oó]|puntualiz[oó]|inform[oó]|report[oó]|de\s+acuerdo\s+con)\b')


# Regla del usuario (2026-09-20): "tragedia con experto de la casa = neutral".
# Si la nota es una tragedia (muerte) y el experto/docente de la marca solo
# aparece citado como fuente, el tono es Neutro aunque sea voz experta.
# No aplica si la marca ACTÚA frente al problema (ayuda, dona, organiza,
# propone solución): eso sigue siendo Positivo.
_TRAGEDIA_PAT = re.compile(
    r'\b(muertes?|muertos?|muertas?|fallec\w*|decesos?|asesinat\w*|homicidios?|'
    r'feminicidios?|suicidios?|tragedias?|tr[áa]gic[oa]s?|v[íi]ctima mortal|'
    r'accidente fatal|muri[óo]|perdi[óo] la vida)\b', re.I)
_ROL_EXPERTO_PAT = re.compile(
    r'\b(investigador(?:a|es)?|docente(?:s)?|profesor(?:a|es)?|expert[oa]s?|'
    r'especialista(?:s)?|rector(?:a)?|decan[oa]s?|cient[íi]fic[oa]s?|'
    r'acad[ée]mic[oa]s?)\b', re.I)
# La marca actúa frente al problema o lidera la acción: no es "solo citada".
_MARCA_ACTORA_PAT = re.compile(
    r'\b(ayud\w*|don[óo]|apoy[óo]|atiend\w*|socorr\w*|bec[óo]as?|propuso|propone|'
    r'articul[óo]|acompa[ñn]\w*|solidariz\w*|organiz\w*|convoc\w*|lider\w*|'
    r'present[óo]|lanz[óo]|inaugur\w*|firm[óo]|anunci\w*|realiz[óo]|impuls\w*|'
    r'entreg[óo])\b', re.I)


# v1.33: verbos de gestión para «sujeto de gestión» (los de _MARCA_ACTORA_PAT
# más nombramientos, convocatorias, aperturas e inversiones). Lista aparte
# para no ampliar las reglas que usan _marca_actora (tragedia).
_VERBOS_GESTION_PAT = re.compile(
    _MARCA_ACTORA_PAT.pattern[:-len(r')\b')] +
    r'|nombr\w*|design\w*|posesion\w*|abri[oó]|abre|abrir[aá]|habilit\w*|ofrec\w*|'
    r'implement\w*|invit\w*|radic\w*|destin\w*|invirti\w*|invierte|recuper\w*|'
    r'renov\w*|construy\w*|instal\w*|activ[oó]|habilitar[aá]|aplicar[aá]|ejecut\w*|'
    r'intervin\w*|interviene|desarticul\w*|captur\w*|dot[oó]|benefici\w*)\b', re.I)


def _marca_sujeto_de_gestion(texto: str, actores: Sequence[str]) -> bool:
    """v1.31: True si un actor de la marca va seguido, a lo sumo 4 palabras
    después, de un verbo de gestión (presentó, entregó, inauguró, anunció,
    lanzó, firmó…): la marca es quien ejecuta la acción, no una mención de
    paso. Más estricto que `_marca_actora` (ventana de 120 caracteres en
    ambos sentidos), porque aquí se usa para conservar un Positivo."""
    formas = [a for a in (actores or []) if a and len(a) >= 4]
    if not texto or not formas:
        return False
    mpat = '(?:' + '|'.join(re.escape(a) for a in sorted(formas, key=len, reverse=True)) + ')'
    verbo = _VERBOS_GESTION_PAT.pattern.replace('\\b(', '(', 1)
    pat = re.compile(r'\b' + mpat + r'\b(?:\s+\w+){0,4}?\s+' + verbo)
    # Por cláusula: la coma, el punto o el punto y coma cortan el sujeto
    # («Según datos de la Alcaldía, la empresa X inauguró…» no cuenta).
    for clausula in re.split(r'[,.;:!?()\n]+', ctrl(texto)):
        if pat.search(nz(clausula)):
            return True
    return False


def _experto_casa_citado(texto: str, actores: Sequence[str]) -> bool:
    """True si un actor de la marca aparece cerca (~100 caracteres) de un rol experto."""
    t = nz(texto)
    if not t:
        return False
    for m in _ROL_EXPERTO_PAT.finditer(t):
        ventana = t[max(0, m.start() - 100):m.end() + 100]
        if any(a in ventana for a in actores):
            return True
    return False


def _marca_actora(texto: str, actores: Sequence[str]) -> bool:
    """True si un actor de la marca aparece cerca (~120 caracteres) de un verbo de acción."""
    t = nz(texto)
    if not t:
        return False
    for m in _MARCA_ACTORA_PAT.finditer(t):
        ventana = t[max(0, m.start() - 120):m.end() + 120]
        if any(a in ventana for a in actores):
            return True
    return False


# La marca como autora del conocimiento: estudio, informe, investigación,
# encuesta, diagnóstico, documento, artículo o columna ELABORADO/PUBLICADO por
# ella. Criterio del usuario: gestiones, estudios y acciones propias = Positivo.
_AUTORIA_PROPIA_PAT = re.compile(
    r'(elaborad[oa] por|realizad[oa] por|estudio de|informe de|investigaci[óo]n de|'
    r'encuesta de|diagn[óo]stico de|documento de|art[íi]culo de|columna de|ponencia de|'
    r'publicad[oa] por|liderad[oa] por|coordinad[oa] por)', re.I)


# Marca mencionada como alma máter de alguien («su formación en la
# Universidad…», «egresado de…», «estudió en…»): lo que sigue («…donde
# participó…») es participación de la persona, no acción de la marca.
_ALMA_MATER_PAT = re.compile(
    r'formaci[oó]n|egresad[oa]s?|graduad[oa]s?|alma m[aá]ter|estudi[oó]\s+en', re.I)


def _mencion_biografica(oracion: str, actores: Sequence[str]) -> bool:
    """True si un actor aparece en la oración como alma máter de alguien.

    Evita que «recordó su formación en la Universidad Simón Bolívar, donde
    participó en…» suba a Positivo: quien participó fue la persona, no la marca
    (caso real Unisimón, v4.18). Solo cuenta si el actor va DESPUÉS de la marca
    biográfica («estudió en la Universidad»); «la Universidad estudió…» es
    acción propia y no se excluye. «estudio» como sustantivo («el estudio de
    la Universidad») tampoco cuenta: se exige «estudió en».
    """
    n = nz(oracion)
    m = _ALMA_MATER_PAT.search(n)
    if not m:
        return False
    return any(a in n[m.end():] for a in actores)


# Clases de evento asistencial: cualquiera de ellas en el texto indica un
# episodio de atención en salud (v4.20).
_CLASES_ASISTENCIALES = frozenset({'salud', 'nacimiento', 'cirugia'})


def _atencion_paciente_en_marca(texto: str, brand: str,
                               aliases: Sequence[str]) -> bool:
    """True si el texto describe la atención de un paciente en la marca.

    Señales (todas a nivel de grupo): un ancla de persona (el paciente,
    detectada en el texto, no configurada), vocabulario de evento de salud
    (las clases de dominio: hospitalización, UCI, pronóstico...) y la
    marca/alias como lugar de la atención («en/de/a la Fundación Santa Fe»,
    «en la Clínica Santa Fe»). Para clientes de salud, el episodio
    asistencial es contenido propio de la marca (v4.20): no es una mención
    incidental.
    """
    t = nz(texto or '')
    if not t:
        return False
    tokens_marca = _tokens_marca(brand, aliases)
    # Solo anclas multi-palabra: un sustantivo común capitalizado («Conversatorio»)
    # no es un paciente. Los nombres de una palabra («Gael») se resuelven por
    # la unificación por ancla del subtema, no aquí.
    if not _anclas_en(texto, tokens_marca):
        return False
    if not (_CLASES_ASISTENCIALES & _clases_de_texto(texto)):
        return False
    actores = [nz(x) for x in [brand] + list(aliases or [])
               if x and len(nz(x)) >= 4]
    sede = (r'(en|de|del|a|al|hacia)\s+(la\s+|el\s+)?'
            r'(cl[ií]nica|hospital|fundaci[oó]n|instituto|centro|sede)?\s*')
    return any(re.search(sede + re.escape(a) + r'(?=\W|$)', t)
               for a in actores)


def aplicar_guarda_positiva(grupos: Sequence[dict], etiquetas: Dict[int, dict],
                            brand: str, aliases: Sequence[str],
                            voceros: Sequence[str] = ()) -> List[int]:
    """Sube Neutro a Positivo solo cuando la marca es autora del hecho favorable.

    Evita el sesgo opuesto del modelo pequeño: una marca mencionada en una nota
    positiva no es automáticamente positiva. La ventana se evalúa por oración
    para que una marca al final de una frase no se convierta en sujeto de la
    siguiente.
    """
    actores = [nz(x) for x in [brand] + list(aliases or []) + list(voceros or [])
               if x and len(nz(x)) >= 4]
    if not actores:
        return []
    # Verbos de acción propia de la marca. Incluyen participios pasivos
    # («organizado por la Universidad…»): en pasiva el actor va después del
    # verbo, introducido por «por». El participio va primero en cada grupo
    # para que «organizado» no calce solo con «organiza».
    verbos = (r'entreg(?:ad[oa]s?|a|ó|aron|an)|inaugur(?:ad[oa]s?|a|ó|aron|an)|'
              r'constru(?:id[oa]s?|ye|yó|yeron|yen)|'
              r'pone en marcha|puso en marcha|lanza|lanzó|lanzad[oa]s?|'
              r'impulsa|impulsó|impulsad[oa]s?|aprueba|aprobó|aprobad[oa]s?|'
              r'destina|destinó|destinad[oa]s?|invierte|invirtió|invertid[oa]s?|'
              r'dona|donó|donad[oa]s?|respalda|respaldó|respaldad[oa]s?|'
              r'apoya|apoyó|apoyad[oa]s?|'
              r'capacita|capacitó|capacitad[oa]s?|organiza|organizó|organizad[oa]s?|'
              r'convoca|convocó|convocad[oa]s?|celebra|celebró|celebrad[oa]s?|'
              r'realiza|realizó|realizad[oa]s?|presenta|presentó|presentad[oa]s?|'
              r'anuncia|anunció|anunciad[oa]s?|publica|publicó|publicad[oa]s?|'
              r'socializa|socializó|socializad[oa]s?|'
              r'gan(?:a|ó|aron|ará|arán)|recib(?:e|ió|ieron|irá|irán)|ocup(?:a|ó|aron|ará|arán)|'
              r'abr(?:e|ió|irá|irán)|firm(?:a|ó|aron|ará|arán)|atend(?:e|ió|erá|erán)|'
              r'pone en servicio|habilita|habilitó|habilitad[oa]s?')
    eventos = r'(congreso|foro|feria|cumbre|seminario|jornada|conferencia|encuentro|festival|reuni[oó]n|reuniones|conversatorio)'
    peticion = re.compile(r'\b(pidió|pide|solicitó|solicita|exigió|exige|debería)\b', re.I)
    critica = re.compile(r'\b(denunci|cuestion|sancion|acus|incumpl|sobrecost|corrup|'
                         r'retras|paraliz|rechaz|investiga(?!ción|cion))\w*', re.I)
    corregidos = []
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or e.get('tono') != 'Neutro':
            continue
        texto = '%s. %s' % (g.get('titulo', ''), g.get('contexto') or g.get('texto', ''))
        # Crítica con respuesta de la marca: queda Neutro (la información se
        # equilibra). Esta guarda no la sube a Positivo aunque el vocero hable.
        if _critica_dirigida(texto, brand, _con_voceros(aliases, voceros)) and _respuesta_marca(texto, actores):
            continue
        # Excepción tragedia: experto de la casa solo citado como fuente en una
        # tragedia = Neutro. No bloquea la marca que actúa (dona, organiza…).
        tragedia_sin_accion = (bool(_TRAGEDIA_PAT.search(texto))
                                and not _marca_actora(texto, actores))
        # v4.20: atención a un paciente en la marca (ancla de persona + evento
        # de salud + marca como lugar de la atención). Para clientes de salud
        # el episodio asistencial es contenido propio: Positivo. No aplica en
        # tragedia sin acción ni con crítica dirigida a la marca.
        if (not tragedia_sin_accion
                and not _critica_dirigida(texto, brand, _con_voceros(aliases, voceros))
                and _atencion_paciente_en_marca(texto, brand, aliases)):
            e['tono'] = 'Positivo'
            corregidos.append(g.get('grupo'))
            continue
        for oracion in re.split(r'(?<=[.!?;:])\s+|\n+', ctrl(texto)):
            n = nz(oracion)
            if (not n or peticion.search(oracion) or critica.search(oracion) or
                    (re.search(r'(informe|estudio|alerta|cifra|panorama|diagnóstico|diagnostico)', oracion, re.I)
                     and not re.search(r'(obra|inversi|beca|premio|convenio|bloque|aula|colabor|particip|elabor|realiz|investig|intervenci|opini[oó]n|ponencia|publica|publicó|socializa|socializ)', oracion, re.I))):
                continue
            voceros_norm = [nz(v) for v in (voceros or []) if v]
            es_columna_vocero = bool(voceros_norm and any(v in n for v in voceros_norm)
                                     and (re.search(r'^\s*(por|de)\s+', oracion, re.I)
                                          or re.search(r'(columna|opini[oó]n|an[aá]lisis|intervenci[oó]n|art[ií]culo)', oracion, re.I)))
            if es_columna_vocero:
                e['tono'] = 'Positivo'
                corregidos.append(g.get('grupo'))
                break
            # Vocero o marca citado como fuente experta: verbo de habla cerca
            # del actor ("consideró el rector de la Universidad Simón Bolívar").
            # No aplica si la oración trae petición o crítica (ya filtradas
            # arriba): una declaración en contexto adverso no suma.
            m_habla = HABLA_PAT.search(n)
            if m_habla and not tragedia_sin_accion:
                ventana = n[max(0, m_habla.start() - 90):m_habla.end() + 70]
                if any(a in ventana for a in actores):
                    e['tono'] = 'Positivo'
                    corregidos.append(g.get('grupo'))
                    break
            if (not tragedia_sin_accion
                    and not _mencion_biografica(oracion, actores)
                    and re.search(r'(colaboraci[oó]n|colabor[oó]|participa|particip[oó]|coautor|coautora|'
                          r'intervenci[oó]n|vocero|vocera|'
                          r'fuente experta|ponencia|present[oó] una)', oracion, re.I)
                    and any(a in n for a in actores)) \
                    or (not tragedia_sin_accion
                        and _AUTORIA_PROPIA_PAT.search(oracion)
                        and any(a in n for a in actores)):
                e['tono'] = 'Positivo'
                corregidos.append(g.get('grupo'))
                break
            # Participación de la marca en reuniones/conversatorios/foros: es
            # Positivo (regla del cliente, 2026-09-22). Requiere verbo de
            # participación + nombre del evento + actor en la misma oración.
            # No aplica en tragedia sin acción de la marca (la regla tragedia
            # corre después y sigue mandando) ni toca Negativos.
            if (not tragedia_sin_accion
                    and not _mencion_biografica(oracion, actores)
                    and re.search(r'\b(participa|participó|participaron|participará|'
                                  r'asiste|asistió|asistieron|hizo parte|hace parte|'
                                  r'formó parte|tomó parte|estuvo presente|'
                                  r'interviene|intervino)\b', oracion, re.I)
                    and re.search(r'\b(reuni[oó]n|reuniones|conversatorio|'
                                  r'mesa de trabajo|mesa redonda|encuentro|'
                                  r'foro|congreso|seminario|jornada|panel|'
                                  r'simposio)\b', oracion, re.I)
                    and any(a in n for a in actores)):
                e['tono'] = 'Positivo'
                corregidos.append(g.get('grupo'))
                break
            # La marca/alias como SEDE del evento («realizado … en la Universidad»,
            # «se llevará a cabo en Unisimón», «un congreso … en la Universidad»).
            # Regla del cliente (2026-09-23): eventos en la marca/alias son
            # Positivo — la marca es anfitriona. No aplica en tragedia sin
            # acción de la marca ni en menciones biográficas («estudió en la
            # Universidad» no trae verbo de evento).
            if not tragedia_sin_accion and not _mencion_biografica(oracion, actores):
                m_sede = re.search(
                    r'\b((realiz|celebr|organiz|desarroll)(ad[oa]s?|ara|an|a|o|aron)|'
                    r'llev(ad[oa]s?|ara|a)\s+a\s+cabo|(tuvo|tiene|tendra)\s+lugar|'
                    r'congreso|foro|feria|cumbre|seminario|jornada|conferencia|'
                    r'(?<!\bme\s)encuentro|festival|reuni[oó]n|reuniones|conversatorio|simposio|panel)\b', n)
                if m_sede:
                    despues_sede = n[m_sede.end():m_sede.end() + 110]
                    # «realiza sus estudios en la Universidad» es formación de
                    # la persona, no un evento de la marca: se excluye.
                    if re.search(r'\b(estudios?|carrera|doctorado|maestr[íi]a|pregrado|tesis|curso)\b',
                                 despues_sede):
                        pass
                    elif any(re.search(r'\ben\s+(?:el\s+|la\s+|los\s+|las\s+)?'
                                       + re.escape(a) + r'(?=\W|$)', despues_sede)
                             for a in actores):
                        e['tono'] = 'Positivo'
                        corregidos.append(g.get('grupo'))
                        break
                else:
                    # v4.20: la marca como lugar del evento en construcción de
                    # sujeto («Serena del Mar vivió una gran fiesta deportiva»,
                    # «la Universidad fue sede del encuentro»): el evento
                    # ocurre EN la marca aunque la gramática la ponga como
                    # sujeto. Se exige sustantivo de evento + verbo de sede.
                    if (re.search(r'\b(fiesta|festejo|carrera|evento|espect[aá]culo|'
                                  r'concierto|encuentro|festival)\b', n)
                            and re.search(r'\b(vivi[oó]|vivieron|acogi[oó]|acogieron|'
                                          r'alberg[oó]|albergaron|fue\s+sede|'
                                          r'sirvi[oó]\s+de\s+sede)\b', n)
                            and any(a in n for a in actores)):
                        e['tono'] = 'Positivo'
                        corregidos.append(g.get('grupo'))
                        break
                # v4.20: alianza/convenio con la marca («alianza entre Morphy y
                # la Fundación…», «convenio con la Universidad…»): la marca es
                # parte del hecho, no mención incidental. Se excluye «de
                # acuerdo con» (atribución de fuente, no alianza).
                m_alianza = re.search(
                    r'\b(alianzas?|convenios?|pactos?|(?<!de\s)acuerdo)\b', n)
                if m_alianza and any(
                        re.search(r'\b(entre|con)\b.{0,80}?'
                                  + re.escape(a) + r'(?=\W|$)',
                                  n[m_alianza.end():m_alianza.end() + 120])
                        for a in actores):
                    e['tono'] = 'Positivo'
                    corregidos.append(g.get('grupo'))
                    break
            if re.search(r'\b(recib(?:ió|e|ieron)|atend(?:erá|ió|e))\b', oracion, re.I) and re.search(
                    r'(premio|acreditaci|reconocimiento|pacientes|benefici)', oracion, re.I):
                e['tono'] = 'Positivo'
                corregidos.append(g.get('grupo'))
                break
            for m in re.finditer(verbos, oracion, re.I):
                antes = nz(oracion[max(0, m.start() - 80):m.start()])
                despues = nz(oracion[m.end():m.end() + 110])
                actor_antes = any(a in antes for a in actores)
                # Pasiva con participio («organizado por la Universidad…»): el
                # actor va después del verbo, introducido por «por». Sin esto,
                # «El encuentro, organizado por la Universidad Simón Bolívar»
                # no subía a Positivo (caso real Unisimón, v4.18).
                actor_por = (not actor_antes and any(
                    re.search(r'\bpor\s+(?:el\s+|la\s+|los\s+|las\s+)?'
                              + re.escape(a) + r'(?=\W|$)', despues)
                    for a in actores))
                if actor_antes or actor_por:
                    # Verbos de organizar/realizar solo son positivos si hay un
                    # evento en la oración (puede estar antes del verbo, como en
                    # «El encuentro, organizado por la Universidad…»).
                    if re.search(r'organiz|convoc|realiz|celebr', m.group(0), re.I) and not re.search(eventos, antes + ' ' + despues):
                        continue
                    if re.search(r'anunci|present', m.group(0), re.I):
                        menciona_informe = bool(re.search(r'(informe|estudio|alerta|cifra|panorama|diagnóstico|diagnostico)', oracion, re.I))
                        autoria = bool(_AUTORIA_PROPIA_PAT.search(oracion))
                        if menciona_informe and not autoria and not any(a in n for a in actores):
                            continue
                        if (not re.search(r'(obra|inversi|programa|beca|sede|congreso|foro|feria|premio|convenio|bloque|aula|programa|paciente)', despues, re.I)
                                and not autoria):
                            continue
                    e['tono'] = 'Positivo'
                    corregidos.append(g.get('grupo'))
                    break
            if e.get('tono') == 'Positivo':
                break
    return corregidos


def aplicar_regla_tragedia(grupos: Sequence[dict], etiquetas: Dict[int, dict],
                           brand: str, aliases: Sequence[str],
                           voceros: Sequence[str] = ()) -> List[int]:
    """Tragedia con experto de la casa citado como fuente = Neutro.

    Baja Positivo a Neutro cuando la nota es una tragedia (muerte) y el
    experto/docente de la marca solo aparece citado como fuente, sin que la
    marca actúe frente al problema (ayudar, donar, organizar, proponer).
    No toca Negativos: un señalamiento dirigido se respeta.
    """
    actores = [nz(x) for x in [brand] + list(aliases or []) + list(voceros or [])
               if x and len(nz(x)) >= 4]
    if not actores:
        return []
    bajados = []
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or e.get('tono') != 'Positivo':
            continue
        texto = '%s. %s' % (g.get('titulo', ''), g.get('contexto') or g.get('texto', ''))
        if not _TRAGEDIA_PAT.search(texto):
            continue
        if _marca_actora(texto, actores):
            continue
        if _experto_casa_citado(texto, actores):
            e['tono'] = 'Neutro'
            bajados.append(g.get('grupo'))
    return bajados


_DECRETO_PAT = re.compile(r'\b(decreto|resoluci[óo]n|acuerdo|ordenanza)\b', re.IGNORECASE)
_CRITICA_DECRETO_STEMS = (
    'critic', 'cuestion', 'rechaz', 'denunc', 'acus', 'sancion', 'polemic',
    'inconform', 'protest', 'repudi', 'conden', 'irregular', 'corrup',
    'abus', 'neglig', 'fracas', 'fall', 'reclam', 'quej', 'demand',
    'escandal', 'tutel', 'incumpl', 'deficien', 'error', 'equivoc',
    'retras', 'señalam', 'reproch', 'censur', 'objec', 'vulner', 'amenaz',
    'carencia',
)


# ---------------------------------------------------------------------------
# v1.20 — Tono del distrito (solo Secretaría, flag tono_distrito_positivo).
# Hechos del distrito para bien sin críticas = Positivo; hecho bueno +
# crítica = Neutro; solo críticas (sin hecho bueno) = Negativo intacto.
# Lectura de decreto (respuesta del usuario 2026-11-01): con beneficio
# concreto + protagonismo, un decreto DE LA ALCALDÍA queda Positivo (el
# distrito levanta el Neutro de la regla decreto); un decreto que NO es
# de la alcaldía queda Neutro (el distrito no levanta; queda el Neutro
# de la regla decreto). Decretos sin beneficio siguen la regla decreto.
# "De alcaldía" = patrón de decreto + actor del perfil en ventana
# cercana (±80 caracteres), o frase explícita (decreto distrital / de
# la alcaldía / del alcalde). Si no se puede atribuir, se trata como NO
# de alcaldía. Duda documentada (no resuelta): un decreto no de alcaldía
# + beneficio + tono previo ya Positivo queda Positivo (la regla
# distrito no baja, solo no levanta); el Neutro forzado en ese caso
# sería una línea más.
# ---------------------------------------------------------------------------
# Verbos de acción propia: stems de aplicar_guarda_positiva (coincidencia
# por inicio de palabra) + acompañ-/facilit- (caso TransMilenio/Alcaldía
# 2026-11-01: "acompañará" y "facilitar" son beneficio aunque la guarda
# no liste esos verbos). 'abr' no está (colisiona con abril) ni 'gan'
# (demasiado corto); las frases de puesta en marcha/servicio van aparte.
_DISTRITO_VERBO_STEMS = (
    'entreg', 'inaugur', 'constru', 'lanz', 'impuls', 'aprob', 'destin',
    'invert', 'don', 'respald', 'apoy', 'capacit', 'organiz', 'convoc',
    'celebr', 'realiz', 'present', 'anunci', 'public', 'socializ',
    'recib', 'ocup', 'firm', 'atend', 'habilit',
    'acompan', 'facilit',
)
_DISTRITO_VERBO_FRASES = ('pone en marcha', 'puso en marcha', 'pone en servicio')
_DISTRITO_BENEFICIO_SUST = (
    'plantacion', 'siembra', 'arbol', 'reforestacion', 'iniciativa',
    'programa', 'proyecto', 'jornada', 'subsidio', 'parque', 'obra',
    'beneficio', 'acompanamiento',
)
_DISTRITO_BENEFICIO_FRASES = ('zona segura', 'zonas seguras')
_DISTRITO_CORRUPCION_STEMS = ('corrup', 'sobrecost', 'malvers', 'despilfarr', 'fraude')
_DISTRITO_ALCALDIA_FRASES = (
    'decreto distrital', 'de la alcaldia', 'del alcalde',
    'acuerdo distrital', 'resolucion distrital',
)


def _hecho_bueno_distrito(nt: str) -> bool:
    """True si el texto normalizado trae beneficio: verbo de acción propia
    (inicio de palabra), frase de puesta en marcha/servicio, sustantivo
    de beneficio (inicio de palabra) o frase de zona segura."""
    if any(f in nt for f in _DISTRITO_VERBO_FRASES + _DISTRITO_BENEFICIO_FRASES):
        return True
    if re.search(r'\b(?:' + '|'.join(_DISTRITO_VERBO_STEMS + _DISTRITO_BENEFICIO_SUST) + r')\w*', nt):
        return True
    return False


def _decreto_de_alcaldia(texto: str, actores) -> bool:
    """True si el patrón de decreto del texto es de la alcaldía: frase
    explícita, o actor del perfil en ventana cercana (±80) al patrón.
    El patrón se busca sobre el texto normalizado para que las
    posiciones coincidan con la ventana."""
    nt = nz(texto)
    if not _DECRETO_PAT.search(nt):
        return False
    if any(f in nt for f in _DISTRITO_ALCALDIA_FRASES):
        return True
    for m in _DECRETO_PAT.finditer(nt):
        ventana = nt[max(0, m.start() - 80): m.end() + 80]
        if any(a and a in ventana for a in actores):
            return True
    return False


def aplicar_regla_distrito(grupos, etiquetas, brand, aliases, voceros=()):
    """Tono del distrito (v1.20, solo con flag tono_distrito_positivo).

    Hecho del distrito para bien + protagonismo de la marca/alias/vocero:
    sin crítica dirigida ni corrupción -> Positivo (sube desde Neutro y,
    en este caso acotado, desde Negativo: un Negativo que sobrevivió a
    negativo_sin_blanco con hecho bueno y sin crítica dirigida es tono
    heredado de la noticia, no señalamiento); hecho bueno + crítica
    dirigida -> Neutro (baja desde Positivo o Negativo). Sin protagonismo
    o sin hecho bueno no se toca (ahí caen "solo críticas" y lo
    referencial). Se saltan los grupos con neutro_pegajoso (la tragedia
    manda). Con patrón de decreto sin atribuir a la alcaldía no se
    levanta a Positivo (queda el Neutro de la regla decreto).
    Devuelve los grupos corregidos.
    """
    actores = [nz(x) for x in [brand] + list(aliases or []) + list(voceros or [])
               if x and len(nz(x)) >= 4]
    if not actores:
        return []
    corregidos = []
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e:
            continue
        if (e.get('flags') or {}).get('neutro_pegajoso'):
            continue
        titulo = g.get('titulo') or ''
        texto = g.get('contexto') or g.get('texto') or ''
        if not _marca_protagonista(titulo, texto, actores):
            continue
        completo = '%s. %s' % (titulo, texto)
        nt = nz(completo)
        if not _hecho_bueno_distrito(nt):
            continue
        if _critica_dirigida(completo, brand, _con_voceros(aliases, voceros)):
            if e.get('tono') != 'Neutro':
                e['tono'] = 'Neutro'
                corregidos.append(g.get('grupo'))
            continue
        # Sin crítica: la corrupción bloquea la subida (no baja).
        if any(s in nt for s in _DISTRITO_CORRUPCION_STEMS):
            continue
        if e.get('tono') == 'Positivo':
            continue
        if _DECRETO_PAT.search(nt) and not _decreto_de_alcaldia(completo, actores):
            continue
        e['tono'] = 'Positivo'
        corregidos.append(g.get('grupo'))
    return corregidos

# Países (forma nz) cuyo nombre en el titular sitúa el hecho fuera de
# Colombia. Solo se usa para la guarda de homónimo extranjero: una
# Defensoría/Alcaldía de otro país no es el cliente.
_PAISES_EXTRANJEROS = {
    'mexico', 'guatemala', 'belice', 'honduras', 'el salvador', 'nicaragua',
    'costa rica', 'panama', 'cuba', 'republica dominicana', 'puerto rico',
    'venezuela', 'ecuador', 'peru', 'bolivia', 'brasil', 'paraguay',
    'chile', 'argentina', 'uruguay', 'espana', 'estados unidos', 'canada',
}


def _contiene_frase(toks, frase):
    """True si la frase (1+ tokens nz) aparece consecutiva en toks."""
    partes = (frase or '').split()
    n = len(partes)
    if n == 0:
        return False
    if n == 1:
        return partes[0] in toks
    return any(toks[k:k + n] == partes for k in range(len(toks) - n + 1))


# ============================================================================
# v1.27 Defensoría (2026-11-02): tono de las Alertas Tempranas (flag de
# perfil `tono_alertas_tempranas`). Criterio: depende de la nota.
#   - La Defensoría (o su vocera) emite, actualiza o advierte mediante una
#     Alerta Temprana: es su labor de prevención => Positivo.
#   - La alerta solo se cita como dato o antecedente => no se toca (lo
#     decide el modelo; normalmente Neutro).
#   - Crítica dirigida a la Defensoría o a su vocera => no se sube (el
#     Negativo del modelo se respeta).
# Que el hecho alertado sea grave (violencia, reclutamiento) o que otra
# entidad haya ignorado la alerta no es crítica a la Defensoría.
# ============================================================================
_ALERTA_TEMPRANA_PAT = re.compile(r'\balertas?\s+tempranas?\b')
_VERBOS_ALERTA = (r'(emiti\w*|emite\w*|expidi\w*|expide\w*|lanz\w*|public\w*|'
                  r'advirti\w*|advierte\w*|alert\w*|activ\w*|actualiz\w*|reiter\w*|'
                  r'present\w*|elev\w*|prend\w*)')


def _marca_emite_alerta(texto: str, actores) -> bool:
    """True si un actor de la marca es sujeto (≤4 palabras antes, misma
    cláusula) de un verbo de emitir/advertir/alertar."""
    formas = [a for a in (actores or []) if a and len(a) >= 2]
    if not texto or not formas:
        return False
    mpat = '(?:' + '|'.join(re.escape(a) for a in sorted(formas, key=len, reverse=True)) + ')'
    pat = re.compile(r'\b' + mpat + r'\b(?:\s+\w+){0,4}?\s+' + _VERBOS_ALERTA)
    for clausula in re.split(r'[,.;:!?()\n]+', ctrl(texto)):
        if pat.search(nz(clausula)):
            return True
    return False


_VERBOS_LABOR_DEFENSORIA = (
    r'(acompa[ñn]\w*|verific\w*|medi[oó]|media|mediar\w*|advirti\w*|advierte\w*|alert\w*|'
    r'denunci\w*|recomend\w*|present\w*|defend\w*|defiende|visit\w*|intervin\w*|interviene|'
    r'atend\w*|atiende|asesor\w*|orient\w*|exhort\w*|instal\w*|lider\w*|logr\w*|'
    r'gestion\w*|ayud\w*|protegi\w*|protege|document\w*|registr\w*|monitore\w*)')


def aplicar_regla_labor_positiva(grupos, etiquetas, brand, aliases, voceros=()):
    """v1.28 Defensoría (flag `tono_labor_positiva`): Neutro -> Positivo
    cuando la marca o su vocera es SUJETO de su labor (acompaña, verifica,
    advierte, denuncia vulneraciones, media, presenta un informe…) en la
    misma cláusula, sin crítica dirigida a ella. Criterio del perfil: la
    nota que destaca la labor de la Defensoría es Positiva. No toca Neutros
    pegajosos. Devuelve los grupos corregidos."""
    blancos = _con_voceros(aliases, voceros)
    actores = [nz(x) for x in [brand] + blancos if x and len(nz(x)) >= 4]
    if not actores:
        return []
    mpat = '(?:' + '|'.join(re.escape(a) for a in sorted(actores, key=len, reverse=True)) + ')'
    pat = re.compile(r'\b' + mpat + r'\b(?:\s+\w+){0,4}?\s+' + _VERBOS_LABOR_DEFENSORIA)
    corregidos = []
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or e.get('tono') != 'Neutro':
            continue
        if (e.get('flags') or {}).get('neutro_pegajoso'):
            continue
        texto = '%s. %s' % (g.get('titulo') or '', g.get('contexto') or g.get('texto') or '')
        if _marca_blanco_de_critica(texto, brand, blancos):
            continue
        if any(pat.search(nz(c)) for c in re.split(r'[,.;:!?()\n]+', ctrl(texto))) \
                or _marca_sujeto_de_gestion(texto, actores):
            e['tono'] = 'Positivo'
            corregidos.append(g.get('grupo'))
    return corregidos


def aplicar_regla_alerta_temprana(grupos, etiquetas, brand, aliases, voceros=()):
    """Sube a Positivo las notas en que la marca emite o advierte mediante
    una Alerta Temprana, sin crítica dirigida a ella. Devuelve los grupos
    corregidos."""
    blancos = _con_voceros(aliases, voceros)
    actores = [nz(x) for x in [brand] + blancos if x and len(nz(x)) >= 2]
    corregidos = []
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or e.get('tono') == 'Positivo':
            continue
        titulo = g.get('titulo') or ''
        texto = '%s. %s' % (titulo, g.get('contexto') or g.get('texto') or '')
        if not _ALERTA_TEMPRANA_PAT.search(nz(texto)):
            continue
        if not _marca_emite_alerta(texto, actores):
            continue
        if _marca_blanco_de_critica(texto, brand, blancos):
            continue
        e['tono'] = 'Positivo'
        corregidos.append(g.get('grupo'))
    return corregidos


def aplicar_regla_homonimo_extranjero(grupos, etiquetas, brand, aliases, voceros=()):
    """Homónimo extranjero = Neutro (regla general, 2026-11-02).

    Si el titular sitúa el hecho en otro país, la nota menciona la
    marca de forma genérica y no hay ningún ancla del cliente (vocero,
    Colombia, alias multi-palabra con lugar), la mención es la entidad
    homónima de ese país, no el cliente: el tono hacia el cliente es
    Neutro, ni Positivo ni Negativo. Caso real: 'Ecuador impone toque
    de queda...' con 'monitoreo de la Defensoría del Pueblo' en el
    contexto, sin Iris Marín ni Colombia — el Positivo no le pertenece
    a la Defensoría colombiana. Corre después de la auditoría Jev
    (que SOBRESCRIBE el tono) para corregir sus misses; no toca el
    subtema. Ante la duda no dispara: basta un ancla del cliente
    (vocero, 'Colombia', alias con lugar) para dejar el tono intacto.
    """
    cambios = 0
    marca_toks = set()
    for x in [brand] + list(aliases or []):
        marca_toks.update(w for w in words(nz(x or '')) if len(w) >= 3)
    vocero_toks = set()
    for v in (voceros or []):
        vocero_toks.update(w for w in words(nz(v or '')) if len(w) >= 4)
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or (e.get('tono') or '') not in ('Positivo', 'Negativo'):
            continue
        tit = str(g.get('titulo') or '')
        txt = ' '.join(str(g.get(k) or '') for k in ('texto', 'contexto'))
        toks_tit = words(nz(tit))
        if not any(_contiene_frase(toks_tit, p) for p in _PAISES_EXTRANJEROS):
            continue
        toks = words(nz(tit)) + words(nz(txt))
        toks_set = set(toks)
        if not (marca_toks & toks_set):
            continue
        if toks_set & {'colombia', 'colombiano', 'colombiana',
                       'colombianos', 'colombianas', 'bogota'}:
            continue
        if vocero_toks & toks_set:
            continue
        # Solo desambigua un alias multi-palabra si trae lugar propio
        # ('de Colombia', 'de Bogotá'): el nombre genérico de la marca
        # ('Defensoría del Pueblo') es justo el homónimo y nunca ancla.
        if any(len(nz(a or '').split()) >= 2
               and (set(nz(a or '').split()) & {'colombia', 'colombiano',
                                                'colombiana', 'bogota'})
               and _contiene_frase(toks, nz(a or ''))
               for a in list(aliases or []) + ([brand] if brand else [])):
            continue
        e['tono'] = 'Neutro'
        cambios += 1
    return cambios


def aplicar_regla_decreto(grupos, etiquetas):
    """Acto normativo sin crítica = Neutro (regla general, 2026-10-31).

    Un decreto, resolución, acuerdo u ordenanza que prohíbe, establece,
    fija, crea o regula algo es una actuación institucional neutra hacia
    la marca: si el tono quedó Negativo pero el texto no trae ninguna
    crítica dirigida, se baja a Neutro. Con crítica explícita (o léxico
    de falla/incumplimiento) se respeta el Negativo. No toca Positivos
    ni Neutros. Vale para cualquier cliente, no solo Secretaría.
    """
    bajados = []
    for g in grupos:
        e = etiquetas.get(g.get('grupo'))
        if not e or e.get('tono') != 'Negativo':
            continue
        texto = '%s. %s' % (g.get('titulo', ''), g.get('contexto') or g.get('texto', ''))
        if not _DECRETO_PAT.search(texto):
            continue
        if any(s in nz(texto) for s in _CRITICA_DECRETO_STEMS):
            continue
        e['tono'] = 'Neutro'
        bajados.append(g.get('grupo'))
    return bajados


# ---------------------------------------------------------------------------
# v4.23 — Prominencia de marca (métrica determinista, sin LLM)
# ---------------------------------------------------------------------------
# Columna "Prominencia" en el xlsx de resultados: mide la presencia de la
# marca en cada noticia contando menciones de la marca y sus alias — tal como
# el usuario los digitó en "Marca o Cliente Principal" y en
# "Alias o términos relacionados" (separados por coma o punto y coma) —
# en las columnas Título y CuerpoEs ("Resumen - Aclaracion" como respaldo).
#
# Es una búsqueda por palabras y similitudes: insensible a mayúsculas y
# tildes, y tolera variantes de separación ("santa fe" = "santa-fe" =
# "santafe"). No usa la API: es un conteo mecánico.
#
# Reglas (definidas por el usuario, 2026-09-24). Solo tres categorías:
#   - Exclusiva:   4 o más menciones en total; o marca en el Título con
#                  2 o más menciones en el cuerpo.
#   - Compartida:  2 o 3 menciones en total; o marca en el Título con 0-1
#                  menciones en el cuerpo (el titular solo no basta).
#   - Referencial: 0 o 1 menciones en total y sin presencia en el título.
# v4.24: si la noticia es un "comunicado de la marca" (su propia voz),
# 2 o más menciones bastan para Exclusiva.
# v4.25: en radio/TV (Aire, Cable, AM, FM, Radio, Televisión) el título lo
# pone un auditor, no el medio: para prominencia solo cuenta el contenido.
# Nota: "marca mencionada junto a otras marcas" (comparativos) no se puede
# detectar sin una lista de competidores; la banda de 2-3 menciones la cubre
# de forma mecánica.

# v4.25: en radio/TV el título lo pone el auditor, no el medio: para
# prominencia SOLO cuenta el contenido de la noticia (no el título).
# Se compara normalizado (sin tildes/mayúsculas); cubre tanto los valores
# crudos ("aire", "cable", "am", "fm") como los normalizados del pipeline
# ("radio", "televisión").
_TIPOS_MEDIO_TITULO_AUDITOR = frozenset({'aire', 'cable', 'am', 'fm', 'radio', 'television'})


def _titulo_no_es_del_medio(tipo_medio):
    """True si el Tipo de Medio es radio/TV: el título es del auditor."""
    return nz(tipo_medio or '') in _TIPOS_MEDIO_TITULO_AUDITOR


def _terminos_prominencia(brand, aliases):
    """Términos de marca/alias normalizados, sin duplicados ni ruido.

    Acepta aliases como lista o como texto separado por coma o punto y coma.
    El término más largo va primero para no contar dos veces
    ("fundación santa fe de bogotá" antes que "santa fe").
    """
    if isinstance(aliases, str):
        aliases = [a.strip() for a in re.split(r'[,;]', aliases) if a.strip()]
    terms = []
    for t in [brand] + list(aliases or []):
        n = nz(t)
        if len(n) >= 2 and n not in terms:
            terms.append(n)
    terms.sort(key=len, reverse=True)
    return terms


def _alternativas_terminos(terms):
    """Alternancia regex de los términos con separadores flexibles."""
    alts = []
    for t in terms:
        ws = t.split()
        alt = r'[\s\-]*'.join(re.escape(w) for w in ws) if len(ws) > 1 else re.escape(t)
        alts.append(alt)
    return '|'.join(alts)


def _patron_prominencia(terms):
    """Un solo regex de alternancia no solapada sobre texto normalizado."""
    if not terms:
        return None
    return re.compile(r'(?<!\w)(?:%s)(?!\w)' % _alternativas_terminos(terms))


def _patron_comunicado(terms):
    """Detecta "comunicado(s) de [la/el/los/las/del] <marca o alias>".

    v4.24: si la noticia ES un comunicado de la marca (su propia voz),
    basta con 2 menciones para ser Exclusiva.
    """
    if not terms:
        return None
    return re.compile(
        r'(?<!\w)comunicados?\s+de\s+(?:l[ao]s?\s+|del\s+)?(?:%s)(?!\w)'
        % _alternativas_terminos(terms))


def _tiene_comunicado_marca(titulo, cuerpo, patron_com):
    if patron_com is None:
        return False
    return bool(patron_com.search(nz('%s %s' % (titulo or '', cuerpo or ''))))


def contar_menciones_prominencia(texto, patron):
    """Ocurrencias no solapadas de los términos en el texto (0 si no hay)."""
    if patron is None:
        return 0
    return len(patron.findall(nz(texto or '')))


def clasificar_prominencia(n_titulo, n_cuerpo, comunicado_marca=False):
    """Etiqueta de prominencia a partir de los conteos de título y cuerpo.

    v4.24: si la noticia es un "comunicado de la marca" (su propia voz),
    2 o más menciones bastan para Exclusiva.
    """
    total = n_titulo + n_cuerpo
    if comunicado_marca and total >= 2:
        return 'Exclusiva'
    if n_titulo >= 1:
        # La marca está en el titular: es Exclusiva salvo que el cuerpo
        # apenas la mencione (0-1) — el titular solo no basta.
        return 'Exclusiva' if n_cuerpo >= 2 else 'Compartida'
    if total >= 4:
        return 'Exclusiva'
    if total >= 2:
        return 'Compartida'
    return 'Referencial'


def calcular_prominencia(titulo, cuerpo, brand, aliases=(), tipo_medio=''):
    """Prominencia de una noticia: 'Exclusiva' | 'Compartida' | 'Referencial'.

    v4.25: si el tipo de medio es radio/TV, el título lo puso un auditor
    (no el medio) y no cuenta: solo vale el contenido.
    """
    terms = _terminos_prominencia(brand, aliases)
    patron = _patron_prominencia(terms)
    if _titulo_no_es_del_medio(tipo_medio):
        titulo = ''
    n_tit = contar_menciones_prominencia(titulo, patron)
    n_cue = contar_menciones_prominencia(cuerpo, patron)
    com = _tiene_comunicado_marca(titulo, cuerpo, _patron_comunicado(terms))
    return clasificar_prominencia(n_tit, n_cue, comunicado_marca=com)


def aplicar_prominencia(rows, km, brand, aliases=()):
    """Agrega row['Prominencia'] a cada fila. Determinista, sin LLM."""
    terms = _terminos_prominencia(brand, aliases)
    patron = _patron_prominencia(terms)
    patron_com = _patron_comunicado(terms)
    k_tit = (km or {}).get('titulo', 'Título')
    k_cue = (km or {}).get('resumen', 'Resumen - Aclaracion')
    k_tipo = (km or {}).get('tipodemedio', 'Tipo de Medio')
    for r in rows:
        tit, cue = r.get(k_tit), r.get(k_cue)
        if _titulo_no_es_del_medio(r.get(k_tipo)):
            tit = ''  # v4.25: en radio/TV el título es del auditor
        n_tit = contar_menciones_prominencia(tit, patron)
        n_cue = contar_menciones_prominencia(cue, patron)
        com = _tiene_comunicado_marca(tit, cue, patron_com)
        r['Prominencia'] = clasificar_prominencia(n_tit, n_cue, comunicado_marca=com)
    return rows
