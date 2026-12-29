# Clausifier — News Analytics & NLP Platform

> Clausifier · Creado por Johnathan Cortés y Claude

**Motor de clasificación:** Claude Haiku (agente + revisor de subtemas, `motor_haiku.py`) por defecto, con `ANTHROPIC_API_KEY` en los Secrets; OpenAI Luna (gpt-6-luna + Jev) opcional. Los PKL de tono/tema funcionan con ambos motores: el PKL pone Tono/Tema y el motor el Subtema. Sin TIPO/GÉNERO.

[![Streamlit App](https://static.streamlit.io/badges/streamlit_badge_black_white.svg)](https://grill-api.streamlit.app/)
[![Python](https://img.shields.io/badge/Python-3.10+-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![Streamlit](https://img.shields.io/badge/Streamlit-1.28+-FF4B4B.svg?logo=streamlit&logoColor=white)](https://streamlit.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Status](https://img.shields.io/badge/Status-Production-brightgreen.svg)]()

```text
  ____ ____  ___ _     _        _    ____ ___ 
 / ___|  _ \|_ _| |   | |      / \  |  _ \_ _|
| |  _| |_) || || |   | |     / _ \ | |_) | | 
| |_| |  _ < | || |___| |___ / ___ \|  __/| | 
 \____|_| \_\___|_____|_____/_/   \_\_|  |___|
```

**Grill-API** es un motor de procesamiento y visualización interactiva para el análisis de noticias generando un tono, tema y subtema. La plataforma ingiere información del admin Grill de GlobalNews Group, aplicando técnicas de Procesamiento de Lenguaje Natural (NLP) para evaluar el sentimiento, extraer entidades nombradas y detectar tendencias informativas de forma automatizada agrupando noticias similares en mismos temas y subtemas y enfocando el tono al impacto de la marca analizada y no al conjunto total de la noticia.

---

## 🌐 Dashboard y Acceso

La plataforma se encuentra desplegada y disponible para pruebas en vivo:

* **URL de Producción:** [https://grill-api.streamlit.app/](https://grill-api.streamlit.app/)

### 🔒 Autenticación

El acceso a la interfaz de producción está resguardado mediante autenticación.

1. Al ingresar a la URL del proyecto, la aplicación solicitará una **contraseña de acceso**.
2. Ingrese las credenciales en el campo de entrada ubicado en el módulo de autenticación (o menú lateral).
3. Una vez validada la contraseña, se desbloquearán los módulos de ingesta, análisis de métricas y gráficos en tiempo real.

> **Nota para evaluadores:** Solicite la contraseña de acceso directamente al mantenedor del proyecto ([@johnathanacortesd](https://github.com/johnathanacortesd)).

---

## 🚀 Funcionalidades

### Alias que solo valen en una empresa (v4.102)

En Fundación Santa Fe, «centro hospitalario» es el cliente si «Menciones - Empresa» dice «Centro Hosp. Serena del Mar - Fundación Santa Fe». En las demás notas puede ser cualquier hospital, así que no es un alias general. Va en `alias`, dentro de la regla de esa empresa (`reglas_menciones` del perfil):

- la nota ya no queda «No aplica» si solo dice «centro hospitalario»;
- esa oración se añade al `Contexto analizado` si es la única que nombra al hospital;
- cuenta como la marca al buscar evidencia de tono («el centro hospitalario fue reconocido…»), con PKL, sin PKL y en modo solo PKL.

### El subtema dice quién y qué (v4.101)

Sale de revisar una corrida real de 321 notas con la v4.100. El código solo señala el subtema sospechoso; decide el modelo, que lee el comienzo de las notas, y el código valida la respuesta. El tono no cambia.

- **La persona equivocada.** Si el subtema nombra a alguien que casi no sale en los titulares y calla a quien sale en la mayoría, se comprueba (`persona_equivocada`). En «X contra Y», Y es a quien X critica, nunca a quien defiende: la regla está en todos los agentes.
- **Un antecedente no es el hecho.** Si ningún titular trae nada del subtema y su nombre propio sale una sola vez en el texto, se pide el hecho principal (`detalle_secundario`).
- **Eventos.** «Debate regional sobre…» también es un nombre vago, incluso con una sola nota. Un foro se llama por su nombre y su sede; dos ediciones o sedes son dos subtemas.
- **El nombre que abre el titular.** Con un solo titular, si el subtema no tiene ningún nombre propio y el titular empieza por uno, se pide. Los nombres con apóstrofo («Pa'lante») ya no se rechazan por «no estar en el texto».
- **Notas de otro asunto dentro de un caso.** Las que no dicen nada de lo que el subtema nombra, si son hasta una de cada cinco, se revisan y pueden pasar a otro subtema que ya exista (`reubicar_notas_ajenas`). Quien pide justicia por un crimen no va con la denuncia de otro plan.

### Un caso, un subtema (v4.100)

La denuncia, su desmentido, las respuestas y el desenlace llevan el mismo subtema, el del hecho que dio origen al caso. Sale de una corrida real en la que un caso de 51 notas quedó repartido en 32, 18 y 1, y el tema se repartió con él.

- **La misma regla para todos los agentes** (`REGLA_UN_CASO`): el que clasifica, el revisor y el evaluador. Antes el evaluador, que pide «el mismo momento», separaba el desmentido de la denuncia.
- **Un par suelto no parte un caso.** Lo que separó el evaluador solo impide unir dos subtemas si separó más de la mitad de sus pares de notas (`separados_por_mayoria`).
- **La reacción va con su caso.** «Debate sobre plan contra Ana Ruiz» y «Denuncia de plan contra Ana Ruiz» se unen por código si dicen lo mismo salvo el comienzo: tres palabras distintivas iguales y un nombre propio (`unir_reaccion_con_su_caso`).
- **Nombres que no dicen qué pasó.** «Debate sobre…», «Polémica por…» o «Controversia sobre…» se reescriben si los titulares no hablan de un debate.
- **Protagonista con un solo titular.** Si el subtema dice «paciente», «joven» o un cargo sin nombre, y el titular y el cuerpo traen el nombre, se pide el nombre.
- **Tono.** No cambia. Con PKL de tono, las notas del mismo subtema siguen llevando el tono de la mayoría, y la evidencia literal se aplica después, nota por nota.

### Evidencia sobre el PKL de tono y subtema con protagonista (v4.99)

Sale de comparar un dossier real de Fundación Santa Fe (320 notas) con su resultado.

- **Tono con PKL.** Con un PKL de tono no hay lectura del modelo ni auditor. El PKL sigue decidiendo, salvo donde el texto dice *literalmente* otra cosa de la marca, un alias o un vocero (`corregir_con_evidencia`):
  - recibe un reconocimiento, inaugura o anuncia algo propio, o el paciente «está en las mejores manos»: Neutro → Positivo;
  - solo es un punto del mapa («el sector frente a la Fundación»): Positivo → Neutro;
  - suspende, cierra o deja de prestar un servicio: Positivo → Neutro, y queda en «Para revisar» como posible Negativo;
  - una acusación sin respuesta de la marca no cambia el tono: solo se avisa.

  Cada cambio aparece en «Para revisar» con la oración. Vale con Haiku, con Luna y en modo solo PKL. Se apaga con `"evidencia_sobre_pkl": false` en el perfil.
- **Tono sin PKL.** El punto de referencia y la suspensión entran a la rúbrica y a las señales del auditor.
- **El subtema nombra a su protagonista.** Si el nombre que sale en la mayoría de los titulares no está en el subtema («Muertes de dos estudiantes…», «… contra presidente»), el modelo lo reescribe y el código valida que el nombre quede (`protagonista_ausente`).
- **Subtemas vecinos.** Al final, los subtemas que se parecen (mismo nombre propio, dos palabras distintivas o casi el mismo texto) se comparan otra vez en una sola consulta corta (`unir_subtemas_vecinos`).
- **Tema con PKL.** El PKL no se toca. «Para revisar» lista los subtemas donde el modelo duda, se contradice entre notas o tiene otra clase con el nombre del subtema («Muerte de…» en «Atención a pacientes» cuando existe «Fallecimientos»).
- **Alias que también es un club.** «Santa Fe» en una oración de fútbol ya no entra al `Contexto analizado` si el texto nombra a la marca completa en otra parte.
- «Lea : …» pegado al cuerpo cuenta como enlace (`Cont relacionado`), y un `Contexto analizado` que empieza por una URL sale completo, no como «Link».

### El nombre del subtema representa a la mayoría (v4.98)

Si un subtema nombra una reacción («Desmentido de…», «Respuesta de…», «Rechazo a…») que está en los titulares de menos de la mitad de sus notas, se renombra por el hecho que dio origen al caso (`nombrar_por_mayoria`). Solo cambia el nombre, nunca qué notas van juntas. Los subtemas fijos del perfil no se tocan.

### Reconocimientos garantizados y hechos completos (v4.97)

- Si el texto dice de forma explícita que la marca recibe un reconocimiento, que recibe a un paciente que nadie recibía, o que inaugura o anuncia algo propio, un Neutro sube a Positivo por código (`garantizar_reconocimiento`). «Reconocido **por** la marca» o «premio entregado **en** la marca» no cuentan.
- La consolidación por hecho siempre da una segunda vuelta con todos los hechos del dossier a la vista. Un resumen de titulares lleva el subtema del hecho donde sale la marca.
- Una fila «No aplica» conserva el subtema de su hecho, salvo que la regla traiga `subtema` o `motivos`.

### Los Neutros también se releen (v4.96)

- **Reconocimiento:** si la marca recibe un reconocimiento, premio o agradecimiento es Positivo, aunque lo comparta con otras entidades.
- **Atención:** recibir o atender a alguien y resolver el caso es Positivo; ser solo el lugar donde alguien estuvo es Neutro.
- **Acusación sin respuesta:** si la nota atribuye a la marca una falla u omisión y no trae su versión, es Negativo.
- `senales_tono` (`precision_marca.py`) busca esas situaciones junto a la marca y manda la nota al auditor. Nunca cambia un tono por su cuenta.
- `reglas_menciones` (perfil, opcional): la nota debe hablar de la empresa de su «Menciones - Empresa»; si no, queda «No aplica» (con `subtema` o `motivos` en la regla, el motivo reemplaza al subtema). En Fundación Santa Fe, las filas de Serena del Mar exigen que la nota hable del hospital.

```json
"reglas_menciones": [{"empresa": "Centro Hosp. Serena del Mar", "exige": ["Hospital Serena del Mar"],
  "alias": ["centro hospitalario"], "nombre": ["Serena del Mar"], "junto_a": ["hospital", "clínica"], "excluye": ["Fundación Serena del Mar"],
  "tono": "No aplica", "subtema": "Sin mención a hospital", "motivos": {}}]
```

### Tono hacia la marca y un subtema por hecho (v4.95)

Lleva al motor el criterio con el que se revisan los dossieres de Defensoría y
de la Secretaría General (`precision_marca.py`):

- **La lectura manda en el tono.** Las reglas por palabras clave ya no cambian
  el tono que decidió el modelo: donde no coinciden, la nota va al auditor. La
  regla solo se aplica si el auditor no respondió. Con PKL de tono manda el PKL
  (desde v4.99, salvo evidencia literal; ver arriba).
- **El subtema es el hecho; el tono va aparte.** Las notas del mismo hecho
  comparten subtema y cada una conserva su tono, según cómo sale la marca.
- **Consolidación por hecho**, también con Haiku: una consulta más compara los
  subtemas y une las notas del mismo hecho contadas con otras palabras. El
  código no une otro lugar, otra persona ni pares que el evaluador separó. Si
  toda la corrida sale de la memoria, no se consulta.
- **Más contexto de la marca.** El modelo y el auditor reciben las oraciones
  donde sale la marca hasta 1.800 caracteres, primero las que traen crítica.
- **Foto** (Neutro) si la marca solo sale en un crédito de imagen, y **No aplica
  / Cont relacionado** si solo sale en el enlace a otra nota. «No aplica» no
  cuenta en los porcentajes de tono.
- **Perfil del cliente:** `subtemas_fijos` admite `"modo": "emite"` (la frase
  cuenta solo si la marca la emite), y hay campos nuevos: `rotulos_fijos`,
  `terminos_relacionados`, `ejemplos`, `tono_por_lectura`, `consolidar_hechos` y
  `detectar_foto_relacionado`. En el perfil de Defensoría, el subtema fijo pasa de «Alertas
  Defensoría del Pueblo» a «Alerta temprana».
- `python tools/banco_skills.py --detalle` mide el código con 35 casos basados
  en los ejemplos de esas revisiones. El modelo es simulado y siempre acierta:
  mide lo que el código conserva, no la calidad del modelo.
- **Vale para todo cliente**, con o sin perfil: la regla de agrupación por
  hecho (`REGLA_HECHOS`) se añade a cualquier guía de subtemas. Lo propio de un
  cliente («Alerta temprana», «Entorno Gustavo Petro») vive solo en su perfil.
  `python tools/banco_clientes.py` lo mide con un gremio, una clínica, una
  universidad y una empresa sin perfil.
- **Dossieres por lotes** (más de 800 filas): al final se unen los hechos que
  quedaron en lotes distintos (`unir_hechos_entre_lotes`), sin tocar el tono.
- Límite: dos notas casi idénticas forman un solo grupo antes de clasificar,
  así que comparten tono.

### Proceso en segundo plano: la app ya no queda en blanco (v4.94)

- El proceso corre en un hilo de fondo del servidor, fuera de la ejecución de
  la página. Antes corría dentro de ella: en corridas largas (10+ minutos),
  si la conexión del navegador se cortaba la app quedaba en blanco y el
  resultado se perdía.
- La página consulta el avance cada 2 s. La URL lleva `?job=<id>`: si la
  página se recarga o se reconecta, retoma el mismo proceso y muestra el
  resultado al terminar (se guarda hasta 3 horas).
- Avisos (p. ej. límite de filas) y errores vuelven al formulario con el
  mensaje visible.

### Dossieres grandes por lotes (v4.93)

- El límite por archivo sube de 1.000 a **10.000 filas**.
- Desde 800 filas el análisis va **por lotes ordenados** (`lotes_dossier.py`):
  primero se arman las noticias sobre todo el archivo (mismo titular, mismo
  comienzo del resumen, duplicadas con su original, menciones de la misma
  nota) y una noticia nunca se parte entre lotes.
- Cada lote recibe como candidatos los temas ya creados, y las noticias
  iguales o casi iguales a una de un lote anterior toman su mismo Tono_IA,
  Subtema_IA y Tema_IA (hacia la misma marca). Al final, el mismo subtema
  lleva el mismo tema en todo el archivo.
- El costo del motor crece con el cuadrado de las filas; por lotes crece en
  línea: 2.500 filas pasan de ~190 s a ~60 s de proceso local (sin contar la
  espera de la API). Con 800 filas o menos nada cambia.

### Volver a la pestaña correcta y conservar el aviso (v4.92)

- Si el proceso se detiene con un aviso (por ejemplo, más de 1.000 filas), el
  mensaje ahora queda visible arriba del formulario; antes lo borraba la
  recarga y la vista volvía a «Dossier estándar» sin explicación.
- Al volver al formulario se abre la pestaña desde la que se inició el
  proceso (estándar o Columnas personalizadas).

### Columnas personalizadas: archivos sin título (v4.91)

- En **Columna de título** hay una opción nueva al final de la lista:
  «— Sin título (solo resumen/cuerpo) —». El análisis usa solo la columna de
  cuerpo; el título queda vacío internamente y no se agrega ninguna columna
  al resultado. Una columna «Título»/«Titulo» que traiga el archivo se
  conserva como «(original)» pero no se usa. La sugerencia por defecto del
  selector no cambia.

### Columnas personalizadas: solo mi lista de subtemas (v4.90)

- Adición opcional en la pestaña **Columnas personalizadas**: el selector
  **Subtemas** trae «Automáticos (como siempre)» (por defecto, sin cambios) y
  «Solo mi lista de subtemas».
- Con la lista activa se elige **qué columna(s) analizar** para el subtema
  (por defecto, las de título y cuerpo) y se edita la lista de categorías
  (precargada con 23 categorías universitarias; botón para restaurarla).
- Formato: `• Nombre: descripción` por línea; una línea sin viñeta que termina
  en `:` abre una sección (va a Tema_IA si se pide); «CATEGORÍA RESIDUAL» en la
  descripción marca la categoría de respaldo.
- El análisis normal (tono, agrupación, etc.) no cambia: al final,
  `Subtema_IA` se reemplaza por UNA categoría de la lista
  (`subtemas_cerrados.py`). Textos idénticos se clasifican una sola vez; una
  respuesta inválida cae a la categoría residual. El costo se suma al total.

### Pérdidas de v4.74 restauradas y un tema por subtema con PKL (v4.89)

- **Misma noticia en un grupo antes de clasificar** (Secretaría v1.47,
  `fusionar_grupos_por_noticia`): las notas con el CuerpoEs igual o muy
  parecido (y con el veto de lugar/persona) se unen en un solo grupo antes de
  llamar al modelo, también con agrupación estricta; así el modelo ve la
  noticia completa una vez y le da un solo subtema. Se apaga con
  `agrupar_por_cuerpo: false` en el perfil.
- **Modo solo PKL:** agrupa con la misma evidencia del flujo con IA
  (`agrupar_noticias_filas`); si falla, usa el agrupador anterior.
- **Cachés de texto** limpias al inicio de cada corrida
  (`limpiar_caches_texto`): la memoria no crece entre dossiers.
- **Un tema por subtema, también con PKL de tema** (regla del usuario): con
  los subtemas ya definitivos, todas las filas con el mismo Subtema_IA llevan
  el mismo Tema_IA. Gana la clase del PKL más frecuente entre ellas (en
  empate, la de la primera fila); nunca un tema inventado.
- **Mismo molde en otra ciudad, del todo:**
  - el rótulo sacado de un titular en MAYÚSCULAS recupera la mayúscula de
    los nombres propios desde el cuerpo («…EN CHÍA» → «…en Chía»); en
    minúscula, la guarda de lugar no lo veía y pasaba a la nota de otra
    ciudad;
  - `_subtemas_mismo_hecho` ya no une un rótulo con un lugar y otro sin él
    o con otro lugar (los nombres de persona no cuentan: «…de Navarro
    Wolff» = «…de Antonio Navarro Wolff»);
  - guarda entre bloques también en títulos similares, subtema por título,
    rótulos finales y subtemas de noticias similares.
- Banco de pruebas, 10 semillas: **0 fusiones y 0 noticias partidas** en
  los dos modos (antes 1 / 1 y 0 / 1); subtema correcto 97,9 % → 98,0 %
  (normal) y 95,6 % → 96,7 % (estricta); con 30 % de rótulos malos del
  modelo, 97,1 % → 97,7 % y 94,1 % → 96,4 %.

### Forma del subtema: vuelven las reglas de v4.71–v4.73 (v4.88)

- Al portar el motor de Defensoría (v4.74) también se perdieron reglas de
  forma del subtema. Se restauran:
  - **Cola de llamado:** «…: lo que dijo Ricardo Salazar», «…: requisitos» o
    «…: esto se sabe» no son el hecho; el subtema nunca es la persona citada
    ni la cola de servicio («así fue…» sí se conserva).
  - **Pretérito con tilde:** un subtema no empieza con «Informó», «Inició»,
    «Conoció»…
  - **Sin hecho:** solo una persona («Ricardo Salazar») o solo tiempo («Fin
    de semana») no es subtema.
  - **Nominalización:** «El Congreso aprobó la reforma pensional en segundo
    debate» → «Aprobación de reforma pensional en segundo debate».
  - **Titular largo:** sin la atribución («…, advierte la Fundación Santa
    Fe») ni la segunda oración coordinada («…baja 15 % y crece la lista de
    espera»: el hecho es la primera).
  - **Mismas palabras, otra forma:** un rótulo con otras mayúsculas o tildes
    es un solo subtema (gana la corrección manual o la forma más repetida).
  - El reemplazo de un subtema mal formado debe nombrar lo que nombra la
    fila (sus lugares y personas).
- **Sin comas, ni empezar con verbo, número o guion** (regla del usuario):
  - los dos motores lo rechazan al guardar y le explican el motivo al modelo
    (Haiku: `problemas_subtema`; Luna: `validar` y la reparación), y los
    prompts lo piden («Entrega de 300 viviendas», no «300 viviendas
    entregadas»);
  - una garantía final (`garantizar_forma_subtemas`) lo cumple sobre lo que
    se exporta: une las comas («Entrega de becas, en Cali» → «Entrega de
    becas en Cali») y quita guiones, cifras y verbos del inicio («15 becas…»
    → «Becas…»), con el mismo arreglo para todas las filas del mismo
    subtema;
  - la coma decimal de una cifra sí vale («Presupuesto de $42,7 billones»);
    los subtemas fijos del perfil no se tocan.
- Se mantiene la regla de v4.67: si al quitar el verbo queda un trozo literal
  del titular («Inició en la radio a los 20» → «Radio a los 20»), sigue
  siendo copia y lo redacta el modelo.
- Banco de pruebas, 10 semillas: filas con subtema correcto 97,7 % → 97,9 %
  (normal) y 95,4 % → 95,6 % (estricta); con 30 % de rótulos malos del
  modelo, 96,4 % → 97,1 % y 93,4 % → 94,1 %. Fusiones y noticias partidas
  sin cambio.

### Agrupación: mismo molde en otro lugar ya no se une (v4.87)

- Al portar el motor de Defensoría (v4.74) se perdieron las guardas de
  v4.71–v4.72 y la app volvió a unir noticias distintas del mismo molde:
  «Becas de enfermería en Cartagena» con «… en Medellín», «Sede de urgencias
  en Chía» con «… en Usaquén». Se restauran:
  - en la agrupación inicial: veto por nombre propio (lugar o persona que la
    otra nota no nombra), veto por cuerpo de las uniones débiles (solo por
    titular, coseno TF-IDF < 0,20) y guarda entre bloques (una nota puente
    sin lugar en el titular ya no encadena dos ciudades);
  - en el grafo de evidencia de la agrupación estricta (la de producción) y
    entre sus componentes;
  - en los pases de títulos similares, subtema por título y asunto repetido
    en titulares.
- La misma noticia reescrita por otro medio se sigue uniendo (nombra los
  mismos lugares y personas).
- Banco de pruebas, 10 semillas (`tools/banco_agrupacion.py`, ahora con
  `--estricta`):

| | v4.86 | v4.87 |
|---|---|---|
| Fusiones de noticias distintas (normal / estricta) | 14 / 14 | 1 / 1 |
| Noticias con subtema partido (normal / estricta) | 0 / 0 | 0 / 1 |
| Filas con un subtema correcto (normal / estricta) | 93,7 % / 93,7 % | 97,7 % / 95,4 % |

### OpenAI Luna con auditor de tono y evaluador de agrupación (v4.86)

- **Auditor de tono:** una segunda lectura con Luna, en lotes de 20 en paralelo
  (hasta 160 grupos por corrida), de los grupos con tono de riesgo: Positivo o
  Negativo sin mención literal del cliente, subtemas con tonos distintos, todo
  Negativo, Positivo sin el cliente en el título y los que no cuadraron rol y
  tono. Usa el prompt del auditor de Haiku y solo aplica un veredicto con tono
  válido y rol coherente. No corre con Jev, PKL de tono ni «Solo Subtema»; se
  apaga con `auditor_tono: false`.
- **Evaluador de agrupación:** el mismo de Haiku (mismo prompt, mismos lotes y
  misma validación) decide con Luna si las noticias parecidas son la misma o se
  separan, antes de las unificaciones automáticas. Se apaga con
  `evaluador_agrupacion: false`.
- Los dos corren a la vez; los cambios del auditor se aplican después. Un lote
  que falla no tumba la corrida. El costo va en el uso de tokens de OpenAI.

### OpenAI Luna con las guardas de Claude Haiku (v4.85)

- **Tono por rol:** Luna recibe la misma rúbrica de Haiku y declara el *rol*
  del cliente en la nota (gestion, logro, critica, afectacion, equilibrada,
  referencial). El tono debe corresponder a ese rol (gestion/logro = Positivo;
  critica/afectacion = Negativo; equilibrada/referencial = Neutro). Si no
  cuadra, o un Positivo/Negativo viene sin rol, la nota vuelve a Luna con el
  motivo y lo que la nota dice del cliente. Si tras dos vueltas sigue sin
  cuadrar: ante la duda, Neutro. La regla de tono del cliente manda en los
  casos que nombre.
- **Validador de subtema de Haiku:** en la vuelta de reparación de Luna se
  suman los controles de Haiku (3 a 7 palabras de contenido, sin verbo
  conjugado, sin copiar titular ni contexto, nunca la entidad o el vocero como
  tema), con el motivo explicado al modelo. Los rótulos fijos del perfil no se
  validan.
- No aplica el control de rol con PKL de tono ni con «Solo Subtema»; con Jev
  activo, Jev sigue poniendo el tono. Se apaga con `luna_guardas_haiku: false`.

### Resumen y texto intercambian lugar (v4.84)

- En el xlsx, **Resumen - Aclaracion** va ahora justo después de «Link Nota»
  (donde iba «texto») y **texto** justo después de «Contexto analizado» (donde
  iba el resumen). El contenido de cada columna no cambia.

### Caracteres del resumen en radio y TV (v4.83)

- En Radio y Televisión, **Duración - Nro. Caracteres** es la cantidad de
  caracteres (espacios incluidos) del «Resumen - Aclaracion» tal como sale en el
  xlsx; vacío o «-» = 0. La duración original de esas notas queda en
  **Tamaño**. Internet, Prensa y Revistas conservan el valor del origen.

### Una fila por marca, con cualquier encabezado (v4.82)

- Si «Menciones - Empresa» (radio y TV) o «Empresa rel.» (internet, prensa y
  revistas) trae varias marcas separadas por «;», la fila completa se duplica
  una vez por marca y cada copia queda con una sola marca. Ya existía, pero
  solo funcionaba si el encabezado se llamaba exactamente así: con «Empresa
  Rel.», «Empresa rel», «MENCIONES - EMPRESA» o un espacio al final, la columna
  se ignoraba y no se duplicaba nada.
- Ahora las columnas conocidas del dossier (Hora, Nro. Pagina, Dimensioncm2,
  Menciones - Empresa, Empresa rel., etc.) se reconocen sin importar
  mayúsculas, tildes, espacios ni signos.
- Si la columna que corresponde al tipo de medio viene vacía, se usa la otra.
  La misma marca repetida en la celda no duplica la fila.
- En «Columnas personalizadas», la columna original de marca también queda con
  la marca de cada fila.

### Columnas Nro. Pagina y Menciones - Empresa (v4.81)

- **Nro. Pagina** del origen va justo antes de «Duración - Nro. Caracteres».
- **Menciones - Empresa** va justo después de «Link (Streaming - Imagen)»:
  en Radio y Televisión lleva la columna «Menciones - Empresa» del origen; en
  Internet, Prensa y Revistas, la columna «Empresa rel.».

### Columna Tamaño (v4.79–v4.80)

- **Tamaño** va justo antes de Audiencia:
  - Internet, Prensa y Revistas: la **Dimensioncm2** del origen.
  - Radio y Televisión: el valor de **Duración - Nro. Caracteres** (que también
    se queda en su columna).
- Las duraciones «hh:mm:ss» (texto u hora de Excel) salen tal cual en Tamaño y
  en Duración - Nro. Caracteres; antes «00:02:30» se volvía el número 230.

### Columna Hora y fechas (v4.78)

- El xlsx de resultado lleva la columna **Hora** del dossier de origen, justo
  después de Fecha (el orden del boletín de Defensoría no la traía).
- Fechas en texto «aaaa-mm-dd» se leen bien: antes, si toda la columna venía
  así, se volteaban día y mes («2026-09-01» salía como 9 de enero). Las demás
  (dd/mm/aaaa y fechas de Excel) no cambian.

### Modelos PKL del cliente con Claude Haiku (v4.77)

- En las dos pestañas se pueden subir el **PKL de tono**, el **de tema**, ambos o
  ninguno (scikit-learn guardado con joblib, p. ej. pipeline tfidf + clf). Si un
  eje no tiene PKL, se mantiene el análisis con IA.
- Funcionan con los dos motores. Con Claude Haiku: el PKL de tono pone el
  Tono_IA (Haiku no analiza el tono ni corre el auditor de tono), el PKL de tema
  pone el Tema_IA con sus clases tal cual y Haiku hace el Subtema_IA, que nunca
  lo pone un PKL.
- **Tema_IA en el xlsx:** el orden del boletín no traía Tema_IA; ahora va entre
  Tono_IA y Subtema_IA cuando se pide el tema o se sube un PKL de tema. Sin IA
  (solo PKL), el xlsx no lleva Subtema_IA.

### Agilidad, avance explicado, columnas y varias marcas (v4.75)

- **Más rápido sin perder precisión:** la normalización de texto que el motor
  repetía millones de veces ahora se guarda en memoria. Dossier de prueba de
  200 notas: 78 s → 4 s fuera de las llamadas a la API, con tono y subtema
  idénticos fila por fila.
- **Avance explicado:** el panel muestra los 5 pasos del análisis IA (contexto
  de la marca, agrupación, Haiku, revisión, repaso final) y cada mensaje dice
  qué hace y cuántas notas lleva; la agrupación informa cuántas notas quedaron
  en cuántas noticias distintas.
- **Qué entregar:** «Tono y Subtema» (por defecto), «Solo Tono» (el xlsx no
  lleva Subtema_IA; el subtema se usa por dentro para que la misma noticia
  tenga el mismo tono) o «Solo Subtema» (Haiku no analiza el tono: más rápido y
  más barato; el xlsx no lleva Tono_IA).
- **Una o varias marcas:** en «Marca» se puede escribir una marca o varias
  separadas por punto y coma o coma («GSK; Sanofi»). Cada una recibe su propio
  tono, con sus propios alias y voceros. Para decir de qué marca es cada alias
  o vocero: «GSK: GlaxoSmithKline, Glaxo; Sanofi: Sanofi Pasteur» (los que
  siguen a «Marca:» son de esa marca); sin indicarlo, se asignan según con qué
  marca aparecen en el dossier y, si no hay evidencia, por la palabra que
  comparten con el nombre de la marca.
- **Tono por la marca de cada fila:** el dossier ya trae una fila por marca
  mencionada, en «Menciones - Empresa» (radio, TV y web) o «Empresa rel.»
  (prensa). Cada fila se mide hacia la marca escrita que coincide con esa
  columna (por nombre o alias); sin esa columna, hacia la marca escrita que
  nombra la nota (primero el titular) o, si no aparece ninguna, hacia la
  primera. Si la columna trae una marca que no se escribió (p. ej. un
  competidor), el tono de esa fila se mide hacia esa marca. Cada marca corre en
  una pasada aparte del motor; con una sola marca y sin filas de otras, es la
  corrida de siempre. El xlsx agrega «Marca analizada» antes de «FECHA INFORME» cuando hay
  más de una marca. Si en todo el dossier hay una sola marca escrita distinto
  («UNAL» / «Universidad Nacional de Colombia»), se toma como el cliente. Una
  marca que falla no tumba las demás: sus filas salen en «Para revisar».

### Motor de Defensoría, versión general (v4.74)

Grill corre el mismo motor que la app de Defensoría del Pueblo (v1.33): la misma
precisión de tono y subtema, la misma agrupación (solo se agrupan notas iguales o
muy parecidas) y el mismo orden de columnas del xlsx de resultado. La diferencia
es que no hay cliente fijo: todo depende de la marca, los alias y los voceros
que se escriban (o del perfil que se elija).

- **Sin perfil** rigen los ajustes de Defensoría sin lo propio de ese cliente:
  agrupación estricta, criterio aspectual estricto y una guía de subtema general
  (el asunto concreto de la nota, nunca la entidad ni el vocero como tema).
- **Orden de columnas** del boletín de Defensoría, sin «HORA B»: ID Noticia,
  Fecha, Medio, Región, Tipo de Medio, Sección - Programa, Título, Duración,
  CPE, Audiencia, Tier, Tono_IA, Subtema_IA, Link Nota, texto, Link (Streaming -
  Imagen), Link Ext, FECHA INFORME, ID duplicada, Contexto analizado, Resumen -
  Aclaracion, Audio, Web Ext. Con un perfil que clasifica TIPO y GÉNERO, van
  después de Subtema_IA.
- **No se usa** lo propio de Defensoría: alertas tempranas, hoja de notas ya
  analizadas y hora del boletín.
- **Al actualizar** en Streamlit Cloud, la app vuelve a cargar todos sus
  módulos juntos (antes podían quedar mezclados la versión nueva y la vieja).
- Desde v4.77 se pueden subir PKL de tono y de tema (ver abajo).

### Misma noticia = un subtema (v4.73, de Defensoría v1.32–v1.33)

Versión general: funciona con la marca, alias y voceros que se escriban en la
app; ninguna regla depende de un cliente.

- **La misma nota en impreso y web** («Vanguardia» / «Vanguardia.com») o
  reproducida por otro medio lleva el mismo subtema: ≈17 palabras seguidas en
  común del Contexto analizado si es el mismo medio, ≈35 si son medios
  distintos. Una frase corta compartida (una cifra) no basta y los fragmentos de
  plantilla no cuentan. (Defensoría v1.33 / Secretaría v1.46)
- **Variantes del mismo hecho** («Evacuación de civiles en Catatumbo» /
  «Evacuación de civiles y menores en Catatumbo») se unen al final, solo si el
  rótulo elegido es fiel al titular y al contexto de cada nota. Hechos distintos
  no se tocan. (Defensoría v1.32, con agrupación estricta)
- **Nunca la entidad como subtema:** «Datos Defensoría del Pueblo», «Gestión de
  la entidad», «Declaraciones de <vocero>» se rechazan y se reescriben con el
  asunto concreto (se calcula con la marca, alias y voceros digitados).
- Garantía final de los **subtemas fijos** del perfil (frase seguida en el
  titular, resumen, cuerpo o contexto).
- El subtema nunca sale con el nombre del medio pegado («… - CAMBIO COLOMBIA») y
  los ID numéricos salen sin «.0» en el Excel.

### Nunca agrupar porque sí (caso «Jardín Olarte», 2026-11-09)

Dossier real de la Secretaría General revisado a mano (51 filas). Con las
etiquetas revisadas como respuesta del modelo, el código las dañaba en 7
subtemas; ahora coinciden salvo una unificación legítima.

- **El pie del medio no es evidencia.** El pase «una noticia = un subtema»
  unía dos notas de Pulzo porque compartían «Pulzo.com se escribe con Z», y
  dos de Bogotá.gov por su pie fijo. Los pasajes entre notas del mismo medio
  ya no cuentan, y un pasaje compartido solo une si además los textos se
  parecen (coseno >= 0,20).
- **El nombre propio de un programa es un subtema válido** («Plan Motos y
  Vehículos en Engativá», «Jóvenes a la E», «Operación Kratos»): no se
  rechaza por corto ni por estar en el titular, y ninguna reparación lo
  reemplaza por un recorte del texto.
- **Una reparación nunca deja un rótulo peor**: si el respaldo recortado
  empieza con verbo o es otro extracto, se conserva el del modelo.

### Agilidad, medición por etapa y pantalla de resultados

**Agilidad (modo Claude Haiku)**

- **Clasificación en paralelo.** Con 4 o más páginas de noticias (100+),
  hasta 4 agentes clasifican tramos a la vez (`motor_haiku.planear_tramos`);
  cada uno solo lee y guarda su tramo. Un agente de cierre clasifica lo que
  haya quedado pendiente y hace la revisión de consistencia entre tramos.
  `paralelo: 1` en `ai_config` vuelve a un solo agente.
- **Auditor de tono y evaluador de agrupación a la vez**, en lugar de uno
  después del otro.
- **Memoria del cliente** (`memoria_cliente.py`). Una noticia ya clasificada
  para el mismo cliente con la misma configuración hereda su tono, subtema y
  tema sin volver al modelo. Vive junto al historial
  (`memoria_<cliente>.json`), caduca a los 45 días y se descarta sola si
  cambia la marca, los alias, voceros, criterio, guía, temas, PKL o las
  instrucciones del motor. Se apaga con la casilla «Reutilizar
  clasificaciones previas» o `memoria: false`.
- **Candidatos por matriz.** El revisor y el evaluador buscan notas parecidas
  con `rapidfuzz.process.cdist` en lugar de comparar par por par en Python
  (mismo resultado, verificado contra el código anterior).

**Medición por etapa.** `process_dossier` devuelve `tiempos`: lectura y
limpieza, análisis (con sus sub-etapas: contexto, agrupación, clasificación,
evaluador y auditor, unificación, reglas, pase final) y generación del Excel.

**Pantalla de resultados.** Distribución de tono, tabla de subtemas con su
reparto por tono, noticias clasificadas con filtro y búsqueda, pestaña «Para
revisar» (tonos que corrigió el auditor con su razón, clasificaciones
aceptadas con observaciones, notas sin mención literal de la marca) y tiempo
por etapa. El historial del cliente se muestra como tabla.

### Tono del cliente por rol y agentes con tareas precisas (modo Claude Haiku)

El tono mide cómo la noticia evalúa al cliente (marca, alias o voceros), no
el ánimo general de la nota. El agente decide primero el **rol** del cliente
y de ahí sale el tono; `guardar_clasificacion` rechaza la fila si no
coinciden.

| Rol | Qué dice la nota del cliente | Tono |
|---|---|---|
| `gestion` | Hace algo a su favor: gestión, obra, programa, pronunciamiento | Positivo |
| `logro` | Le atribuyen un resultado o impacto favorable, un reconocimiento | Positivo |
| `critica` | Crítica, denuncia, sanción o cuestionamiento dirigido a él | Negativo |
| `afectacion` | Le atribuyen una falla, crisis o impacto adverso | Negativo |
| `equilibrada` | Señalamiento con su respuesta o descargo | Neutro |
| `referencial` | Mención de paso: dato, fuente, antecedente, contexto | Neutro |

El criterio de tono del perfil sigue mandando en los casos que nombre.

Agentes del modo Haiku y su tarea:

- **Clasificador** (agente principal): rol, tono y subtema por noticia.
  `leer_noticias` marca `sin_mencion_literal` cuando el texto no nombra al
  cliente, sus alias ni sus voceros. El subtema se redacta como hecho +
  objeto + dato distintivo y pasa una prueba de precisión (no le sirve a
  otra noticia del lote ni solo a un medio).
- **revisor-subtemas** (subagente): mismo hecho solo si coinciden evento,
  actores, lugar y momento; un subtema preciso por hecho. Recibe el cliente,
  alias, voceros y criterio en su propio prompt (antes dependía de que el
  agente principal se los copiara).
- **auditor-tono** (`motor_haiku.auditar_tono`, lanzado por código al
  terminar el agente): verifica solo el tono de las filas de riesgo:
  Negativos, tonos sin mención literal del cliente, Positivos sin el cliente
  en el título y subtemas con tonos distintos. Solo aplica veredictos con
  rol y tono coherentes. No corre con PKL de tono. Se apaga con
  `auditor_tono: false` en `ai_config`.
- **evaluador-agrupacion**: ahora recibe el cliente, alias, voceros y
  criterio (antes fijaba el tono común del grupo sin saber de quién se mide).

El resumen (`analisis['haiku']`) trae `roles` (conteo por rol) y
`auditor_tono` (filas revisadas, cambios con su razón y costo).

### Agrupación consistente (actualizada)

El pipeline crea un identificador `Grupo noticia` para republicaciones y noticias equivalentes. La pertenencia se valida con título normalizado, palabras distintivas y similitud semántica; no se fusionan hechos con acciones contradictorias (por ejemplo, aprobación frente a rechazo). Una vez clasificado el grupo, se propagan sus valores canónicos de `Tono IA`, `Tema` y `Subtema` a todas sus filas, evitando que una misma noticia cambie de tono o tema entre medios.

Los subtemas se limpian y limitan a un máximo de seis palabras, como frases nominales completas, sin collages de keywords, verbos conjugados ni etiquetas genéricas. Las filas marcadas como duplicadas conservan su relación mediante `ID duplicada`; las filas equivalentes no eliminadas conservan toda su clasificación y el nuevo `Grupo noticia`.

`Marca principal` es el eje obligatorio del análisis. El motor busca el nombre completo, sus alias y coincidencias distintivas relacionadas en `Título` y `Resumen - Aclaración`. El tono mide exclusivamente el impacto reputacional sobre esa marca; el tema y el subtema describen el hecho relacionado con ella. Una etiqueta que sea solamente el nombre de la marca, una versión incompleta del nombre o una frase genérica se rechaza y se regenera.

Las validaciones no contienen nombres ni reglas especiales para clientes concretos. El mecanismo es reutilizable: separa los tokens de cualquier `Marca principal`, identifica el tipo de acontecimiento y conserva las palabras que describen su objeto. Por ejemplo, puede formar etiquetas como `Lanzamiento de carrera deportiva`, `Convenio de formación profesional` o `Investigación por fallas operativas`, según el contenido de cada noticia.

### Una noticia = un subtema, un tono y un tema (v4.72)

Pedido: noticias iguales o realmente similares (mismo título, mismo
`CuerpoEs`, textos similares en esas columnas o en `Contexto analizado`)
deben llevar el mismo subtema, y el subtema debe ser el correcto. Se
conservan el modelo de API y el orden de columnas del xlsx final.

**Qué fallaba (medido con un banco de pruebas nuevo).** Después del modelo,
unos trece pases tocaban el subtema por grupo y luego por FILA (fidelidad
por fila, anti-copia, título final, forma final). Cada uno podía reemplazar
el rótulo de una fila por un recorte de su propio titular, así que la misma
noticia terminaba con varios subtemas («Disminución de donantes de órganos»
en unas filas, «Lista de espera» y «Preocupación en hospitales» en otras),
o con un rótulo peor que el del modelo («Requisitos» en lugar de
«Prevención del cáncer de mama»). Además, una nota puente cuyo titular no
nombra el lugar («…sede de urgencias en el norte de Bogotá») encadenaba
«…en Chía» con «…en Usaquén».

- **Pase final por noticia** (`unificar_por_noticia`), después de volcar el
  análisis en las filas, así que nada posterior lo deshace:
  - *Noticias*: filas del mismo grupo, del mismo hecho consolidado, con el
    mismo titular comparable (sin «VIDEO |», sin « - Medio», sin cola de
    llamado, sin comillas ni mayúsculas), el mismo `CuerpoEs`, un pasaje
    literal compartido (8 palabras seguidas con cifra, o dos pasajes) o
    coseno TF-IDF ≥ 0.50 con enlace promedio ≥ 0.35 entre bloques (sin
    encadenar). Nunca une dos notas del mismo molde que nombran, cada una,
    un lugar o una persona ausente en la otra.
  - *Subtema*: uno por noticia, elegido entre los de sus filas y los que el
    modelo escribió para sus grupos, cotejado contra la noticia COMPLETA
    (todos sus titulares y textos). Orden: subtema fijo del perfil > bien
    formado y con asunto (solo la marca no vale) > fiel > sin copia de
    ningún titular > escrito por el modelo para esa noticia > más filas.
    La paráfrasis del modelo se acepta aunque un medio use otras palabras;
    un rótulo que describe mejor a OTRA noticia del dossier se rechaza.
  - *Molde en otra ciudad*: si dos noticias distintas comparten rótulo y
    chocan por lugar/persona, cada una recupera su rótulo propio o se
    especifica con su lugar («Apertura de sede de urgencias en Chía»).
  - *Tono*: uno por noticia y por subtema compartido (mayoría; empate por la
    evidencia del texto). *Tema*: uno por subtema (con PKL de tema, la
    clase del PKL más frecuente de la noticia).
- **Agrupación** (`construir_grupos`, consolidación por evidencia): las
  uniones se aplican de la más fuerte a la más débil y la guarda de lugar
  o persona se revisa entre BLOQUES y titulares del mismo molde; si un
  titular no nombra lugar, se usa el de la primera oración del cuerpo
  (sin la entradilla «BOGOTÁ (Colprensa).»).
- **Rótulos de emergencia** más fieles: sin colas de servicio
  («: requisitos», «: así funciona…»), sin atribución («…, advierte la
  Fundación»), sin la segunda oración coordinada («…y crece la lista de
  espera») ni entradillas de agencia. Si la reformulación anti-copia falla,
  se conserva el rótulo del modelo cuando el respaldo derivado del titular
  es otra copia.
- **Modo solo PKL**: el tono y el tema se unifican con el mismo
  agrupamiento por evidencia (el agrupador anterior partía o mezclaba
  noticias).
- **Agilidad**: `ctrl()` (la función más llamada) usa una expresión regular
  y `sq()` se memoriza; el pase nuevo cuesta ~1-2 s de CPU en 700 filas.

**Banco de pruebas** (`tools/banco_agrupacion.py`, sin API): dossier
sintético con verdad de base (20 noticias, 70-120 notas por semilla, con
titulares parafraseados, prefijos/sufijos del medio, mayúsculas, resúmenes
de radio, mismo cuerpo con otro titular y trampas «mismo molde en otra
ciudad» / «mismo asunto, otro hecho») y un modelo simulado que redacta el
subtema de forma distinta por grupo.

| 10 semillas (172 noticias con varias notas) | v4.71 | v4.72 |
|---|---|---|
| Noticias con subtema partido | 12 | 0 |
| Fusiones de noticias distintas | 4 | 0 |
| Noticias con tono / tema partido | 1 / 1 | 0 / 0 |
| Filas con un subtema correcto de su noticia | 91.4 % | 95.4 % |
| Con 30 % de rótulos malos del modelo: partidas / fusiones / correctas | 12 / 5 / 88.8 % | 0 / 0 / 93.6 % |
| Modo solo PKL (agrupamiento): noticias partidas / grupos mezclados | 68 / 32 | 0 / 0 |

```bash
python3 tools/banco_agrupacion.py --semillas 10            # resumen
python3 tools/banco_agrupacion.py --semillas 10 --ruido 0.3 --detalle
```

### Agrupación estricta y rendimiento (v4.71)

Pedido: un dossier de 250 notas tardaba 857 s; y noticias iguales o muy
similares deben quedar con el mismo tono y subtema (con PKL), o con el mismo
tono, tema y subtema (sin PKL), como en API_Secretaria_General_Bogota.

**Por qué tardaba.** No era la API: era CPU del código determinista. Los
pases por pares (fila×fila, grupo×grupo, rótulo×fila) volvían a normalizar y
tokenizar el `CuerpoEs` completo en cada par. El peor caso era
`unificar_etiquetas_titulos_similares`, que recalculaba la «huella de
historia de riesgo» de las dos filas en cada uno de los ~31.000 pares de un
dossier de 250 notas; `_es_geografia` además reconstruía y normalizaba toda
la lista de geografía en cada llamada.

- `nz()`, `words()`, `raiz()`, `_contenido_discriminante`, 5-gramas de
  contexto, fechas/bigramas de evento y raíces del texto se memorizan por
  texto (caché acotada, se limpia al inicio de cada corrida). Mismo
  resultado; cada texto se procesa una vez.
- La huella de riesgo se calcula una vez por fila y solo se comparan las
  filas que la tienen.
- La reformulación anti-copia final (`reparar_copias_finales`) llama al
  modelo en paralelo (antes, en serie).
- Medición con un dossier sintético de 250 notas (cuerpos de ~4.000
  caracteres, modelo simulado sin latencia): v4.70 tardaba 359 s de CPU;
  v4.71 tarda ~7 s (500 notas: ~18 s). El resto del tiempo real es la
  espera de la API.

**Reglas de agrupación de Secretaría (v1.29-v1.35), ahora en Grill.** El
analizador es el mismo de Secretaría; lo específico de Bogotá (TIPO/GÉNERO,
tono del distrito, tono solo por gestión, menciones ajenas) queda detrás de
flags del perfil que los clientes de Grill no activan.

- **Agrupación estricta por defecto** (`agrupacion_estricta`, un perfil
  puede poner `false`): dos notas comparten subtema solo con evidencia
  (título igual o muy parecido, Contexto analizado o CuerpoEs con pasajes
  compartidos). Sin uniones por parecido del rótulo ni por «ancla» temática.
- Consolidación por evidencia (`consolidar_por_evidencia`), variantes del
  mismo rótulo, un subtema por asunto repetido en titulares, garantía
  final `garantizar_coherencia_hecho` (misma noticia ⇒ mismo subtema; mismo
  subtema ⇒ mismo tono, también cuando el tono viene del PKL) y revisión
  final de forma del subtema (sin comas, puntos, pronombre inicial ni
  «sujeto + verbo»).
- Tono: `CRITICA_PAT` con inicio de palabra («atac» ya no coincide dentro
  de «contratación»), críticas al vocero cuentan como críticas a la marca,
  empates resueltos con la evidencia del texto, homónimo de otro país =
  Neutro.

**Nuevas guardas v4.71 (aplican con o sin PKL).**

- *Mismo molde, otro lugar o persona*: «…becas en Cartagena» y «…becas en
  Medellín» no son la misma noticia. Si cada titular nombra un lugar o una
  persona que no aparece en ninguna parte de la otra nota, no se unen
  (agrupación, grafo de evidencia, coherencia por texto, título final,
  asunto del titular).
- La cola de llamado del titular («…: lo que dijo X», «…: esto se sabe»,
  «…: detalles») no cuenta para comparar titulares ni se usa como subtema.
- Un subtema nunca empieza con un pretérito con tilde («Informó este
  miércoles», «Conoció el pasado jueves»: `RE_VERBO` comparaba terminaciones
  con tilde sobre texto ya sin tildes), ni es solo una persona («Ricardo
  Salazar») o solo una expresión de tiempo («Fin de semana»).
- La revisión final de forma solo cambia un subtema por otro que
  corresponda a esa fila.

Resultado en el dossier sintético (50 noticias, 250 notas): historias con
subtema partido 35 → 0-1 (subtemas distintos 81 → ~48 para 50 noticias); historias con tono o tema distinto entre sus notas:
0, con y sin PKL.

### Coherencia de tema y subtema con el texto (v4.70)

Regla: noticias iguales o realmente similares (columnas `Título` y sobre todo
`CuerpoEs`) llevan el mismo subtema; un subtema nunca se pone a una noticia
que no tiene que ver con él, y los subtemas solo se agrupan en un tema si
guardan relación con el texto de `Contexto analizado`. Aplica con o sin PKL.

- **Similitud por texto** (`coherencia_texto.py`): TF-IDF sin tildes, sin
  palabras vacías y sin los tokens de marca/alias/voceros (están en todas
  las notas y no distinguen hechos). Calibración: la misma noticia reescrita
  por otro medio ≈ 0.55-0.70; hechos distintos del mismo asunto ≈ 0.15-0.20;
  notas ajenas ≈ 0.00-0.05.
- **Agrupación de notas**: las uniones solo por parecido del titular son
  débiles y se vetan si los dos `CuerpoEs` (250+ caracteres) no se parecen
  (coseno < 0.20). Las uniones fuertes (cuerpo idéntico o contenido,
  pasajes compartidos, titular casi copia) se conservan.
- **Coherencia de subtemas** (`coherencia_subtemas_por_texto`), después de
  todas las unificaciones por rótulo y antes del voto de tono y del tema:
  - *Separar*: dentro de un subtema, las notas sin relación textual con el
    grupo principal lo pierden, salvo que el rótulo completo esté en su
    titular/entrada/Contexto y el etiquetador se lo haya dado. Recuperan su
    subtema propio (si es fiel a su noticia) o reciben uno nuevo.
  - *Unir*: notas con similitud ≥ 0.45 (la misma noticia) y subtemas
    distintos adoptan el rótulo de la mayoría si es fiel a todas.
  - La reparación anti-copia final ya no puede devolver un subtema que este
    pase rechazó.
- **Tema** (`refinar_familias_por_contexto`): una familia de subtemas se
  separa si sus `Contexto analizado` no tienen relación (coseno < 0.08), y
  dos subtemas con `Contexto analizado` muy parecido (≥ 0.30) van al mismo
  tema aunque sus rótulos no compartan palabras.
- **Contexto analizado**: se extrae del `CuerpoEs` cuando trae la marca, un
  alias o un vocero (antes: el texto más largo disponible). Los voceros
  también se buscan por nombre + primer apellido («Miguel Silva» para
  «Miguel Silva Moyano»; «Juan Pérez» para «Juan Carlos Pérez»).
- **Columna `texto`**: Contexto analizado sin el Título aunque el título
  difiera en forma (comillas, espacios, entidades HTML); no corta dentro de
  una palabra.
- **Columna `Link Ext`**: solo el texto de la URL, sin hipervínculo, sin
  azul ni subrayado.
- **Rótulo de emergencia**: el verbo del titular se nominaliza
  («Secretaría General lanza ventanilla…» → «Lanzamiento de ventanilla…»).

### 👥 Perfiles de cliente (multicliente)

El tono, los alias, los voceros y la lista de Temas se adaptan por cliente sin tocar código:

- **Selector "Perfil de cliente"** en la interfaz: carga marca, alias, voceros, criterio de tono y lista de Temas guardados. Los campos se pueden editar antes de procesar.
- **Guardar perfil**: en *Ajustes finos* puedes guardar la configuración actual como un JSON en `clientes/` para reutilizarla en próximas corridas.
- **Criterio de tono personalizado**: cada perfil puede traer su propia regla de tono en texto libre (`criterio_custom`), que reemplaza a las del catálogo para ese cliente.
- **Historial por cliente**: cada corrida queda registrada y se muestra en "Historial del cliente".

- **Ingesta Multi-fuente:** Captura y normalización de artículos desde RSS, sitios web y conectores de API.
- **Análisis de Sentimientos:** Clasificación automatizada de titulares y contenido en espectros positivo, neutro y negativo.
- **Extracción de Entidades y Palabras Clave:** Detección de organizaciones, personajes públicos y términos recurrentes.
- **Visualización Dinámica:** Cuadros de mando interactivos con filtros temporales, categoría y medio.
- **Estructuración de Datos:** Exportación y procesamiento estructurado listo para integración con otros sistemas.

---

## 🏗️ Arquitectura del Sistema

```text
+-----------------------------------------------------------------------+
|                         FUENTES DE NOTICIAS                           |
|            [ RSS Feeds ]     [ Web Portals ]     [ APIs ]             |
+-----------------------------------------------------------------------+
                                   |
                                   v
+-----------------------------------------------------------------------+
|                              GRILL-API                                |
|  +-------------------+  +--------------------+  +-------------------+ |
|  | Extractor / Ingesta|  | Modulo de Auth     |  | Pipeline NLP /    | |
|  | (Data Collector)  |  | (Secrets & Session)|  | Sentiment Engine  | |
|  +-------------------+  +--------------------+  +-------------------+ |
+-----------------------------------------------------------------------+
                                   |
                                   v
+-----------------------------------------------------------------------+
|                          INTERFAZ STREAMLIT                           |
|        [ Dashboard Web ]  <--->  https://grill-api.streamlit.app/     |
+-----------------------------------------------------------------------+
```

---

## 🛠️ Stack Tecnológico

- **Core Engine:** Python 3.10+
- **Frontend / Dashboard:** Streamlit
- **Procesamiento de Datos:** Pandas, NumPy
- **NLP & Analítica:** NLTK, TextBlob, SpaCy *(según módulo)*
- **Visualización:** Plotly, Altair
- **Infraestructura:** Streamlit Cloud Container Runtime

---

## ⚙️ Instalación y Ejecución Local

### Prerrequisitos

- Python 3.10 o superior
- `pip` y `virtualenv`

### 1. Clonar el repositorio

```bash
git clone https://github.com/johnathanacortesd/Grill-API.git
cd Grill-API
```

### 2. Configurar el entorno virtual

```bash
# Crear entorno virtual
python -m venv venv

# Activar en Linux/macOS
source venv/bin/activate

# Activar en Windows
# venv\Scripts\activate

# Instalar dependencias
pip install -r requirements.txt
```

### 3. Configuración de Secretos

Cree la carpeta `.streamlit` y el archivo `secrets.toml` dentro de la raíz del proyecto para definir la contraseña de acceso local:

```bash
mkdir -p .streamlit
cat <<EOF > .streamlit/secrets.toml
password = "tu_contrasena_local"
EOF
```

### 4. Ejecutar la aplicación

```bash
streamlit run app.py
```

La aplicación estará disponible en `http://localhost:8501`.

### 5. Alternativa Colab (si Streamlit Cloud no carga o falla al subir el xlsx)

`Grill_API_Colab.py` ejecuta **la misma app** (`app.py`) dentro de Google Colab: clona el repo, instala `requirements.txt` y lanza `streamlit run app.py`. Mismas pestañas, funciones, modelos y precisión que la app publicada; no es una reimplementación.

1. Claves `APP_PASSWORD`, `OPENAI_API_KEY`, `TYPESAFE_API_KEY` (Jev, necesaria para el mismo tono que producción), `REGIONES_CSV_URL`, `INTERNET_CSV_URL`: en Colab *Secrets* (icono de llave, *Acceso del cuaderno* activado).
2. Pegar `Grill_API_Colab.py` completo en una celda (se muestra como formulario; *Editar → Mostrar/ocultar código* para ocultarlo) y ejecutarla. Las instalaciones son silenciosas.
3. Pulsar **Abrir la app ↗** en el panel que aparece (enlace público de Cloudflare, `trycloudflare.com`). Si el túnel se cae, se reabre solo y el panel muestra el enlace nuevo.

**Deje el cuaderno abierto mientras usa la app.** La app corre dentro de la celda: si cierra la pestaña, detiene la celda o Colab desconecta la sesión (≈90 min sin actividad, máximo ≈12 h en la versión gratuita), la app se apaga.

Con `GUARDAR_EN_DRIVE = True` los perfiles de cliente y el historial se guardan en Google Drive.

---

## ☁️ Despliegue en Producción

Para desplegar esta aplicación en **Streamlit Community Cloud**:

1. Vincule el repositorio `johnathanacortesd/Grill-API`.
2. Configure el archivo de inicio como `app.py`.
3. En la sección **Advanced Settings -> Secrets**, agregue la variable de entorno correspondiente a la contraseña:

```toml
password = "tu_contrasena_de_produccion"
```

---

## 📄 Licencia

Este proyecto está distribuido bajo la licencia **MIT**. Para más detalles, consulte el archivo [LICENSE](LICENSE).

---

**Mantenedor:** [Johnathan A. Cortés D.](https://github.com/johnathanacortesd)
```
