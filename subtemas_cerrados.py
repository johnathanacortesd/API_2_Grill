"""
v4.90 — Subtemas de una lista cerrada para la pestaña "Columnas personalizadas".

Adición opcional: si el usuario activa "Solo mi lista de subtemas", después
del análisis normal (que no cambia) la columna Subtema_IA se reemplaza por UNA
categoría de su lista, elegida por el modelo a partir de las columnas que el
usuario indique. Sin la opción activa este módulo no se usa.

Formato de la lista (una categoría por línea):

    • Nombre de la categoría: descripción opcional
    - Otra categoría: ...
    Categoría sin descripción

Una línea que no empieza por viñeta y termina en ":" abre una sección (por
ejemplo "5 categorías específicas:"); las categorías bajo ella llevan esa
sección, que se escribe en Tema_IA (si se pidió esa columna). Una descripción que contenga
"CATEGORÍA RESIDUAL" marca la categoría de respaldo.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from unidecode import unidecode

SECCION_POR_DEFECTO = "Categorías generales"
SIN_CLASIFICAR = "Sin clasificar"

SUBTEMAS_POR_DEFECTO = """\
• Vida universitaria: Actividades del campus, eventos institucionales, ceremonias y grados, deportes, convivencia y cotidianidad de la comunidad universitaria. CATEGORÍA RESIDUAL: úsala solo si ninguna otra describe mejor el asunto central.
• Formación académica: Programas de pregrado, posgrado y educación continua, nuevas carreras, admisiones, oferta curricular, procesos pedagógicos y calidad de la enseñanza.
• Investigación y ciencia: Proyectos de investigación, publicaciones científicas, grupos de investigación, hallazgos y producción de conocimiento (cuando NO son de salud ni de ambiente).
• Innovación y transferencia tecnológica: Spin-offs, patentes, emprendimiento universitario, prototipos, alianzas industria-academia, transferencia de resultados de investigación al sector productivo.
• Extensión y proyección social: Programas de extensión, trabajo comunitario, voluntariado, vinculación con territorios, impacto social de la universidad en poblaciones vulnerables.
• Internacionalización: Convenios internacionales, movilidad académica, intercambios estudiantiles y docentes, redes globales, doble titulación y cooperación exterior.
• Política y gestión institucional: Gobierno universitario, elecciones y designación de rector y directivos, reformas estatutarias, decisiones del Consejo Superior o Académico, planes de desarrollo.
• Financiamiento y presupuesto: Presupuesto universitario, transferencias del Estado, déficit fiscal, recursos para las universidades públicas, autonomía financiera y rendición de cuentas.
• Infraestructura y campus: Construcción, renovación y mantenimiento de edificios, laboratorios, bibliotecas, sedes regionales y espacios físicos universitarios.
• Tecnología e innovación digital: Transformación digital, plataformas virtuales, educación en línea, inteligencia artificial, ciberseguridad y herramientas tecnológicas institucionales.
• Bienestar universitario: Salud mental, apoyo psicosocial, alimentación, becas, subsidios, permanencia estudiantil y programas de apoyo socioeconómico a estudiantes.
• Diversidad e inclusión: Equidad de género, inclusión de personas con discapacidad, enfoque diferencial, comunidades étnicas, LGBTQ+ y políticas antidiscriminación.
• Medio ambiente y sostenibilidad: Gestión ambiental del campus, investigación en ecología, cambio climático, biodiversidad, energías limpias y compromisos de sostenibilidad.
• Relaciones con el Estado y política pública: Interacción con el gobierno nacional y territorial, asesoría a políticas públicas, relación con el Congreso, Ministerio de Educación y entidades estatales.
• Conflicto, orden público y seguridad: Protestas, bloqueos, tropeles, cierres de campus, vandalismo, orden público, seguridad universitaria, agresiones y conflictos internos.
• Cultura y patrimonio: Museos, archivos, colecciones, expresiones artísticas, patrimonio cultural de la universidad, festivales y actividades culturales.
• Salud pública y ciencias de la salud: Facultades de medicina, enfermería y odontología, investigación médica o clínica, hospitales universitarios, epidemiología y respuesta a emergencias sanitarias.
• Opinión y análisis experto: Declaraciones de académicos como fuente experta sobre coyunturas ajenas a la universidad, columnas de opinión y posicionamiento público ante temas nacionales.

5 categorías específicas:

• Reforma a la educación superior: Debates, proyectos de ley y políticas sobre el sistema de educación superior en Colombia, reforma a la Ley 30, financiación del sistema y autonomía.
• Acreditación y calidad educativa: Acreditación institucional y de programas, rankings universitarios (QS, THE, ScimagoIR...), evaluación de calidad, pares académicos y certificaciones.
• Propiedad intelectual y derechos de autor: Conflictos sobre patentes, derechos de publicación, acceso abierto, uso de obras académicas y política de propiedad intelectual universitaria.
• Relación universidad-empresa: Contratos con el sector privado, centros de investigación financiados por empresas, conflictos de interés, consultoría académica y spin-offs empresariales.
• Crisis o emergencia institucional: Crisis GRAVES y sostenidas: paros prolongados, intervenciones externas, escándalos administrativos, crisis de gobernanza o colapso de servicios.
"""

_VINETA = re.compile(r"^\s*(?:[•·\-\*–—▪●◦]|\d+[\.\)])\s*")
_RESIDUAL = re.compile(r"categor[ií]a\s+residual", re.IGNORECASE)


@dataclass(frozen=True)
class Categoria:
    nombre: str
    descripcion: str = ""
    seccion: str = SECCION_POR_DEFECTO
    residual: bool = False


def _clave(texto: str) -> str:
    t = unidecode(str(texto or "")).lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def _nombre_seccion(linea: str) -> str:
    s = linea.strip().rstrip(":").strip()
    s = re.sub(r"^\d+\s+", "", s)  # "5 categorías específicas" -> "categorías específicas"
    return (s[:1].upper() + s[1:]) if s else SECCION_POR_DEFECTO


def parse_lista_subtemas(texto: str) -> List[Categoria]:
    """Convierte el texto del usuario en categorías únicas, en orden."""
    categorias: List[Categoria] = []
    vistos = set()
    seccion = SECCION_POR_DEFECTO
    for bruta in str(texto or "").splitlines():
        linea = bruta.strip()
        if not linea:
            continue
        tiene_vineta = bool(_VINETA.match(linea))
        if not tiene_vineta and linea.endswith(":"):
            seccion = _nombre_seccion(linea)
            continue
        linea = _VINETA.sub("", linea, count=1).strip()
        if ":" in linea:
            nombre, desc = linea.split(":", 1)
        else:
            nombre, desc = linea, ""
        nombre, desc = nombre.strip(), desc.strip()
        if not nombre:
            continue
        k = _clave(nombre)
        if k in vistos:
            continue
        vistos.add(k)
        categorias.append(Categoria(nombre, desc, seccion, bool(_RESIDUAL.search(desc))))
    return categorias


def categoria_respaldo(categorias: Sequence[Categoria]) -> str:
    """La categoría residual si existe; si no, 'Sin clasificar'."""
    for c in categorias:
        if c.residual:
            return c.nombre
    return SIN_CLASIFICAR


def texto_de_columnas(fila: Dict[str, Any], columnas: Sequence[str], max_chars: int = 2400) -> str:
    """Une los valores de las columnas elegidas como 'Columna: valor'."""
    partes = []
    for col in columnas:
        v = fila.get(col, "")
        if v is None:
            continue
        s = str(v).strip()
        if not s or s.lower() == "nan":
            continue
        partes.append(f"{col}: {s}" if len(columnas) > 1 else s)
    return "\n".join(partes)[:max_chars]


SISTEMA_SUBTEMA_CERRADO = (
    "Eres analista de medios. Clasificas cada noticia en UNA sola categoría de "
    "una lista cerrada, según su asunto central. No inventas categorías. "
    "Respondes únicamente con JSON válido."
)


def prompt_subtema_cerrado(texto: str, categorias: Sequence[Categoria],
                           marca: str = "", aliases: Sequence[str] = ()) -> str:
    lineas = []
    secciones = []
    for c in categorias:
        if c.seccion not in secciones:
            secciones.append(c.seccion)
    for sec in secciones:
        if len(secciones) > 1:
            lineas.append(f"[{sec}]")
        for i, c in enumerate(categorias, 1):
            if c.seccion != sec:
                continue
            lineas.append(f"{i}. {c.nombre}" + (f": {c.descripcion}" if c.descripcion else ""))
    lista = "\n".join(lineas)

    reglas = [
        "Elige la categoría que mejor describe el ASUNTO CENTRAL de la noticia, no un detalle secundario.",
    ]
    if marca:
        al = f" (alias: {', '.join(aliases)})" if aliases else ""
        reglas.append(f"Analiza el asunto en relación con '{marca}'{al}.")
    if len(secciones) > 1:
        reglas.append(
            f"Las categorías de las secciones posteriores a '{secciones[0]}' son más específicas: "
            "si el asunto central encaja claramente en una de ellas, prefiérela sobre una general."
        )
    resp = categoria_respaldo(categorias)
    if resp != SIN_CLASIFICAR:
        reglas.append(f"'{resp}' es residual: úsala solo si ninguna otra describe mejor el asunto.")
    reglas.append('Responde solo con {"id": <número de la categoría>}.')

    return (
        f"CATEGORÍAS:\n{lista}\n\n"
        "REGLAS:\n- " + "\n- ".join(reglas) + "\n\n"
        f"NOTICIA:\n{texto}"
    )


def interpretar_respuesta(datos: Optional[dict], categorias: Sequence[Categoria]) -> Optional[Categoria]:
    """Acepta {"id": n} o {"categoria": "nombre"}; devuelve None si no encaja."""
    if not isinstance(datos, dict) or not categorias:
        return None
    for k in ("id", "numero", "número", "n"):
        if k in datos:
            try:
                n = int(str(datos[k]).strip().rstrip("."))
            except (TypeError, ValueError):
                break
            if 1 <= n <= len(categorias):
                return categorias[n - 1]
            break
    for k in ("categoria", "categoría", "subtema", "nombre"):
        if k in datos and datos[k]:
            objetivo = _clave(datos[k])
            for c in categorias:
                if _clave(c.nombre) == objetivo:
                    return c
    return None


def armonizar_por_grupo(valores: List[Any], grupos: Optional[Sequence[Any]]) -> List[Any]:
    """Misma noticia (mismo grupo) -> misma categoría: la más frecuente del grupo."""
    if not grupos or len(grupos) != len(valores):
        return list(valores)
    por_grupo: Dict[Any, List[int]] = {}
    for i, g in enumerate(grupos):
        por_grupo.setdefault(g, []).append(i)
    out = list(valores)
    for idxs in por_grupo.values():
        if len(idxs) < 2:
            continue
        # El dict conserva el orden de aparición: en empate gana el primero.
        cuenta: Dict[Any, int] = {}
        for i in idxs:
            cuenta[valores[i]] = cuenta.get(valores[i], 0) + 1
        ganador = max(cuenta, key=cuenta.get)
        for i in idxs:
            out[i] = ganador
    return out


def deduplicar_textos(textos: Sequence[str]) -> Tuple[List[str], List[int]]:
    """Devuelve textos únicos (por clave normalizada) y el índice de cada fila."""
    unicos: List[str] = []
    pos: Dict[str, int] = {}
    mapa: List[int] = []
    for t in textos:
        k = _clave(t)
        if k not in pos:
            pos[k] = len(unicos)
            unicos.append(t)
        mapa.append(pos[k])
    return unicos, mapa


# ----------------------------------------------------------------------------
# Integración con el pipeline
# ----------------------------------------------------------------------------
COLUMNAS_TEXTO_POR_DEFECTO = ("Título", "Resumen - Aclaracion")

# Encabezados que renombrar_columnas_xlsx aparta con el sufijo "(original)".
_APARTADAS = {"Título", "Resumen - Aclaracion", "CuerpoEs", "Cuerpo", "Texto",
              "Texto completo", "Resumen", "resumen corto"}


def columna_tras_renombrar(etiqueta: str, sel_titulo: Optional[str], sel_cuerpo: str) -> str:
    """Nombre que tendrá la columna elegida después de renombrar_columnas_xlsx."""
    if etiqueta == sel_titulo:
        return "Título"
    if etiqueta == sel_cuerpo:
        return "Resumen - Aclaracion"
    base = str(etiqueta or "").strip()
    if base in _APARTADAS or (sel_titulo is None and base == "Titulo"):
        return base + " (original)"
    return base


def categorias_a_config(categorias: Sequence[Categoria]) -> List[dict]:
    return [{"nombre": c.nombre, "descripcion": c.descripcion,
             "seccion": c.seccion, "residual": c.residual} for c in categorias]


def categorias_de_config(datos: Sequence[Any]) -> List[Categoria]:
    out = []
    for d in datos or []:
        if isinstance(d, Categoria):
            out.append(d)
        elif isinstance(d, dict) and str(d.get("nombre") or "").strip():
            out.append(Categoria(str(d["nombre"]).strip(), str(d.get("descripcion") or "").strip(),
                                 str(d.get("seccion") or SECCION_POR_DEFECTO),
                                 bool(d.get("residual"))))
    return out


def aplicar_subtemas_cerrados(rows: List[dict], ai_config: dict,
                              llamar: Optional[Callable[[dict, List[dict]], str]] = None,
                              progress: Optional[Callable[[int, str], None]] = None,
                              uso: Optional[dict] = None) -> dict:
    """Reemplaza Subtema_IA (y Tema_IA si se pidió) con categorías de la lista.

    Textos idénticos se clasifican una sola vez. Si el modelo no devuelve una
    categoría válida (tras un reintento) se usa la categoría residual.
    Devuelve un resumen {categorias, filas, llamadas, sin_respuesta_valida}.
    """
    categorias = categorias_de_config((ai_config or {}).get("subtemas_cerrados"))
    if not categorias or not rows:
        return {}
    if llamar is None:
        from analyzer_tono_tema import llamar_llm as llamar
    cfg = {"api_key": ai_config.get("api_key") or "",
           "model": ai_config.get("model") or "gpt-6-luna",
           "base_url": ai_config.get("base_url"),
           "timeout": int(ai_config.get("timeout", 120) or 120)}
    marca = str(ai_config.get("brand") or "").strip()
    aliases = list(ai_config.get("aliases") or [])
    columnas = [c for c in (ai_config.get("columnas_subtema") or []) if c] \
        or list(COLUMNAS_TEXTO_POR_DEFECTO)
    respaldo = categoria_respaldo(categorias)
    sec_respaldo = next((c.seccion for c in categorias if c.nombre == respaldo), SIN_CLASIFICAR)

    textos = [texto_de_columnas(r, columnas) for r in rows]
    unicos, mapa = deduplicar_textos(textos)
    hechos = [0]

    def _uno(texto: str) -> Optional[Categoria]:
        cat = None
        if texto.strip():
            msgs = [{"role": "system", "content": SISTEMA_SUBTEMA_CERRADO},
                    {"role": "user", "content": prompt_subtema_cerrado(texto, categorias, marca, aliases)}]
            for _ in range(2):
                try:
                    bruto = llamar(cfg, msgs, json_mode=True, max_tokens=40, uso=uso)
                    datos = json.loads(re.search(r"\{.*\}", bruto or "", re.S).group(0))
                except Exception:
                    datos = None
                cat = interpretar_respuesta(datos, categorias)
                if cat is not None:
                    break
        hechos[0] += 1
        if progress and (hechos[0] % 10 == 0 or hechos[0] == len(unicos)):
            try:
                progress(94, "Subtemas de tu lista: %d de %d" % (hechos[0], len(unicos)))
            except Exception:
                pass
        return cat

    workers = max(1, min(16, int(ai_config.get("workers", 8) or 8)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(_uno, unicos))

    poner_tema = bool(ai_config.get("incluir_tema")) and not ai_config.get("theme_pkl_bytes")
    for r, j in zip(rows, mapa):
        c = res[j]
        r["Subtema_IA"] = c.nombre if c else respaldo
        if poner_tema:
            r["Tema_IA"] = c.seccion if c else sec_respaldo
    return {"categorias": len(categorias), "filas": len(rows), "llamadas": len(unicos),
            "sin_respuesta_valida": sum(1 for c in res if c is None),
            "columnas": columnas}
