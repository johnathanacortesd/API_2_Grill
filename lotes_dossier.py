"""v4.93 — Procesamiento por lotes para dossieres de más de TAM_LOTE_FILAS filas.

El motor compara cada noticia con las demás (agrupación, unificación), así que
su costo crece con el cuadrado de las filas: 1.000 filas tardan ~3,5 veces lo
que tardan 500. Con archivos grandes se procesa por lotes, en orden:

1. Se arman "noticias" sobre TODO el archivo (mismo titular normalizado, mismo
   comienzo del resumen, filas de la misma nota con varias menciones y
   duplicadas con su original). Una noticia nunca se parte entre lotes.
2. Los lotes se llenan en el orden del archivo hasta TAM_LOTE_FILAS filas.
3. Cada lote corre por el motor normal. Antes, recibe como candidatos los
   temas ya creados en lotes anteriores (mismos nombres de tema).
4. Después de cada lote, las noticias iguales o casi iguales (mismo criterio
   de `memoria_cliente.buscar_referencia`) a una de un lote anterior toman su
   mismo Tono_IA, Subtema_IA y Tema_IA, medidos hacia la misma marca.
5. Las notas del mismo hecho que cayeron en lotes distintos, aunque lo cuenten
   con otras palabras, toman un solo subtema (`unir_hechos_entre_lotes`); el
   tono de cada nota no cambia.
6. Al final, el mismo subtema lleva el mismo tema en todo el archivo.

Con TAM_LOTE_FILAS filas o menos este módulo no se usa.
"""
from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from unidecode import unidecode

TAM_LOTE_FILAS = 800

_RX_PAL = re.compile(r"[a-z0-9ñ]+")
_VACIAS = {"", "-", "nan", "none", "n/a"}


def _norm(texto) -> str:
    return " ".join(_RX_PAL.findall(unidecode(str(texto or "")).lower()))


def _celda(v) -> str:
    if isinstance(v, dict):
        v = v.get("value")
    s = str(v if v is not None else "").strip()
    return "" if s.lower() in ("nan", "none") else s


class _DSU:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, a: int) -> int:
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def noticias_globales(rows: Sequence[dict], km: dict) -> List[int]:
    """Id de noticia por fila (el índice de su primera fila). O(n)."""
    n = len(rows)
    dsu = _DSU(n)
    tk, rk = km.get("titulo", "Título"), km.get("resumen", "Resumen - Aclaracion")
    idk, dk = km.get("idnoticia", "ID Noticia"), km.get("idduplicada", "ID duplicada")
    primero: Dict[Tuple[str, str], int] = {}

    def _clave(tipo: str, valor: str, i: int) -> None:
        if not valor:
            return
        k = (tipo, valor)
        if k in primero:
            dsu.union(primero[k], i)
        else:
            primero[k] = i

    for i, r in enumerate(rows):
        _clave("idx", str(r.get("original_index", "")), i)
        tit = _norm(_celda(r.get(tk)))
        if len(tit.split()) >= 4:
            _clave("tit", tit, i)
        res = _norm(_celda(r.get(rk))).split()
        if len(res) >= 12:
            _clave("res", " ".join(res[:25]), i)
        _clave("id", _celda(r.get(idk)), i)
    for i, r in enumerate(rows):
        dup = _celda(r.get(dk))
        if dup and ("id", dup) in primero:
            dsu.union(primero[("id", dup)], i)
    return [dsu.find(i) for i in range(n)]


def armar_lotes(noticias: Sequence[int], tam: int = TAM_LOTE_FILAS) -> List[List[int]]:
    """Lotes de índices de fila, en orden del archivo, sin partir noticias."""
    miembros: Dict[int, List[int]] = defaultdict(list)
    for i, g in enumerate(noticias):
        miembros[g].append(i)
    lotes: List[List[int]] = []
    actual: List[int] = []
    for g in sorted(miembros, key=lambda g: miembros[g][0]):
        idxs = miembros[g]
        if actual and len(actual) + len(idxs) > tam:
            lotes.append(actual)
            actual = []
        actual.extend(idxs)
    if actual:
        lotes.append(actual)
    return [sorted(l) for l in lotes]


class IndiceReferencias:
    """Noticias ya clasificadas en lotes anteriores, con búsqueda por
    palabras compartidas para no comparar cada fila contra todas."""

    def __init__(self):
        self.refs: List[dict] = []
        self._inv: Dict[str, List[int]] = defaultdict(list)

    @staticmethod
    def _tokens(titulo: str, texto: str) -> set:
        pal = [w for w in _norm(titulo).split() if len(w) >= 5]
        pal += [w for w in _norm(texto).split()[:30] if len(w) >= 6]
        return set(pal)

    def agregar(self, ref: dict) -> None:
        j = len(self.refs)
        self.refs.append(ref)
        for t in self._tokens(ref["titulo"], ref["texto"]):
            self._inv[t].append(j)

    def candidatos(self, titulo: str, texto: str, marca: str, maximo: int = 40) -> List[dict]:
        cuenta: Counter = Counter()
        for t in self._tokens(titulo, texto):
            lista = self._inv.get(t)
            if lista and len(lista) < 2000:  # palabras demasiado comunes no ayudan
                cuenta.update(lista)
        return [self.refs[j] for j, c in cuenta.most_common(maximo)
                if c >= 2 and self.refs[j]["marca"] == marca]


def _valor(r: dict, col: str) -> str:
    v = str(r.get(col) or "").strip()
    return "" if v.lower() in _VACIAS else v


def anclar_a_lotes_previos(rows: List[dict], idxs: Sequence[int], noticias: Sequence[int],
                           indice: IndiceReferencias, km: dict, col_marca: str) -> int:
    """Las noticias del lote iguales o casi iguales a una ya clasificada
    toman su tono, subtema y tema. Devuelve cuántas filas cambiaron."""
    import memoria_cliente
    tk, rk = km.get("titulo", "Título"), km.get("resumen", "Resumen - Aclaracion")
    por_noticia: Dict[int, List[int]] = defaultdict(list)
    for i in idxs:
        por_noticia[noticias[i]].append(i)
    cambios = 0
    for miembros in por_noticia.values():
        ref = None
        for i in miembros:
            r = rows[i]
            tit, txt = _celda(r.get(tk)), _celda(r.get(rk))
            cands = indice.candidatos(tit, txt, str(r.get(col_marca) or ""))
            if cands:
                ref = memoria_cliente.buscar_referencia(cands, tit, [txt] if txt else [])
            if ref:
                break
        if not ref:
            continue
        for i in miembros:
            r = rows[i]
            for col in ("Tono_IA", "Subtema_IA", "Tema_IA"):
                if ref.get(col) and _valor(r, col) and r.get(col) != ref[col]:
                    r[col] = ref[col]
                    cambios += 1
    return cambios


def registrar_lote(rows: List[dict], idxs: Sequence[int], indice: IndiceReferencias,
                   km: dict, col_marca: str) -> None:
    tk, rk = km.get("titulo", "Título"), km.get("resumen", "Resumen - Aclaracion")
    for i in idxs:
        r = rows[i]
        if r.get("is_duplicate") or not _valor(r, "Subtema_IA") and not _valor(r, "Tono_IA"):
            continue
        indice.agregar({
            "titulo": _celda(r.get(tk)), "texto": _celda(r.get(rk)),
            "subtema": _valor(r, "Subtema_IA") or "-",
            "Tono_IA": _valor(r, "Tono_IA"), "Subtema_IA": _valor(r, "Subtema_IA"),
            "Tema_IA": _valor(r, "Tema_IA"), "marca": str(r.get(col_marca) or ""),
        })


def temas_de(rows: Sequence[dict]) -> List[str]:
    vistos, out = set(), []
    for r in rows:
        t = _valor(r, "Tema_IA")
        if t and t.lower() not in vistos:
            vistos.add(t.lower())
            out.append(t)
    return out


def fusionar_analisis(base: dict, nuevo: dict) -> dict:
    base = dict(base or {})
    if not base:
        base = dict(nuevo or {})
        base["para_revisar"] = list((nuevo or {}).get("para_revisar") or [])
        base["tiempos"] = dict((nuevo or {}).get("tiempos") or {})
        return base
    nuevo = nuevo or {}
    base["costo_aprox_usd"] = round(float(base.get("costo_aprox_usd") or 0)
                                    + float(nuevo.get("costo_aprox_usd") or 0), 4)
    base["para_revisar"] = list(base.get("para_revisar") or []) + list(nuevo.get("para_revisar") or [])
    tiempos = dict(base.get("tiempos") or {})
    for k, v in (nuevo.get("tiempos") or {}).items():
        try:
            tiempos[k] = round(float(tiempos.get(k) or 0) + float(v or 0), 2)
        except (TypeError, ValueError):
            pass
    base["tiempos"] = tiempos
    if nuevo.get("marcas_analizadas"):
        m = dict(base.get("marcas_analizadas") or {})
        for k, v in nuevo["marcas_analizadas"].items():
            if k in m and isinstance(v, dict):
                m[k] = dict(m[k], filas=int(m[k].get("filas") or 0) + int(v.get("filas") or 0),
                            ok=bool(m[k].get("ok")) and bool(v.get("ok")))
            else:
                m[k] = v
        base["marcas_analizadas"] = m
    return base


def enrich_por_lotes(rows: List[dict], km: dict, ai_config: dict, ai_extra: dict,
                     correr_lote: Callable[[List[dict], dict, Callable], Tuple[List[dict], dict]],
                     progress: Optional[Callable[[int, str], None]] = None,
                     col_marca: str = "Marca analizada",
                     tam: int = TAM_LOTE_FILAS) -> Tuple[List[dict], dict]:
    """Corre `correr_lote(filas, ai_extra, progreso)` por lotes y deja las
    filas en el orden original, con tono/subtema/tema coherentes entre lotes."""
    t0 = time.time()
    noticias = noticias_globales(rows, km)
    lotes = armar_lotes(noticias, tam)
    indice = IndiceReferencias()
    analisis: dict = {}
    anclados = 0
    tax_usuario = ai_extra.get("taxonomia")
    tax_auto = not isinstance(tax_usuario, dict) and (
        not tax_usuario or str(tax_usuario).lower().startswith("autom"))
    temas_previos: List[str] = []
    for n, idxs in enumerate(lotes, 1):
        sub = [rows[i] for i in idxs]
        for pos, r in zip(idxs, sub):
            r["_pos_lote"] = pos
        extra = dict(ai_extra)
        if tax_auto and temas_previos:
            # Mismos nombres de tema que en los lotes anteriores (como
            # candidatos: un hecho nuevo todavía puede abrir otro tema).
            extra["taxonomia"] = {"temas": list(temas_previos), "reglas": []}
        lo, hi = 70 + int(23 * (n - 1) / len(lotes)), 70 + int(23 * n / len(lotes))

        def _prog(pct, msg, _n=n, _lo=lo, _hi=hi, _f=len(idxs)):
            loc = max(0.0, min(1.0, (float(pct) - 70) / 23.0))
            if progress:
                progress(int(_lo + (_hi - _lo) * loc),
                         "Lote %d de %d (%d filas) · %s" % (_n, len(lotes), _f, msg))

        salida, res = correr_lote(sub, extra, _prog)
        # El motor puede devolver otras dicts u otro orden: se reubican.
        for r in salida:
            pos = r.get("_pos_lote")
            if isinstance(pos, int):
                rows[pos] = r
        anclados += anclar_a_lotes_previos(rows, idxs, noticias, indice, km, col_marca)
        registrar_lote(rows, idxs, indice, km, col_marca)
        if tax_auto:
            for t in temas_de(rows[i] for i in idxs):
                if t.lower() not in {x.lower() for x in temas_previos}:
                    temas_previos.append(t)
        analisis = fusionar_analisis(analisis, res)
    from precision_marca import unir_hechos_entre_lotes
    if progress:
        progress(93, "Uniendo los hechos que quedaron en lotes distintos…")
    union = unir_hechos_entre_lotes(rows, lotes, km, dict(ai_config or {}, **(ai_extra or {})), col_marca)
    cambios = union.pop("cambios")
    if cambios:
        idk = km.get("idnoticia", "ID Noticia")
        por_id = {str(rows[i].get(idk) or ""): s for i, s in cambios.items()}
        for x in analisis.get("para_revisar") or []:
            if x.get("id") and str(x["id"]) in por_id:
                x["subtema"] = por_id[str(x["id"])]
    analisis["costo_aprox_usd"] = round(float(analisis.get("costo_aprox_usd") or 0) + union["costo_usd"], 4)
    for r in rows:
        r.pop("_pos_lote", None)
    analisis["lotes"] = {"lotes": len(lotes), "filas_por_lote": tam,
                         "filas_ancladas_a_lotes_previos": anclados,
                         "hechos_unidos_entre_lotes": union["hechos"],
                         "segundos": round(time.time() - t0, 1)}
    return rows, analisis
