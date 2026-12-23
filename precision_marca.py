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
"""
from __future__ import annotations

import copy
import json
import re
from collections import Counter, defaultdict
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

TAM_BLOQUE_HECHOS = 60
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


_DEPENDE = re.compile(
    r'^(?:"|«|“)?\s*(?:la entidad|el organismo|el ente|la instituci[oó]n|la funcionaria|el funcionario|'
    r'el mandatario|la administraci[oó]n|ella|adem[aá]s|tambi[eé]n|asimismo|as[ií] mismo|sin embargo|'
    r'no obstante|por su parte|en respuesta|al respecto)\b', re.I)


def contexto_para_modelo(contexto: str, texto: str, terminos: Sequence[str],
                         tope: int = TOPE_CONTEXTO_MODELO) -> str:
    """Contexto analizado + TODAS las demás oraciones donde sale la marca (y
    la siguiente, si depende de ella). La columna «Contexto analizado» se
    corta a pocas oraciones: una crítica a la marca más abajo no llegaba al
    modelo. Si no cabe todo, entran primero las que traen crítica."""
    az = _az()
    contexto = str(contexto or '').strip()
    pat = _patron(terminos)
    if not pat:
        return contexto
    ors = _oraciones(texto)
    ya = az.nz(contexto)
    extra: List[Tuple[int, str]] = []
    for k, o in enumerate(ors):
        propia = bool(pat.search(az.nz(o)))
        sigue = k > 0 and _DEPENDE.match(o) and bool(pat.search(az.nz(ors[k - 1])))
        n = az.nz(o)
        if (propia or sigue) and n and n not in ya:
            ya += ' ' + n
            extra.append((k, o))
    libre = tope - len(contexto)
    elegidas = []
    for k, o in sorted(extra, key=lambda x: (not az.CRITICA_PAT.search(x[1]), x[0])):
        if len(o) + 5 <= libre:
            elegidas.append((k, o))
            libre -= len(o) + 5
    return ' […] '.join([x for x in [contexto] if x] + [o for _k, o in sorted(elegidas)])


_CREDITO = re.compile(
    r'^\W*(?:[^\s:]+\s+){0,4}?(?:(?:fotos?|fotograf[ií]as?|cr[eé]ditos?|im[aá]genes|imagen|cortes[ií]a|'
    r'captura de (?:video|pantalla))\s*(?::|\||/|-|–|cortes[ií]a)|cortes[ií]a\s+(?:de\s+)?)\s*', re.I)
_ENLACE = re.compile(
    r'^\W*(?:lea|lee|vea|mira|mire|consulte|conozca|escuche)\s+(?:tambi[eé]n|adem[aá]s|m[aá]s|aqu[ií])\b'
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
                if (m or etiqueta_antes) and len(o.split()) <= 40:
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

PROMPT_HECHOS = (
    'Eres editor jefe de un monitoreo de medios en Colombia. Recibes las noticias de un dossier (cada id '
    'es una nota o un grupo de notas iguales) con el subtema que les puso otro analista, que trabajó sin '
    'ver el dossier completo. Tu tarea es que cada HECHO tenga UN solo subtema.\n'
    '1. Agrupa los ids que cuentan el MISMO HECHO aunque cambien el medio, el titular, las palabras, el '
    'ángulo o el papel del cliente. El tono NO cuenta: una nota a favor y otra neutra del mismo hecho van juntas.\n'
    '2. Un caso que avanza es UN solo hecho: el ataque, las declaraciones, la búsqueda, las capturas, la '
    'muerte y las despedidas de la víctima. Nómbralo por el caso completo («Ataque y muerte del profesor '
    'Juan Cubillos»), no por una etapa («Captura de atacantes…») ni por algo que todavía no ha pasado.\n'
    '3. NO agrupes hechos distintos que solo comparten entidad, vocero, ciudad, sector o palabras '
    '(dos anuncios del mismo alcalde, el mismo tipo de hecho en dos municipios o con dos víctimas). Una '
    'crítica con protagonista propio es otro hecho («Peñalosa critica a la Alcaldía por el Bronx» frente a '
    '«Entrega de primera etapa del Bronx»). Ante la duda, NO agrupes.\n'
    '4. Subtema del hecho: frase nominal completa de 3 a 8 palabras que sirva para TODAS sus notas, con el '
    'nombre, lugar o programa que lo distingue. Si uno de los propuestos ya lo hace, cópialo tal cual. Sin '
    'comas ni paréntesis; no empieza con verbo, número ni guion; no copia un titular; no repite a la '
    'entidad como tema.\n'
    'Responde SOLO JSON, solo con los hechos que reúnen 2 o más ids: '
    '{"hechos":[{"ids":[1,2],"sub_tema":"..."}]}. Si no hay ninguno: {"hechos":[]}.')


def _pedido_hechos(cfg: dict, bloque: Sequence[dict], etiquetas: Dict[int, dict]) -> str:
    az = _az()
    lineas = ['CLIENTE: %s' % (cfg.get('brand') or '')]
    if (cfg.get('guia_subtema') or '').strip():
        lineas.append('GUÍA DE SUBTEMAS DEL CLIENTE: %s' % cfg['guia_subtema'].strip())
    lineas.append('NOTICIAS:')
    for g in bloque:
        lineas.append('id=%d | SUBTEMA: «%s» | TITULAR: %s | CONTEXTO: %s' % (
            g['grupo'], (etiquetas.get(g['grupo']) or {}).get('sub_tema') or '',
            az.sq(g.get('titulo') or '')[:200],
            az.sq(g.get('contexto_marca') or g.get('contexto') or g.get('texto') or '')[:420]))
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


def consolidar_hechos(cfg: dict, grupos: Sequence[dict], etiquetas: Dict[int, dict],
                      consulta: Callable[[str, str], str], separados: Sequence[frozenset] = (),
                      omitir: Sequence[int] = (), workers: int = 4) -> Dict[int, str]:
    """{grupo: subtema del hecho} para los hechos con 2 o más grupos, y deja
    ese subtema en `etiquetas`. El modelo decide; el código valida:

    - cada nota comparte palabras distintivas con otra del hecho;
    - no une el mismo molde en otro lugar o con otra persona, ni pares que
      el evaluador de agrupación separó (`separados`, pares de grupos);
    - el rótulo cumple la forma y no trae nombres que no estén en las notas.

    Con varios bloques hay una segunda vuelta con un representante por hecho,
    para unir los que quedaron en bloques distintos. Nunca lanza."""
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
        juntos: List[int] = []
        for r in reps:
            otros = [i for q in reps if q != r for i in miembros[q]]
            if not any(len(dist[i] & dist[o]) >= 2 for i in miembros[r] for o in otros):
                continue
            ya = [i for q in juntos for i in miembros[q]]
            if any(frozenset((i, o)) in separados for i in miembros[r] for o in ya):
                continue
            if any(az.conflicto_entre_bloques(tits(i), cuerpo(i), tits(o), cuerpo(o), excl)
                   for i in miembros[r][:4] for o in ya[:8]):
                continue
            juntos.append(r)
        if len(juntos) < 2:
            return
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

    def bloques_de(gs):
        orden = az._orden_por_afinidad(gs, etiquetas)
        return [orden[i:i + TAM_BLOQUE_HECHOS] for i in range(0, len(orden), TAM_BLOQUE_HECHOS)]

    bloques = bloques_de(vivos)
    bloque_de = {g['grupo']: n for n, b in enumerate(bloques) for g in b}
    for hechos in preguntar(bloques):
        for h in hechos:
            if isinstance(h, dict):
                aplicar(h)
    if len(bloques) > 1:
        # Segunda vuelta: solo representantes que se parecen a uno de otro bloque.
        reps = sorted(miembros)
        inv = defaultdict(set)
        for r in reps:
            for w in dist[r]:
                inv[w].add(r)
        cerca = set()
        for r in reps:
            c = Counter(o for w in dist[r] if len(inv[w]) <= 12 for o in inv[w]
                        if bloque_de[o] != bloque_de[r])
            if any(n >= 2 for n in c.values()):
                cerca.add(r)
        if len(cerca) > 1:
            for hechos in preguntar(bloques_de([por_id[r] for r in sorted(cerca)])):
                for h in hechos:
                    if isinstance(h, dict):
                        aplicar(h)
    return {i: s for r, s in canon.items() for i in miembros[r]}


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
