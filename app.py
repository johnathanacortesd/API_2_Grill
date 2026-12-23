# ======================================
# Importaciones
# ======================================
import html
import io
import json
import logging
import os
import re
import time
import sys
import streamlit as st
import pandas as pd


def _modulos_del_proyecto_al_dia() -> None:
    """v1.31: tras publicar una versión nueva, Streamlit Cloud puede volver a
    correr app.py con los módulos del proyecto de la versión anterior aún en
    memoria (pipeline, analyzer_tono_tema, memoria_cliente…), y un nombre
    nuevo da ImportError («cannot import name 'cargar_hoja_analizadas'»).
    Si algún .py del proyecto cambió en disco después de cargarse, se sacan
    de memoria TODOS los módulos del proyecto para que se importen de nuevo
    juntos, en la misma versión. Si nada cambió no hace nada."""
    base = os.path.dirname(os.path.abspath(__file__))
    try:
        huella = tuple(sorted((f, os.path.getmtime(os.path.join(base, f)))
                              for f in os.listdir(base) if f.endswith(".py")))
    except OSError:
        return
    previa = getattr(sys, "_sgb_huella_modulos", None)
    sys._sgb_huella_modulos = huella
    if previa == huella:
        return
    propios = [n for n, m in list(sys.modules.items())
               if n not in ("__main__", __name__)
               and getattr(m, "__file__", None)
               and os.path.abspath(m.__file__) != os.path.abspath(__file__)
               and os.path.dirname(os.path.abspath(m.__file__)) == base]
    if not propios:
        return
    if previa is None:
        # Primera corrida de este código en el proceso: solo hay módulos
        # viejos si algún archivo se modificó después de que el proceso
        # arrancó (la actualización llegó con la app corriendo).
        try:
            inicio = os.stat("/proc/self").st_ctime
        except OSError:
            return
        if not any(mt > inicio for _f, mt in huella):
            return
    for n in propios:
        sys.modules.pop(n, None)


_modulos_del_proyecto_al_dia()


from catalogo_tono_tema import CRITERIOS_TONO
import subtemas_cerrados as subc

# v4.91: opción del selector de título para archivos que solo traen resumen.
SIN_TITULO_OPCION = "— Sin título (solo resumen/cuerpo) —"
from pkl_classifier import PklClassifierError, load_sklearn_estimator
from perfil_cliente import precision_de, cargar_perfil, guardar_perfil, listar_perfiles, perfil_a_resumen, slugify
from pipeline import (process_dossier, leer_columnas_xlsx, sugerir_columna,
                      renombrar_columnas_xlsx, construir_ai_config_custom,
                      LimiteFilasError, ErrorSheetsAnalizadas,
                      cargar_ids_analizados_desde_sheets, cargar_hoja_analizadas)

# Versión visible de la app (se muestra en el encabezado). Actualizar en cada release.
APP_VERSION = "v4.95"

# v4.74: versión general del motor de Defensoría. No hay cliente fijo: el
# análisis depende de la marca, los alias y los voceros que se escriban (o
# del perfil que se elija). Sin perfil rigen los ajustes generales de abajo.
APP_NOMBRE = "Clausifier"

# v4.77: modelos PKL del cliente (opcionales).
AYUDA_PKL = ("Puedes subir el PKL de tono, el de tema, ambos o ninguno. Si un eje no tiene PKL, "
             "se mantiene el análisis con IA. Funcionan con los dos motores: con Claude Haiku el "
             "PKL pone el Tono y/o el Tema y Haiku el Subtema (el subtema nunca lo pone un PKL). "
             "Si subes un PKL de tema, la columna Tema_IA se genera con sus clases aunque hayas "
             "elegido «Solo Tono_IA + Subtema_IA».")


def _ui_pkl(sufijo: str = ""):
    """Dos cargadores de PKL (tono y tema). Devuelve los archivos subidos."""
    st.markdown('<div class="sec-label">3. Modelos PKL del cliente (opcional)</div>',
                unsafe_allow_html=True)
    st.caption(AYUDA_PKL)
    c_tono, c_tema = st.columns(2)
    with c_tono:
        f_tono = st.file_uploader(
            "PKL de tono", type=["pkl"], key="pkl_tono" + sufijo,
            help="Modelo de scikit-learn (pipeline de texto, p. ej. tfidf + clf) para el tono.")
    with c_tema:
        f_tema = st.file_uploader(
            "PKL de tema", type=["pkl"], key="pkl_tema" + sufijo,
            help="Modelo de scikit-learn (pipeline de texto, p. ej. tfidf + clf) para el tema.")
    return f_tono, f_tema


def _leer_pkl(f_tono, f_tema):
    """Bytes de los PKL subidos, validados. Detiene la app con el error si no sirven."""
    tone_bytes = f_tono.getvalue() if f_tono else None
    theme_bytes = f_tema.getvalue() if f_tema else None
    try:
        if tone_bytes:
            load_sklearn_estimator(tone_bytes, "tono")
        if theme_bytes:
            load_sklearn_estimator(theme_bytes, "tema")
    except PklClassifierError as exc:
        st.error(str(exc))
        st.stop()
    return tone_bytes, theme_bytes


# v4.74: qué columnas del análisis se entregan.
OPCIONES_COLUMNAS_IA = {
    "Tono y Subtema": "ambas",
    "Solo Tono": "tono",
    "Solo Subtema": "subtema",
}
AYUDA_COLUMNAS_IA = ("«Solo Tono»: el xlsx no lleva Subtema_IA (el subtema se usa por dentro "
                     "para que la misma noticia tenga el mismo tono). «Solo Subtema»: Claude "
                     "Haiku no analiza el tono (más rápido y más barato) y el xlsx no lleva Tono_IA.")

# v4.74: una o varias marcas.
AYUDA_MARCA = (
    "Una marca, o varias separadas por punto y coma o coma (p. ej. «GSK; Sanofi»): cada una "
    "recibe su propio tono, con sus propios alias y voceros. El tono de cada fila se mide hacia "
    "la marca de su «Menciones - Empresa» / «Empresa rel.» (por nombre o alias); sin esa "
    "columna, hacia la marca que nombra la nota (primero el titular). Si la fila trae una marca "
    "que no escribiste (p. ej. un competidor), su tono se mide hacia esa marca. Con más de una "
    "marca el xlsx agrega «Marca analizada».")
AYUDA_ALIAS = (
    "Variantes del nombre que deban atribuirse a la marca. Con varias marcas, indica de cuál es "
    "cada uno: «GSK: GlaxoSmithKline, Glaxo; Sanofi: Sanofi Pasteur» (los que siguen a «Marca:» "
    "son de esa marca). Sin indicarlo se asignan según con qué marca aparecen en el dossier.")
AYUDA_VOCEROS = (
    "Personas cuyo nombre se atribuye a la marca para el tono. Con varias marcas: «GSK: Ana "
    "Gómez; Sanofi: Luis Díaz»; sin indicarlo se asignan según con qué marca aparecen.")

# Ajustes generales (los de Defensoría sin lo propio de ese cliente).
GUIA_SUBTEMA_GENERAL = (
    "El sub-tema indica de qué habla ESA nota, con precisión: el asunto o hecho concreto en "
    "2 a 5 palabras (p. ej. 'Informe sobre líderes sociales asesinados', 'Crisis humanitaria "
    "en el Catatumbo', 'Cierre de vía en la calle 13'). Nunca la entidad o la persona como "
    "tema: no el nombre del cliente, 'Gestión de <cliente>' ni 'Declaraciones de <vocero>'; "
    "si el cliente o su vocero solo opinan sobre un asunto, el sub-tema es ese asunto. NO "
    "fuerces una nota a un sub-tema que no es el suyo. Solo las notas iguales o muy parecidas "
    "(mismo titular, mismo texto o el mismo hecho contado casi igual) comparten exactamente "
    "el mismo sub-tema; las demás conservan el suyo."
)

# v4.51: sello del analizador que realmente corre en el contenedor. Se lee
# del módulo del analizador (ya importado vía pipeline); si el despliegue
# tiene un analizador viejo sin ANALYZER_BUILD, muestra "sin-sello" en vez
# de romper: así el encabezado prueba qué código corre, no solo qué app.py.
try:
    import analyzer_tono_tema as _mod_analizador
    SELLO_ANALIZADOR = getattr(_mod_analizador, "ANALYZER_BUILD", "sin-sello")
except Exception:
    SELLO_ANALIZADOR = "sin-sello"

logger = logging.getLogger("limpieza_grill")
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

# ======================================
# CSS Personalizado · Tema Claude dashboards · blanco y naranja oscuro (v4.55)
# ======================================
THEME_CLARO = """
:root,[data-testid="stApp"]{
    color-scheme:light;
    --bg:#ffffff;--s1:#ffffff;--s2:#faf9f7;--s3:#f5f3ef;
    --border:#e9e4db;--border2:#ddd5c9;--border-input:#ddd5c9;--border-focus:#9c3d12;
    --text:#1f1e1d;--text2:#57534e;--text3:#6b6560;--text4:#a39e99;--text-label:#1f1e1d;
    --acento:#9c3d12;--acento-hover:#7e310e;--acento-soft:rgba(156,61,18,0.07);--acento-line:rgba(156,61,18,0.30);
    --naranja:#c25e21;--rojo:#c0392b;
    --grad-br:linear-gradient(90deg,#9c3d12,#c25e21);
    --green:#2e7d4f;--green-bg:rgba(46,125,79,0.08);--green-bdr:rgba(46,125,79,0.30);
    --red:#c0392b;--amber:#9a6a14;--blue:#9c3d12;
    --success-bg:rgba(46,125,79,0.07);
    --success-title:#2e7d4f;
    --r:8px;--r2:10px;--r3:14px;
    --shadow-sm:0 1px 2px rgba(28,25,23,0.05);
    --shadow-md:0 12px 32px rgba(28,25,23,0.08);
    --transition:all 0.15s ease-out;
}
"""


def load_custom_css():
    theme_vars = THEME_CLARO
    theme_extra = ""
    st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800&display=swap');
""" + theme_vars + theme_extra + """
html,body,[data-testid="stApp"]{
    background:var(--bg)!important;color:var(--text)!important;
    font-family:'Inter',-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
    font-size:15px;-webkit-font-smoothing:antialiased;letter-spacing:0.002em;
}
[data-testid="stApp"]{
    background:var(--bg)!important;
}
::selection{background:rgba(156,61,18,0.28);color:#1f1e1d;}
#MainMenu,footer,header{visibility:hidden}.stDeployButton{display:none}
.block-container{padding-top:1.75rem!important;padding-bottom:0!important;max-width:1080px!important}
[data-testid="stAppViewBlockContainer"]{padding-top:1.25rem!important}
/* v4.37: pestañas visibles estilo Muse AI (nombres siempre legibles).
   Streamlit >=1.47 renderiza las pestañas con react-aria
   (div[data-testid="stTab"], .react-aria-SelectionIndicator) en vez de
   baseweb (button[data-baseweb="tab"]); se cubren ambos DOM. */
[data-testid="stTabs"] [role="tablist"],
div[data-baseweb="tab-list"]{gap:1.75rem!important;border-bottom:1px solid var(--border)!important;background:transparent!important;border-radius:0!important;padding:0 0.25rem!important;display:flex!important;}
div[data-testid="stTabs"] div[role="tablist"]{gap:1.75rem!important;border-bottom:1px solid var(--border)!important;background:transparent!important;}
div[data-testid="stTab"],
button[data-baseweb="tab"]{font-size:0.92rem!important;letter-spacing:0.01em;transition:var(--transition);border-radius:0!important;border-bottom:2px solid transparent!important;background:transparent!important;}
button[data-baseweb="tab"]{padding:0.6rem 0.15rem 0.7rem!important;}
div[data-testid="stTab"]{padding:0.6rem 0.15rem 0.7rem!important;}
div[data-testid="stTab"] p,
div[data-testid="stTab"] div[data-testid="stMarkdownContainer"] p,
button[data-baseweb="tab"] p,
button[data-baseweb="tab"] div[data-testid="stMarkdownContainer"] p{color:#6b6560!important;font-weight:500!important;}
div[data-testid="stTab"]:hover,
button[data-baseweb="tab"]:hover{background:transparent!important;border-bottom:2px solid var(--border2)!important;}
div[data-testid="stTab"]:hover p,
button[data-baseweb="tab"]:hover p{color:#1f1e1d!important;}
div[data-testid="stTab"][data-selected="true"],
div[data-testid="stTab"][aria-selected="true"],
button[data-baseweb="tab"][aria-selected="true"]{font-weight:600!important;background:transparent!important;box-shadow:none!important;border-bottom:2px solid var(--acento)!important;}
div[data-testid="stTab"][data-selected="true"] p,
div[data-testid="stTab"][aria-selected="true"] p,
button[data-baseweb="tab"][aria-selected="true"] p{color:var(--acento)!important;font-weight:600!important;}
div.react-aria-SelectionIndicator,
div[data-testid="stTab"] .react-aria-SelectionIndicator,
div[data-baseweb="tab-highlight"]{display:none!important;}
div[data-baseweb="tab-border"]{display:none!important;}
[data-testid="stStatusWidget"]{background:var(--s2)!important;color:var(--text2)!important;border:1px solid var(--border)!important;}
.app-header{background:#ffffff;border:1px solid var(--border);border-radius:var(--r3);padding:0.8rem 1.25rem;margin-bottom:1.1rem;display:flex;align-items:center;gap:0.85rem;box-shadow:var(--shadow-sm);}
.app-header-legacy::before{content:'';position:absolute;top:0;left:0;right:0;height:2px;background:var(--grad-br);box-shadow:0 2px 8px rgba(156,61,18,0.35);}
.app-header-icon{width:36px;height:36px;background:var(--acento-soft);border:1px solid var(--acento-line);border-radius:10px;display:flex;align-items:center;justify-content:center;font-size:1.1rem;color:var(--acento);flex-shrink:0;box-shadow:none;}
.app-header-text{flex:1}
.app-header-title{font-family:'Inter',sans-serif;font-size:1.2rem;font-weight:700;color:var(--text);letter-spacing:-0.01em;line-height:1.25}
.app-header-version{font-family:'Inter',sans-serif;font-size:0.72rem;font-weight:500;color:var(--text3);letter-spacing:0.02em;margin-top:0.2rem}
.app-header-badge{background:var(--acento-soft);border:1px solid var(--acento-line);color:var(--acento);font-family:'Inter',sans-serif;font-size:0.66rem;font-weight:600;padding:0.28rem 0.75rem;border-radius:6px;letter-spacing:0.12em;text-transform:uppercase;white-space:nowrap;}
.metrics-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:0.75rem;margin:0.9rem 0}
.metric-card{background:var(--s1);border:1px solid var(--border);border-radius:var(--r2);padding:1rem 0.6rem;text-align:center;box-shadow:var(--shadow-sm);}
.metric-card-legacy::before{content:'';position:absolute;top:0;left:0;right:0;height:2px;border-radius:var(--r2) var(--r2) 0 0}




.metric-val{font-family:'Inter',sans-serif;font-size:1.55rem;font-weight:700;line-height:1;margin-bottom:0.3rem;letter-spacing:-0.02em;color:var(--text)}
.metric-lbl{font-family:'Inter',sans-serif;font-size:0.64rem;font-weight:600;color:var(--text3);text-transform:uppercase;letter-spacing:0.12em;font-weight:500}
[data-testid="stForm"]{background:var(--s1)!important;border:1px solid var(--border)!important;border-radius:var(--r3)!important;padding:1.5rem 1.75rem!important;box-shadow:var(--shadow-sm)!important;}
.sec-label{font-family:'Inter',sans-serif;font-size:0.95rem;font-weight:600;color:var(--text);letter-spacing:0.005em;padding-bottom:0.45rem;border-bottom:1px solid var(--border);margin:1.2rem 0 0.8rem;display:flex;align-items:center;gap:0.6rem;}
.tono-barra{display:flex;gap:2px;height:22px;margin:0.5rem 0 0.55rem;border-radius:4px;overflow:hidden}
.tono-seg{height:100%;min-width:3px}
.tono-ley{display:flex;flex-wrap:wrap;gap:1.4rem;font-size:0.88rem;color:var(--text2);margin-bottom:0.6rem}
.tono-ley b{color:var(--text);font-weight:600}
.tono-dot{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:0.4rem;vertical-align:baseline}
.sec-label::before{content:'';display:inline-block;width:3px;height:15px;background:var(--acento);border-radius:2px;box-shadow:none}
.upload-zone{display:grid;grid-template-columns:1fr;gap:0.6rem;margin:0.3rem 0}
.upload-zone-card{background:var(--s2);border:1px dashed var(--border2);border-radius:var(--r2);padding:0.65rem 0.85rem;display:flex;align-items:center;gap:0.65rem;transition:var(--transition);}
.upload-zone-card:hover{border-color:var(--acento-line);background:#faf9f7}
.upload-zone-icon{width:34px;height:34px;border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:1rem;flex-shrink:0;background:var(--s1);border:1px solid var(--border);color:var(--text2)}
.upload-zone-text{flex:1;min-width:0}
.upload-zone-title{font-family:'Inter',sans-serif;font-size:0.84rem;font-weight:600;color:var(--text);line-height:1.2}
.upload-zone-desc{font-size:0.72rem;color:var(--text3);line-height:1.35}
[data-testid="stFileUploader"]{background:var(--s2)!important;border:1px dashed var(--border2)!important;border-radius:var(--r)!important;padding:0.45rem 0.65rem!important;transition:var(--transition)!important;min-height:auto!important;}
[data-testid="stFileUploader"]:hover{border-color:var(--acento-line)!important;background:#faf9f7!important;}
[data-testid="stFileUploader"] section{padding:0.2rem!important}
[data-testid="stFileUploader"] section>div{font-size:0.88rem!important;color:var(--text2)!important}
[data-testid="stFileUploader"] section small{font-size:0.8rem!important;color:var(--text3)!important}
[data-testid="stFileUploader"] button{background:var(--s1)!important;border:1px solid var(--border2)!important;color:var(--text)!important;font-weight:500!important;font-size:0.85rem!important;border-radius:6px!important;padding:0.3rem 0.85rem!important;font-family:'Inter',sans-serif!important;transition:var(--transition)!important;}
[data-testid="stFileUploader"] button:hover{background:var(--acento)!important;color:#ffffff!important;border-color:var(--acento)!important}
[data-testid="stTextInput"] input,[data-testid="stNumberInput"] input{background:#ffffff!important;border:1px solid var(--border-input)!important;color:var(--text)!important;border-radius:var(--r)!important;font-family:'Inter',sans-serif!important;font-size:1rem!important;padding:0.5rem 0.75rem!important;transition:var(--transition)!important;}
[data-testid="stTextInput"] input:focus,[data-testid="stNumberInput"] input:focus{border-color:var(--acento)!important;box-shadow:0 0 0 3px rgba(156,61,18,0.22)!important;outline:none!important;}
label[data-testid="stWidgetLabel"] p{font-family:'Inter',sans-serif!important;color:var(--text-label)!important;font-size:0.92rem!important;font-weight:600!important;margin-bottom:0.15rem!important;}
[data-testid="stTextInput"] input::placeholder,[data-baseweb="input"]::placeholder{color:var(--text4)!important;opacity:1!important;}
.stButton>button,[data-testid="stDownloadButton"]>button{background:var(--s2)!important;border:1px solid var(--border2)!important;color:var(--text)!important;border-radius:10px!important;font-family:'Inter',sans-serif!important;font-weight:500!important;font-size:0.95rem!important;transition:var(--transition)!important;padding:0.55rem 1.3rem!important;box-shadow:var(--shadow-sm)!important;}
.stButton>button:hover,[data-testid="stDownloadButton"]>button:hover{border-color:var(--acento-line)!important;background:#f5f3ef!important;color:var(--text)!important;}
.stButton>button[kind="primary"],[data-testid="stDownloadButton"]>button[kind="primary"]{background:var(--acento)!important;border:none!important;color:#ffffff!important;font-weight:600!important;font-size:1rem!important;padding:0.6rem 1.5rem!important;border-radius:10px!important;box-shadow:0 2px 8px rgba(156,61,18,0.28)!important;letter-spacing:0.01em}
.stButton>button[kind="primary"]:hover,[data-testid="stDownloadButton"]>button[kind="primary"]:hover{background:var(--acento-hover)!important;border:none!important;color:#ffffff!important;box-shadow:0 4px 12px rgba(156,61,18,0.35)!important;}
.success-banner{background:var(--success-bg);border:1px solid var(--green-bdr);border-radius:var(--r2);padding:0.9rem 1.2rem;margin:0.6rem 0 1rem;display:flex;align-items:center;gap:0.85rem;box-shadow:var(--shadow-sm);}
.success-icon{width:32px;height:32px;background:rgba(46,125,79,0.12);border:1px solid var(--green-bdr);border-radius:50%;display:flex;align-items:center;justify-content:center;color:var(--green);font-size:0.95rem;flex-shrink:0;}
.success-title{font-family:'Inter',sans-serif;font-size:0.95rem;font-weight:700;color:var(--success-title);margin-bottom:0.1rem}
.success-sub{font-size:0.8rem;color:var(--text2)}
.auth-wrap{max-width:440px;margin:10vh auto 0;text-align:center}
.auth-icon{width:64px;height:64px;background:var(--acento-soft);border:1px solid var(--acento-line);border-radius:16px;display:inline-flex;align-items:center;justify-content:center;font-size:1.6rem;color:var(--acento);margin-bottom:1.25rem;box-shadow:0 2px 10px rgba(28,25,23,0.08);}
.auth-eyebrow{font-family:'Inter',sans-serif;font-size:0.68rem;font-weight:600;color:var(--acento);letter-spacing:0.18em;text-transform:uppercase;margin-bottom:0.85rem}
.auth-title{font-family:'Inter',sans-serif;font-size:1.75rem;font-weight:700;color:var(--text);margin-bottom:0.45rem;letter-spacing:-0.02em;line-height:1.2}
.auth-sub{font-size:0.92rem;color:var(--text2);margin-bottom:1.75rem;line-height:1.5}
.auth-foot{font-family:'Inter',sans-serif;font-size:0.72rem;color:var(--text4);margin-top:1.4rem;letter-spacing:0.04em;text-align:center}
[data-testid="stProgressBar"]>div>div{background:var(--grad-br)!important;border-radius:4px!important;height:6px!important;box-shadow:0 2px 8px rgba(156,61,18,0.4)!important;}
[data-testid="stDataFrame"]{border:1px solid var(--border)!important;border-radius:var(--r2)!important;box-shadow:var(--shadow-sm)!important;overflow:hidden!important;}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#ddd5c9;border-radius:5px;border:2px solid var(--bg)}
::-webkit-scrollbar-thumb:hover{background:#a39e99}
.footer{font-family:'Inter',sans-serif;font-size:0.64rem;font-weight:500;color:var(--text4);text-align:center;padding:0.9rem 0 0.6rem;letter-spacing:0.14em;text-transform:uppercase;border-top:1px solid var(--border);margin-top:1.2rem;}
.stElementContainer{margin-bottom:0!important}
[data-testid="stVerticalBlock"]>div{gap:0.55rem!important}
[data-testid="stHorizontalBlock"]>div{gap:0.5rem!important}
hr{border-color:var(--border)!important;margin:0.6rem 0!important}
.config-badge{display:inline-flex;align-items:center;gap:0.4rem;background:var(--s2);border:1px solid var(--border);border-radius:6px;padding:0.25rem 0.7rem;font-family:'Inter',sans-serif;font-size:0.66rem;font-weight:500;color:var(--text3);margin-bottom:0.6rem;letter-spacing:0.08em;}
.live-panel{background:#ffffff;border:1px solid var(--border);border-radius:var(--r3);padding:1.4rem 1.6rem;margin:1.5rem auto;max-width:720px;box-shadow:var(--shadow-sm);}
.live-panel-legacy::before{content:'';position:absolute;top:0;left:0;right:0;height:2px;background:var(--grad-br);box-shadow:0 2px 8px rgba(156,61,18,0.35);}
.live-head{display:flex;align-items:center;gap:0.75rem;margin-bottom:0.8rem;}
.live-pulse{width:10px;height:10px;border-radius:50%;background:var(--acento);box-shadow:none;animation:livePulse 1.6s ease-out infinite;flex-shrink:0;}
@keyframes livePulse{0%{box-shadow:0 0 0 0 rgba(156,61,18,0.45)}70%{box-shadow:0 0 0 10px rgba(156,61,18,0)}100%{box-shadow:0 0 0 0 rgba(156,61,18,0)}}
.live-title{font-family:'Inter',sans-serif;font-size:0.95rem;font-weight:600;color:var(--text);line-height:1.25;letter-spacing:0.01em}
.live-sub{font-size:0.78rem;color:var(--text3);margin-top:0.25rem}
.live-metrics{display:grid;grid-template-columns:repeat(3,1fr);gap:0.6rem;margin:0.5rem 0 0.8rem}
.live-metric{background:var(--s2);border:1px solid var(--border);border-radius:var(--r);padding:0.6rem 0.5rem;text-align:center}
.live-metric-val{font-family:'Inter',sans-serif;font-size:1.15rem;font-weight:700;color:var(--text);line-height:1.1}
.live-metrics .live-metric:nth-child(3) .live-metric-val{color:var(--acento)}
.live-metric-lbl{font-family:'Inter',sans-serif;font-size:0.6rem;font-weight:500;color:var(--text3);text-transform:uppercase;letter-spacing:0.12em;margin-top:0.2rem}
.step-list{display:flex;flex-direction:column;gap:0.3rem;margin:0.2rem 0 0.7rem}
.step-item{display:flex;align-items:center;gap:0.55rem;font-size:0.82rem;color:var(--text3);padding:0.22rem 0.1rem}
.step-item .dot{width:18px;height:18px;border-radius:50%;border:1.5px solid var(--border2);display:flex;align-items:center;justify-content:center;font-size:0.62rem;flex-shrink:0;background:var(--s1);color:transparent}
.step-item.is-done{color:var(--text2)}
.step-item.is-done .dot{background:rgba(46,125,79,0.14);border-color:var(--green);color:var(--green)}
.step-item.is-active{color:var(--text);font-weight:600}
.step-item.is-active .dot{border-color:var(--acento);color:var(--acento);box-shadow:none;animation:livePulse 1.6s ease-out infinite}
.live-hint{background:rgba(156,61,18,0.06);border:1px solid rgba(156,61,18,0.25);color:#7e310e;border-radius:var(--r);padding:0.55rem 0.75rem;font-size:0.78rem;line-height:1.4}
.live-detail{font-size:0.8rem;color:var(--text2);margin-top:0.5rem;font-family:'Inter',sans-serif}
div[data-testid="stAlert"]{border-radius:var(--r2)!important}
[data-testid="stAlert"]>div{background:var(--s2)!important;color:var(--text2)!important;}
[data-testid="stCheckbox"] p,[data-testid="stToggle"] p{color:var(--text-label)!important}
[role="radiogroup"] label p,[data-testid="stRadio"] label p{color:var(--text-label)!important;font-size:0.85rem!important;}
[data-baseweb="select"]>div{background:#ffffff!important;color:var(--text)!important;border-color:var(--border-input)!important;border-radius:6px!important;}
[data-baseweb="select"]>div:focus-within{border-color:var(--acento)!important;box-shadow:0 0 0 3px rgba(156,61,18,0.16)!important;}
div[data-baseweb="popover"] div[role="listbox"],ul[data-baseweb="menu"]{background:#ffffff!important;border:1px solid var(--border2)!important;}
ul[data-baseweb="menu"] li{color:var(--text2)!important;}
ul[data-baseweb="menu"] li:hover,ul[data-baseweb="menu"] li[aria-selected="true"]{background:var(--acento-soft)!important;color:var(--text)!important;}
[data-baseweb="input"]{background:#ffffff!important;color:var(--text)!important}
[data-baseweb="textarea"]{background:#ffffff!important;color:var(--text)!important;border-color:var(--border-input)!important;border-radius:6px!important;}
[data-baseweb="textarea"]:focus-within{border-color:var(--acento)!important;box-shadow:0 0 0 3px rgba(156,61,18,0.16)!important;}
.stMarkdown,.stCaption{color:var(--text2)}
.stMarkdown a{color:var(--acento)!important;}
[data-testid="stExpander"]{background:var(--s1)!important;border:1px solid var(--border)!important;border-radius:var(--r2)!important;}
[data-testid="stExpander"] summary{color:var(--text2)!important;}
code{color:var(--acento)!important;background:var(--acento-soft)!important;}
@media(max-width:768px){
    .metrics-grid{grid-template-columns:repeat(2,1fr)}
    .live-metrics{grid-template-columns:1fr 1fr 1fr}
    .app-header{flex-direction:column;text-align:center;gap:0.5rem;padding:1rem}
}
</style>
""", unsafe_allow_html=True)

# ======================================
# Autenticación Básica
# ======================================
def check_password():
    if st.session_state.get("password_correct", False):
        return True
    configurada = bool(st.secrets.get("APP_PASSWORD"))
    st.markdown(f"""
    <div class="auth-wrap">
        <div class="auth-icon">◈</div>
        <div class="auth-eyebrow">Acceso privado</div>
        <div class="auth-title">Sistema de Limpieza y Análisis</div>
        <div class="auth-sub">Ingresa la contraseña para continuar con el análisis de noticias.</div>
    </div>""", unsafe_allow_html=True)
    if not configurada:
        st.warning("⚠️ No hay APP_PASSWORD en los Secrets: configura una contraseña antes de "
                   "publicar la app (Streamlit Cloud → Settings → Secrets).")
    _, col, _ = st.columns([1, 1.6, 1])
    with col:
        with st.form("pw"):
            pw = st.text_input("Contraseña", type="password", placeholder="Ingresa tu contraseña")
            if st.form_submit_button("Ingresar", use_container_width=True, type="primary"):
                if configurada and pw == st.secrets.get("APP_PASSWORD"):
                    st.session_state["password_correct"] = True
                    st.rerun()
                else:
                    st.error("Contraseña incorrecta")
        st.markdown(f"<div class=\"auth-foot\">{APP_VERSION}</div>",
                    unsafe_allow_html=True)
    return False

# ======================================
# Configuración vía Google Sheets
# ======================================
CONFIG_CACHE_TTL = 300

@st.cache_data(ttl=CONFIG_CACHE_TTL, show_spinner=False)
def _fetch_map_from_csv(csv_url: str) -> dict:
    df = pd.read_csv(csv_url, header=None, dtype=str)
    df = df.dropna(how="all")
    mapping = pd.Series(
        df.iloc[:, 1].values,
        index=df.iloc[:, 0].astype(str).str.lower().str.strip()
    ).to_dict()
    mapping = {k: v for k, v in mapping.items() if k not in ("nan", "")}
    return mapping

def load_config_from_sheets():
    regiones_url = st.secrets.get("REGIONES_CSV_URL")
    internet_url = st.secrets.get("INTERNET_CSV_URL")

    if not regiones_url or not internet_url:
        st.error("❌ Faltan REGIONES_CSV_URL e INTERNET_CSV_URL en st.secrets.")
        st.stop()

    try:
        region_map = _fetch_map_from_csv(regiones_url)
        internet_map = _fetch_map_from_csv(internet_url)
    except Exception as e:
        st.error(f"❌ No se pudo leer la configuración desde Google Sheets: {e}")
        st.stop()

    return region_map, internet_map

def refresh_config_cache():
    _fetch_map_from_csv.clear()

# ======================================
# Proceso Principal
# ======================================
PIPELINE_STEPS = [
    ("config", "Cargar configuración"),
    ("read", "Leer el Excel"),
    ("norm", "Limpiar y normalizar"),
    ("dups", "Menciones y duplicadas"),
    ("ai", "Análisis IA (Tono, Tema, Subtema)"),
    ("export", "Generar archivo de resultado"),
]

# Reloj del panel en vivo: MM:SS (H:MM:SS pasada la hora).
def _fmt_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"

def _fmt_size(n_bytes: int) -> str:
    if not n_bytes: return ""
    mb = n_bytes / (1024 * 1024)
    if mb < 0.1: return f"{n_bytes / 1024:.0f} KB"
    return f"{mb:.1f} MB"

def _active_step(pct: int, msg: str) -> str:
    if pct >= 100 or "completad" in msg.lower():
        return "done"
    if pct >= 94 or "Generando archivo" in msg or "Guardando" in msg:
        return "export"
    if pct >= 70 or "IA" in msg or "Analizando" in msg or "semántica" in msg:
        return "ai"
    if pct >= 55 or "duplicad" in msg.lower() or "Expandiendo" in msg:
        return "dups"
    if pct >= 40 or "Normaliz" in msg or "Columnas" in msg:
        return "norm"
    if pct >= 8 or "Excel" in msg or "Leyendo" in msg:
        return "read"
    return "config"

# v4.74: sub-pasos del análisis IA, para saber en qué va (el mensaje del
# motor dice «Paso N de 5»).
PASOS_IA = [
    "Contexto de la marca (dónde aparece el cliente en cada nota)",
    "Agrupación: solo notas iguales o muy parecidas van juntas",
    "Claude Haiku decide tono y subtema de cada noticia",
    "Revisión: evaluador de agrupación y auditor de tono",
    "Repaso final: misma noticia = mismo subtema y tono",
]


def _paso_ia(msg: str, pct: int):
    m = re.search(r"Paso (\d) de 5", str(msg or ""))
    if m:
        return int(m.group(1))
    if pct >= 93:
        return 5
    if pct >= 89:
        return 4
    if pct >= 75:
        return 3
    if pct >= 73:
        return 2
    return 1 if pct >= 70 else 0


def _render_pasos_ia(msg: str, pct: int) -> str:
    actual = _paso_ia(msg, pct)
    if not actual:
        return ""
    filas = []
    for k, txt in enumerate(PASOS_IA, 1):
        if k < actual:
            cls, mark = "is-done", "✓"
        elif k == actual:
            cls, mark = "is-active", "●"
        else:
            cls, mark = "", str(k)
        filas.append(f'<div class="step-item {cls}"><span class="dot">{mark}</span>{html.escape(txt)}</div>')
    return ('<div class="live-hint" style="margin-top:0.6rem;font-weight:600">'
            'Análisis IA, paso %d de 5</div><div class="step-list">%s</div>' % (actual, "".join(filas)))


def _render_live_html(pct, msg, elapsed, file_label, active_key):
    steps_html = []
    reached_active = False
    for key, label in PIPELINE_STEPS:
        if active_key == "done":
            cls, mark = "is-done", "✓"
        elif key == active_key:
            cls, mark = "is-active", "●"
            reached_active = True
        elif not reached_active:
            cls, mark = "is-done", "✓"
        else:
            cls, mark = "", ""
        steps_html.append(f'<div class="step-item {cls}"><span class="dot">{mark}</span>{label}</div>')
        
    file_line = f" · {html.escape(file_label)}" if file_label else ""
    title = "Limpieza completada" if active_key == "done" else "Procesando dossier de noticias"
    safe_msg = html.escape(str(msg or ""))
    
    return f"""
    <div class="live-panel">
      <div class="live-head">
        <div class="live-pulse"></div>
        <div>
          <div class="live-title">{title}</div>
          <div class="live-sub">El proceso sigue activo{file_line}. No cierres esta pestaña.</div>
        </div>
      </div>
      <div class="live-metrics">
        <div class="live-metric"><div class="live-metric-val">{int(pct)}%</div><div class="live-metric-lbl">Avance</div></div>
        <div class="live-metric"><div class="live-metric-val">{elapsed}</div><div class="live-metric-lbl">Tiempo</div></div>
        <div class="live-metric"><div class="live-metric-val">en curso</div><div class="live-metric-lbl">Estado</div></div>
      </div>
      <div class="step-list">{''.join(steps_html)}</div>
      {_render_pasos_ia(msg, pct) if active_key == "ai" else ""}
      <div class="live-hint">Límite de seguridad: máximo 10.000 filas por archivo; desde 800 filas el análisis va por lotes ordenados y las noticias iguales o similares conservan el mismo tono, subtema y tema.</div>
      <div class="live-detail">{safe_msg}</div>
    </div>
    """

# ─── pantalla de resultados ───────────────────────────────────────────────
# Tono: dos polos y un punto medio gris (validado para daltonismo); el
# nombre, el conteo y el porcentaje van siempre en texto junto al color.
COLORES_TONO = {"Positivo": "#2e7d4f", "Neutro": "#b5afa8", "Negativo": "#c0392b"}


def resumen_tonos(vista: list) -> list:
    """[(tono, n, pct)] en orden Positivo, Neutro, Negativo (solo con datos)."""
    total = sum(1 for f in vista if f.get("Tono") in COLORES_TONO)
    out = []
    for t in COLORES_TONO:
        n = sum(1 for f in vista if f.get("Tono") == t)
        out.append((t, n, (100.0 * n / total) if total else 0.0))
    return out


def tabla_subtemas(vista: list) -> pd.DataFrame:
    """Subtemas con número de notas y su reparto por tono, de mayor a menor."""
    filas = [f for f in vista if f.get("Subtema")]
    if not filas:
        return pd.DataFrame()
    df = pd.DataFrame(filas)
    g = df.groupby("Subtema")
    out = pd.DataFrame({"Notas": g.size()})
    if "Tono" in df.columns and df["Tono"].astype(bool).any():
        for t in COLORES_TONO:
            out[t] = g["Tono"].apply(lambda x, t=t: int((x == t).sum()))
    if "Tema" in df.columns and df["Tema"].astype(bool).any():
        out.insert(0, "Tema", g["Tema"].agg(lambda x: x.mode().iat[0] if len(x.mode()) else ""))
    return out.sort_values(["Notas"], ascending=False).reset_index()


def _render_resultados(vista: list, analisis: dict, tiempos: list) -> None:
    """Distribución de tono, subtemas, vista previa, filas para revisar y
    tiempo por etapa. Todo sale de datos ya calculados (no relee el xlsx)."""
    if vista and any(f.get("Tono") or f.get("Subtema") for f in vista):
        st.markdown('<div class="sec-label">Resultado de la clasificación</div>',
                    unsafe_allow_html=True)
        tonos = resumen_tonos(vista) if any(f.get("Tono") for f in vista) else []
        segs = "".join(
            '<div class="tono-seg" title="%s: %d notas (%.1f%%)" style="flex:%d 1 0;background:%s"></div>'
            % (t, n, pct, n, COLORES_TONO[t]) for t, n, pct in tonos if n)
        ley = "".join(
            '<span><span class="tono-dot" style="background:%s"></span><b>%s</b> %d · %.1f%%</span>'
            % (COLORES_TONO[t], t, n, pct) for t, n, pct in tonos)
        if tonos:
            st.markdown('<div class="tono-barra" role="img" aria-label="Distribución de tono">%s</div>'
                        '<div class="tono-ley">%s</div>' % (segs, ley), unsafe_allow_html=True)

        tab_sub, tab_filas, tab_rev = st.tabs(["Subtemas", "Noticias clasificadas", "Para revisar"])
        with tab_sub:
            df_sub = tabla_subtemas(vista)
            if df_sub.empty:
                st.caption("Esta corrida no generó subtemas.")
            else:
                st.caption("%d subtemas en %d noticias únicas." % (len(df_sub), len(vista)))
                st.dataframe(
                    df_sub, hide_index=True, use_container_width=True,
                    column_config={"Notas": st.column_config.ProgressColumn(
                        "Notas", format="%d", min_value=0, max_value=int(df_sub["Notas"].max()),
                        color="gray")})
        with tab_filas:
            c1, c2 = st.columns([1, 3])
            f_tono = c1.selectbox("Tono", ["Todos"] + list(COLORES_TONO) + ["No aplica"], key="res_filtro_tono")
            f_txt = c2.text_input("Buscar en título, subtema o medio", key="res_filtro_txt")
            df = pd.DataFrame(vista)
            df = df[[c for c in df.columns if df[c].astype(bool).any()]]
            if f_tono != "Todos" and "Tono" in df.columns:
                df = df[df["Tono"] == f_tono]
            if f_txt.strip():
                q = f_txt.strip().lower()
                df = df[df.apply(lambda r: q in " ".join(map(str, r.values)).lower(), axis=1)]
            st.caption("%d de %d noticias únicas." % (len(df), len(vista)))
            st.dataframe(df, hide_index=True, use_container_width=True,
                         height=360 if len(df) > 9 else "auto")
        with tab_rev:
            rev = (analisis or {}).get("para_revisar") or []
            if rev:
                st.caption("%d filas que conviene mirar antes de entregar. El tono y el subtema "
                           "son los finales del archivo." % len(rev))
                st.dataframe(
                    pd.DataFrame(rev)[["motivo", "id", "titulo", "tono", "subtema", "detalle"]].rename(
                        columns={"motivo": "Motivo", "id": "ID", "titulo": "Título", "tono": "Tono",
                                 "subtema": "Subtema", "detalle": "Detalle"}),
                    hide_index=True, use_container_width=True,
                    height=320 if len(rev) > 8 else "auto")
            elif (analisis or {}).get("motor") == "haiku":
                st.caption("Ninguna fila quedó marcada para revisión.")
            else:
                st.caption("La lista de revisión solo está disponible con el motor Claude Haiku.")
    if tiempos:
        total = sum(t["segundos"] for t in tiempos if not t.get("sub")) or 1.0
        with st.expander("Tiempo por etapa (%s)" % _fmt_elapsed(total)):
            df_t = pd.DataFrame([{
                "Etapa": ("   ↳ " if t.get("sub") else "") + t["etapa"],
                "Segundos": t["segundos"],
                "% del total": round(100.0 * t["segundos"] / total, 1)} for t in tiempos])
            st.dataframe(df_t, hide_index=True, use_container_width=True,
                         column_config={"% del total": st.column_config.ProgressColumn(
                             "% del total", format="%.1f%%", min_value=0, max_value=100, color="gray")})


# v4.94: el proceso corre en un hilo de fondo, fuera de la ejecución de la
# página. Antes corría dentro de ella: si la conexión del navegador se cortaba
# en una corrida larga (10+ min con lotes), la app quedaba en blanco y el
# resultado se perdía. Ahora la página solo consulta el avance cada 2 s y, si
# se recarga, retoma el mismo trabajo por el parámetro ?job= de la URL.
import threading
import uuid

_TRABAJO_TTL_SEG = 3 * 3600


@st.cache_resource
def _trabajos() -> dict:
    """Registro de trabajos del servidor (compartido entre sesiones)."""
    return {}


def _limpiar_trabajos_viejos() -> None:
    ahora = time.time()
    for k, j in list(_trabajos().items()):
        if ahora - float(j.get("t_fin") or j.get("t0") or ahora) > _TRABAJO_TTL_SEG:
            _trabajos().pop(k, None)


def _correr_trabajo(job: dict, blob: bytes, region_map, internet_map, ai_config) -> None:
    def _avance(pct, msg):
        job["pct"], job["msg"] = pct, msg

    try:
        job["result"] = process_dossier(
            io.BytesIO(blob), region_map, internet_map, progress=_avance,
            ai_config=ai_config,
            # v4.56: el tiempo reportado cubre todo el proceso.
            t_inicio=job["t0"])
        job["estado"] = "listo"
    except LimiteFilasError as exc:
        job["error"], job["estado"] = f"⚠️ {exc}", "aviso"
    except Exception as exc:  # noqa: BLE001
        logger.exception("Fallo en el proceso de limpieza")
        job["error"], job["estado"] = f"El proceso se interrumpió: {exc}", "error"
    finally:
        job["t_fin"] = time.time()


def run_cleaning_process(df_file, file_meta=None, ai_config=None):
    """Carga la configuración (en la página, porque puede mostrar errores) y
    lanza el proceso en segundo plano. Devuelve el id del trabajo o None."""
    file_meta = file_meta or {}
    file_label = file_meta.get("name", "")
    size_lbl = _fmt_size(file_meta.get("size") or 0)
    if file_label and size_lbl:
        file_label = f"{file_label} ({size_lbl})"
    t_start = time.time()
    st.markdown(_render_live_html(1, "Cargando configuración…", "0s", file_label, "load"),
                unsafe_allow_html=True)
    region_map, internet_map = load_config_from_sheets()
    # v1.7: filtro de notas ya analizadas (Google Sheets). Se lee
    # la hoja actual en cada corrida; si no se puede leer y el
    # filtro está activado, se detiene sin procesar (el usuario
    # puede desactivar el filtro y procesar todo).
    ai_config_efectivo = ai_config
    _excluir = bool(ai_config and ai_config.get("excluir_analizados"))
    _refs = bool(ai_config and ai_config.get("referencias_sheets", False))
    if _excluir or _refs:
        st.caption("Leyendo notas ya analizadas (Google Sheets)…")
        try:
            # v1.30: una sola lectura para los IDs y los subtemas ya publicados.
            ids_analizados, referencias = cargar_hoja_analizadas(con_referencias=_refs)
        except ErrorSheetsAnalizadas as exc:
            if _excluir:
                st.session_state["_error_proceso"] = f"⚠️ {exc}"
                return None
            st.warning(f"⚠️ No se tomaron los subtemas de la hoja: {exc}")
            ids_analizados, referencias = None, []
        ai_config_efectivo = dict(ai_config)
        if _excluir:
            ai_config_efectivo["ids_analizados"] = ids_analizados
        if referencias:
            ai_config_efectivo["referencias_sheets"] = referencias
            st.caption(f"Subtemas ya publicados en la hoja: {len(referencias)} notas recientes")
        else:
            ai_config_efectivo.pop("referencias_sheets", None)
    _limpiar_trabajos_viejos()
    job_id = uuid.uuid4().hex[:12]
    job = {"estado": "corriendo", "pct": 1, "msg": "Iniciando…", "t0": t_start,
           "file_label": file_label, "ai_config": ai_config, "result": None, "error": None}
    _trabajos()[job_id] = job
    blob = df_file.getvalue() if hasattr(df_file, "getvalue") else df_file.read()
    threading.Thread(target=_correr_trabajo, name="proceso-" + job_id, daemon=True,
                     args=(job, blob, region_map, internet_map, ai_config_efectivo)).start()
    return job_id


def _aplicar_resultado(result: dict, ai_config) -> None:
    st.session_state["medios_sin_mapear"] = result.get("medios_sin_mapear") or None
    st.session_state["analisis"] = result.get("analisis") or {}
    st.session_state["vista"] = result.get("vista") or []
    st.session_state["tiempos"] = result.get("tiempos") or []
    st.session_state["output_data"] = result["output_data"]
    st.session_state["output_filename"] = result["output_filename"]
    st.session_state["processing_complete"] = True
    st.session_state.update({
        "total_rows": result["total_rows"],
        "unique_rows": result["unique_rows"],
        "duplicates": result["duplicates"],
        "process_duration": result["process_duration"],
        "omitidas_analizadas": result.get("omitidas_analizadas", 0),
        "omitidas_analizadas_aplicado": result.get(
            "omitidas_analizadas_aplicado", False),
    })
    if ai_config and ai_config.get("brand"):
        st.session_state["ai_config"] = ai_config
    if result.get("analisis"):
        st.session_state["analisis_usado"] = result["analisis"]


def _terminar_trabajo(job_id: str) -> None:
    """Pasa el resultado (o el aviso) del trabajo a la sesión y lo libera."""
    job = _trabajos().pop(job_id, None)
    st.session_state.pop("job_id", None)
    st.session_state["procesando"] = False
    try:
        del st.query_params["job"]
    except Exception:
        pass
    if job is None:
        st.session_state["_error_proceso"] = (
            "⚠️ El proceso ya no está disponible (la app se reinició mientras corría). "
            "Vuelve a iniciarlo.")
        return
    if job["estado"] == "listo" and job.get("result"):
        _aplicar_resultado(job["result"], job.get("ai_config"))
    else:
        st.session_state["_error_proceso"] = job.get("error") or "⚠️ El proceso no terminó."


@st.fragment(run_every=2)
def _vista_trabajo(job_id: str) -> None:
    job = _trabajos().get(job_id)
    if job is None or job["estado"] != "corriendo":
        st.rerun()  # toda la página: pasa el resultado a la sesión
        return
    pct, msg = int(job.get("pct") or 0), str(job.get("msg") or "")
    st.markdown(_render_live_html(pct, msg, _fmt_elapsed(time.time() - job["t0"]),
                                  job.get("file_label") or "", _active_step(pct, msg)),
                unsafe_allow_html=True)
    st.progress(min(100, max(0, pct)), text=msg)


# ======================================
# Interfaz de Usuario
# ======================================
def main():
    st.set_page_config(
        page_title=APP_NOMBRE + " · Limpieza y Análisis de Noticias",
        page_icon="◈",
        layout="wide",
        initial_sidebar_state="collapsed"
    )
    load_custom_css()
    if not check_password(): return

    # v4.94: trabajo en segundo plano (de esta sesión o retomado por ?job=
    # tras recargar la página). Si ya terminó, su resultado pasa a la sesión.
    _job_activo = st.session_state.get("job_id") or st.query_params.get("job")
    if _job_activo:
        _j = _trabajos().get(_job_activo)
        if _j is None or _j["estado"] != "corriendo":
            _terminar_trabajo(_job_activo)
            _job_activo = None
        else:
            st.session_state["job_id"] = _job_activo
            st.session_state["procesando"] = True
    _procesando = bool(st.session_state.get("procesando"))

    # `ui` es el contenedor raíz de la vista. Durante el procesamiento queda
    # vacío a propósito: al crearse en la misma posición del script reemplaza
    # de inmediato el contenido anterior (encabezado + formulario), sin depender
    # de que el frontend limpie los elementos de la vista previa.
    ui = st.empty()

    if _procesando:
        # Solo se muestra la tarjeta "Procesando dossier de noticias", que se
        # dibuja más abajo junto a la barra de progreso. Nada más.
        pass
    elif not st.session_state.get("processing_complete", False):
        with ui.container():
            st.markdown(f"""
            <div class="app-header">
                <div class="app-header-icon">◈</div>
                <div class="app-header-text">
                    <div class="app-header-title">{APP_NOMBRE} — Limpieza y Análisis de Noticias</div>
                    <div class="app-header-version">{APP_VERSION} · motor {html.escape(SELLO_ANALIZADOR)}</div>
                </div>
                <div class="app-header-badge">Estructurador + IA</div>
            </div>""", unsafe_allow_html=True)
            col_cfg1, col_cfg2 = st.columns([4, 1])
            with col_cfg1:
                st.markdown(
                    '<span class="config-badge">⚙ Configuración: Google Sheets (Regiones / Internet)</span>',
                    unsafe_allow_html=True
                )
            with col_cfg2:
                if st.button("↻ Refrescar config", use_container_width=True):
                    refresh_config_cache()
                    st.success("Config recargada")

            # v4.92: si el proceso se detuvo con un aviso (p. ej. límite de
            # filas), el mensaje se muestra aquí: antes lo borraba el rerun y
            # la vista volvía a la pestaña estándar sin explicación.
            _err_proc = st.session_state.pop("_error_proceso", None)
            if _err_proc:
                st.error(_err_proc)
            # v4.92: al volver al formulario se abre la pestaña desde la que
            # se inició el proceso (antes siempre volvía a "Dossier estándar").
            _TABS_PRINCIPALES = ["📋 Dossier estándar", "🗂 Columnas personalizadas"]
            tab_std, tab_custom = st.tabs(
                _TABS_PRINCIPALES,
                default=_TABS_PRINCIPALES[1] if st.session_state.get("_tab_origen") == "custom"
                else _TABS_PRINCIPALES[0])
            with tab_std:
                # --- Perfil de cliente (multicliente): precarga marca, alias, voceros,
                #     criterio de tono y lista de Temas guardados para cada cliente. ---
                _SIN_PERFIL = "Sin perfil (configuración manual)"
                try:
                    _perfiles = listar_perfiles()
                except Exception:
                    _perfiles = []
                _opciones_perfil = [_SIN_PERFIL] + [p["nombre"] for p in _perfiles]
                # v4.74: versión general: por defecto «Sin perfil» (marca,
                # alias y voceros escritos a mano, con los ajustes generales).
                _indice_perfil_defecto = 0
                sel_perfil = st.selectbox(
                    "Perfil de cliente",
                    _opciones_perfil,
                    index=_indice_perfil_defecto,
                    help="Carga la configuración guardada del cliente. Puedes editar los campos "
                         "abajo antes de procesar; también puedes guardar la configuración actual "
                         "como un perfil nuevo desde 'Ajustes finos'.",
                )
                _perfil_actual = None
                if sel_perfil != _SIN_PERFIL:
                    _pid = next((p["id"] for p in _perfiles if p["nombre"] == sel_perfil), None)
                    if _pid:
                        _perfil_actual = cargar_perfil(_pid)
                        if st.session_state.get("_perfil_aplicado") != sel_perfil:
                            st.session_state["brand_input"] = _perfil_actual.get("brand", "")
                            st.session_state["alias_input"] = "; ".join(_perfil_actual.get("aliases", []))
                            st.session_state["voceros_input"] = "; ".join(_perfil_actual.get("voceros", []))
                            st.session_state["criterio_input"] = (
                                _perfil_actual.get("criterio") or list(CRITERIOS_TONO)[0])
                            st.session_state["criterio_custom_input"] = _perfil_actual.get("criterio_custom", "")
                            st.session_state["_perfil_taxonomia"] = _perfil_actual.get("taxonomia")
                            st.session_state["_perfil_guia_subtema"] = _perfil_actual.get("guia_subtema") or GUIA_SUBTEMA_GENERAL
                            st.session_state["_perfil_subtemas_fijos"] = _perfil_actual.get("subtemas_fijos") or []
                            st.session_state["_perfil_clasificar_tipo_genero"] = bool(_perfil_actual.get("clasificar_tipo_genero"))
                            st.session_state["_perfil_tono_distrito_positivo"] = bool(_perfil_actual.get("tono_distrito_positivo"))
                            st.session_state["_perfil_agrupacion_estricta"] = True
                            st.session_state["_perfil_tono_alertas_tempranas"] = bool(_perfil_actual.get("tono_alertas_tempranas"))
                            st.session_state["_perfil_tono_labor_positiva"] = bool(_perfil_actual.get("tono_labor_positiva"))
                            st.session_state["_perfil_formato_boletin"] = True
                            _cm_p = _perfil_actual.get("hora_boletin_corte_manana")
                            _ct_p = _perfil_actual.get("hora_boletin_corte_tarde")
                            st.session_state["_perfil_hora_boletin_corte_manana"] = _cm_p if (isinstance(_cm_p, int) and not isinstance(_cm_p, bool)) else 13
                            st.session_state["_perfil_hora_boletin_corte_tarde"] = _ct_p if (isinstance(_ct_p, int) and not isinstance(_ct_p, bool)) else 18
                            st.session_state["_perfil_hora_boletin_manana"] = _perfil_actual.get("hora_boletin_manana") or "1:00 p.m."
                            st.session_state["_perfil_hora_boletin_tarde"] = _perfil_actual.get("hora_boletin_tarde") or "6:00 p.m."
                            st.session_state["_perfil_precision"] = precision_de(_perfil_actual)
                            st.session_state["_perfil_aplicado"] = sel_perfil
                            st.rerun()
                        st.caption("📋 " + perfil_a_resumen(_perfil_actual))
                else:
                    st.session_state["_perfil_aplicado"] = None
                    st.session_state["_perfil_precision"] = precision_de()
                    st.session_state["_perfil_taxonomia"] = None
                    st.session_state["_perfil_guia_subtema"] = GUIA_SUBTEMA_GENERAL
                    st.session_state["_perfil_subtemas_fijos"] = []
                    st.session_state["_perfil_clasificar_tipo_genero"] = False
                    st.session_state["_perfil_tono_distrito_positivo"] = False
                    st.session_state["_perfil_agrupacion_estricta"] = True
                    st.session_state["_perfil_tono_alertas_tempranas"] = False
                    st.session_state["_perfil_tono_labor_positiva"] = False
                    st.session_state["_perfil_formato_boletin"] = True
                    st.session_state["_perfil_hora_boletin_corte_manana"] = 13
                    st.session_state["_perfil_hora_boletin_corte_tarde"] = 18
                    st.session_state["_perfil_hora_boletin_manana"] = "1:00 p.m."
                    st.session_state["_perfil_hora_boletin_tarde"] = "6:00 p.m."

                # Motor de clasificación (fuera del formulario para que oculte
                # al instante los controles que solo aplican a OpenAI).
                _MOTORES = ["Claude Haiku (agente + revisor)", "OpenAI Luna (gpt-6-luna)"]
                motor_sel = st.radio(
                    "Motor de clasificación",
                    _MOTORES,
                    index=0,
                    horizontal=True,
                    key="motor_clasificacion",
                    help="Claude Haiku (por defecto) usa un agente "
                         "con un revisor de subtemas. OpenAI Luna es el motor anterior (gpt-6-luna + Jev). La limpieza, el Contexto analizado y las "
                         "guardas deterministas son las mismas.",
                )
                _haiku = motor_sel == _MOTORES[0]
                if _haiku and not st.secrets.get("ANTHROPIC_API_KEY"):
                    st.error("❌ Falta configurar ANTHROPIC_API_KEY en los Secrets de Streamlit: el motor "
                             "Claude Haiku la necesita. El motor «OpenAI Luna» sigue disponible.")
                if _haiku:
                    st.caption("Claude Haiku: Tono, Subtema y Tema los clasifica un agente Claude Haiku "
                               "con un revisor de consistencia. Se factura a la clave de Claude Platform "
                               "(ANTHROPIC_API_KEY). Si subes PKL de tono o de tema, el PKL manda en ese eje y Haiku hace el Subtema; modelo, lotes, paralelo y "
                               "verificaciones no aplican.")
                with st.form("main_form"):
                    st.markdown('<div class="sec-label">1. Sube el archivo de entrada</div>', unsafe_allow_html=True)
                    st.markdown("""
                    <div class="upload-zone">
                        <div class="upload-zone-card">
                            <div class="upload-zone-icon uz-dossier">📋</div>
                            <div class="upload-zone-text">
                                <div class="upload-zone-title">Dossier de Noticias</div>
                                <div class="upload-zone-desc">Sube el .xlsx con las columnas Título y Resumen - Aclaracion.</div>
                            </div>
                        </div>
                    </div>""", unsafe_allow_html=True)
            
                    f1 = st.file_uploader("Dossier", type=["xlsx"], label_visibility="collapsed", key="f1")

                    st.markdown('<div class="sec-label">2. Configuración de Análisis IA (Tono, Tema, Subtema)</div>', unsafe_allow_html=True)
                    enable_ai = st.checkbox("Activar análisis reputacional con IA (tono, subtema y tema)", value=True)
                    columnas_ia_sel = st.radio("Qué entregar", list(OPCIONES_COLUMNAS_IA), index=0,
                                               horizontal=True, key="columnas_ia",
                                               help=AYUDA_COLUMNAS_IA)
            
                    c_brand, c_alias = st.columns(2)
                    with c_brand:
                        brand_input = st.text_input(
                            "Marca o Cliente Principal*",
                            placeholder="Ej: Universidad de Antioquia  ·  varias: GSK; Sanofi; Moderna",
                            help=AYUDA_MARCA,
                            key="brand_input",
                        )
                    with c_alias:
                        alias_input = st.text_input(
                            "Alias o términos relacionados (separados por coma o punto y coma)",
                            placeholder="Ej: UdeA; Alma Mater  ·  varias marcas: GSK: GlaxoSmithKline; Sanofi: Sanofi Pasteur",
                            help=AYUDA_ALIAS,
                            key="alias_input",
                        )

                    c_crit, c_voc = st.columns([3, 2])
                    with c_crit:
                        criterio = st.radio(
                            "Criterio del tono",
                            list(CRITERIOS_TONO.keys()),
                            index=0,
                            horizontal=False,
                            key="criterio_input",
                            help=("Aspectual estricto: la crítica dirigida a la marca es lo único Negativo "
                                  "(gobiernos, alcaldías, entidades públicas). Favorabilidad del sector: "
                                  "cuenta cómo queda parado el sector aunque la marca no sea el actor (gremios, "
                                  "cámaras, empresas de un sector)."),
                        )
                    with c_voc:
                        voceros_input = st.text_input(
                            "Vocero(s) de la marca (opcional)",
                            placeholder="Ej: Gonzalo Moreno; el rector",
                            help=AYUDA_VOCEROS,
                            key="voceros_input",
                        )
                        tax_nombre = st.selectbox(
                            "Lista de Temas",
                            ["Automática según el archivo (recomendada)",
                             "Gobierno territorial (21 cubos)",
                             "Gremio o sector (16 cubos)"],
                            index=0,
                            help="Por defecto los Temas se arman bottom-up en ESTE lote: se agrupan subtemas "
                                 "afines y se nombra cada familia. No hay memoria entre corridas. "
                                 "Las listas fijas o un JSON solo se usan como nombres candidatos.",
                        )
                        _OPCIONES_TEMA = [
                            "Solo Tono_IA + Subtema_IA (rápido)",
                            "Agregar Tema_IA con IA (etapa adicional)",
                        ]
                        modo_tema_input = st.radio(
                            "Columna Tema_IA",
                            _OPCIONES_TEMA,
                            index=0,
                            help="El Tema agrupa los subtemas en cubos. La etapa de temas con IA es "
                                 "secuencial y alarga el proceso.",
                        )
                        prominencia_chk = st.checkbox(
                            "Agregar columna Prominencia (presencia de la marca)",
                            value=False,
                            help="Métrica determinista (sin IA): cuenta menciones de la marca y sus "
                                 "alias en Título y CuerpoEs. Exclusiva: 4+ menciones, o marca en el "
                                 "título con 2+ en el cuerpo, o 'comunicado de la marca' con 2+ "
                                 "menciones. Compartida: 2-3 menciones, o marca en el título con "
                                 "0-1 en el cuerpo. Referencial: 0-1 menciones. En radio/TV el "
                                 "título lo pone el auditor y no cuenta: solo vale el contenido.",
                        )
                        # v4.74: la hoja de notas ya analizadas es de Defensoría;
                        # la versión general no la usa.
                        excluir_analizados_chk = False
                        referencias_sheets_chk = False

                    with st.expander("⚙ Ajustes finos del análisis (opcional)"):
                        ca, cb, cc, cd = st.columns(4)
                        with ca:
                            tam_lote_input = st.slider("Grupos por llamada", 5, 30, 10, 1,
                                                       disabled=_haiku,
                                                       help="10 es un buen punto de partida.")
                        with cb:
                            workers_input = st.slider("Llamadas en paralelo", 1, 16, 8, 1,
                                                      disabled=_haiku,
                                                      help="Sube para dossiers grandes; más hilos, más velocidad.")
                        with cc:
                            umbral_titulo_input = st.slider("Similitud de titulares (%)", 75, 100, 92, 1,
                                                            help="Bájalo para fusionar la misma noticia publicada por "
                                                                 "muchos medios con titulares distintos.")
                        with cd:
                            umbral_cuerpo_input = st.slider("Similitud de resúmenes (%)", 70, 100, 85, 1)
                        tax_file = st.file_uploader(
                            "Reutilizar la lista de Temas de un cliente (JSON, opcional)",
                            type=["json"], key="tax_json",
                            help="Si subes la lista que descargaste de un período anterior del mismo cliente, "
                                 "los Temas se mantienen idénticos entre meses (mejor para comparar).",
                        )
                        cubos_objetivo_input = st.slider("Cubos objetivo cuando la lista es automática", 8, 25, 16, 1)
                        votos_input = st.slider(
                            "Verificaciones del tono por grupo", 1, 3, 2, 1,
                            disabled=_haiku,
                            help="Cada grupo se etiqueta N veces y gana la mayoría; un empate cae a Neutro. "
                                 "Con 2 se reducen los vaivenes de los modelos pequeños; con 3 sube el costo "
                                 "una vez más.")
                        if _haiku:
                            # Motor Claude Haiku: el modelo de OpenAI no aplica.
                            modelo_input = "claude-haiku-5-5"
                        else:
                            modelo_input = st.text_input(
                                "Modelo de IA",
                                value="gpt-6-luna",
                                disabled=True,
                                key="modelo_fijo",
                                help="Único modelo habilitado: gpt-6-luna (el más rápido y económico, "
                                     "$0.10 por 1M tokens de entrada; ideal para dossiers de alto volumen).",
                            )
                        memoria_chk = st.checkbox(
                            "Reutilizar clasificaciones previas de este cliente", value=True,
                            help="Solo Claude Haiku. Una noticia ya clasificada para este cliente con la "
                                 "misma configuración hereda su tono y subtema sin volver al modelo: más "
                                 "rápido, sin costo y con el mismo resultado. Desmárcalo para clasificar "
                                 "todo de nuevo.")
                        st.markdown("**💾 Perfil de cliente**")
                        guardar_chk = st.checkbox(
                            "Guardar esta configuración como perfil al procesar",
                            help="Crea o actualiza el JSON del cliente (marca, alias, voceros, criterio y "
                                 "lista de Temas si subiste un JSON) para reutilizarlo en próximas corridas.",
                        )
                        sobrescribir_chk = st.checkbox(
                            "Sobrescribir el perfil si ya existe uno con ese nombre",
                            help="Por seguridad, si el perfil ya existe y no marcas esta casilla, "
                                 "el proceso se detiene con un aviso en lugar de reemplazarlo.",
                        )
                        nombre_perfil = st.text_input(
                            "Nombre del perfil",
                            key="nombre_perfil_input",
                            placeholder="Por defecto se usa la marca",
                        )
                        criterio_custom = st.text_area(
                            "Criterio de tono personalizado (opcional)",
                            key="criterio_custom_input",
                            height=80,
                            placeholder="Si lo llenas, este texto reemplaza al criterio del catálogo para este cliente.",
                            help="Texto libre con la regla de tono propia del cliente. Tiene prioridad sobre "
                                 "el criterio seleccionado arriba.",
                        )

                    f_tono, f_tema = _ui_pkl()

                    if st.form_submit_button("▶ Iniciar Limpieza y Análisis", use_container_width=True, type="primary"):
                        if not f1:
                            st.error("Por favor, sube un archivo Excel.")
                        elif enable_ai and not brand_input.strip():
                            st.error("Por favor indica la Marca o Cliente Principal para realizar el análisis enfocado.")
                        else:
                            api_key = st.secrets.get("OPENAI_API_KEY")
                            typesafe_api_key = st.secrets.get("TYPESAFE_API_KEY")
                            if enable_ai and _haiku:
                                _clave_claude = st.secrets.get("ANTHROPIC_API_KEY")
                                if not _clave_claude:
                                    st.error("❌ Falta configurar ANTHROPIC_API_KEY en los Secrets de Streamlit: "
                                             "el motor Claude Haiku la necesita. Elige «OpenAI Luna» "
                                             "para procesar sin ella.")
                                    st.stop()
                                for _otra in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_PROFILE"):
                                    os.environ.pop(_otra, None)
                                os.environ["ANTHROPIC_API_KEY"] = str(_clave_claude)
                            elif enable_ai and not api_key:
                                st.error("❌ Falta configurar OPENAI_API_KEY en los Secrets de Streamlit: se usa para subtema y tema.")
                                st.stop()
                            if enable_ai and not _haiku and not typesafe_api_key:
                                st.warning("Sin TYPESAFE_API_KEY la verificación de temas con Jev queda desactivada "
                                           "(es opcional); el tono, el subtema y el tema se generan igual con la API de OpenAI.")
                    
                            aliases_parsed = [
                                a.strip() for a in re.split(r"[,;]", alias_input) if a.strip()
                            ]
                            tax_cargada = None
                            if tax_file is not None:
                                try:
                                    tax_cargada = json.loads(tax_file.getvalue().decode("utf-8"))
                                    if not isinstance(tax_cargada, dict) or not tax_cargada.get("temas"):
                                        raise ValueError("el JSON debe traer la clave 'temas' con la lista de cubos")
                                    tax_cargada.setdefault("reglas", [])
                                except Exception as exc:
                                    st.error(f"La lista de Temas (JSON) no es válida: {exc}")
                                    st.stop()
                            tone_bytes, theme_bytes = _leer_pkl(f_tono, f_tema)
                            st.session_state["pending_dossier"] = f1.getvalue()
                            st.session_state["pending_meta"] = {
                                "name": f1.name,
                                "size": int(getattr(f1, "size", 0) or len(st.session_state["pending_dossier"])),
                            }
                            criterio_texto = (criterio_custom or "").strip()
                            if guardar_chk:
                                _nombre_final = (nombre_perfil or "").strip() or brand_input.strip()
                                _pid_cand = slugify(_nombre_final)
                                _existe = any(p["id"] == _pid_cand for p in listar_perfiles())
                                if _existe and not sobrescribir_chk:
                                    st.warning(
                                        "Ya existe un perfil llamado '%s'. Si quieres actualizarlo, "
                                        "marca 'Sobrescribir el perfil si ya existe' y procesa de nuevo; "
                                        "si es otro cliente, cambia el nombre del perfil." % _nombre_final
                                    )
                                    st.stop()
                                try:
                                    _pid = guardar_perfil({
                                        "nombre": _nombre_final,
                                        "brand": brand_input.strip(),
                                        "aliases": aliases_parsed,
                                        "voceros": [v.strip() for v in re.split(r"[,;]", voceros_input) if v.strip()],
                                        "criterio": criterio,
                                        "criterio_custom": criterio_texto,
                                        "guia_subtema": st.session_state.get("_perfil_guia_subtema") or "",
                                        "subtemas_fijos": st.session_state.get("_perfil_subtemas_fijos") or [],
                                        "clasificar_tipo_genero": bool(st.session_state.get("_perfil_clasificar_tipo_genero")),
                                        "tono_distrito_positivo": bool(st.session_state.get("_perfil_tono_distrito_positivo")),
                                        "agrupacion_estricta": bool(st.session_state.get("_perfil_agrupacion_estricta")),
                                        "tono_alertas_tempranas": bool(st.session_state.get("_perfil_tono_alertas_tempranas")),
                                        "tono_labor_positiva": bool(st.session_state.get("_perfil_tono_labor_positiva")),
                                        "formato_boletin": bool(st.session_state.get("_perfil_formato_boletin")),
                                        "hora_boletin_corte_manana": st.session_state.get("_perfil_hora_boletin_corte_manana", 13),
                                        "hora_boletin_corte_tarde": st.session_state.get("_perfil_hora_boletin_corte_tarde", 18),
                                        "hora_boletin_manana": st.session_state.get("_perfil_hora_boletin_manana") or "1:00 p.m.",
                                        "hora_boletin_tarde": st.session_state.get("_perfil_hora_boletin_tarde") or "6:00 p.m.",
                                        "taxonomia": tax_cargada,
                                        "notas": "",
                                        **(st.session_state.get("_perfil_precision") or precision_de()),
                                    })
                                    st.toast(f"Perfil de cliente guardado: {_pid}")
                                except ValueError as exc:
                                    st.error(str(exc))
                                    st.stop()
                            # Precedencia de la lista de Temas: JSON subido > opción elegida >
                            # taxonomía del perfil > automática del lote.
                            _TAX_AUTO = "Automática según el archivo (recomendada)"
                            _perfil_tax = st.session_state.get("_perfil_taxonomia")
                            if tax_cargada:
                                tax_eff = tax_cargada
                            elif tax_nombre != _TAX_AUTO:
                                tax_eff = tax_nombre
                            elif _perfil_tax:
                                tax_eff = _perfil_tax
                            else:
                                tax_eff = tax_nombre
                            # v4.26: la prominencia también construye el config aunque no haya
                            # IA (es determinista, no necesita LLM).
                            if enable_ai or tone_bytes or theme_bytes or prominencia_chk:
                                st.session_state["pending_ai_config"] = {
                                    **(st.session_state.get("_perfil_precision") or precision_de()),
                                    "enabled": bool(enable_ai),
                                    "brand": brand_input.strip(),
                                    "aliases": aliases_parsed,
                                    "voceros": [v.strip() for v in re.split(r"[,;]", voceros_input) if v.strip()],
                                    "criterio": criterio,
                                    "criterio_texto": criterio_texto,
                                    "guia_subtema": st.session_state.get("_perfil_guia_subtema") or "",
                                    "subtemas_fijos": st.session_state.get("_perfil_subtemas_fijos") or [],
                                    "clasificar_tipo_genero": bool(st.session_state.get("_perfil_clasificar_tipo_genero")),
                                    "tono_distrito_positivo": bool(st.session_state.get("_perfil_tono_distrito_positivo")),
                                    "agrupacion_estricta": bool(st.session_state.get("_perfil_agrupacion_estricta")),
                                    "tono_alertas_tempranas": bool(st.session_state.get("_perfil_tono_alertas_tempranas")),
                                    "tono_labor_positiva": bool(st.session_state.get("_perfil_tono_labor_positiva")),
                                    "formato_boletin": bool(st.session_state.get("_perfil_formato_boletin")),
                                    "hora_boletin_corte_manana": st.session_state.get("_perfil_hora_boletin_corte_manana", 13),
                                    "hora_boletin_corte_tarde": st.session_state.get("_perfil_hora_boletin_corte_tarde", 18),
                                    "hora_boletin_manana": st.session_state.get("_perfil_hora_boletin_manana") or "1:00 p.m.",
                                    "hora_boletin_tarde": st.session_state.get("_perfil_hora_boletin_tarde") or "6:00 p.m.",
                                    "taxonomia": tax_eff,
                                    "cubos_objetivo": int(cubos_objetivo_input),
                                    "votos": int(votos_input),
                                    "incluir_tema": modo_tema_input == _OPCIONES_TEMA[1],
                                    "incluir_prominencia": bool(prominencia_chk),
                                    "columnas_ia": OPCIONES_COLUMNAS_IA.get(columnas_ia_sel, "ambas"),
                                    "tone_pkl_bytes": tone_bytes,
                                    "theme_pkl_bytes": theme_bytes,
                                    "memoria": bool(memoria_chk),
                                    "excluir_analizados": bool(excluir_analizados_chk),
                                    "referencias_sheets": bool(referencias_sheets_chk),
                                    "permitir_cubos_nuevos": True,
                                    "tam_lote": int(tam_lote_input),
                                    "workers": int(workers_input),
                                    "umbral_titulo": int(umbral_titulo_input),
                                    "umbral_cuerpo": int(umbral_cuerpo_input),
                                    "api_key": api_key if enable_ai else None,
                                    "typesafe_api_key": typesafe_api_key if enable_ai else None,
                                    "typesafe_model": "jev-latest",
                                    "model": modelo_input,
                                    "motor": "haiku" if _haiku else "openai",
                                    "historial_dir": st.secrets.get("HISTORIAL_DIR"),
                                }
                            else:
                                st.session_state["pending_ai_config"] = None
                            # v4.32: sin IA no hay Subtema_IA (ningún PKL lo genera).
                            if not enable_ai and (tone_bytes or theme_bytes):
                                st.warning("⚠️ IA desactivada: la columna Subtema_IA no se genera "
                                           "(los PKL solo cubren tono y/o tema).")
                            st.session_state["_tab_origen"] = "std"
                            st.session_state["procesando"] = True
                            st.session_state["processing_complete"] = False
                            st.rerun()
            with tab_custom:
                # v4.27 — Pestaña "Columnas personalizadas". El análisis (tono/tema/subtema)
                # es exactamente el mismo que el de la pestaña estándar; lo único que cambia
                # es que el usuario elige qué columnas del xlsx se usan como título y cuerpo
                # (CuerpoEs). Esas columnas se renombran a "Título" y "Resumen - Aclaracion"
                # antes de entrar al pipeline normal.
                st.markdown('<div class="sec-label">1. Sube el archivo y elige las columnas</div>', unsafe_allow_html=True)
                st.caption("Usa esta pestaña cuando las columnas de tu archivo no se llamen «Título» ni "
                           "«Resumen - Aclaracion». El análisis de tono, tema y subtema es el mismo; solo cambia "
                           "qué columnas se usan como título y cuerpo (CuerpoEs). El resultado conserva todas "
                           "las columnas originales de tu archivo —incluidos los hipervínculos de la palabra "
                           "«Link»— y agrega al final las columnas del análisis.")
                f2 = st.file_uploader("Dossier con columnas personalizadas", type=["xlsx"],
                                      label_visibility="collapsed", key="f2_columnas")
                _cols_custom = leer_columnas_xlsx(f2.getvalue()) if f2 is not None else []
                sel_titulo = sel_cuerpo = None
                if f2 is not None:
                    if not _cols_custom:
                        st.error("No se pudieron leer las columnas del archivo.")
                    else:
                        _labels = [lbl for lbl, _ in _cols_custom]
                        _sug_t = sugerir_columna(_labels, ("título", "titulo", "headline", "titular"))
                        _sug_c = sugerir_columna(_labels, ("resumen", "resumen - aclaracion", "cuerpoes",
                                                           "cuerpo", "body", "texto", "contenido"))
                        c_ct, c_cc = st.columns(2)
                        with c_ct:
                            # v4.91: la opción "Sin título" va al final para no
                            # cambiar la columna sugerida por defecto.
                            sel_titulo = st.selectbox(
                                "Columna de título", _labels + [SIN_TITULO_OPCION],
                                index=_labels.index(_sug_t) if _sug_t in _labels else 0,
                                key="custom_col_titulo",
                                help="Esta columna se usará como «Título» en el análisis de tono, tema y subtema. "
                                     "Si tu archivo solo trae resumen, elige «%s»." % SIN_TITULO_OPCION)
                            if sel_titulo == SIN_TITULO_OPCION:
                                sel_titulo = None
                        with c_cc:
                            sel_cuerpo = st.selectbox(
                                "Columna de cuerpo (CuerpoEs)", _labels,
                                index=_labels.index(_sug_c) if _sug_c in _labels else 0,
                                key="custom_col_cuerpo",
                                help="Esta columna se usará como «Resumen - Aclaracion» (CuerpoEs) en el análisis.")

                st.markdown('<div class="sec-label">2. Configuración del análisis (igual que la pestaña estándar)</div>', unsafe_allow_html=True)
                enable_ai_c = st.checkbox("Activar análisis reputacional con IA (tono, subtema y tema)",
                                          value=True, key="enable_ai_custom")
                columnas_ia_c = st.radio("Qué entregar", list(OPCIONES_COLUMNAS_IA), index=0,
                                         horizontal=True, key="columnas_ia_custom",
                                         help=AYUDA_COLUMNAS_IA)
                cc_brand, cc_alias = st.columns(2)
                with cc_brand:
                    brand_c = st.text_input(
                        "Marca o Cliente Principal*",
                        placeholder="Ej: Universidad de Antioquia  ·  varias: GSK; Sanofi; Moderna",
                        key="brand_custom",
                        help=AYUDA_MARCA)
                with cc_alias:
                    alias_c = st.text_input(
                        "Alias o términos relacionados (separados por coma o punto y coma)",
                        placeholder="Ej: UdeA; Alma Mater  ·  varias marcas: GSK: GlaxoSmithKline; Sanofi: Sanofi Pasteur",
                        key="alias_custom",
                        help=AYUDA_ALIAS)
                cc_crit, cc_voc = st.columns([3, 2])
                with cc_crit:
                    criterio_c = st.radio("Criterio del tono", list(CRITERIOS_TONO.keys()), index=0,
                                          key="criterio_custom_radio")
                with cc_voc:
                    voceros_c = st.text_input(
                        "Vocero(s) de la marca (opcional)",
                        placeholder="Ej: Gonzalo Moreno; el rector",
                        key="voceros_custom",
                        help=AYUDA_VOCEROS)
                    tax_nombre_c = st.selectbox(
                        "Lista de Temas",
                        ["Automática según el archivo (recomendada)",
                         "Gobierno territorial (21 cubos)",
                         "Gremio o sector (16 cubos)"],
                        index=0,
                        key="tax_nombre_custom",
                        help="Por defecto los Temas se arman bottom-up en ESTE lote. "
                             "Las listas fijas o un JSON solo se usan como nombres candidatos.",
                    )
                criterio_custom_c = st.text_area(
                    "Criterio de tono personalizado (opcional)",
                    key="criterio_custom_text_custom",
                    height=80,
                    placeholder="Si lo llenas, este texto reemplaza al criterio del catálogo para este cliente.",
                    help="Texto libre con la regla de tono propia del cliente. Tiene prioridad sobre "
                         "el criterio seleccionado arriba.",
                )
                _OPCIONES_TEMA_C = [
                    "Solo Tono_IA + Subtema_IA (rápido)",
                    "Agregar Tema_IA con IA (etapa adicional)",
                ]
                modo_tema_c = st.radio("Columna Tema_IA", _OPCIONES_TEMA_C, index=0, key="modo_tema_custom")
                prominencia_c = st.checkbox(
                    "Agregar columna Prominencia (presencia de la marca)",
                    value=False, key="prominencia_custom",
                    help="Igual que en la pestaña estándar: métrica determinista que va al final, "
                         "después de «Contexto analizado».")
                excluir_analizados_c = False
                referencias_sheets_c = False

                # v4.90 — Subtemas de una lista cerrada (opcional). Con la opción
                # por defecto ("Automáticos") todo funciona exactamente como antes.
                _OPCIONES_SUB_C = ["Automáticos (como siempre)", "Solo mi lista de subtemas"]
                modo_sub_c = st.radio(
                    "Subtemas", _OPCIONES_SUB_C, index=0, horizontal=True,
                    key="modo_subtemas_custom",
                    help="«Solo mi lista»: Subtema_IA será siempre una de las categorías que "
                         "escribas abajo. El tono y el resto del análisis no cambian.")
                usar_lista_c = modo_sub_c == _OPCIONES_SUB_C[1]
                categorias_c, columnas_sub_c = [], []
                if usar_lista_c:
                    if "lista_subtemas_custom" not in st.session_state:
                        st.session_state["lista_subtemas_custom"] = subc.SUBTEMAS_POR_DEFECTO
                    if f2 is not None and _cols_custom:
                        _labels_sc = [lbl for lbl, _ in _cols_custom]
                        _def_sc = [x for x in (sel_titulo, sel_cuerpo) if x and x in _labels_sc]
                        columnas_sub_c = st.multiselect(
                            "Columna(s) a analizar para el subtema", _labels_sc,
                            default=_def_sc, key="columnas_subtema_custom",
                            help="El modelo lee estas columnas para elegir la categoría. "
                                 "Por defecto, las de título y cuerpo elegidas arriba.")
                    else:
                        st.caption("Sube el archivo para elegir qué columna(s) analizar.")
                    _ls1, _ls2 = st.columns([4, 1])
                    with _ls1:
                        st.caption("Una categoría por línea: `• Nombre: descripción`. Una línea sin viñeta "
                                   "que termina en `:` abre una sección (va a Tema_IA si la pides). "
                                   "Escribe *CATEGORÍA RESIDUAL* en la descripción de la categoría de respaldo.")
                    with _ls2:
                        if st.button("Restaurar lista por defecto", key="reset_lista_subtemas_custom"):
                            st.session_state["lista_subtemas_custom"] = subc.SUBTEMAS_POR_DEFECTO
                            st.rerun()
                    _txt_lista_c = st.text_area("Lista de subtemas", key="lista_subtemas_custom", height=300)
                    categorias_c = subc.parse_lista_subtemas(_txt_lista_c)
                    if categorias_c:
                        _secs_c = {}
                        for _c in categorias_c:
                            _secs_c[_c.seccion] = _secs_c.get(_c.seccion, 0) + 1
                        st.caption("**%d** subtemas · %s · Respaldo: **%s**" % (
                            len(categorias_c), " · ".join("%s: %d" % kv for kv in _secs_c.items()),
                            subc.categoria_respaldo(categorias_c)))
                    else:
                        st.warning("La lista de subtemas está vacía.")

                with st.expander("⚙ Ajustes finos del análisis (opcional)"):
                    cca, ccb, ccc, ccd = st.columns(4)
                    with cca:
                        tam_lote_c = st.slider("Grupos por llamada", 5, 30, 10, 1,
                                               key="tam_lote_custom",
                                               help="10 es un buen punto de partida.")
                    with ccb:
                        workers_c = st.slider("Llamadas en paralelo", 1, 16, 8, 1,
                                               key="workers_custom",
                                               help="Sube para dossiers grandes; más hilos, más velocidad.")
                    with ccc:
                        umbral_titulo_c = st.slider("Similitud de titulares (%)", 75, 100, 92, 1,
                                                    key="umbral_titulo_custom",
                                                    help="Bájalo para fusionar la misma noticia publicada por "
                                                         "muchos medios con titulares distintos.")
                    with ccd:
                        umbral_cuerpo_c = st.slider("Similitud de resúmenes (%)", 70, 100, 85, 1,
                                                    key="umbral_cuerpo_custom")
                    tax_file_c = st.file_uploader(
                        "Reutilizar la lista de Temas de un cliente (JSON, opcional)",
                        type=["json"], key="tax_json_custom",
                        help="Si subes la lista que descargaste de un período anterior del mismo cliente, "
                             "los Temas se mantienen idénticos entre meses (mejor para comparar).",
                    )
                    cubos_objetivo_c = st.slider("Cubos objetivo cuando la lista es automática", 8, 25, 16, 1,
                                                 key="cubos_objetivo_custom")
                    votos_c = st.slider(
                        "Verificaciones del tono por grupo", 1, 3, 2, 1,
                        key="votos_custom",
                        help="Cada grupo se etiqueta N veces y gana la mayoría; un empate cae a Neutro. "
                             "Con 2 se reducen los vaivenes de los modelos pequeños; con 3 sube el costo "
                             "una vez más.")
                    modelo_sel_c = st.text_input(
                        "Modelo de IA",
                        value="gpt-6-luna",
                        disabled=True,
                        key="modelo_custom",
                        help="Único modelo habilitado: gpt-6-luna (el más rápido y económico, "
                             "$0.10 por 1M tokens de entrada; ideal para dossiers de alto volumen).",
                    )

                f_tono_c, f_tema_c = _ui_pkl("_custom")

                if st.button("▶ Iniciar Limpieza y Análisis", use_container_width=True,
                             type="primary", key="btn_custom"):
                    if f2 is None:
                        st.error("Por favor, sube un archivo Excel.")
                    elif not _cols_custom:
                        st.error("No se pudieron leer las columnas del archivo.")
                    elif sel_titulo == sel_cuerpo:
                        st.error("La columna de título y la de cuerpo deben ser diferentes.")
                    elif usar_lista_c and not enable_ai_c:
                        st.error("«Solo mi lista de subtemas» necesita el análisis con IA activado.")
                    elif usar_lista_c and not categorias_c:
                        st.error("Tu lista de subtemas está vacía.")
                    elif usar_lista_c and not columnas_sub_c:
                        st.error("Elige al menos una columna a analizar para el subtema.")
                    elif enable_ai_c and not (brand_c or "").strip():
                        st.error("Por favor indica la Marca o Cliente Principal para realizar el análisis enfocado.")
                    else:
                        api_key = st.secrets.get("OPENAI_API_KEY")
                        typesafe_api_key = st.secrets.get("TYPESAFE_API_KEY")
                        if enable_ai_c and not api_key:
                            st.error("❌ Falta configurar OPENAI_API_KEY en los Secrets de Streamlit: se usa para subtema y tema.")
                            st.stop()
                        if enable_ai_c and not typesafe_api_key:
                            st.warning("Sin TYPESAFE_API_KEY la verificación de temas con Jev queda desactivada "
                                       "(es opcional); el tono, el subtema y el tema se generan igual con la API de OpenAI.")
                        try:
                            blob_custom = renombrar_columnas_xlsx(f2.getvalue(), sel_titulo, sel_cuerpo)
                        except ValueError as exc:
                            st.error(str(exc))
                            st.stop()
                        tone_bytes_c, theme_bytes_c = _leer_pkl(f_tono_c, f_tema_c)
                        st.session_state["pending_dossier"] = blob_custom
                        st.session_state["pending_meta"] = {
                            "name": f2.name,
                            "size": len(blob_custom),
                        }
                        # v4.34: precedencia de la lista de Temas igual que la estándar
                        # (JSON subido > opción elegida; sin perfiles en esta pestaña).
                        tax_cargada_c = None
                        if tax_file_c is not None:
                            try:
                                tax_cargada_c = json.loads(tax_file_c.getvalue().decode("utf-8"))
                                if not isinstance(tax_cargada_c, dict) or not tax_cargada_c.get("temas"):
                                    raise ValueError("el JSON debe traer la clave 'temas' con la lista de cubos")
                                tax_cargada_c.setdefault("reglas", [])
                            except Exception as exc:
                                st.error(f"La lista de Temas (JSON) no es válida: {exc}")
                                st.stop()
                        tax_eff_c = tax_cargada_c if tax_cargada_c is not None else tax_nombre_c
                        st.session_state["pending_ai_config"] = construir_ai_config_custom(
                            brand_c, alias_c, voceros_c, criterio_c,
                            incluir_tema=(modo_tema_c == _OPCIONES_TEMA_C[1]),
                            incluir_prominencia=bool(prominencia_c),
                            excluir_analizados=bool(excluir_analizados_c),
                            enable_ai=enable_ai_c,
                            api_key=api_key,
                            typesafe_api_key=typesafe_api_key,
                            historial_dir=st.secrets.get("HISTORIAL_DIR"),
                            # v4.77: PKL del cliente opcionales (tono y/o tema).
                            tone_pkl_bytes=tone_bytes_c,
                            theme_pkl_bytes=theme_bytes_c,
                            model=modelo_sel_c,
                            # v1.26: si no se escribe un criterio aquí, se usa
                            # el del perfil cargado (como guía y subtemas fijos).
                            criterio_texto=(criterio_custom_c or "").strip()
                            or (st.session_state.get("criterio_custom_input") or ""),
                            guia_subtema=st.session_state.get("_perfil_guia_subtema") or "",
                            subtemas_fijos=st.session_state.get("_perfil_subtemas_fijos") or [],
                            clasificar_tipo_genero=bool(st.session_state.get("_perfil_clasificar_tipo_genero")),
                            tono_distrito_positivo=bool(st.session_state.get("_perfil_tono_distrito_positivo")),
                            agrupacion_estricta=bool(st.session_state.get("_perfil_agrupacion_estricta")),
                            tono_alertas_tempranas=bool(st.session_state.get("_perfil_tono_alertas_tempranas")),
                            tono_labor_positiva=bool(st.session_state.get("_perfil_tono_labor_positiva")),
                            formato_boletin=bool(st.session_state.get("_perfil_formato_boletin")),
                            hora_boletin_corte_manana=st.session_state.get("_perfil_hora_boletin_corte_manana", 13),
                            hora_boletin_corte_tarde=st.session_state.get("_perfil_hora_boletin_corte_tarde", 18),
                            hora_boletin_manana=st.session_state.get("_perfil_hora_boletin_manana") or "1:00 p.m.",
                            hora_boletin_tarde=st.session_state.get("_perfil_hora_boletin_tarde") or "6:00 p.m.",
                            taxonomia=tax_eff_c,
                            subtemas_cerrados=(subc.categorias_a_config(categorias_c)
                                               if usar_lista_c else None),
                            columnas_subtema=([subc.columna_tras_renombrar(x, sel_titulo, sel_cuerpo)
                                               for x in columnas_sub_c] if usar_lista_c else None),
                            sin_titulo=sel_titulo is None,
                            cubos_objetivo=int(cubos_objetivo_c),
                            votos=int(votos_c),
                            tam_lote=int(tam_lote_c),
                            workers=int(workers_c),
                            umbral_titulo=int(umbral_titulo_c),
                            umbral_cuerpo=int(umbral_cuerpo_c),
                        )
                        if st.session_state["pending_ai_config"] is not None:
                            st.session_state["pending_ai_config"]["referencias_sheets"] = bool(
                                referencias_sheets_c)
                            st.session_state["pending_ai_config"].update(
                                st.session_state.get("_perfil_precision") or precision_de())
                            st.session_state["pending_ai_config"]["columnas_ia"] = \
                                OPCIONES_COLUMNAS_IA.get(columnas_ia_c, "ambas")
                        if not enable_ai_c and (tone_bytes_c or theme_bytes_c):
                            st.warning("⚠️ IA desactivada: la columna Subtema_IA no se genera "
                                       "(los PKL solo cubren tono y/o tema).")
                        st.session_state["_tab_origen"] = "custom"
                        st.session_state["procesando"] = True
                        st.session_state["processing_complete"] = False
                        st.rerun()
    else:
        with ui.container():
            total = st.session_state.total_rows
            uniq  = st.session_state.unique_rows
            dups  = st.session_state.duplicates
            dur   = st.session_state.process_duration
        
            st.markdown(
                '<div class="success-banner"><div class="success-icon">✓</div>'
                '<div><div class="success-title">Proceso completado</div>'
                '<div class="success-sub">El archivo estructurado y analizado con IA se encuentra listo para descargar</div></div></div>',
                unsafe_allow_html=True
            )

            medios_sin_mapear = st.session_state.get("medios_sin_mapear")
            if medios_sin_mapear:
                st.warning(
                    "⚠️ Medios sin región asignada en Sheets (quedaron N/A): "
                    f"{', '.join(medios_sin_mapear)}."
                )
            if st.session_state.get("omitidas_analizadas_aplicado"):
                st.info(
                    "Notas ya analizadas omitidas según Google Sheets: "
                    f"{st.session_state.get('omitidas_analizadas', 0)}. El archivo "
                    "descargable contiene solo las notas nuevas."
                )

            analisis = st.session_state.get("analisis") or {}
            if analisis:
                grupos = analisis.get("grupos")
                cubos_nuevos = analisis.get("cubos_nuevos") or []
                reglas = analisis.get("temas_por_regla")
                por_llm = analisis.get("temas_por_llm")
                fallback = len(analisis.get("grupos_con_fallback") or [])
                errores = analisis.get("errores_api") or []
                guarda = len(analisis.get("tono_corregido_por_guarda") or [])
                votos = analisis.get("votos_tono")
                piezas = []
                if grupos:
                    piezas.append(f"{grupos} hechos únicos agrupados")
                if votos:
                    piezas.append(f"tono verificado {votos}× por grupo")
                if guarda:
                    piezas.append(f"guarda del tono: {guarda} Negativos sin señalamiento pasaron a Neutro")
                if reglas is not None:
                    piezas.append(f"Tema por reglas: {reglas} · por IA: {por_llm or 0}")
                uni_llm = analisis.get("subtemas_unificados_llm") or 0
                if uni_llm:
                    piezas.append(f"subtemas unificados entre lotes por IA: {uni_llm}")
                if cubos_nuevos:
                    piezas.append("Cubos nuevos específicos: " + ", ".join(cubos_nuevos[:4]))
                if fallback:
                    piezas.append(f"⚠️ {fallback} etiquetas con respaldo determinista")
                _mem = analisis.get("memoria") or {}
                if _mem.get("reutilizadas"):
                    piezas.append(f"{_mem['reutilizadas']} noticias reutilizadas de corridas anteriores "
                                  f"(sin costo)")
                _ag = (analisis.get("haiku") or {}).get("agentes") or 0
                if _ag > 1:
                    piezas.append(f"{_ag} agentes clasificaron en paralelo")
                if piezas:
                    st.info("**Análisis de Tono/Tema/Sub-tema**\n" + "\n".join("- " + x for x in piezas))
                if errores:
                    st.caption("Avisos del modelo: " + " | ".join(map(str, errores[:2])))
                temas_gen = analisis.get("taxonomia") or []
                detalle_tax = analisis.get("taxonomia_detalle") or {}
                if temas_gen:
                    modo = analisis.get("modo_taxonomia")
                    if modo in ("lote", "automatica"):
                        etiqueta = "de este lote"
                    else:
                        etiqueta = "nombres candidatos del cliente"
                    titulo_exp = "Temas de este lote (%d, %s)" % (len(temas_gen), etiqueta)
                    with st.expander(titulo_exp, expanded=(modo in ("lote", "automatica"))):
                        st.markdown(" · ".join("`%s`" % t for t in temas_gen))
                        if detalle_tax:
                            st.download_button(
                                "⬇ Descargar Temas de este lote (JSON)",
                                data=json.dumps(detalle_tax, ensure_ascii=False, indent=1),
                                file_name="temas_%s.json" % str(
                                    st.session_state.get("output_filename", "cliente")).replace(".xlsx", ""),
                                mime="application/json",
                            )
                            st.caption("Son los Temas armados bottom-up en esta corrida. El próximo lote "
                                       "vuelve a agrupar sus propios subtemas; no se reutiliza el vocabulario.")
        
            costo = (analisis or {}).get("costo_aprox_usd")
            uso_t = (analisis or {}).get("uso_tokens") or {}
            modelo_c = (analisis or {}).get("costo_modelo") or ""
            if costo is not None:
                costo_txt = "$%.2f" % costo if costo >= 0.01 else "$%.4f" % costo
                det_costo = "%s tokens de entrada / %s de salida · %d llamadas · %s" % (
                    f"{uso_t.get('input', 0):,}".replace(",", "."),
                    f"{uso_t.get('output', 0):,}".replace(",", "."),
                    uso_t.get('llamadas', 0), modelo_c)
            else:
                costo_txt, det_costo = "—", ""

            st.markdown(f"""
            <div class="metrics-grid">
              <div class="metric-card m-total"><div class="metric-val" style="color:var(--text)">{total}</div><div class="metric-lbl">Total Registros</div></div>
              <div class="metric-card m-unique"><div class="metric-val" style="color:var(--green)">{uniq}</div><div class="metric-lbl">Únicos</div></div>
              <div class="metric-card m-dup"><div class="metric-val" style="color:var(--amber)">{dups}</div><div class="metric-lbl">Duplicados</div></div>
              <div class="metric-card m-time"><div class="metric-val" style="color:var(--blue)">{dur}</div><div class="metric-lbl">Tiempo de Ejecución</div></div>
              <div class="metric-card m-cost" title="{det_costo}"><div class="metric-val" style="color:var(--amber)">{costo_txt}</div><div class="metric-lbl">Costo IA aprox.</div></div>
            </div>""", unsafe_allow_html=True)
            if det_costo:
                st.caption("Costo estimado del análisis: " + det_costo + ".")
        
            _historial = []
            try:
                from historial_cliente import listar_historial
                _sl = (st.session_state.get("ai_config") or {}).get("brand", "") or \
                    (st.session_state.get("pending_ai_config") or {}).get("brand", "")
                if _sl:
                    _historial = listar_historial(_sl, extra=st.session_state.get("ai_config_extra") or {})
            except Exception:
                _historial = []
            if _historial:
                with st.expander(f"Historial del cliente ({len(_historial)} corridas previas)"):
                    st.dataframe(pd.DataFrame([{
                        "Fecha": h.get("fecha", ""), "Únicas": h.get("unique_rows", ""),
                        "Filas": h.get("total_rows", ""), "Duración": h.get("process_duration", ""),
                        "Temas": len(h.get("temas") or h.get("taxonomia") or []),
                        "Archivo": h.get("archivo", "")} for h in _historial[:30]]),
                        hide_index=True, use_container_width=True)

            _render_resultados(st.session_state.get("vista") or [],
                               st.session_state.get("analisis") or {},
                               st.session_state.get("tiempos") or [])

            c1, c2 = st.columns(2)
            c1.download_button(
                "⬇ Descargar Xlsx Estructurado con IA",
                data=st.session_state.output_data,
                file_name=st.session_state.output_filename,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
                type="primary"
            )
            if c2.button("Nuevo análisis", use_container_width=True):
                pwd = st.session_state.get("password_correct")
                st.session_state.clear()
                st.session_state.password_correct = pwd
                st.rerun()

    if st.session_state.get("pending_dossier"):
        blob = st.session_state.pop("pending_dossier")
        meta = st.session_state.pop("pending_meta", {}) or {}
        ai_cfg = st.session_state.pop("pending_ai_config", None)
        job_id = None
        try:
            job_id = run_cleaning_process(io.BytesIO(blob), meta, ai_config=ai_cfg)
        finally:
            if job_id:
                st.session_state["job_id"] = job_id
                st.query_params["job"] = job_id
            else:
                st.session_state["procesando"] = False
        st.rerun()

    if _job_activo:
        _vista_trabajo(_job_activo)

    # El pie solo se muestra fuera del procesamiento.
    if not _procesando:
        st.markdown(
            f'<div class="footer">{APP_NOMBRE} · Estructuración y Limpieza · Johnathan Cortés ©</div>',
            unsafe_allow_html=True
        )

if __name__ == "__main__":
    main()
