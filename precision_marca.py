# -*- coding: utf-8 -*-
"""v4.95 — Precisión de tono hacia la marca y de subtema por hecho.

Lleva al motor el criterio de las skills de revisión (Defensoría, Secretaría):

1. **La lectura manda en el tono.** Las reglas por palabras clave ya no
   cambian el tono que decidió el modelo: donde no coinciden, la nota va al
   auditor (`sugerencias_tono`). Solo se aplican si el auditor no respondió.
2. **El subtema es el hecho; el tono va aparte.** Dos notas del mismo hecho
   llevan el mismo subtema y cada una su tono, según cómo sale la marca.
3. **Consolidación por hecho** (`consolidar_hechos`), también con Claude
   Haiku y con agrupación estricta: une notas con otro titular y otro texto.
4. **El rótulo del modelo se respeta** (`restituir_rotulos`): un subtema bien
   formado no termina reemplazado por un recorte del cuerpo.
5. **Foto** y **Cont relacionado** (`tipo_mencion`): la marca solo aparece en
   un crédito de imagen o en el enlace a otra nota.

v4.96 — Los Neutros también se releen: `senales_tono` manda al auditor las
notas donde la marca podría recibir un reconocimiento, atender a alguien,
mostrar un resultado propio o quedar acusada sin respuesta. Nunca cambia un
tono por su cuenta. `aplicar_reglas_menciones` exige que la nota hable de la
empresa de su «Menciones - Empresa» (perfil: `reglas_menciones`).

v4.102 — Alias que solo valen en las filas de una empresa (`alias` en
`reglas_menciones`): «centro hospitalario» es el cliente en las notas de «Centro
Hosp. Serena del Mar», no en las de la Fundación en Bogotá.

v4.101 — El subtema nombra a quien es (`persona_equivocada`), lo que anuncia el
titular (`detalle_secundario`) y qué evento fue («Debate regional sobre…» no lo
dice); una nota de otro asunto que se coló en un caso vuelve a su subtema
(`reubicar_notas_ajenas`). El código solo sospecha: decide el modelo.

v4.100 — Un caso = un subtema: la reacción va con su caso (`unir_reaccion_con_su_
caso`) y un par suelto que separó el evaluador no impide unir dos subtemas
(`separados_por_mayoria`).

v4.99 — Evidencia literal también sobre el PKL de tono (`corregir_con_evidencia`):
la marca como punto de referencia de una obra o la suspensión de su servicio no
son Positivo. El subtema nombra a su protagonista (`protagonista_ausente`) y los
subtemas vecinos se comparan otra vez, de a pares (`unir_subtemas_vecinos`).
"""
from __future__ import annotations

import copy
import json
import re
from collections import Counter, defaultdict
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

TAM_BLOQUE_HECHOS = 60
TAM_VUELTA_FINAL = 120
TOPE_CONTEXTO_MODELO = 1800
SUB_FOTO, SUB_RELACIONADO, TONO_NO_APLICA = 'Foto', 'Cont relacionado', 'No aplica'


def _az():
    import analyzer_tono_tema as az
    return az


# ─── menciones de la marca en el texto ────────────────────────────────────

def _patron(terminos: Sequence[str]):
    az = _az()
    formas = sorted({az.nz(t) for t in terminos or [] if len(az.nz(t)) >= 2}, key=len, reverse=True)
    if not formas:
        return None
    return re.compile(r'(?<![a-z0-9])(?:' + '|'.join(re.escape(f) for f in formas) + r')(?![a-z0-9])')


def _oraciones(texto: str) -> List[str]:
    return [re.sub(r'\s+', ' ', o).strip()
            for o in re.split(r'(?<=[.!?…])\s+|\r?\n+', str(texto or '')) if o.strip()]


# «Santa Fe» (alias de la Fundación) en la tabla de titulares de la Liga.
_CLUB = re.compile(r'\b(?:futbol\w*|exfutbolista|liga|betplay|copa|campin|estadio|clubes|club|win sports|goles|gol'
                   r'|hinchas?|hinchada|torneo|campeonato|semifinal|cuadrangular\w*|atletico|deportivo|director tecnico)\b')


# Clubes cuyo nombre corto coincide con el de empresas y entidades.
_NOMBRES_DE_CLUB = frozenset((
    'santa fe', 'santafe', 'nacional', 'atletico nacional', 'america', 'america de cali', 'millonarios', 'junior',
    'medellin', 'tolima', 'deportes tolima', 'bucaramanga', 'cali', 'deportivo cali', 'once caldas', 'pereira',
    'pasto', 'envigado', 'equidad', 'la equidad', 'fortaleza', 'alianza', 'patriotas', 'aguilas', 'llaneros',
    'cucuta', 'huila', 'quindio', 'magdalena', 'union magdalena', 'jaguares'))


def oraciones_de_marca(oraciones: Sequence[str], terminos: Sequence[str]) -> List[str]:
    """Las oraciones que nombran a la marca. Un alias que también es el nombre de
    un club («Santa Fe», de la Fundación Santa Fe) no cuenta si la oración habla
    de fútbol y el texto nombra a la marca completa en otra parte. Si el cliente
    es el club (su nombre completo sale en oraciones de fútbol), no se filtra."""
    az = _az()
    pat = _patron(terminos)
    if not pat:
        return []
    hits = [(o, az.nz(o)) for o in oraciones if pat.search(az.nz(o))]
    formas = {az.nz(t) for t in terminos or [] if len(az.nz(t)) >= 2}
    completas = [f for f in formas if f not in _NOMBRES_DE_CLUB or not az._forma_corta_ambigua(f, formas)]
    if len(completas) == len(formas):
        return [o for o, _n in hits]
    pc = _patron(completas)
    propias = [n for _o, n in hits if pc and pc.search(n)]
    if not propias or any(_CLUB.search(n) for n in propias):
        return [o for o, _n in hits]
    return [o for o, n in hits if pc.search(n) or not _CLUB.search(n)]


_DEPENDE = re.compile(
    r'^(?:"|«|“)?\s*(?:la entidad|el organismo|el ente|la instituci[oó]n|la funcionaria|el funcionario|'
    r'el mandatario|la administraci[oó]n|ella|adem[aá]s|tambi[eé]n|asimismo|as[ií] mismo|sin embargo|'
    r'no obstante|por su parte|en respuesta|al respecto)\b', re.I)
# «…un reconocimiento a las entidades aliadas. Entre ellas estuvieron X y la marca.»
_LISTA = re.compile(r'^\W*entre\s+(?:ellas|ellos|estas|estos|las|los)\b', re.I)


def contexto_para_modelo(contexto: str, texto: str, terminos: Sequence[str],
                         tope: int = TOPE_CONTEXTO_MODELO, primero: Sequence[str] = ()) -> str:
    """Contexto analizado + TODAS las demás oraciones donde sale la marca (y
    la siguiente, si depende de ella). La columna «Contexto analizado» se
    corta a pocas oraciones: una crítica a la marca más abajo no llegaba al
    modelo. Si no cabe todo, entran primero las que traen crítica, luego las
    que nombran a `primero` (la entidad exacta que se mide) y las que traen
    una señal de tono."""
    az = _az()
    contexto = str(contexto or '').strip()
    pat = _patron(terminos)
    if not pat:
        return contexto
    ors = _oraciones(texto)
    ya = az.nz(contexto)
    de_marca = set(oraciones_de_marca(ors, terminos))
    extra: List[Tuple[int, str]] = []
    for k, o in enumerate(ors):
        propia = o in de_marca
        sigue = k > 0 and _DEPENDE.match(o) and ors[k - 1] in de_marca
        n = az.nz(o)
        anuncia = k + 1 < len(ors) and _LISTA.match(ors[k + 1]) and ors[k + 1] in de_marca
        if (propia or sigue or anuncia) and n and n not in ya:
            ya += ' ' + n
            extra.append((k, o))
    libre = tope - len(contexto)
    elegidas = []
    foco = _patron(primero)

    def _peso(x):
        n = az.nz(x[1])
        return (not az.CRITICA_PAT.search(x[1]), not (foco and foco.search(n)),
                not any(p.search(n) for p in _SENALES_FAVOR), x[0])

    for k, o in sorted(extra, key=_peso):
        if len(o) + 5 <= libre:
            elegidas.append((k, o))
            libre -= len(o) + 5
    return ' […] '.join([x for x in [contexto] if x] + [o for _k, o in sorted(elegidas)])


_CREDITO = re.compile(
    r'^\W*(?:[^\s:]+\s+){0,4}?(?:(?:fotos?|fotograf[ií]as?|cr[eé]ditos?|im[aá]genes|imagen|cortes[ií]a|'
    r'captura de (?:video|pantalla))\s*(?::|\||/|-|–|cortes[ií]a)|cortes[ií]a\s+(?:de\s+)?)\s*', re.I)
_ENLACE = re.compile(
    r'^\W*(?:lea|lee|vea|mira|mire|consulte|conozca|escuche)\s+(?:tambi[eé]n|adem[aá]s|m[aá]s|aqu[ií])\b'
    r'|^\W*(?:lea|lee|vea)\s*:'
    r'|^\W*(?:adem[aá]s|tambi[eé]n)[,\s]+(?:lea|lee|vea)\b'
    r'|^\W*(?:le|te|les)\s+(?:puede|podr[ií]a|recomendamos|sugerimos)\b(?:\s+interesar)?'
    r'|^\W*(?:puede|podr[ií]a)\s+(?:interesarle|interesarte)'
    r'|^\W*(?:noticias?|notas?|contenidos?|art[ií]culos?)\s+(?:relacionad[oa]s?|recomendad[oa]s?)'
    r'|^\W*(?:relacionad[oa]s?|recomendad[oa]s?|en otras noticias|m[aá]s noticias|siga leyendo)\s*(?::|$)', re.I)


def tipo_mencion(titulo: str, textos: Sequence[str], terminos: Sequence[str]) -> Optional[str]:
    """'foto' si la marca solo sale en créditos de imagen; 'relacionado' si
    solo sale en el titular o enlace a otra nota; None en cualquier otro caso
    (mención dentro del contenido, sin mención, o duda)."""
    az = _az()
    pat = _patron(terminos)
    if not pat or pat.search(az.nz(titulo)):
        return None
    hallados: Set[str] = set()
    for texto in textos:
        etiqueta_antes = False
        for o in _oraciones(texto):
            m = _ENLACE.search(o)
            solo_etiqueta = bool(m) and len(o[m.end():].split()) < 3
            if pat.search(az.nz(o)):
                sin_par = re.sub(r'\(([^()]{2,80})\)\W*$', '', o)
                # «Lea : <titular con la marca> <cuerpo sin punto en medio>»
                hasta = len(az.nz(o)[:[x.end() for x in pat.finditer(az.nz(o))][-1]].split())
                if (m or etiqueta_antes) and (len(o.split()) <= 40 or m and hasta <= 25):
                    hallados.add('relacionado')
                elif _CREDITO.search(o) and len(pat.sub(' ', az.nz(o[_CREDITO.search(o).end():])).split()) <= 6:
                    hallados.add('foto')
                elif sin_par != o and not pat.search(az.nz(sin_par)) and len(o.split()) <= 30 \
                        and _solo_termino(o[len(sin_par):], pat):
                    hallados.add('foto')
                else:
                    return None
            etiqueta_antes = solo_etiqueta
    if not hallados:
        return None
    return 'foto' if 'foto' in hallados else 'relacionado'


def _solo_termino(parentesis: str, pat) -> bool:
    """«(Alcaldía de Bogotá)», «(Foto: Alcaldía Mayor de Bogotá)»."""
    resto = pat.sub(' ', _az().nz(parentesis))
    return not [w for w in re.findall(r'[a-z]+', resto) if w not in
                ('foto', 'fotos', 'cortesia', 'credito', 'imagen', 'de', 'la', 'del', 'mayor', 'bogota')]


def aplicar_tipo_mencion(rows: List[dict], km: dict, terminos: Sequence[str],
                         con_tema: bool = False) -> Dict[str, int]:
    """Foto => Neutro / Foto. Solo enlace a otra nota => No aplica / Cont relacionado."""
    az = _az()
    out = {'foto': 0, 'relacionado': 0}
    for r in rows:
        if r.get('is_duplicate'):
            continue
        textos = list(dict.fromkeys(str(r.get(c) or '') for c in
                                    (km.get('resumen', 'Resumen - Aclaracion'), 'Resumen - Aclaracion', 'CuerpoEs')))
        t = tipo_mencion(az._titulo_fila(r, km), textos, terminos)
        if not t:
            continue
        out[t] += 1
        r['Tono_IA'] = 'Neutro' if t == 'foto' else TONO_NO_APLICA
        r['Subtema_IA'] = SUB_FOTO if t == 'foto' else SUB_RELACIONADO
        if con_tema:
            r['Tema_IA'] = '-'
        if str(r.get('TIPO') or '').strip(' -'):
            r['TIPO'] = 'Información general' if t == 'foto' else '-'
            r['GÉNERO'] = 'Noticia' if t == 'foto' else '-'
    return out


# ─── subtemas fijos del perfil ────────────────────────────────────────────

_EMITE = re.compile(
    r'\b(?:emit\w*|expid\w*|public\w*|lanz\w*|actualiz\w*|present\w*|elev\w*|activ\w*)\s+(?:\w+\s+){0,3}?__F__'
    r'|\b(?:mediante|a traves de|segun|con|en)\s+(?:la|una|su|esta)\s+(?:\w+\s+)?__F__'
    r'|__F__\s+(?:de inminencia\s+)?(?:(?:n|no|nro|numero)\s+)?\d{1,3}\b')


def regla_fija_aplica(regla: dict, texto: str, actual: str = '', titulos: Sequence[str] = ()) -> bool:
    """¿El subtema fijo corresponde a la nota? Con `"modo": "emite"` no basta
    con que la frase aparezca: la marca debe emitirla o advertir con ella
    («emitió la Alerta Temprana 031», «mediante la Alerta Temprana 027»), el
    titular debe empezar por ella o el modelo debe haberla puesto como
    subtema. «La Corte ordena incluir las alertas tempranas…» no cuenta."""
    az = _az()
    frase = str((regla or {}).get('contiene') or '').strip()
    if not frase:
        return False
    if str((regla or {}).get('modo') or '').strip().lower() != 'emite':
        return az._frase_contigua(frase, texto) or az._frase_contigua(frase, actual)
    f = r'\s+'.join(re.escape(w) + r'(?:s|es)?' for w in az.nz(frase).split())
    if re.match(r'(?:\W*(?:nueva|una|la)\s+)?' + f + r'\b', az.nz(actual)) \
            or any(re.match(f + r'\b', az.nz(t)) for t in titulos):
        return True
    return bool(re.search(_EMITE.pattern.replace('__F__', '(?:' + f + ')'), az.nz(texto)))


def guia_rotulos(rotulos: Sequence[dict]) -> str:
    """Rótulos fijos que decide el modelo («Entorno Gustavo Petro»)."""
    return '\n'.join(
        'Rótulo fijo: el sub_tema es EXACTAMENTE "%s"%s cuando %s.'
        % (r['subtema'], ' y el tono %s' % r['tono'] if r.get('tono') else '', str(r['cuando']).strip(' .'))
        for r in rotulos or [] if isinstance(r, dict) and r.get('subtema') and r.get('cuando'))


def grupos_con_rotulo_fijo(etiquetas: Dict[int, dict], rotulos: Sequence[dict]) -> Dict[int, dict]:
    nz = _az().nz
    por = {nz(r['subtema']): r for r in rotulos or [] if isinstance(r, dict) and r.get('subtema')}
    return {g: por[nz((e or {}).get('sub_tema') or '')] for g, e in etiquetas.items()
            if nz((e or {}).get('sub_tema') or '') in por}


# ─── tono: las reglas avisan, la lectura decide ───────────────────────────

def sugerencias_tono(grupos: Sequence[dict], etiquetas: Dict[int, dict], cfg: dict) -> Dict[int, str]:
    """{grupo: tono} donde las reglas por palabras clave darían otro tono.
    Corre sobre una copia: no cambia `etiquetas`."""
    az = _az()
    et = copy.deepcopy(etiquetas)
    b, al, vo = cfg.get('brand') or '', list(cfg.get('aliases') or []), list(cfg.get('voceros') or [])
    pegajosos: Set[int] = set()
    for regla in (az.aplicar_guarda_tono, az.aplicar_regla_critica_con_respuesta,
                  az.aplicar_regla_negativo_sin_blanco):
        pegajosos |= set(regla(grupos, et, b, al, voceros=vo) or ())
    az.aplicar_guarda_positiva(grupos, et, b, al, voceros=vo)
    for regla in (az.aplicar_regla_tragedia, az.aplicar_regla_positivo_incidental):
        pegajosos |= set(regla(grupos, et, b, al, voceros=vo) or ())
    for g in pegajosos:
        if g in et:
            et[g].setdefault('flags', {})['neutro_pegajoso'] = True
    az.aplicar_regla_decreto(grupos, et)
    for flag, regla in (('tono_distrito_positivo', az.aplicar_regla_distrito),
                        ('tono_labor_positiva', az.aplicar_regla_labor_positiva),
                        ('tono_alertas_tempranas', az.aplicar_regla_alerta_temprana)):
        if cfg.get(flag):
            regla(grupos, et, b, al, voceros=vo)
    az.aplicar_regla_homonimo_extranjero(grupos, et, b, al, voceros=vo)
    return {g: e.get('tono') for g, e in et.items()
            if e.get('tono') in az.TONOS and e.get('tono') != (etiquetas.get(g) or {}).get('tono')}


def motivo_alarma(tono: str) -> str:
    return ('una regla automática por palabras clave sugiere %s: puede estar equivocada; relee el '
            'contexto y decide por lo que la nota dice del cliente' % tono)


# Sobre texto normalizado (sin tildes, en minúsculas). Solo sirven para pedir
# otra lectura: aquí un falso positivo cuesta una fila más en el auditor.
_RECONOCE = re.compile(r'\b(?:reconoci(?:do|da|dos|das|o|eron|miento|mientos)|galardon\w*|premi(?:o|os|ada|ado|adas|ados|aron)'
                       r'|exalt\w+|homenaje\w*|distincion\w*|condecor\w+|elogi\w+|agradec\w+)\b')
_ATIENDE = re.compile(r'\b(?:recibid|aceptad|acogid|atendid|salvad)[oa]s?\s+(?:en|por)\b|\bmejores manos\b'
                      r'|\b(?:recibio|acepto|acogio|atendio|acompan(?:o|ara)|salvo)\s+(?:a|al|la|el)\b')
_RESULTADO = re.compile(r'\b(?:inaugur\w+|ampli(?:o|ara|acion|aciones)|abri(?:o|ra)|lanz(?:o|ara)|estren(?:o|a|ara)'
                        r'|en alianza con|acredit\w+|certific(?:o|ada|ado|acion))\b')
_CARGO = (r'(?:gerente|director\w*|jef[ea]|president\w*|rector\w*|doctor\w*|medic\w*|especialista|vocer\w*'
          r'|investigador\w*|lider)')
_SENALES_FAVOR = (_RECONOCE, _ATIENDE, _RESULTADO)
_ACUSA = re.compile(
    r'\bno\s+(?:\w+\s+){0,2}?(?:aparec\w+|entreg\w+|inform\w+|respond\w+|explic\w+|atend\w+|adjunt\w+|report\w+)'
    r'|\b(?:omiti\w+|omision\w*|ocult\w+|negligen\w+|se nego|nego la atencion|perdi(?:o|eron) (?:el|la|los|las)'
    r'|mala atencion|guardo silencio|quejas?|reproch\w+)\b')


# La marca como punto del mapa: «el sector ubicado frente a la Fundación X».
_ART = r'\s+(?:la\s+|el\s+|los\s+|las\s+)?'
_JUNTO_AL_LUGAR = re.compile(
    r'\b(?:frente\s+(?:a|al)|cerca\s+(?:de|del)|al\s+lado\s+(?:de|del)|diagonal\s+(?:a|al)|contigu[oa]s?\s+(?:a|al)'
    r'|detras\s+(?:de|del)|a\s+la\s+altura\s+(?:de|del)|a\s+espaldas\s+(?:de|del)|alrededor(?:es)?\s+(?:de|del)'
    r'|inmediaciones\s+(?:de|del))' + _ART + r'__TIPO__$')
_ZONA_DE = re.compile(r'\b(?:sector|area|zona|tramo|espacio|esquina|costado|cuadra|paradero|estacion|puente|corredor|separador)'
                      r'\s+(?:de|del|correspondiente\s+(?:a|al)|aledan[oa]\s+(?:a|al))' + _ART + r'__TIPO__$')
_VIA = re.compile(r'\b(?:carril\w*|calles?|carreras?|avenida|obras?|tramos?|vial\w*|via|vias|movilidad|puente\w*|peaton\w*'
                  r'|ciclorruta\w*|andenes|transito|trancon\w*|transmilenio|idu|troncal|desvios?|espacio publico)\b')
_SERVICIO = r'(?:atencion(?:es)?|servicios?|urgencias|consultas?|sedes?|pacientes|afiliados|usuarios|cirugias|hospitalizacion|citas)'
_SUSPENDE = (r'(?:suspend\w+|suspension\s+(?:de|del)|cierre\s+(?:de|del)|cerr(?:o|ara|aron|aran)|restring\w+'
             r'|dej(?:o|ara|aran|aron)\s+de\s+(?:prestar|atender|recibir)|no\s+(?:recibira|atendera|prestara)n?)'
             r'(?:\s+\w+){0,4}?\s+' + _SERVICIO + r'\b')


def mencion_de_lugar(titulo: str, textos: Sequence[str], terminos: Sequence[str]) -> str:
    """La oración, si TODAS las menciones de la marca la usan como punto de
    referencia en el mapa; '' si alguna dice otra cosa. Nadie evalúa a una
    clínica porque habiliten un carril frente a ella."""
    az = _az()
    pat = _patron(terminos)
    if not pat:
        return ''
    lugar = re.compile(_JUNTO_AL_LUGAR.pattern.replace('__TIPO__', _TIPO))
    zona = re.compile(_ZONA_DE.pattern.replace('__TIPO__', _TIPO))
    primera = ''
    for texto in [titulo] + list(textos):
        for o in oraciones_de_marca(_oraciones(texto), terminos):
            n = az.nz(o)
            for m in pat.finditer(n):
                antes = n[:m.start()]
                if not (lugar.search(antes) or zona.search(antes) and _VIA.search(n)):
                    return ''
            primera = primera or o
    return primera


def suspende_servicio(textos: Sequence[str], terminos: Sequence[str]) -> str:
    """La oración donde la MARCA suspende, cierra o deja de prestar un servicio."""
    az = _az()
    pat = _patron(terminos)
    if not pat:
        return ''
    propia = re.compile(pat.pattern + r'(?P<medio>[^.;]{0,170}?)\b' + _SUSPENDE)
    for texto in textos:
        for o in _oraciones(texto):
            m = propia.search(az.nz(o))
            if m and not re.search(r'\b(?:donde|quien|mientras|luego de que|despues de que|evit\w+|tras)\b', m.group('medio')):
                return o
    return ''


def senales_tono(textos: Sequence[str], terminos: Sequence[str], tono: str) -> str:
    """Motivo para releer una nota según lo que dice JUNTO a la marca, o ''.
    Las listas («Entre ellas estuvieron…») se leen con la oración anterior y
    las acusaciones, también con la siguiente («ese reporte no apareció…»)."""
    az = _az()
    pat = _patron(terminos)
    if not pat:
        return ''
    motivos: List[str] = []

    def _pon(m):
        if m not in motivos:
            motivos.append(m)

    formas = pat.pattern
    cargo = re.compile(_CARGO + r'\b[^.;]{0,90}?' + formas)
    if tono != 'Negativo' and suspende_servicio(textos, terminos):
        _pon('el cliente suspende, cierra o deja de prestar un servicio: no es gestion a favor. Si la nota muestra el '
             'daño a los usuarios es afectacion (Negativo); si explica la causa o culpa a un tercero, equilibrada (Neutro)')
    for texto in textos:
        ors = [o for parte in str(texto or '').split('[…]') for o in _oraciones(parte)]
        ns = [az.nz(o) for o in ors]
        for k, n in enumerate(ns):
            if not pat.search(n):
                continue
            if tono != 'Positivo':
                junto = (ns[k - 1] + ' ' if k and _LISTA.match(ors[k]) else '') + n
                if _RECONOCE.search(junto):
                    _pon('la nota podría reconocer, premiar o agradecer al cliente: si el reconocimiento '
                         'es para él, aunque lo comparta con otros, es logro (Positivo)')
                if _ATIENDE.search(n):
                    _pon('el cliente podría estar recibiendo o atendiendo a alguien: si resuelve el caso es '
                         'gestion (Positivo); si solo es el lugar donde ocurrió algo, referencial')
                if _RESULTADO.search(n) or cargo.search(n):
                    _pon('la nota podría mostrar un resultado, servicio o vocero del cliente: si es suyo, es '
                         'gestion o logro (Positivo), aunque ocupe poco espacio')
            if tono != 'Negativo' and _ACUSA.search(n + ' ' + (ns[k + 1] if k + 1 < len(ns) else '')):
                _pon('podría haber una acusación u omisión atribuida al cliente: si recae en él y la nota no '
                     'trae su respuesta, es critica (Negativo); si recae en otro, referencial')
    return '; '.join(motivos)


# Quién recibe y quién solo está cerca: «fue reconocido POR la marca», «premio
# entregado EN la marca» no son reconocimientos a la marca.
_DISTINCION = r'(?:reconocimientos?|premios?|galardon(?:es)?|homenajes?|distincion(?:es)?|condecoracion(?:es)?|medallas?)'
_HONRADO = (r'(?:reconocid[oa]s?|galardonad[oa]s?|premiad[oa]s?|exaltad[oa]s?|homenajead[oa]s?|condecorad[oa]s?'
            r'|distinguid[oa]s?)')
# El alias puede venir tras el tipo de entidad: «en la Clínica <alias>».
_TIPO = r'(?:(?:hospital|clinica|centro|fundacion|universidad|empresa|sede|alcaldia|secretaria|instituto)\s+(?:\w+\s+)?(?:de\s+|del\s+)?)?'
_NO_ES_PARA = re.compile(r'(?:\b(?:por|en|de|del|desde|con|ante|para|segun|junto a|sin)\s+(?:el\s+|la\s+|los\s+|las\s+)?' + _TIPO + r')$')
_ADVERSO = re.compile(r'\b(?:no|nunca|sin|pese a|pero|perdio|retir\w+|devolv\w+|critic\w+|denunci\w+|cuestion\w+'
                      r'|polemic\w+|rechaz\w+)\b')


def reconocimiento_explicito(textos: Sequence[str], terminos: Sequence[str]) -> str:
    """La oración donde el texto dice, sin interpretación, que la MARCA recibe
    un reconocimiento, premio u homenaje (sola o en una lista), o ''."""
    az = _az()
    pat = _patron(terminos)
    if not pat:
        return ''
    recibe = re.compile(r'\b(?:recibi(?:o|eron|ran?)|gan(?:o|aron)|obtuv(?:o|ieron))\s+(?:\w+\s+){0,3}?' + _DISTINCION + r'\b')
    pasiva = re.compile(r'\b(?:fue(?:ron)?|sera|seran|ha sido|han sido|resulto|resultaron)\s+(?:\w+\s+){0,2}?' + _HONRADO + r'\b')
    entrega = re.compile(r'\b' + _DISTINCION + r'\s+(?:\w+\s+){0,2}?(?:a|al)\s')
    for texto in textos:
        ors = [o for parte in str(texto or '').split('[…]') for o in _oraciones(parte)]
        ns = [az.nz(o) for o in ors]
        for k, n in enumerate(ns):
            menciones = [m for m in pat.finditer(n) if not _NO_ES_PARA.search(n[:m.start()])]
            if not menciones or _ADVERSO.search(n):
                continue
            # «…reconocimiento a las entidades. Entre ellas estuvieron X y la marca»
            if k and _LISTA.match(ors[k]) and entrega.search(ns[k - 1]) and not _ADVERSO.search(ns[k - 1]):
                return ors[k - 1] + ' ' + ors[k]
            for m in menciones:
                antes, despues = n[:m.start()], n[m.end():]
                v = recibe.search(despues) or pasiva.search(despues)
                # Sujeto: la marca va antes del verbo y nadie más se mete en medio.
                if v and not re.search(r'\b(?:donde|que|quien|cuyo|cuya|mientras|cuando)\b', despues[:v.start()]):
                    return ors[k]
                # «Fueron reconocidos X, Y y la marca»; «reconocimientos a X, entre ellas la marca»
                for v in list(pasiva.finditer(antes)) + list(entrega.finditer(antes)):
                    medio = antes[v.end():]
                    if len(medio) <= 260 and not re.search(
                            r'\b(?:donde|quien|mientras|cuando|asisti\w+|particip\w+|acompan\w+|explic\w+|dijo)\b', medio):
                        return ors[k]
    return ''


_ESPERA = re.compile(r'\b(?:remision(?:es)?|sin recibir|sin confirmacion|sin lograr|solicitudes|gestionad\w+|negad\w+'
                     r'|denuncia (?:difundida|publica)|llamado de)\b')
_LUTO = re.compile(r'\b(?:muert\w*|muri\w+|fallec\w+|asesin\w+|atentad\w*|homicid\w*|magnicidi\w*|escoltas|armad[oa]s)\b')


def accion_explicita(textos: Sequence[str], terminos: Sequence[str]) -> str:
    """La oración donde la MARCA, dicho sin rodeos: recibe a un paciente o
    usuario que nadie recibía; inaugura, abre o amplía algo suyo; su directivo
    anuncia un resultado propio; o el usuario valora su atención («ya está en las
    mejores manos»). '' si no, si hay una muerte o si suspende un servicio."""
    az = _az()
    pat = _patron(terminos)
    if not pat:
        return ''
    formas = pat.pattern
    acoge = re.compile(r'\b(?:recibid|aceptad|acogid)[oa]s?\s+(?:en|por)\s+(?:el\s+|la\s+)?' + _TIPO + formas)
    propio = re.compile(formas + r'(?:[^.;]{0,90}?\bque)?(?:\s+(?:este ano|hoy|ayer|ya|tambien|recientemente))?\s+'
                        r'(?:inauguro|abrio|estreno|amplio|habilito|puso en (?:marcha|servicio))\s+(?:su|sus|un|una|el|la|los|las|nuev[oa]s?)\b')
    directivo = re.compile(r'\b(?:gerente|director(?:a)?(?: general| medic[oa]| ejecutiv[oa])?|president[ea]|rector(?:a)?)\s+'
                           r'(?:de\s+la|del|de)\s+' + _TIPO + formas + r'\W{0,3}(?:\w+\W+){0,4}?(?:revelo|anuncio|presento)\b')
    valora = re.compile(formas + r'[^.;]{0,120}\b(?:mejores|buenas|excelentes)\s+manos\b')
    if suspende_servicio(textos, terminos):
        return ''
    for texto in textos:
        todo = az.nz(texto)
        for o in _oraciones(texto):
            n = az.nz(o)
            if not pat.search(n) or _LUTO.search(n) or az.CRITICA_PAT.search(o) and not acoge.search(n):
                continue
            if (acoge.search(n) and _ESPERA.search(todo)) or propio.search(n) or directivo.search(n) or valora.search(n):
                return o
    return ''


def garantizar_reconocimiento(rows: List[dict], km: dict, terminos: Sequence[str],
                              reglas: Sequence[dict] = ()) -> List[int]:
    """Regla del usuario: si la marca recibe un reconocimiento (o actúa de
    forma explícita, ver `accion_explicita`), la nota es Positivo. Solo sube Neutros; un Negativo (reconocimiento + crítica) queda."""
    az = _az()
    out = []
    for i, r in enumerate(rows):
        if r.get('is_duplicate') or r.get('Tono_IA') != 'Neutro':
            continue
        textos = [az._titulo_fila(r, km), str(r.get(km.get('resumen', 'Resumen - Aclaracion')) or ''),
                  str(r.get('Contexto analizado') or '')]
        propios = list(terminos) + alias_de_fila(r, km, reglas)
        if reconocimiento_explicito(textos, propios) or accion_explicita(textos, propios):
            r['Tono_IA'] = 'Positivo'
            out.append(i)
    return out


def _textos_de(r: dict, km: dict) -> Tuple[str, List[str]]:
    return _az()._titulo_fila(r, km), [
        str(r.get(km.get('resumen', 'Resumen - Aclaracion')) or r.get('Resumen - Aclaracion') or ''),
        str(r.get('Contexto analizado') or '')]


def corregir_con_evidencia(rows: List[dict], km: dict, terminos: Sequence[str],
                           reglas: Sequence[dict] = ()) -> List[dict]:
    """Con PKL de tono no hay lectura ni auditor: el PKL decide, salvo donde el
    texto dice LITERALMENTE otra cosa de la marca.

    - Neutro -> Positivo: recibe un reconocimiento o actúa de forma explícita.
    - Positivo -> Neutro: solo es un punto de referencia en el mapa, o suspende
      un servicio (la nota queda señalada: puede ser Negativo).
    - Acusación sin respuesta: no cambia el tono, solo la señala.

    Devuelve [{fila, de, a, motivo, oracion}]; `a` == `de` es solo un aviso."""
    out = []
    de_todos = list(terminos)
    for i, r in enumerate(rows):
        tono = r.get('Tono_IA')
        if r.get('is_duplicate') or tono not in _az().TONOS:
            continue
        tit, textos = _textos_de(r, km)
        todos = [tit] + textos
        terminos = de_todos + alias_de_fila(r, km, reglas)
        nuevo, motivo, o = tono, '', ''
        if tono == 'Neutro':
            o = reconocimiento_explicito(todos, terminos) or accion_explicita(todos, terminos)
            if o:
                nuevo, motivo = 'Positivo', 'la marca recibe un reconocimiento o hace algo a su favor'
        elif tono == 'Positivo':
            o = suspende_servicio(todos, terminos)
            if o:
                nuevo, motivo = 'Neutro', 'la marca suspende un servicio: revisa si es Negativo'
            else:
                o = mencion_de_lugar(tit, textos, terminos)
                if o:
                    nuevo, motivo = 'Neutro', 'la marca solo es un punto de referencia'
        if not motivo and tono != 'Negativo':
            o = acusacion_directa(textos, terminos)
            if o:
                motivo = 'posible acusación a la marca sin su respuesta: revisa si es Negativo'
        if motivo:
            r['Tono_IA'] = nuevo
            out.append({'fila': i, 'de': tono, 'a': nuevo, 'motivo': motivo, 'oracion': o[:240]})
    return out


_FALTA = re.compile(r'\b(?:ese|este|dicho|el|tal)\s+(?:reporte|informe|resultado|examen|documento|dato|registro)\b[^.;]{0,60}?'
                    r'\bno\s+(?:\w+\s+){0,2}?(?:aparec\w+|fue\s+\w+|figur\w+|qued\w+|se\s+\w+|esta\w*)'
                    r'|\bhistoria clinica\b[^.;]{0,80}?\bno\s+(?:\w+\s+){0,2}?(?:aparec\w+|inclu\w+|registr\w+|contien\w+)'
                    r'|\bno\s+(?:\w+\s+){0,2}?(?:aparec\w+|figur\w+|inclu\w+)[^.;]{0,60}?\bhistoria clinica\b')
_RESPONDE = re.compile(r'\b(?:respondi\w+|respondio|aclar\w+|explico|asegur\w+|senalo|sostuvo|indico|comunicado)\b')


def acusacion_directa(textos: Sequence[str], terminos: Sequence[str]) -> str:
    """Más estricta que `senales_tono`: algo que la marca debía entregar o
    registrar no está, dicho en su oración o en las dos siguientes, y la marca
    no responde en ninguna. '' si no."""
    az = _az()
    pat = _patron(terminos)
    if not pat:
        return ''
    responde = re.compile(pat.pattern + r'[^.;]{0,40}?' + _RESPONDE.pattern)
    for texto in textos:
        ors = _oraciones(texto)
        ns = [az.nz(o) for o in ors]
        if any(responde.search(n) for n in ns):
            continue
        for k, n in enumerate(ns):
            if pat.search(n):
                for j in range(k, min(k + 3, len(ns))):
                    if _FALTA.search(ns[j]):
                        return ors[j]
    return ''


# ─── reglas por «Menciones - Empresa» ─────────────────────────────────────

def _reglas_validas(reglas) -> List[dict]:
    return [r for r in reglas or [] if isinstance(r, dict) and r.get('empresa') and r.get('exige')]


def _es_de_la_empresa(regla: dict, r: dict, km: dict) -> bool:
    az = _az()
    return az.nz(regla['empresa']) in az.nz(str(
        r.get(km.get('menciones', 'Menciones - Empresa')) or r.get('Menciones - Empresa') or ''))


def alias_de_fila(r: dict, km: dict, reglas: Sequence[dict]) -> List[str]:
    """Palabras que cuentan como la marca solo en las filas de una empresa
    (`alias` de la regla): «centro hospitalario» es el cliente si «Menciones -
    Empresa» dice «Centro Hosp. Serena del Mar», no en las demás notas."""
    return [a for regla in _reglas_validas(reglas) if _es_de_la_empresa(regla, r, km) for a in regla.get('alias') or []]


def contexto_con_alias_de_empresa(contexto: str, r: dict, km: dict, reglas: Sequence[dict]) -> str:
    """El `Contexto analizado` muestra por qué la nota es de la empresa: si solo
    la nombra con un `alias` de la regla, se añade esa oración, literal. Las
    notas que ya la nombran de otra forma conservan su contexto."""
    az = _az()
    for regla in _reglas_validas(reglas):
        pat = _patron(regla.get('alias'))
        if not pat or not _es_de_la_empresa(regla, r, km) or pat.search(az.nz(contexto)):
            continue
        texto = az._texto_fila(r, km)
        if cumple_regla_mencion(dict(regla, alias=[]), [az._titulo_fila(r, km), texto]):
            continue
        for o in _oraciones(texto):
            if pat.search(az.nz(o)):
                if len(o) > 500:        # una transcripción de radio sin puntos
                    p = next((o.lower().find(a.lower()) for a in regla['alias'] if a.lower() in o.lower()), 0)
                    o = o[max(0, p - 250):p + 250].strip()
                return ('%s %s' % (contexto if contexto.strip(' -') else '', o)).strip()
    return contexto


def cumple_regla_mencion(regla: dict, textos: Sequence[str]) -> bool:
    """¿La nota habla de verdad de la empresa? Sí, si nombra algo de `exige` o de
    `alias`, o si `nombre` sale en la misma oración que una palabra de `junto_a`."""
    az = _az()
    exige, nombre = _patron(list(regla.get('exige') or []) + list(regla.get('alias') or [])), _patron(regla.get('nombre'))
    junto, fuera = _patron(regla.get('junto_a')), _patron(regla.get('excluye'))
    for texto in textos:
        if exige and exige.search(az.nz(texto)):
            return True
        for o in _oraciones(texto) if nombre and junto else ():
            n = az.nz(o)
            n = fuera.sub(' ', n) if fuera else n
            if nombre.search(n) and junto.search(n):
                return True
    return False


def aplicar_reglas_menciones(rows: List[dict], km: dict, reglas: Sequence[dict],
                             con_tono: bool = True, con_tema: bool = False) -> int:
    """La fila cuya nota no habla de su empresa queda con el tono de la regla
    («No aplica»). El subtema solo cambia si la regla trae `subtema`/`motivos`."""
    az = _az()
    n = 0
    col_res = km.get('resumen', 'Resumen - Aclaracion')
    for regla in _reglas_validas(reglas):
        for r in rows:
            if r.get('is_duplicate') or not _es_de_la_empresa(regla, r, km):
                continue
            resumen = str(r.get(col_res) or r.get('Resumen - Aclaracion') or '')
            textos = [az._titulo_fila(r, km), resumen if resumen.strip(' -') else str(r.get('CuerpoEs') or '')]
            if cumple_regla_mencion(regla, textos):
                continue
            todo = az.nz(' '.join(textos))
            motivo = next((s for t, s in (regla.get('motivos') or {}).items() if az.nz(t) in todo),
                          regla.get('subtema') or '')
            if con_tono:
                r['Tono_IA'] = regla.get('tono') or TONO_NO_APLICA
            if motivo:          # sin motivo en el perfil, la nota conserva el subtema de su hecho
                r['Subtema_IA'] = motivo
            if con_tema and motivo:
                r['Tema_IA'] = '-'
            if str(r.get('TIPO') or '').strip(' -'):
                r['TIPO'] = r['GÉNERO'] = '-'
            n += 1
    return n


def bloques_mismo_pasaje(rows: Sequence[dict], filas: Sequence[int], mapa: Dict[int, int],
                         km: dict, umbral: int = 85) -> List[List[int]]:
    """Parte una noticia en bloques que comparten tono: mismo grupo, mismo
    titular o pasaje de la marca casi igual. Dos notas del mismo hecho donde
    una destaca a la marca y otra solo la menciona quedan en bloques aparte."""
    from rapidfuzz import fuzz
    az = _az()
    bloques: List[dict] = []
    for i in filas:
        t = az.nz(az._titulo_fila(rows[i], km))
        c = az.nz(str(rows[i].get('Contexto analizado') or '').strip(' -'))
        g = mapa.get(i)
        for b in bloques:
            if g in b['g'] or (t and t in b['t']) or (c and any(
                    c == x or fuzz.ratio(c, x) >= umbral for x in b['c'])):
                break
        else:
            b = {'g': set(), 't': set(), 'c': [], 'i': []}
            bloques.append(b)
        b['g'].add(g)
        b['t'].add(t)
        if c and c not in b['c'] and len(b['c']) < 12:
            b['c'].append(c)
        b['i'].append(i)
    return [b['i'] for b in bloques]


# ─── un hecho = un subtema ────────────────────────────────────────────────

# Vale para cualquier cliente: el motor la añade a su guía de subtemas.
REGLA_HECHOS = (
    'AGRUPACIÓN POR HECHO (vale para todo cliente y prima sobre cualquier otra indicación de agrupación): las '
    'notas del mismo hecho llevan EXACTAMENTE el mismo sub-tema aunque cambien el medio, el titular, las '
    'palabras, el ángulo, el vocero o el tono. Un hecho que avanza (anuncio o denuncia, desmentido, respuestas, desenlace) se nombra '
    'completo, no por una etapa. Hechos distintos que solo comparten la entidad, la ciudad, el sector o '
    'palabras clave llevan sub-temas distintos. El sub-tema nombra el caso con su protagonista (persona, '
    'programa, obra o lugar), no con una cifra o un detalle. Si la nota es un resumen de titulares o un '
    'noticiero con muchos temas, el sub-tema es el del hecho donde aparece el cliente, igual que las demás '
    'notas de ese hecho: nunca «Titulares…» ni «Resumen de noticias…».')

PROMPT_HECHOS = (
    'Eres editor jefe de un monitoreo de medios en Colombia. Recibes las noticias de un dossier (cada id '
    'es una nota o un grupo de notas iguales) con el subtema que les puso otro analista, que trabajó sin '
    'ver el dossier completo. Tu tarea es que cada HECHO tenga UN solo subtema.\n'
    '1. Agrupa los ids que cuentan el MISMO HECHO aunque cambien el medio, el titular, las palabras, el '
    'ángulo o el papel del cliente. El tono NO cuenta: una nota a favor y otra neutra del mismo hecho van juntas.\n'
    '2. Un caso que avanza es UN solo hecho: un ataque, las reacciones, las capturas y la muerte de la víctima; '
    'el anuncio de una fusión, la respuesta de los accionistas y la aprobación; la falla de un producto, las '
    'quejas y el retiro del mercado. Nómbralo por el caso completo («Falla y retiro de la leche Andina»), no '
    'por una etapa («Quejas de clientes») ni por algo que todavía no ha pasado.\n'
    'También es un solo hecho la denuncia, sus detalles y quien la desmiente o la investiga («Denuncia de un plan '
    'contra Ana Ruiz», «Ofrecían dinero por Ana Ruiz» y «La familia niega el plan contra Ana Ruiz» van juntas). '
    'Un resumen de titulares va con el hecho en el que aparece el cliente.\n'
    '3. NO agrupes hechos distintos que solo comparten entidad, vocero, ciudad, sector o palabras '
    '(dos anuncios del mismo vocero, dos convenios de la misma empresa, el mismo tipo de hecho en dos '
    'ciudades o con dos personas, dos ediciones de un evento, un crimen ya cometido y la denuncia de otro plan contra la '
    'misma persona). Una crítica con protagonista propio es otro '
    'hecho («Veedores cuestionan el contrato del hospital» frente a «Apertura del hospital»). Ante la duda, '
    'NO agrupes.\n'
    '4. Subtema del hecho: frase nominal completa de 3 a 8 palabras que sirva para TODAS sus notas, con el '
    'nombre, lugar o programa que lo distingue (la persona o el caso, no una cifra ni un detalle). En «X contra Y», Y es a quien X critica, no a quien defiende. Si uno de los propuestos ya lo hace, cópialo tal cual. Sin '
    'comas ni paréntesis; no empieza con verbo, número ni guion; no copia un titular; no repite a la '
    'entidad como tema.\n'
    'Responde SOLO JSON, solo con los hechos que reúnen 2 o más ids: '
    '{"hechos":[{"ids":[1,2],"sub_tema":"..."}]}. Si no hay ninguno: {"hechos":[]}.')


_RESUMEN_TITULARES = re.compile(
    r'^(?:resumen|recuento|repaso|sintesis|panorama)\s+(?:de|con)\s+(?:los\s+|las\s+)?(?:titulares|noticias)'
    r'|^(?:titulares|noticias)\s+(?:de|del|con)\b')


def _oraciones_marca(g: dict, cfg: dict) -> List[str]:
    pat = _patron([cfg.get('brand') or ''] + list(cfg.get('aliases') or []) + list(cfg.get('relacionados') or [])
                  + list(cfg.get('voceros') or []))
    ctx = str(g.get('contexto_marca') or g.get('contexto') or g.get('texto') or '')
    return [o for o in _oraciones(ctx) if pat and pat.search(_az().nz(o))]


def _pasaje_marca(g: dict, cfg: dict, tope: int = 420) -> str:
    """Comienzo del contexto; si la marca no sale ahí, desde donde sale."""
    az = _az()
    ctx = az.sq(g.get('contexto_marca') or g.get('contexto') or g.get('texto') or '')
    if len(ctx) <= tope:
        return ctx
    propias = _oraciones_marca(g, cfg)
    if propias and az.sq(propias[0])[:60] not in ctx[:tope - 60]:
        return (ctx[:120] + ' […] ' + az.sq(' '.join(propias)))[:tope]
    return ctx[:tope]


def _pedido_hechos(cfg: dict, bloque: Sequence[dict], etiquetas: Dict[int, dict]) -> str:
    az = _az()
    lineas = ['CLIENTE: %s' % (cfg.get('brand') or '')]
    if (cfg.get('guia_subtema') or '').strip():
        lineas.append('GUÍA DEL CLIENTE (para NOMBRAR el subtema; qué va junto lo deciden las reglas 1 a 3): %s' % cfg['guia_subtema'].strip())
    lineas.append('NOTICIAS:')
    for g in bloque:
        lineas.append('id=%d | SUBTEMA: «%s» | TITULAR: %s | CONTEXTO: %s' % (
            g['grupo'], (etiquetas.get(g['grupo']) or {}).get('sub_tema') or '',
            az.sq(g.get('titulo') or '')[:200],
            _pasaje_marca(g, cfg)))
    return '\n'.join(lineas)


def rotulo_valido(s: str) -> bool:
    """Forma del subtema (verbo, comas, número, largo), sin cotejar titulares."""
    import motor_haiku as mh
    return bool(str(s or '').strip()) and not mh.problemas_subtema(s)


def _nombra_el_asunto(s: str, texto: str, cfg_marca: Sequence[str] = ()) -> bool:
    """Alguna palabra distintiva del subtema está en la noticia. `_etiqueta_
    fiel_a_texto` solo coteja nombres propios: sin esto, un rótulo de otra
    noticia («Avance del programa de vacunación» en un premio) pasaría."""
    az = _az()
    propias = (az._contenido_discriminante(s) - az.GENERICO_NO_UNEN) \
        - az._contenido_discriminante(' '.join(cfg_marca))
    en_nota = az._contenido_discriminante(texto)
    return not propias or any(az._emparentado(a, b) for a in propias for b in en_nota)


def _copia_literal(s: str, titulos: Sequence[str]) -> bool:
    """Recorte textual de un titular. «Apertura de tramos…» frente a «Abren
    tramos…» no lo es: nombra el hecho."""
    import motor_haiku as mh
    sub = mh._toks(s)
    # El antetítulo («Pico y placa en Bogotá: así rige este lunes») nombra el
    # asunto: no es un recorte.
    titulos = [t for t in titulos if mh._toks(str(t).split(':')[0]) != sub or ':' not in str(t)]
    return any(t and (mh._similitud(' '.join(sub), mh._simple(t)) >= 0.90
                      or mh._corrida_contigua(sub, mh._toks(t)) >= max(3, 0.85 * len(sub)))
               for t in titulos)


def separados_por_mayoria(pares: Sequence[Sequence[int]], grupo_de: Dict[int, int]) -> List[frozenset]:
    """Los pares de grupos que el evaluador separó de verdad: más de la mitad de
    sus pares de notas. Un par suelto entre un grupo de 32 y otro de 18 no
    impide unirlos (un caso = un subtema); entre dos notas sí."""
    tam = Counter(g for g in grupo_de.values() if g)
    cuenta: Counter = Counter()
    for p in {frozenset(p) for p in pares}:
        gs = frozenset(grupo_de.get(i) for i in p)
        if len(gs) == 2 and None not in gs:
            cuenta[gs] += 1
    out = []
    for gs, n in cuenta.items():
        a, b = gs
        if n * 2 > tam[a] * tam[b]:
            out.append(gs)
    return out


def consolidar_hechos(cfg: dict, grupos: Sequence[dict], etiquetas: Dict[int, dict],
                      consulta: Callable[[str, str], str], separados: Sequence[frozenset] = (),
                      omitir: Sequence[int] = (), workers: int = 4,
                      lote_de: Optional[Dict[int, int]] = None) -> Dict[int, str]:
    """{grupo: subtema del hecho} para los hechos con 2 o más grupos, y deja
    ese subtema en `etiquetas`. El modelo decide; el código valida:

    - cada nota comparte palabras distintivas con otra del hecho;
    - no une el mismo molde en otro lugar o con otra persona, ni pares que
      el evaluador de agrupación separó (`separados`, pares de grupos);
    - no une dos subtemas que nombran lugares o personas ajenos a la otra nota
      («Planta de quesos en Pasto» y «… en Duitama»);
    - el rótulo cumple la forma y no trae nombres que no estén en las notas.

    Siempre hay una segunda vuelta con un representante por hecho y todos los
    hechos a la vista, para unir los que la primera dejó partidos. Con `lote_de` ({grupo:
    lote}) los hechos ya vienen unidos dentro de cada lote y solo corre esa
    segunda vuelta, entre lotes. Nunca lanza."""
    from concurrent.futures import ThreadPoolExecutor
    az = _az()
    omitir = set(omitir)
    vivos = [g for g in grupos if g.get('grupo') in etiquetas and g['grupo'] not in omitir]
    if len(vivos) < 2:
        return {}
    por_id = {g['grupo']: g for g in vivos}
    excl = az._tokens_marca(cfg.get('brand') or '', cfg.get('aliases') or [], cfg.get('voceros') or [])
    marca = az._contenido_discriminante(' '.join(
        [cfg.get('brand') or ''] + list(cfg.get('aliases') or []) + list(cfg.get('voceros') or [])))
    separados = {frozenset(p) for p in separados}

    def tits(gid):
        return [str(por_id[gid].get('titulo') or '')] + [str(t) for t in por_id[gid].get('titulos_alt') or []]

    def cuerpo(gid):
        g = por_id[gid]
        return ' '.join(str(g.get(k) or '') for k in ('contexto_marca', 'texto'))[:4000]

    dist = {i: (az._contenido_discriminante(' '.join(tits(i)) + ' ' + cuerpo(i)[:1500])
                - az.GENERICO_NO_UNEN) - marca for i in por_id}
    # Nombres propios del subtema que recibió cada grupo y palabras de su nota.
    # Sin siglas: la otra nota puede traerlas desarrolladas («IA»).
    propios = {i: {az.raiz(n) for n in az._nombres_propios_en_etiqueta(
        re.sub(r'\b[A-ZÁÉÍÓÚÑ]{2,}\b', 'x', etiquetas[i].get('sub_tema') or ''), cfg.get('brand') or '', cfg.get('aliases') or [])} for i in por_id}
    palabras = {i: {az.raiz(w) for w in re.findall(r'[a-z0-9]+', az.nz(' '.join(tits(i)) + ' ' + cuerpo(i)))}
                for i in por_id}

    def otro_nombre(i, o):
        """Mismo tipo de hecho con otro lugar o persona: cada subtema nombra
        a alguien y ninguno de esos nombres sale en la otra nota."""
        return bool(propios[i] and propios[o]) and not propios[i] & palabras[o] and not propios[o] & palabras[i]

    miembros: Dict[int, List[int]] = {i: [i] for i in por_id}   # representante -> grupos
    canon: Dict[int, str] = {}

    def preguntar(bloques):
        def uno(b):
            try:
                txt = consulta(PROMPT_HECHOS, _pedido_hechos(cfg, b, etiquetas)) or ''
                ini, fin = txt.find('{'), txt.rfind('}')
                data = json.loads(txt[ini:fin + 1]) if ini >= 0 else {}
                return data.get('hechos') or [] if isinstance(data, dict) else []
            except Exception:  # noqa: BLE001 - un bloque que falla no tumba la corrida
                return []
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(bloques)))) as ex:
            return list(ex.map(uno, bloques))

    def aplicar(hecho):
        reps: List[int] = []
        for x in hecho.get('ids') or []:
            try:
                x = int(x)
            except (TypeError, ValueError):
                continue
            if x in miembros and x not in reps:
                reps.append(x)
        # Si el modelo mezcló hechos incompatibles, cada nota va con las
        # suyas en vez de perderse la unión correcta.
        partes: List[List[int]] = []
        for r in reps:
            otros = [i for q in reps if q != r for i in miembros[q]]
            if not any(len(dist[i] & dist[o]) >= 2 for i in miembros[r] for o in otros):
                continue
            for parte in partes:
                if compatible(r, [i for q in parte for i in miembros[q]]):
                    parte.append(r)
                    break
            else:
                partes.append([r])
        for parte in partes:
            if len(parte) > 1:
                unir(parte, hecho)

    def compatible(r, ya):
        # Un hecho ya unido no se bloquea por un par suelto que el evaluador
        # separó: pesa la mayoría de los pares entre los dos lados.
        pares = [(i, o) for i in miembros[r] for o in ya]
        sep = sum(frozenset(p) in separados for p in pares)
        return not (
            sep * 2 > len(pares) or any(otro_nombre(i, o) for i, o in pares)
            or any(az.conflicto_entre_bloques(tits(i), cuerpo(i), tits(o), cuerpo(o), excl)
                   for i in miembros[r][:4] for o in ya[:8]))

    def unir(juntos, hecho):
        ids = [i for r in juntos for i in miembros[r]]
        todo = ' '.join(' '.join(tits(i)) + ' ' + cuerpo(i) for i in ids)
        titulares = [t for i in ids for t in tits(i)]
        peso = Counter()
        for i in ids:
            peso[(etiquetas[i].get('sub_tema') or '').strip()] += int(por_id[i].get('n') or 1)
        propuesta = re.sub(r'\s+', ' ', str(hecho.get('sub_tema') or '')).strip(' .«»"\'')
        for s in [propuesta] + [s for s, _n in peso.most_common()]:
            if rotulo_valido(s) and not _copia_literal(s, titulares) \
                    and az._etiqueta_fiel_a_texto(s, '', todo, cfg.get('brand') or '', cfg.get('aliases') or []) \
                    and _nombra_el_asunto(s, todo, [cfg.get('brand') or '']):
                break
        else:
            return
        rep = juntos[0]
        for r in juntos[1:]:
            miembros[rep] = miembros[rep] + miembros.pop(r)
            canon.pop(r, None)
        canon[rep] = s
        for i in ids:
            etiquetas[i]['sub_tema'] = s

    def con_su_hecho():
        """Un resumen de titulares sin hecho va con el que cuenta la oración
        donde sale la marca (3 o más palabras distintivas en común)."""
        for r in [r for r in list(miembros) if len(miembros[r]) == 1]:
            if r not in miembros or not _RESUMEN_TITULARES.match(az.nz(etiquetas[r].get('sub_tema') or '')):
                continue
            mejor = (0, 0, None)
            for o in _oraciones_marca(por_id[r], cfg):
                pals = az._contenido_discriminante(o) - az.GENERICO_NO_UNEN - marca
                for q in miembros:
                    if q == r or _RESUMEN_TITULARES.match(az.nz(etiquetas[q].get('sub_tema') or '')):
                        continue
                    comun = max(len(pals & dist[i]) for i in miembros[q])
                    mejor = max(mejor, (comun, len(miembros[q]), q), key=lambda x: x[:2])
            if mejor[0] >= 3:
                q = mejor[2]
                s = etiquetas[q]['sub_tema']
                miembros[q] = miembros[q] + miembros.pop(r)
                canon[q] = s
                etiquetas[r]['sub_tema'] = s

    def bloques_de(gs, tam=TAM_BLOQUE_HECHOS):
        orden = az._orden_por_afinidad(gs, etiquetas)
        return [orden[i:i + tam] for i in range(0, len(orden), tam)]

    bloques = [] if lote_de else bloques_de(vivos)
    bloque_de = lote_de or {g['grupo']: n for n, b in enumerate(bloques) for g in b}
    for hechos in (preguntar(bloques) if bloques else []):
        for h in hechos:
            if isinstance(h, dict):
                aplicar(h)
    # Segunda vuelta, siempre: un representante por hecho y todos los hechos
    # del dossier a la vista (la primera ve bloques con notas repetidas).
    # Entre lotes, solo si algún hecho se parece a uno de otro lote.
    reps = sorted(miembros)
    if lote_de:
        inv = defaultdict(set)
        for r in reps:
            for w in dist[r]:
                inv[w].add(r)
        reps = [r for r in reps if any(n >= 2 for n in Counter(
            o for w in dist[r] if len(inv[w]) <= 12 for o in inv[w] if bloque_de[o] != bloque_de[r]).values())]
    if len(reps) > 1:
        for hechos in preguntar(bloques_de([por_id[r] for r in reps], TAM_VUELTA_FINAL)):
            for h in hechos:
                if isinstance(h, dict):
                    aplicar(h)
    con_su_hecho()
    return {i: s for r, s in canon.items() for i in miembros[r]}


# ─── el nombre le sirve a la mayoría de las notas ─────────────────────────

# Subtemas que nombran una reacción, no el hecho: {inicio del rótulo: cómo se
# dice en una nota que de verdad trata de eso}. Sobre texto normalizado.
_VAGO = r'(?:debates?|polemicas?|controversias?|discusion(?:es)?)(?: [a-z]+)? (?:sobre|por|en torno|alrededor)'
_REACCIONES = tuple((re.compile(r'^(?:%s)\b' % a), re.compile(r'\b(?:%s)' % b)) for a, b in (
    (r'desmentidos?|desmentida|negacion|negativa', r'desmi\w+|desment\w+|nieg\w+|nego\b|negaron|negando|falso|falsa|desestim\w+'
                                                  r'|cortina de humo|no existe|no hubo|descart\w+'),
    (r'respuestas?|replicas?|aclaracion(?:es)?|defensa', r'respond\w+|respuesta|replic\w+|aclar\w+|defiend\w+|defendi\w+'
                                                         r'|rompio el silencio|se pronunci\w+|explic\w+|contest\w+'),
    (r'reaccion(?:es)?|rechazos?|repudio', r'reaccion\w*|rechaz\w+|repudi\w+|conden\w+|lament\w+|solidari\w+'),
    # Vagos: no dicen qué pasó («Debate sobre plan contra Ana Ruiz», «Debate
    # regional sobre salud»).
    (_VAGO, r'debat\w+|polemic\w+|controver\w+|discut\w+|discusion\w*'),
))
MIN_NOTAS_NOMBRE = 3
MAX_NOMBRES = 25

PROMPT_NOMBRE = (
    'Eres editor de un monitoreo de medios en Colombia. Un grupo de notas del MISMO hecho lleva un subtema que solo '
    'describe a una minoría de ellas (una reacción, una etapa) o no dice qué pasó («Debate sobre…»). Escribe un subtema que les sirva a TODAS: nombra el '
    'hecho que dio origen al caso, con su protagonista. Si es un foro o encuentro, di su nombre y su sede o edición («Encuentro regional Salud Andina en Tunja»). Ej.: si 30 notas cuentan la denuncia de un plan contra Ana '
    'Ruiz y 10 el desmentido, «Denuncia de presunto plan contra Ana Ruiz», no «Desmentido del plan». Frase nominal '
    'completa de 3 a 8 palabras, sin comas ni paréntesis; no empieza con verbo ni número; no copia un titular; no '
    'afirma como cierto lo que es denuncia o versión. Responde SOLO JSON: {"sub_tema":"..."}.')


def reaccion_minoritaria(sub: str, notas: Sequence[str]) -> Optional[Tuple[int, int]]:
    """(notas que tratan de la reacción, total) si el subtema nombra una
    reacción que está en menos de la mitad de las notas; None si está bien."""
    az = _az()
    for inicio, dicho in _REACCIONES:
        if inicio.match(az.nz(sub)):
            n = sum(bool(dicho.search(az.nz(t))) for t in notas)
            return (n, len(notas)) if n * 2 < len(notas) else None
    return None


PROMPT_PROTAGONISTA = (
    'Eres editor de un monitoreo de medios en Colombia. Un grupo de notas del MISMO hecho lleva un subtema que no '
    'nombra a quien protagoniza casi todos sus titulares: dice su cargo, cuántos son o solo el lugar. Reescribe el '
    'subtema con ese nombre propio, conservando el hecho. Ej.: «Muertes de dos jóvenes por intoxicación» con titulares '
    'sobre Ana Ruiz -> «Muerte de Ana Ruiz por intoxicación»; «Críticas de Pedro Páramo contra presidente» con '
    'titulares sobre el expresidente Luis Mora -> «Críticas de Pedro Páramo contra Luis Mora». Frase nominal completa '
    'de 3 a 8 palabras, sin comas ni paréntesis; no empieza con verbo ni número; no copia un titular; no afirma como '
    'cierto lo que es denuncia o versión; no cambia un cargo por otro (un expresidente no es el presidente). En «X contra '
    'Y», Y es a quien X critica, NUNCA a quien X defiende: compruébalo en el texto. Si el subtema actual ya es exacto, '
    'devuélvelo igual. Responde '
    'SOLO JSON: {"sub_tema":"..."}.')
PROMPT_DETALLE = (
    'Eres editor de un monitoreo de medios en Colombia. El subtema de una nota nombra un antecedente que el texto '
    'menciona de paso y no lo que anuncia su titular. Escribe el subtema del HECHO PRINCIPAL: lo que dice el titular y '
    'desarrolla el texto, con su protagonista. Ej.: columna titulada «El ministro favorece a las constructoras» que '
    'recuerda una ley de 2010 -> «Críticas al ministro por favorecer a constructoras», no «Ley de vivienda de 2010». '
    'Frase nominal completa de 3 a 8 palabras, sin comas ni paréntesis; no empieza con verbo ni número; no copia el '
    'titular; no afirma como cierto lo que es opinión, denuncia o versión. Responde SOLO JSON: {"sub_tema":"..."}.')
_CARGO_SIN_NOMBRE = re.compile(
    r'\b(?:ex)?(?:president[ea]|senador[ae]?s?|ministr[oa]s?|alcald(?:e|esa)|gobernador[a]?|congresistas?|concejal(?:es)?'
    r'|candidat[oa]s?|estudiantes?|jovenes?|joven|mujer(?:es)?|hombres?|pacientes?|cantante|actor|actriz|periodista'
    r'|empresari[oa]s?|abogad[oa]s?|medic[oa]s?|victimas?)\b')
_NO_PROTAGONIZA = frozenset(
    'enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre lunes martes miercoles '
    'jueves viernes sabado domingo navidad video foto fotos noticias colombia festival foro premios'.split())


def lugares_de(textos: Sequence[str]) -> Set[str]:
    """Nombres propios que en este dossier se usan como lugar («en Bogotá»,
    «desde Cartagena») en 2 o más textos y en una de cada diez apariciones."""
    en, total = Counter(), Counter()
    for t in dict.fromkeys(_az().nz(x) for x in textos if x):
        en.update(set(re.findall(r'\b(?:en|desde|hacia)\s+(?:el\s+|la\s+)?([a-z]{3,})', t)))
        total.update(set(re.findall(r'[a-z]{3,}', t)))
    return {n for n, k in en.items() if k >= 2 and k * 10 >= total[n]}


def _nombres_con_apoyo(titular: str, cuerpo: str) -> Set[str]:
    """Palabras del titular que también en el cuerpo van siempre con mayúscula,
    dos o más veces en mitad de una oración: son nombres propios aunque el
    titular lleve casi todo en mayúsculas («Monseñor Noel en presencia de Dios»)."""
    az = _az()
    out = set()
    for w in set(re.findall(r'\b[A-ZÁÉÍÓÚÑ][\wáéíóúñü]{2,}', str(titular or ''))):
        if az.nz(w) not in az.CONECT and not re.search(r'\b%s\b' % re.escape(w.lower()), cuerpo) \
                and len(re.findall(r'(?<=[a-záéíóúñü,] )%s\b' % re.escape(w), cuerpo)) >= 2:
            out.add(az.nz(w))
    return out


def protagonista_ausente(sub: str, titulares: Sequence[str], marca: Sequence[str] = (),
                         lugares: Sequence[str] = (), cuerpo: str = '') -> str:
    """El nombre propio que sale en la mayoría de los titulares distintos y que
    el subtema no trae («Ana Ruiz» en «Muertes de dos estudiantes por
    talio»), o ''. No cuenta un lugar («en Bogotá»), la marca, ni un subtema que
    ya nombra a otro protagonista igual de frecuente, salvo que además deje un
    cargo sin nombre («Denuncias de X contra presidente»). Con un solo titular
    solo mira los subtemas sin ningún nombre que dicen «paciente», «joven» o un
    cargo, o cuyo titular empieza por el nombre («Campaña Vamos Tunja alcanza…»);
    el nombre tiene que estar también en el `cuerpo`."""
    az = _az()
    tits = [t for _k, t in {az.nz(t): str(t) for t in titulares if str(t or '').strip()}.items()]
    uno = len(tits) < 2
    con_cargo = bool(_CARGO_SIN_NOMBRE.search(az.nz(sub)))
    if not tits or uno and not (cuerpo and (con_cargo or not az._nombres_propios_en_etiqueta(sub))):
        return ''
    propias = {w for m in marca for w in az.nz(m).split()} | _NO_PROTAGONIZA | set(lugares)
    siglas = {az.nz(w) for t in tits for w in re.findall(r'\b[A-ZÁÉÍÓÚÑ]{2,4}\b', t)}
    nombres = {n for t in tits for n in (
        _nombres_con_apoyo(t, cuerpo) if uno else az._nombres_propios_titular(t) or _nombres_con_apoyo(t, cuerpo))}
    nombres -= propias | siglas
    if uno and not con_cargo:       # quien abre el titular, no quien sale al final
        nombres &= set(az.nz(' '.join(tits[0].split()[:5])).split())
    if not nombres:
        return ''
    norm = [az.nz(t) for t in tits]
    veces: Counter = Counter()
    lugar: Counter = Counter()
    for n in nombres:
        for t in norm:
            if re.search(r'(?<![a-z0-9])' + re.escape(n) + r'(?![a-z0-9])', t):
                veces[n] += 1
                lugar[n] += bool(re.search(r'\b(?:en|desde|hacia)\s+(?:el\s+|la\s+)?' + re.escape(n) + r'(?![a-z0-9])', t))
    s = az.nz(sub)
    en_rotulo = {n for n in nombres if az.raiz(n) in {az.raiz(w) for w in s.split()}}
    if uno and en_rotulo:
        return ''
    # «Sede deportiva en La Ciudad Soñada»: el nombre completo es el lugar.
    sitio = {w for m in re.finditer(r'\b(?:en|desde|hacia)\s+(?:(?:el|la|los|las)\s+)?'
                                    r'((?:[A-ZÁÉÍÓÚÑ]\w+\s*)+)', str(sub or '')) for w in az.nz(m.group(1)).split()}
    ya = max([veces[n] for n in en_rotulo - sitio if lugar[n] * 2 < veces[n]
              and not re.search(r'\b(?:en|desde|hacia)\s+(?:el\s+|la\s+)?' + re.escape(n), s)] or [0])
    minimo = 1 if uno else max(2, -(-3 * len(tits) // 5))
    faltan = {n for n in nombres - en_rotulo if veces[n] >= minimo and lugar[n] * 2 < veces[n]}
    if not faltan or ya >= max(veces[n] for n in faltan) and not _CARGO_SIN_NOMBRE.search(s):
        return ''
    # El nombre completo tal como va en los titulares («Ana Ruiz»). Si va
    # pegado a uno que el subtema sí trae («Miguel» Uribe), no falta nadie.
    mejor: Counter = Counter()
    for t in tits:
        for m in re.finditer(r"[A-ZÁÉÍÓÚÑ][\w'’]+(?:\s+(?:de\s+(?:la\s+)?)?[A-ZÁÉÍÓÚÑ][\w'’]+)*", t):
            pals = [w for w in az.nz(m.group(0)).split()]
            if faltan & set(pals):
                if en_rotulo & set(pals):
                    return ''
                corrida = ' '.join(w for w in m.group(0).split()
                                   if az.nz(w) in nombres or w in ('de', 'la') or re.search(r"\w['’]\w", w))
                if uno:     # gana el que más nombra el cuerpo
                    mejor[corrida] = sum(cuerpo.count(w) for w in corrida.split() if az.nz(w) in nombres)
                    continue
                mejor[re.sub(r'^(?:(?:de|la)\s+)+|(?:\s+(?:de|la))+$', '', corrida)] += 1
    return max(mejor, key=lambda x: (mejor[x], len(x))) if mejor else ''


def persona_equivocada(sub: str, titulares: Sequence[str], marca: Sequence[str] = (),
                       lugares: Sequence[str] = ()) -> Optional[Tuple[str, str]]:
    """(quien sobra, quien falta) si el subtema nombra a alguien que está en menos
    de la mitad de los titulares y calla a quien sale en casi todos: «Críticas
    de Páramo contra Luis Mora» cuando los titulares dicen que Páramo critica a
    Ana Ruiz. `protagonista_ausente` no lo ve porque el subtema ya nombra a
    Páramo. Es una sospecha: decide el modelo con el texto."""
    az = _az()
    tits = list({az.nz(t): str(t) for t in titulares if str(t or '').strip()}.values())
    if len(tits) < 2:
        return None
    fuera = {w for m in marca for w in az.nz(m).split()} | _NO_PROTAGONIZA | set(lugares)
    fuera |= {az.nz(w) for t in tits for w in re.findall(r'\b[A-ZÁÉÍÓÚÑ]{2,4}\b', t)}
    sitio = {w for m in re.finditer(r'\b(?:en|desde|hacia)\s+(?:(?:el|la|los|las)\s+)?((?:[A-ZÁÉÍÓÚÑ]\w+\s*)+)',
                                    str(sub or '')) for w in az.nz(m.group(1)).split()}
    norm = [az.nz(t) for t in tits]

    def en(n):
        return sum(bool(re.search(r'\b%s\b' % re.escape(n), t)) for t in norm)
    sobra = {n for n in az._nombres_propios_en_etiqueta(sub) if n not in fuera | sitio and en(n) * 2 < len(tits)}
    del_rotulo = {az.raiz(w) for w in az.nz(sub).split()}
    falta = {n for t in tits for n in az._nombres_propios_titular(t)
             if n not in fuera and az.raiz(n) not in del_rotulo and en(n) * 5 >= 3 * len(tits)}
    if not sobra or not falta:
        return None
    # Quien falta, como va en los titulares («Ana Ruiz»).
    corridas = Counter(' '.join(w for w in m.group(0).split() if az.nz(w) in falta) for t in tits
                       for m in re.finditer(r'[A-ZÁÉÍÓÚÑ]\w+(?:\s+[A-ZÁÉÍÓÚÑ]\w+)*', t))
    corridas.pop('', None)
    if not corridas:
        return None
    return ' '.join(w for w in str(sub).split() if az.nz(w) in sobra), max(corridas, key=lambda c: (corridas[c], len(c)))


def detalle_secundario(sub: str, titulares: Sequence[str], cuerpos: Sequence[str]) -> str:
    """El nombre propio del subtema que el texto dice una sola vez, si además
    ningún titular trae nada del subtema: es un antecedente («Ley Mora» en una
    columna contra el ministro), no el hecho. Un titular que no informa («La
    Figura») no sirve para juzgar."""
    az = _az()
    propias = az._contenido_discriminante(sub) - az.GENERICO_NO_UNEN
    tits = [az._contenido_discriminante(t) for t in titulares]
    if not propias or not tits or min(map(len, tits)) < 4 \
            or any(az._emparentado(a, b) for a in propias for t in tits for b in t):
        return ''
    nombres = set(az._nombres_propios_en_etiqueta(sub))
    for m in re.finditer(r'[A-ZÁÉÍÓÚÑ]\w{3,}(?:\s+[A-ZÁÉÍÓÚÑ]\w{3,})*', str(sub)):
        if set(az.nz(m.group(0)).split()) & nombres and all(
                len(re.findall(r'\b%s\b' % re.escape(m.group(0)), str(c))) == 1 for c in cuerpos):
            return m.group(0)
    return ''


def nombrar_por_mayoria(rows: List[dict], km: dict, consulta: Optional[Callable[[str, str], str]],
                        marca: str = '', protegidos: Sequence[str] = (), aliases: Sequence[str] = ()) -> Dict[str, str]:
    """{subtema anterior: nuevo}. Solo cambia el NOMBRE de un subtema, en todas
    sus filas: nunca qué notas van juntas. Nunca lanza. Motivos: nombra una
    reacción que está en la minoría de las notas, no dice qué pasó («Debate
    sobre…»), calla a su protagonista, nombra a otra persona o nombra un
    antecedente. Los tres últimos solo cambian si el modelo lo confirma."""
    from concurrent.futures import ThreadPoolExecutor
    az = _az()
    fuera = {az.nz(x) for x in protegidos} | {'', '-', az.nz(SUB_FOTO), az.nz(SUB_RELACIONADO)}
    clases: Dict[str, List[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        s = az.nz(str(r.get('Subtema_IA') or ''))
        if s not in fuera and not r.get('is_duplicate'):
            clases[s].append(i)
    casos = []
    lugares = lugares_de([az._titulo_fila(r, km) for r in rows]
                         + [str(r.get('Contexto analizado') or '') for r in rows]) if consulta else ()
    for s, idxs in clases.items():
        actual = str(rows[idxs[0]].get('Subtema_IA') or '').strip()
        titulares = [az._titulo_fila(rows[i], km) for i in idxs]
        # Notas con otro titular: tres copias de la misma no dicen más que una.
        distintas = list({az.nz(t): i for t, i in zip(reversed(titulares), reversed(idxs))}.values())[::-1]
        cuerpos = [az._texto_fila(rows[i], km)[:6000] for i in distintas[:12]]
        vago = bool(re.match(_VAGO, s))
        minoria = reaccion_minoritaria(actual, titulares) if vago or len(idxs) >= MIN_NOTAS_NOMBRE else None
        falta, motivo, prompt = '', '', PROMPT_NOMBRE
        if minoria:
            motivo = 'no dice qué pasó' if vago else 'solo describe %d de %d notas' % minoria
        elif consulta:
            quien = [marca] + list(aliases)
            otra = persona_equivocada(actual, titulares, quien, lugares)
            falta = otra[1] if otra else protagonista_ausente(actual, titulares, quien, lugares, cuerpo=' '.join(cuerpos[:3]))
            lateral = '' if falta else detalle_secundario(actual, titulares, cuerpos)
            if otra:
                motivo = 'nombra a %s, que casi no sale en los titulares, y no a %s, que sale en la mayoría' % otra
            elif falta:
                motivo = 'no nombra a %s, que sale en %s' % (falta, 'la mayoría de los titulares' if len(
                    {az.nz(t) for t in titulares}) > 1 else 'el titular')
            elif lateral:
                motivo = 'nombra «%s», que el texto menciona una sola vez' % lateral
            prompt = PROMPT_DETALLE if lateral else PROMPT_PROTAGONISTA
        if motivo:
            casos.append((s, idxs, actual, titulares, minoria, falta, motivo, prompt, cuerpos))
    casos = sorted(casos, key=lambda c: -len(c[1]))[:MAX_NOMBRES]

    def _proponer(caso):
        _s, _idxs, actual, titulares, _minoria, _falta, motivo, prompt, cuerpos = caso
        if not consulta:
            return ''
        try:
            txt = consulta(prompt, 'SUBTEMA ACTUAL: «%s» (%s)\nTITULARES:\n%s\nCOMIENZO DE ALGUNAS NOTAS:\n%s' % (
                actual, motivo, '\n'.join('- %s' % az.sq(t)[:180] for t in list(dict.fromkeys(titulares))[:50]),
                '\n'.join('- %s' % az.sq(c)[:900] for c in cuerpos[:3]))) or ''
            data = json.loads(txt[txt.find('{'):txt.rfind('}') + 1])
            return re.sub(r'\s+', ' ', str(data.get('sub_tema') or '')).strip(' .«»"\'')
        except Exception:  # noqa: BLE001 - sin respuesta queda el nombre de respaldo
            return ''
    if not casos:
        return {}
    with ThreadPoolExecutor(max_workers=min(4, len(casos))) as ex:
        propuestas = list(ex.map(_proponer, casos))
    out: Dict[str, str] = {}
    for (s, idxs, actual, titulares, minoria, falta, _motivo, prompt, cuerpos), propuesta in zip(casos, propuestas):
        todo = ' '.join(['%s %s' % (t, str(rows[i].get('Contexto analizado') or '')[:1500])
                         for t, i in zip(titulares, idxs)] + cuerpos)
        # Respaldo sin modelo: «Desmentido de X» o «Debate sobre X» -> «Caso de X».
        m = re.match(r'(?:desmentidos?|negaci[oó]n)\s+(del?\s+.+)$', actual, re.I) if minoria else None
        # Solo si X trae un nombre: «Caso de acceso en salud» no dice más.
        v = re.match(r'(?:debates?|pol[eé]micas?|controversias?|discusi[oó]n(?:es)?)(?:\s+\w+)?\s+(?:sobre|por)\s+(.+)$',
                     actual, re.I) if minoria else None
        v = v if v and az._nombres_propios_en_etiqueta(v.group(1)) else None
        nombre = set(az.nz(falta).split()) - {'de', 'la'}
        for nuevo in (propuesta, 'Caso ' + m.group(1) if m else '', 'Caso de ' + v.group(1) if v else ''):
            if nuevo and rotulo_valido(nuevo) and not reaccion_minoritaria(nuevo, titulares) \
                    and az.nz(nuevo) not in clases and not _copia_literal(nuevo, titulares) \
                    and (not falta or nombre & set(az.nz(nuevo).split())) \
                    and (prompt is not PROMPT_DETALLE or _nombra_el_asunto(nuevo, ' '.join(titulares), [marca])) \
                    and az._etiqueta_fiel_a_texto(nuevo, '', todo, marca, []) \
                    and _nombra_el_asunto(nuevo, todo, [marca]):
                for i in idxs:
                    rows[i]['Subtema_IA'] = nuevo
                clases[az.nz(nuevo)] = clases.pop(s)
                out[actual] = nuevo
                break
    return out


# ─── subtemas vecinos: una vuelta corta, de a pares ───────────────────────

MAX_PARES_VECINOS = 40


def _grupos_de_subtemas(rows: Sequence[dict], clases: Dict[str, List[int]], km: dict) -> Tuple[List[dict], Dict[int, dict]]:
    """Un «grupo» por subtema, con sus titulares y el pasaje de la marca."""
    az = _az()
    grupos, etiquetas = [], {}
    for gid, ms in enumerate(clases.values(), 1):
        tits = list(dict.fromkeys(az._titulo_fila(rows[i], km) for i in ms))
        ctx = next((str(rows[i].get('Contexto analizado')) for i in ms
                    if str(rows[i].get('Contexto analizado') or '').strip(' -')), '')
        grupos.append({'grupo': gid, 'n': len(ms), 'idxs': ms, 'titulo': tits[0], 'titulos_alt': tits[1:6],
                       'texto': az._texto_fila(rows[ms[0]], km), 'contexto_marca': ctx})
        etiquetas[gid] = {'sub_tema': str(rows[ms[0]].get('Subtema_IA') or '').strip()}
    return grupos, etiquetas


def pares_vecinos(grupos: Sequence[dict], etiquetas: Dict[int, dict], marca: Sequence[str],
                  lugares: Sequence[str] = ()) -> List[Tuple[int, int]]:
    """Pares de subtemas que podrían ser el mismo hecho: comparten un nombre
    propio poco repetido o dos palabras distintivas del rótulo, o casi todo el
    vocabulario de sus notas. Solo elige qué preguntar."""
    az = _az()
    de_marca = az._contenido_discriminante(' '.join(marca))

    def pals(t):
        return (az._contenido_discriminante(t) - az.GENERICO_NO_UNEN) - de_marca
    rot = {g['grupo']: pals(etiquetas[g['grupo']]['sub_tema']) for g in grupos}
    nom = {g['grupo']: {az.raiz(n) for n in az._nombres_propios_en_etiqueta(
        etiquetas[g['grupo']]['sub_tema'], marca[0] if marca else '', list(marca[1:])) if n not in set(lugares)} for g in grupos}
    nota = {g['grupo']: pals(' '.join([g['titulo']] + g['titulos_alt']) + ' ' + g['contexto_marca'][:1500]
                             + ' ' + g['texto'][:1500]) for g in grupos}
    raro = Counter(n for ns in nom.values() for n in ns)
    out = []
    ids = [g['grupo'] for g in grupos]
    for k, a in enumerate(ids):
        for b in ids[k + 1:]:
            comun, nombres = rot[a] & rot[b], {n for n in nom[a] & nom[b] if raro[n] <= 5}
            texto = len(nota[a] & nota[b])
            parecido = texto / max(1, min(len(nota[a]), len(nota[b])))
            if len(comun) >= 2 or nombres or (texto >= 8 and parecido >= 0.45):
                out.append((2 * len(comun) + len(nombres) + 2 * parecido, a, b))
    return [(a, b) for _p, a, b in sorted(out, reverse=True)[:MAX_PARES_VECINOS]]


_REACCION_AL_CASO = re.compile(
    r'^(?:debates?|polemicas?|controversias?|discusion(?:es)?|desmentidos?|negacion|respuestas?|replicas?|aclaracion(?:es)?'
    r'|reaccion(?:es)?|rechazos?)\s+(?:sobre|por|del?|al?|ante|frente a|en torno a|contra)\s+')
_INICIO_DE_CASO = re.compile(
    r'^(?:(?:denuncias?|revelacion(?:es)?|investigacion|anuncio|acusacion(?:es)?|alertas?)\s+(?:sobre|por|del?|contra)\s+)?')


def unir_reaccion_con_su_caso(rows: List[dict], marca: Sequence[str] = (),
                              protegidos: Sequence[str] = ()) -> Dict[str, str]:
    """{subtema de la reacción: subtema del caso}. «Debate sobre plan contra Ana
    Ruiz» y «Denuncia de plan contra Ana Ruiz» dicen lo mismo salvo la primera
    palabra: es un caso, no dos (regla del usuario). No consulta al modelo.
    Pide tres palabras distintivas iguales, una de ellas un nombre propio."""
    az = _az()
    fuera = {az.nz(x) for x in protegidos} | {'', '-', az.nz(SUB_FOTO), az.nz(SUB_RELACIONADO)}
    clases: Dict[str, List[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        s = str(r.get('Subtema_IA') or '').strip()
        if az.nz(s) not in fuera and not r.get('is_duplicate'):
            clases[s].append(i)

    def objeto(s, patron):
        resto = patron.sub('', az.nz(s), count=1)
        return frozenset(az._contenido_discriminante(resto) - {'contra', 'presunto', 'supuesto'})
    casos = {s: objeto(s, _INICIO_DE_CASO) for s in clases if not _REACCION_AL_CASO.match(az.nz(s))}
    out = {}
    for s in [s for s in clases if s not in casos]:
        que = objeto(s, _REACCION_AL_CASO)
        nombres = {az.raiz(n) for n in az._nombres_propios_en_etiqueta(s, marca[0] if marca else '', list(marca[1:]))}
        if len(que) < 3 or not nombres & {az.raiz(w) for w in que}:
            continue
        iguales = [c for c, o in casos.items() if o == que]
        if iguales:
            out[s] = max(iguales, key=lambda c: len(clases[c]))
            for i in clases[s]:
                rows[i]['Subtema_IA'] = out[s]
    return out


def unir_subtemas_vecinos(rows: List[dict], km: dict, cfg: dict, consulta: Optional[Callable[[str, str], str]],
                          protegidos: Sequence[str] = (), separadas: Sequence[Sequence[int]] = ()) -> Dict[str, str]:
    """{subtema anterior: subtema del hecho}. La vuelta final de
    `consolidar_hechos` ve todos los hechos a la vez y con 80 o más se le pasan
    pares evidentes («Visita de X a Y» y «Proyectos de X»). Esta mira solo los
    que se parecen, ya con los subtemas definitivos, y usa las mismas
    validaciones. No cambia el tono. Nunca lanza."""
    az = _az()
    if not consulta:
        return {}
    fuera = {az.nz(x) for x in protegidos} | {'', '-', az.nz(SUB_FOTO), az.nz(SUB_RELACIONADO)}
    clases: Dict[str, List[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        s = az.nz(str(r.get('Subtema_IA') or ''))
        if s not in fuera and not r.get('is_duplicate'):
            clases[s].append(i)
    if len(clases) < 2:
        return {}
    marca = [cfg.get('brand') or ''] + list(cfg.get('aliases') or []) + list(cfg.get('voceros') or [])
    try:
        grupos, etiquetas = _grupos_de_subtemas(rows, clases, km)
        pares = pares_vecinos(grupos, etiquetas, marca, lugares_de(
            [az._titulo_fila(r, km) for r in rows] + [str(r.get('Contexto analizado') or '') for r in rows]))
        if not pares:
            return {}
        en_par = {g for p in pares for g in p}
        grupos = [g for g in grupos if g['grupo'] in en_par]
        antes = {g['grupo']: etiquetas[g['grupo']]['sub_tema'] for g in grupos}
        de_fila = {i: g['grupo'] for g in grupos for i in g['idxs']}
        sep = separados_por_mayoria(separadas, de_fila)
        pregunta = '\nPARES POR DECIDIR (¿cuentan el MISMO CASO? La denuncia, su desmentido, las respuestas y el ' \
                   'desenlace son un caso; compartir solo la persona o el tema no basta):\n' + '\n'.join(
            '- %d y %d' % p for p in pares)
        hechos = consolidar_hechos(cfg, grupos, {g: etiquetas[g] for g in antes}, lambda s, u: consulta(s, u + pregunta),
                                   separados=sep, lote_de={g: g for g in antes})
    except Exception:  # noqa: BLE001 - esta vuelta nunca tumba la corrida
        return {}
    out = {}
    for g in grupos:
        nuevo = hechos.get(g['grupo'])
        if nuevo and nuevo != antes[g['grupo']]:
            out[antes[g['grupo']]] = nuevo
            for i in g['idxs']:
                rows[i]['Subtema_IA'] = nuevo
    return out


PROMPT_AJENAS = (
    'Eres editor de un monitoreo de medios en Colombia. Un subtema reúne muchas notas de un caso, y algunas no '
    'mencionan lo que ese subtema nombra. Para cada NOTA decide si de todos modos cuenta ese caso o si cuenta el hecho '
    'de otro subtema que ya existe.\n__REGLA_UN_CASO__\n'
    'Una nota que resume varias noticias se queda si una de ellas es del caso. Ante la duda, se queda. Responde SOLO '
    'JSON, solo con las notas que cambian: {"notas":[{"id":1,"sub_tema":"copia exacta de uno de los OTROS SUBTEMAS"}]}. '
    'Si no cambia ninguna: {"notas":[]}.')
MIN_NOTAS_CASO = 5


def notas_ajenas(sub: str, notas: Sequence[Tuple[str, str]], marca: Sequence[str] = ()) -> List[int]:
    """Posiciones de las notas (titular, texto) que no traen NADA de lo que el
    subtema nombra, aparte de los nombres propios: en «Denuncia de plan contra
    Ana Ruiz», las que no dicen ni denuncia ni plan. Solo cuentan si son hasta
    una de cada cinco: si son más, el que está mal es el subtema."""
    if len(notas) < MIN_NOTAS_CASO:
        return []
    que = _lo_que_nombra(sub, marca)
    if len(que) < 2:
        return []
    out = [k for k, (t, x) in enumerate(notas) if not _lo_dice(que, '%s %s' % (t, x))]
    return out if len(out) * 5 <= len(notas) else []


def _lo_que_nombra(sub: str, marca: Sequence[str] = ()) -> Set[str]:
    az = _az()
    nombres = {az.raiz(n) for n in az._nombres_propios_en_etiqueta(sub, marca[0] if marca else '', list(marca[1:]))}
    return {w for w in az._contenido_discriminante(sub) - az.GENERICO_NO_UNEN - {'contra', 'presunto', 'supuesto', 'caso'}
            if az.raiz(w) not in nombres}


def _lo_dice(palabras: Set[str], texto: str) -> int:
    az = _az()
    en_nota = az._contenido_discriminante(texto)
    return sum(any(az._emparentado(a, b) for b in en_nota) for a in palabras)


def reubicar_notas_ajenas(rows: List[dict], km: dict, cfg: dict, consulta: Optional[Callable[[str, str], str]],
                          protegidos: Sequence[str] = ()) -> Dict[int, str]:
    """{fila: subtema nuevo}. Al unir un caso entero se cuelan notas de otro
    asunto de la misma persona (piden justicia por el crimen y quedan en la
    denuncia de un plan). El código señala las que no dicen nada de lo que el
    subtema nombra; el modelo decide, y solo puede moverlas a un subtema que ya
    existe y del que la nota sí habla. No cambia el tono. Nunca lanza."""
    az = _az()
    if not consulta:
        return {}
    fuera = {az.nz(x) for x in protegidos} | {'', '-', az.nz(SUB_FOTO), az.nz(SUB_RELACIONADO)}
    marca = [cfg.get('brand') or ''] + list(cfg.get('aliases') or []) + list(cfg.get('voceros') or [])
    clases: Dict[str, List[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        s = str(r.get('Subtema_IA') or '').strip()
        if az.nz(s) not in fuera and not r.get('is_duplicate'):
            clases[s].append(i)
    objeto = {s: _lo_que_nombra(s, marca) for s in clases}
    lugares = lugares_de([az._titulo_fila(r, km) for r in rows] + [str(r.get('Contexto analizado') or '') for r in rows])
    nombres = {s: set(az._nombres_propios_en_etiqueta(s, marca[0], marca[1:])) - lugares - set(az.CONECT) for s in clases}

    def habla_de(sub, texto):
        """Nombra a su protagonista y algo del hecho, o la mitad del hecho."""
        n = _lo_dice(objeto[sub], texto)
        return n and (n >= 2 and n * 2 >= len(objeto[sub]) or bool(nombres[sub] & set(az.nz(texto).split())))
    out: Dict[int, str] = {}
    for s, idxs in list(clases.items()):
        # Las filas del mismo titular son una sola nota y se mueven juntas.
        por_titular: Dict[str, List[int]] = defaultdict(list)
        for i in idxs:
            por_titular[az.nz(az._titulo_fila(rows[i], km))].append(i)
        notas = [(az._titulo_fila(rows[ms[0]], km), ' '.join(
            '%s %s' % (rows[i].get('Contexto analizado') or '', az._texto_fila(rows[i], km)[:1500]) for i in ms))
            for ms in por_titular.values()]
        filas = list(por_titular.values())
        pedidas = {}
        for k in notas_ajenas(s, notas, marca)[:12]:
            # Los subtemas de los que la nota sí habla, el más parecido primero.
            opciones = sorted((o for o in clases if o != s and habla_de(o, ' '.join(notas[k]))),
                              key=lambda o: (-_lo_dice(az._contenido_discriminante(o), ' '.join(notas[k])), -len(clases[o])))[:6]
            if opciones:
                pedidas[k] = opciones
        if not pedidas:
            continue
        otras = [t for k, (t, _x) in enumerate(notas) if k not in pedidas][:6]
        pedido = 'SUBTEMA: «%s» (%d notas). Así son las demás:\n%s\n\nNOTAS POR DECIDIR:\n%s' % (
            s, len(idxs), '\n'.join('- %s' % az.sq(t)[:160] for t in otras), '\n'.join(
                'id=%d | TITULAR: %s | TEXTO: %s | DONDE SALE EL CLIENTE: %s | OTROS SUBTEMAS: %s' % (
                    k, az.sq(notas[k][0])[:200], az.sq(az._texto_fila(rows[filas[k][0]], km))[:900],
                    az.sq(rows[filas[k][0]].get('Contexto analizado') or '')[:600],
                    ' / '.join('«%s»' % o for o in ops)) for k, ops in pedidas.items()))
        try:
            import motor_haiku as mh
            txt = consulta(PROMPT_AJENAS.replace('__REGLA_UN_CASO__', mh.REGLA_UN_CASO), pedido) or ''
            datos = json.loads(txt[txt.find('{'):txt.rfind('}') + 1]).get('notas') or []
            for d in datos:
                k = int(d.get('id'))
                nuevo = next((o for o in pedidas.get(k, ()) if az.nz(o) == az.nz(str(d.get('sub_tema') or ''))), '')
                for i in filas[k] if nuevo else ():
                    rows[i]['Subtema_IA'] = out[i] = nuevo
        except Exception:  # noqa: BLE001 - sin respuesta válida la nota se queda
            continue
    return out


def unir_hechos_entre_lotes(rows: List[dict], lotes: Sequence[Sequence[int]], km: dict, ai_config: dict,
                            col_marca: str = 'Marca analizada') -> dict:
    """Dossieres por lotes: el mismo hecho en dos lotes termina con el mismo
    subtema, para cualquier cliente. No cambia el tono. Nunca lanza."""
    az = _az()
    cfg = dict(ai_config or {})
    out = {'hechos': 0, 'filas': 0, 'costo_usd': 0.0, 'cambios': {}}
    if len(lotes) < 2 or not cfg.get('consolidar_hechos', True) or cfg.get('subtemas_cerrados') \
            or cfg.get('columnas_ia') == 'tono':
        return out
    haiku = str(cfg.get('motor') or '').lower() == 'haiku'
    if not haiku and not str(cfg.get('api_key') or '').strip():
        return out
    fijos = {az.nz(str((r or {}).get('subtema') or '')) for r in
             list(cfg.get('subtemas_fijos') or []) + list(cfg.get('rotulos_fijos') or []) if isinstance(r, dict)}
    fijos |= {'', '-', az.nz(SUB_FOTO), az.nz(SUB_RELACIONADO)}
    uso = {'input': 0, 'output': 0, 'llamadas': 0}
    if haiku:
        import motor_haiku as mh
        mh.CONSULTAS.clear()
        consulta = mh.consulta_simple
    else:
        llm = {'api_key': cfg.get('api_key') or '', 'model': cfg.get('model') or az.MODELO_DEFECTO,
               'base_url': cfg.get('base_url') or az.BASE_URL_DEFECTO, 'timeout': int(cfg.get('timeout') or 120)}

        def consulta(s, u):
            return az.llamar_llm(llm, [{'role': 'system', 'content': s}, {'role': 'user', 'content': u}],
                                 max_tokens=6000, uso=uso)
    por_marca: Dict[str, Dict[str, List[int]]] = defaultdict(lambda: defaultdict(list))
    en_lotes: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
    for n, idxs in enumerate(lotes):
        for i in idxs:
            s = az.nz(str(rows[i].get('Subtema_IA') or ''))
            if s not in fijos and not rows[i].get('is_duplicate'):
                por_marca[str(rows[i].get(col_marca) or '')][s].append(i)
                en_lotes[(str(rows[i].get(col_marca) or ''), s)].add(n)
    for marca, clases in por_marca.items():
        grupos, etiquetas = _grupos_de_subtemas(rows, clases, km)
        lote_de = {}
        for gid, s in enumerate(clases, 1):
            # Un subtema que ya está en varios lotes se compara con todos.
            ns = en_lotes[(marca, s)]
            lote_de[gid] = next(iter(ns)) if len(ns) == 1 else -gid
        propia = dict(cfg, brand=marca or cfg.get('brand') or '')
        try:
            hechos = consolidar_hechos(propia, grupos, etiquetas, consulta, lote_de=lote_de)
        except Exception:  # noqa: BLE001 - unir lotes nunca tumba la corrida
            continue
        out['hechos'] += len(set(hechos.values()))
        for g in grupos:
            for i in g['idxs'] if g['grupo'] in hechos else ():
                if rows[i].get('Subtema_IA') != hechos[g['grupo']]:
                    rows[i]['Subtema_IA'] = hechos[g['grupo']]
                    out['cambios'][i] = hechos[g['grupo']]
    # Con todos los lotes juntos cambia qué es mayoría.
    antes = {i: r.get('Subtema_IA') for i, r in enumerate(rows)}
    try:
        nombrar_por_mayoria(rows, km, consulta, str(cfg.get('brand') or ''), fijos,
                            list(cfg.get('aliases') or []) + list(cfg.get('voceros') or []))
    except Exception:  # noqa: BLE001
        pass
    out['cambios'].update({i: r['Subtema_IA'] for i, r in enumerate(rows) if r.get('Subtema_IA') != antes[i]})
    out['filas'] = len(out['cambios'])
    out['costo_usd'] = round(sum(mh.CONSULTAS), 6) if haiku else az._costo_aprox_usd(cfg.get('model'), uso)[0]
    return out


def restituir_rotulos(rows: List[dict], mapa: Dict[int, int], km: dict, modelo: Dict[int, str],
                      hechos: Dict[int, str], noticias: Sequence[Sequence[int]],
                      brand: str = '', aliases: Sequence[str] = ()) -> int:
    """Pase sobre las filas volcadas: el subtema del hecho consolidado manda,
    y una noticia cuyo rótulo final no escribió el modelo (un recorte del
    titular o del cuerpo) recupera el del modelo si está bien formado, es
    fiel a la nota y no lo usa otra noticia. Devuelve filas cambiadas."""
    az = _az()
    nz = az.nz
    del_modelo = {nz(s) for s in list(modelo.values()) + list(hechos.values()) if s}
    usan = defaultdict(set)
    for n, ms in enumerate(noticias):
        for i in ms:
            usan[nz(rows[i].get('Subtema_IA') or '')].add(n)
    cambios = 0
    for n, ms in enumerate(noticias):
        c = Counter(hechos[mapa[i]] for i in ms if mapa.get(i) in hechos)
        nuevo = c.most_common(1)[0][0] if c else ''
        actuales = {nz(rows[i].get('Subtema_IA') or '') for i in ms}
        if not nuevo:
            if actuales <= del_modelo:
                continue
            tits = [az._titulo_fila(rows[i], km) for i in ms]
            texto = ' '.join(tits + [az._texto_fila(rows[i], km) for i in ms[:10]])
            for s, _k in Counter(modelo.get(mapa.get(i)) or '' for i in ms).most_common():
                if s and rotulo_valido(s) and not _copia_literal(s, tits) and usan[nz(s)] <= {n} \
                        and az._etiqueta_fiel_a_texto(s, '', texto, brand, aliases) \
                        and _nombra_el_asunto(s, texto, [brand]):
                    nuevo = s
                    break
        if not nuevo:
            continue
        for i in ms:
            if rows[i].get('Subtema_IA') != nuevo:
                rows[i]['Subtema_IA'] = nuevo
                cambios += 1
        usan[nz(nuevo)].add(n)
    return cambios
