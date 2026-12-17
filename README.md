# FAB Cádiz scraper

El proyecto sigue los calendarios de ADESA en CENTRAL y permite guardar la
temporada provincial de Cádiz en un archivo SQLite con los partidos de todos
los clubes.

## Resultados de todos los clubes de Cádiz

### Cobertura automática mientras la FAB solicita verificación

La lectura automática se concentra en **3. Marcadores pendientes de ADESA**.
Usa una sola ficha pública por turno con candidatos. Si la FAB deniega el
acceso se mantiene la pausa compartida. Los turnos rápidos usan la agenda
del club. Un turno sin partidos elegibles termina sin consultar la ficha.

También se ha observado una verificación HTTP 403 al abrir la primera página
del calendario, antes de cambiar filtros. Para proteger los turnos de ADESA,
**1. Calendario** y **2. Resultados** omiten sus trabajos programados por
defecto. La ejecución manual de 2 sólo cuenta candidatos en SQLite en este
modo. La ejecución manual de 1 respeta la pausa y lee sólo los grupos que
ya aparecen al abrir cada competición configurada.

La cobertura se limita a la ficha de ADESA y sus grupos. Cuando la Federación
permita el calendario, `FAB_CALENDARIO_AUTOMATICO=1` reactiva las dos pasadas
diarias sin formularios. Para el recorrido completo autorizado, la variable
de repositorio `FAB_FORMULARIOS_AUTORIZADOS=1` reactiva ambos trabajos y los
filtros. En todos los casos se respetan las pausas de la FAB.

### Publicación y conservación de actas

El workflow **1. Calendario** reutiliza la edición guardada de la temporada. En modo
`automatico`, una misma lectura genera la captura provincial y permite actualizar
los grupos habituales de CENTRAL cuando Supabase está disponible. Con HTTP 402
continúa en SQLite. El destino explícito `central` mantiene la escritura habitual;
`temporada-provincial-sqlite` usa sólo la edición provincial. La variable de
repositorio `FAB_CALENDARIO_DESTINO` elige el destino de las dos pasadas programadas.

La rama `datos-cadiz` conserva cada temporada en `temporadas/AAAA-AAAA`. Los
encuentros, los resultados y las huellas de verificación se publican juntos.
Una pasada completa puede incorporar partidos. Si algunos grupos quedan pendientes
de revisión, una lectura que haya terminado puede aportar los marcadores de encuentros
ya publicados cuya identidad se haya comprobado.

Si la FAB interrumpe la navegación, el turno sigue marcado como fallido.
Tras guardar la pausa, se pueden publicar las actas de los grupos verificados
antes del rechazo, siempre que se haya restaurado la edición anterior.
Tanto en ese caso como en la lectura limitada, `publicar-verificados` compara
el grupo entero y sólo admite cierres nuevos con identidad y origen oficiales.
Conserva las actas anteriores y permite rectificar la fecha de un partido
que acaba de finalizar si no hay otra jornada que pueda confundirse con él.
En modo limitado se revierte cada grupo incompleto en SQLite antes de procesar
el siguiente. El resumen de Actions identifica la cobertura parcial.

El recuperador de ADESA adelanta los marcadores
aceptados por CLUB. Si la misma ficha de la FAB muestra encuentros terminados
entre otros clubes, comprueba su grupo, jornada, fecha y equipos contra los
partidos pendientes de la edición provincial. Esto aprovecha la consulta ya
realizada. Si la FAB deniega el acceso en ese turno, se descarta ese lote de la
ficha. Las publicaciones comprueban la edición anterior y conservan cualquier
acta que ya tuviera tanteo.

En los encuentros de otros clubes, una discrepancia de fecha o de nombre
requiere el mismo marcador y la misma fila en dos lecturas de la FAB. Se
guarda la ficha validada de la temporada en la caché de Actions. Repetir
la misma ejecución no añade una observación. Si falta la copia anterior,
se admiten sólo coincidencias exactas.

- Sólo se corrige una fecha previa de CENTRAL sin hora, hasta siete días,
  con ambos días ya pasados y sin otro encuentro de esos equipos en el
  grupo para esa fecha o jornada. Se conservan el identificador y la sede.
- Los nombres patrocinados admitidos para Puerto Real se limitan a los
  grupos de 2026/27 enumerados en `scripts/alias_ficha_provincial.py`. Se
  exigen actas anteriores con dos rivales y al menos una en el mismo grupo.
  La fecha debe coincidir y los nombres publicados se conservan.
- Una localía invertida, un cambio simultáneo de fecha y nombre o un
  tanteo previo distinto requieren revisión. Los partidos del club siguen
  exigiendo los recibos de CLUB. El registro `PENDIENTE_FICHA` explica
  cada diferencia del club sin entregar marcadores dudosos.

La web muestra la edición provincial en [Resultados de Cádiz](https://adesa80.com/resultados/cadiz).
La fecha más reciente de partido y la de publicación de la copia se muestran por separado.

Con Python 3.12 y Chromium de Playwright, se puede inicializar la temporada
con una copia pública de CENTRAL y cotejar calendarios HTML oficiales ya guardados.
Pasa las capturas juntas para detectar discrepancias entre ellas. El importador
funciona sin conexión, conserva los identificadores de CENTRAL y escribe en el
informe los archivos rechazados y las actas que requieren revisión.

```sh
python scripts/importar_calendarios_guardados.py --temporada 2026-2027 \
  --semilla ligas.sqlite --base cadiz.sqlite capturas/*.html > informe.json
python scripts/exportar_resultados_temporada.py cadiz.sqlite resultados.csv
```

El CSV ordena los marcadores por fecha de partido, del más reciente al más
antiguo. `origen_marcador` distingue los resultados heredados de CENTRAL de
los leídos en la FAB. Las fechas cubiertas dependen de las capturas disponibles.
Para una pasada desde el índice en el entorno habitual del scraper, el comando
es `python scraper_competicion.py --temporada-sqlite cadiz.sqlite`.

## Categorías y equipos de ADESA 80

En 2026/27 el recorrido con formularios cubre las Copas Andalucía A y B, Primer Año, Liga
Pre-Minibasket y Programa Babybasket. En cada pasada general se recorren las
categorías, fases y grupos publicados por la FAB. Con `discover_club_competitions`
activado también se explora el índice de Cádiz. En las competiciones adicionales
se incorpora el grupo cuando hay un partido del club fechado entre julio y junio
de la temporada configurada. Si falla el índice se siguen las URLs configuradas.

El scraper registra en `club_team_aliases` cada nombre federativo que contiene
la marca completa del club, tanto en casa como fuera. La web puede así consultar
variantes como «ADESA 80 A» y «ADESA 80 B» por su nombre exacto. Una inscripción
con un nombre comercial sin la marca requiere identificarla explícitamente.
Las altas de partidos incluyen el grupo en su clave. Los partidos ya publicados
conservan su identificador y sus enlaces.

## Plan de mejora aplicado

1. Un único detector y política de horarios para CI y el scraper de resultados.
2. Consulta ligera antes de instalar dependencias o abrir Chromium.
3. Seguimiento frecuente cerca del final previsto y progresivamente más espaciado.
4. Estado de reintentos persistente, limpieza de resueltos y errores visibles.
5. Dos scrapeos completos diarios, con horario de Madrid y ajuste automático DST.
6. Evitar selecciones de categorías/fases/grupos que ya están seleccionados.
7. Pruebas de regresión de horarios, persistencia y fallos; CI en cada PR a `main`.

## Horarios y seguimiento

Los horarios de los workflows usan `timezone: Europe/Madrid`:

| Trabajo | Programación |
| --- | --- |
| Calendario provincial habilitado | Cada día a las **12:17** y **23:47** |
| Detector con formularios habilitados | Cada 10 minutos, de **07:07 a 01:57**, todos los días |
| Navegador de resultados | Sólo con formularios habilitados y consultas vencidas |
| Recuperación general de CLUB | Cada día a las **09:37**, **13:37**, **17:37** y **21:37** |
| Ficha de CLUB durante una jornada | Comprobación cada **15 minutos de 08:07 a 01:52**, si hay un partido en su ventana y acceso reciente a la ficha |

La primera consulta espera hasta **hora publicada + `match_duration_hours`**
(actualmente una hora). El comienzo del partido se deduce de su horario publicado.
Los partidos sin fecha confirmada se recogen en las pasadas generales.

Con los formularios habilitados, si CENTRAL responde HTTP 402, el detector rápido restaura la edición SQLite de
la temporada activa y cuenta pendientes de todos los clubes gaditanos. Durante
la pausa compartida se omite el turno. Una vez vencida, el detector espera una
lectura correcta de la ficha de ADESA posterior a la pausa antes de consultar
el calendario. Cada turno revisa como máximo dos grupos. Tienen prioridad los
partidos con horario. Los huecos disponibles permiten revisar citas de ayer sin
hora, entre las 09:00 y las 21:00, con cuatro horas entre consultas.

En el detector rápido, la rama `datos-cadiz` recibe únicamente marcadores nuevos de partidos conocidos,
tras cotejar fecha, jornada, grupo y equipos. Un rechazo de la FAB descarta la
pasada y registra la siguiente pausa. El resumen de Actions indica el origen
consultado, los candidatos y los resultados añadidos.

El detector filtra en CENTRAL la temporada, el club, las fechas recientes y los
horarios con formato de reloj antes de descargar filas. Sólo pide el historial de
reintentos si el partido puede entrar en la ventana de consulta mientras siga
vigente la lectura del detector. `watch_all_clubs` amplía el seguimiento a todos los clubes.
La paginación evita perder partidos cuando la API limita el tamaño de la respuesta.

Tras una lectura correcta sin resultado, CENTRAL espera diez minutos entre los
primeros siete sondeos. Los siguientes intervalos son de 60, 150, 240 y 240 minutos.
El límite son **11 consultas** dentro de las **24 horas** siguientes al final estimado.
Los intervalos se calculan desde la última consulta, sin acumular intentos perdidos.
Una tolerancia configurable de 180 segundos permite aprovechar el siguiente tick
aunque la instalación o el navegador retrasen la consulta; nunca adelanta la primera
consulta y mantiene al menos cinco minutos entre reintentos normales.

Para un inicio a las 18:00, sin retrasos del ejecutor, el primer turno sería a las
19:07 y el séptimo a las 20:07. Los siguientes serían a las 21:07, 23:37,
07:07 y 11:07 del día siguiente. Un marcador publicado en la pasada general
también detiene el seguimiento de ese partido.
GitHub Actions puede retrasar ejecuciones: estos horarios son objetivos de programación,
no una garantía de latencia. [Comportamiento oficial de schedule](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).

Al guardar un resultado se borran sus reintentos. Un fallo de red, navegador, grupo
vacío o escritura en base de datos conserva el presupuesto y aplica una espera.
Agotar el presupuesto deja el partido en `esperando_resultado`; nunca se deduce
`aplazado` por el resultado de otros partidos. Los dos generales diarios siguen
recogiendo resultados tardíos. Cambiar la hora publicada reinicia los reintentos.

### Recuperación de marcadores en CLUB

El workflow `3-marcadores-club.yml` consulta los partidos pendientes de la temporada
en la copia de CLUB. Funciona incluso cuando CENTRAL está restringida y también
recupera marcadores que la FAB publica tarde. Requiere el secreto dedicado
`FAB_MARCADORES_TOKEN` para leer candidatos y entregar marcadores en
`https://adesa80.com/api/jobs/marcadores-fab`. El precheck entrega los candidatos al trabajador en un archivo temporal privado de esa ejecución. Con los formularios habilitados, Playwright puede abrir Chrome si falta un resultado en la ficha.

En cada pasada general el job guarda los horarios conocidos de ayer, hoy y
mañana del calendario de CLUB. Los turnos rápidos usan esa agenda y una
lectura correcta de la ficha en los últimos siete días. Fuera de las ventanas
se omiten las consultas a CLUB y a la FAB. En la ventana de dos a seis horas
después del inicio se confirman los pendientes en CLUB y se lee una sola ficha
para todos. Un horario deja de activar turnos cuando ya no quedan pendientes
con ese inicio. CLUB admite publicar desde las dos horas, o al día siguiente
si falta la hora. Los encuentros antiguos y sin hora siguen en la pasada general.

Cuando el turno 3 ya ha leído la ficha, conserva durante siete días el
artefacto `citas-ficha` para cotejar los partidos de las dos semanas
anteriores y siguientes. La huella SHA-256 se calcula con la temporada,
competición, categoría, fase, grupo, jornada completa y equipos en orden
local y visitante. La fecha, la hora y el marcador observado se guardan
por separado cuando proceden. Se excluyen jornadas ambiguas y los
marcadores parciales. El artefacto carece de HTML, nombres y credenciales.
Se usa para comprobar cambios. La publicación de ADESA sigue requiriendo
la confirmación de CLUB.

La [ficha oficial de ADESA 80](https://www.andaluzabaloncesto.org/cadiz/resultados-club-196/adesa-80)
reúne los calendarios del club en una sola página. Con los formularios habilitados, si un partido sigue sin
marcador confirmado o la ficha sufre un fallo técnico, la pasada general consulta el calendario
individual de su grupo. Cada pasada abre como máximo 12 grupos individuales y
rota el primero. Sólo admite las competiciones incluidas en `team_config.json`.

Para guardar un marcador deben coincidir categoría, fase, grupo, fecha y ambos
equipos en el mismo orden, además de la jornada cuando consta en los dos sitios.
Una fila ambigua o un marcador parcial quedan para revisión. Un 0–0 requiere una
declaración explícita de finalización en esa misma fila. Si la FAB restringe el
acceso, la pasada se detiene y el registro de GitHub recoge la respuesta. Cada
resultado confirmado se entrega por separado para que una corrección concurrente
afecte sólo a ese partido.

Una denegación de acceso al origen pausa los tres trabajos automáticos. Todos
respetan la fecha o los segundos de `Retry-After` y esperan cuatro horas si
la cabecera falta o es inválida. Tras vencer la pausa, el primer turno permitido
de CLUB comprueba todos los pendientes, incluidos los antiguos o sin hora. Si
es rápido y hay candidatos, lee una sola ficha del club. Los calendarios por
grupo quedan para el general ordinario con formularios habilitados. La lectura válida de la ficha vuelve
a habilitar la agenda rápida. Si CLUB no tiene pendientes, el turno termina sin
contactar con la FAB. La agenda registra el vencimiento antes de consultar: un
fallo técnico se reintenta en el siguiente general ordinario y una nueva
restricción espera a su propio vencimiento. La subida manual de una ficha
guardada sigue disponible.

### Cómo interpretar un rechazo de la FAB

En GitHub Actions, abre el resumen del turno y busca **Diagnóstico de acceso a la FAB**.
El registro del paso también incluye una línea JSON con el prefijo `DIAGNOSTICO_FAB`.
Se genera al guardar la pausa por una respuesta de la FAB. Los turnos aplazados y
los errores de cuota de CENTRAL se registran por separado.

- Un HTTP 403 sólo indica que se ha denegado la petición. El 429 indica un límite de solicitudes.
- `verificacion_indicada` identifica una respuesta con `CF-Mitigated: challenge`.
  `verificacion_html` indica que el documento recibido contenía una página de verificación o denegación.
- `CF-Ray` y `X-Request-ID`, si se reciben en un formato reconocido, ayudan a localizar la
  respuesta en los registros del proveedor. Hace falta más información para atribuir el rechazo.
- La hora de la respuesta y la de reanudación se expresan en UTC. Se distingue el
  `Retry-After` normalizado de la pausa efectiva compartida por los lectores.

El diagnóstico usa la respuesta del turno programado, sin otras peticiones. Omite las
cookies, los enlaces completos, el cuerpo de la respuesta y las cabeceras sin filtrar.
La caché de la pausa sigue guardando únicamente el vencimiento.

## Coste y fiabilidad

- Dos pasadas generales al día frente a las cuatro anteriores: **50 % menos pasadas**.
- Un solo job por detector, sin setup de Python, pip ni Chromium cuando no hay trabajo.
- El navegador reutiliza durante 15 minutos la consulta del precheck; no repite el detector.
- Una lectura por grupo agrupa los partidos pendientes. Las búsquedas en grupos alternativos
  se limitan al primer y último intento, con caché por fase durante la ejecución.
- No hay commits automáticos de estado. Supabase es la fuente de reintentos de CI;
  un fallo de persistencia hace fallar la ejecución, evitando reinicios silenciosos.
- Los workflows de CENTRAL comparten una cola serial (`queue: max`) para evitar escrituras simultáneas
  y conservar los scrapeos generales pendientes. [Colas de GitHub Actions](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).
- La huella de contenido solo se confirma después de persistir el grupo correctamente.
  La versión nueva de la huella fuerza una primera sincronización para reparar posibles
  escrituras incompletas de la versión anterior.

El calendario comprueba CENTRAL antes de instalar Chromium o consultar la FAB.
Cuando una pasada llega a ejecutar el scraper en `main`, avisa a la web de
ADESA mediante un token temporal de GitHub Actions. CLUB compara las huellas
de los datos públicos que devuelve `fab_manifiesto_publico()` en CENTRAL.
Una corrección o una baja cambia la huella del grupo afectado. El cron diario
de CLUB también hace esta comprobación para recuperar avisos perdidos.
La función se instala con `sql/007_fab_manifiesto_publico.sql`.
Un HTTP 402 identifica una restricción de Supabase. Si la causa es
`exceed_egress_quota`, el registro de Actions indica que se ha agotado la
transferencia y la siguiente ejecución programada vuelve a comprobar el acceso.
Las escrituras masivas de partidos, clasificaciones y reintentos solicitan
respuesta mínima, igual que el cierre de una ejecución y las operaciones de
limpieza que sólo necesitan confirmar el éxito. Las jornadas con estructura incompleta o con un marcador
publicado que vuelve en blanco conservan el grupo guardado. El registro recoge
la incidencia y la pasada continúa con los demás grupos. Los marcadores
corregidos con ambos tanteos se actualizan. Un torneo provincial descubierto sin categorías
queda para la siguiente pasada. Una competición configurada sin calendario se
registra como incidencia.

La frecuencia de comprobaciones ligeras aumenta para reducir la espera de resultados;
el ahorro se concentra en las pasadas completas, navegadores y consultas duplicadas.
El tiempo total depende de los partidos y de cuándo publique la federación el marcador.

## Uso local

Requiere Python 3.12+, dependencias de `requirements.txt`, Chromium de Playwright y
`CENTRAL_SUPABASE_URL` / `CENTRAL_SUPABASE_SERVICE_KEY` (o sus alias `SUPABASE_*`).
Los scrapers cargan `.env`; el precheck ligero lee exclusivamente variables de entorno.

```sh
pip install -r requirements.txt
playwright install --with-deps chromium
python scraper_resultados.py --check
python scraper_resultados.py
python scraper_competicion.py
python -m unittest discover -s tests -v
```

`--check` no abre el navegador ni modifica el estado. `--reset` limpia los reintentos.
`intentos_resultados.json` queda como respaldo local; `.scraper-pending.json` es una
instantánea efímera de CI y no contiene credenciales.

### Publicar desde una ficha oficial guardada

Un mantenedor que disponga de la ficha pública del club guardada como HTML
puede abrir [el preparador local](scripts/preparar-ficha.html) en el navegador,
seleccionar el archivo, revisar las filas pendientes y copiar el fragmento al
[formulario de GitHub](https://github.com/Fernandogbuzon/fab-cadiz-scraper/actions/workflows/4-ficha-guardada.yml).
Selecciona la rama `main` y el destino `club`. El archivo completo se procesa en el
dispositivo. Sólo se transfieren las filas elegidas y las cabeceras deportivas.
La edición provincial incorpora los marcadores que confirme CLUB.

Para usar la terminal, indica las fechas en que se jugaron los partidos en orden día/mes/año.

```sh
python scripts/preparar_ficha_club.py ficha-publica.html 29/11/2026 02/12/2026 > ficha-recortada.html
gh workflow run 4-ficha-guardada.yml --ref main -F ficha_html=@ficha-recortada.html
```

El primer comando extrae sólo las filas con resultado del club y las cabeceras
que identifican su competición, grupo y jornada. Revisa los marcadores antes
del segundo comando. El trabajo coteja las filas con los pendientes de CLUB,
omite las que ya no tienen un partido pendiente y publica los marcadores
confirmados en una transacción. Si la identidad es ambigua, pide revisar el lote.

### Conservar las temporadas y restaurarlas en D1

El archivo SQLite reúne los clubes, sus equipos, las competiciones, sus categorías
y grupos, los partidos y las clasificaciones. Conserva los UUID y la clave de
cada partido. La web y sus tareas continúan utilizando sus conexiones configuradas
hasta que se adapte cada consumidor al nuevo origen.

Con `psql` configurado para leer CENTRAL mediante libpq, ejecuta desde la raíz
del repositorio en un directorio con espacio para la exportación. La cuenta
necesita lectura de las siete tablas y permiso para ejecutar
`public.fab_manifiesto_publico()`. Usa un nombre nuevo para cada edición.

```sh
mkdir -p archivo-local
python scripts/exportar_central_publica.py archivo-local/exportacion
python scripts/copia_publica.py crear archivo-local/exportacion archivo-local/temporadas.sqlite --manifiesto archivo-local/exportacion/manifiesto.json
python scripts/copia_publica.py sql archivo-local/temporadas.sqlite archivo-local/temporadas.sql
```

La primera orden toma los datos y el manifiesto en una misma lectura de
PostgreSQL. La segunda coteja las huellas de las cinco tablas de referencia
y de todos los grupos. La tercera produce SQL de restauración con índices.
Con un binding `FAB` que apunte a una base D1 vacía dedicada a **resultados
públicos**, la restauración se prueba con
`wrangler d1 execute FAB --local --file archivo-local/temporadas.sql`.
Comprueba en esa copia los recuentos por temporada y
la consulta de un grupo antes de importar en una D1 remota. Guarda una copia
independiente de cada cierre de temporada para poder restaurarla con SQLite.

El mantenedor también puede aplicar una ficha oficial recortada al archivo local.
Este comando comprueba club, competición, grupo, jornada, fecha y equipos.
Una fila con cierre oficial explícito puede confirmarse el mismo día una vez
iniciado el partido. Un tanteo sin esa marca conserva el margen de dos horas
desde el inicio, o hasta el día siguiente cuando falta la hora. Una segunda
aplicación del mismo marcador conserva la edición. Las clasificaciones
proceden de su propia publicación federativa.

```sh
python scripts/aplicar_ficha_sqlite.py archivo-local/temporadas.sqlite ficha-recortada.html
```

### Confirmar marcadores en Cloudflare D1

La base dedicada del scraper se llama `fab-cadiz-resultados`. Antes de activar la
escritura, importa las siete tablas y coteja la exportación remota con el manifiesto
de CENTRAL y las claves de los partidos. La escritura trabaja sobre encuentros
existentes y conserva sus UUID.

En GitHub Actions configura las variables `FAB_D1_ACCOUNT_ID` y `FAB_D1_DATABASE_ID`
para esa base y el secreto `FAB_D1_API_TOKEN` con permiso D1 Edit en la cuenta
dedicada del scraper. El token sólo se entrega al paso que accede a D1. El primer
despacho comprueba la ficha recortada y el segundo confirma sus marcadores.

```sh
gh workflow run 4-ficha-guardada.yml --ref main -f destino=d1-comprobar -F ficha_html=@ficha-recortada.html
gh workflow run 4-ficha-guardada.yml --ref main -f destino=d1-confirmar -F ficha_html=@ficha-recortada.html
```

La comprobación cuenta los cambios previstos. Al confirmar, aplicar otra vez el
mismo tanteo conserva el resultado. Si D1 carece de algún partido del fragmento,
la confirmación se detiene antes de escribir. Una identidad ambigua, un acta
distinta o un cambio de horario durante la confirmación requieren revisar el partido. El destino
`club` mantiene la entrega habitual a ADESA.

Activa la variable de repositorio `FAB_D1_MARCADORES` con valor `1` tras verificar
la base remota. El recuperador de ADESA envía también a D1 los marcadores de la
ficha oficial que acaba de confirmar en CLUB. Si la publicación en D1 falla,
los recortes pendientes quedan en el artefacto de la ejecución y pueden
reprocesarse con `destino=d1-confirmar`. Las confirmaciones obtenidas en los
calendarios individuales de los grupos se entregan a CLUB. El calendario completo,
las altas de partidos, las clasificaciones y los reintentos de CENTRAL siguen usando
Supabase. Para cambiar el origen de la web quedan por migrar esas escrituras y
conectar la sincronización de D1 con la copia de lectura de CLUB. Los datos de
socios y las inscripciones pertenecen a la base del club.
