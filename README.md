# FAB Cádiz scraper

Scraping de calendarios y resultados de las competiciones de `team_config.json`,
con persistencia en Supabase Central. No necesita servicios nuevos ni cambios de
esquema para la programación adaptativa.

## Categorías y equipos de ADESA 80

Se siguen completas las Copas Andalucía A y B, Primer Año, Liga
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

Con `"season": "auto"`, calendario, detector y recuperación de marcadores cambian
de temporada el 1 de julio a las 00:00 de Madrid. Para consultar una temporada
concreta se admite, por ejemplo, `"season": "2026-2027"`. Una consulta histórica
conserva los IDs federativos de sus URLs. Un ID ya vinculado a una temporada
conserva en ella los partidos aplazados más allá de junio. Ante un ID nuevo o
reutilizado, el calendario exige fechas que permitan atribuir el grupo a la
temporada seleccionada antes de guardar sus resultados y su clasificación.

Si la FAB reutiliza un ID de la edición anterior, el registro muestra la URL y
la temporada ya asociada. Comprueba en la ficha oficial el calendario, las
jornadas y los equipos de la **nueva edición**. Sólo tras confirmarlo, añade
a `team_config.json` la URL exacta del registro y la temporada verificada, por
ejemplo:

```json
"competition_season_overrides": {
  "https://www.andaluzabaloncesto.org/cadiz/delegacion-competicion-2741/comp-copa-andalucia-b": "2027-2028"
}
```

Ejecuta de nuevo el calendario. La nueva edición recibe sus propias claves de
competición y partidos. Los grupos con fechas de ambas ediciones quedan pendientes
de revisión; la siguiente temporada requiere una nueva confirmación si se vuelve
a reutilizar el ID.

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
| Calendario completo | Cada día a las **12:17** y **23:47** |
| Detector ligero | Cada 10 minutos, de **07:07 a 01:57**, todos los días |
| Navegador de resultados | Solo cuando el detector encuentra consultas vencidas |
| Recuperación general de CLUB | Cada día a las **09:37**, **13:37**, **17:37** y **21:37** |
| Ficha de CLUB durante una jornada | Comprobación cada **15 minutos de 08:07 a 01:52**, si hay un partido en su ventana y acceso reciente a la ficha |

La primera consulta espera hasta **hora publicada + `match_duration_hours`**
(actualmente una hora). El comienzo del partido se deduce de su horario publicado;
la fuente no proporciona confirmación de inicio real ni de duración efectiva.
Los partidos sin fecha/hora válidas se recogen en los scrapeos generales.

Se filtran la temporada actual, el club configurado y la ventana reciente antes
de descargar filas. `watch_all_clubs` amplía el seguimiento a todos los clubes.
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
`https://adesa80.com/api/jobs/marcadores-fab`. El precheck entrega los candidatos al trabajador en un archivo temporal privado de esa ejecución. Si falta un resultado en la ficha, Playwright abre el Chrome que incluye el runner.

En cada pasada general el job guarda los horarios conocidos de ayer, hoy y
mañana del calendario de CLUB. Los turnos rápidos usan esa agenda y una
lectura correcta de la ficha en los últimos siete días. Fuera de las ventanas
se omiten las consultas a CLUB y a la FAB. En la ventana de dos a seis horas
después del inicio se confirman los pendientes en CLUB y se lee una sola ficha
para todos. Un horario deja de activar turnos cuando ya no quedan pendientes
con ese inicio. CLUB admite publicar desde las dos horas, o al día siguiente
si falta la hora. Los encuentros antiguos y sin hora siguen en la pasada general.

En **Actions → 3. Marcadores pendientes de ADESA → Run workflow**, el campo
opcional `temporada` permite recuperar otro curso. En terminal, por ejemplo,
`python marcadores_club.py --temporada 2025-2026 --comprobar` cuenta los
pendientes de ese curso. Al quitar `--comprobar` se buscan y entregan los
marcadores que todavía publica la FAB. El cron utiliza la temporada configurada.

Para desplegar este contrato, aplica primero en CLUB la migración
`20261203123000_pendientes_fab_por_temporada.sql` de `adesa-digital`, despliega
después el endpoint `/api/jobs/marcadores-fab` que acepta la temporada y activa
por último esta versión del trabajador.

La [ficha oficial de ADESA 80](https://www.andaluzabaloncesto.org/cadiz/resultados-club-196/adesa-80)
reúne los calendarios del club en una sola página. Si un partido sigue sin
marcador confirmado o la ficha sufre un fallo técnico, la pasada general consulta el calendario
individual de su grupo. Cada pasada abre como máximo 12 grupos individuales y
rota el primero. Con `discover_club_competitions` activo también admite
competiciones que la ficha oficial identifica por título, categoría, fase y grupo.
Para los pendientes contrasta los enlaces con el índice de Cádiz, que publica los
nuevos identificadores de cada curso. Si se desactiva el descubrimiento, usa las
competiciones configuradas en `team_config.json`.

Para guardar un marcador deben coincidir categoría, fase, grupo, fecha y ambos
equipos en el mismo orden, además de la jornada cuando consta en los dos sitios.
Una fila ambigua o un marcador parcial quedan para revisión. Un 0–0 requiere una
declaración explícita de finalización en esa misma fila. Si la FAB restringe el
acceso, la pasada se detiene y el registro de GitHub indica la causa. Cada
resultado confirmado se entrega por separado para que una corrección concurrente
afecte sólo a ese partido.

Una denegación de acceso al origen pausa los tres trabajos automáticos. Todos
respetan la fecha o los segundos de `Retry-After` y esperan cuatro horas si
la cabecera falta o es inválida. El turno rápido vuelve a habilitarse con una
lectura correcta de la ficha en la recuperación general de CLUB tras un rechazo
de su ficha. La subida manual de una ficha guardada sigue disponible.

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
respuesta mínima. Las jornadas con estructura incompleta conservan el grupo guardado.
Si la FAB deja en blanco un marcador ya publicado, se conserva su tanteo guardado,
se incorporan los resultados nuevos del mismo grupo y se calcula la clasificación
con ambos. Los marcadores corregidos con ambos tanteos se actualizan. El calendario
y el detector sólo aceptan un 0–0 cuando la fila declara que el partido ha finalizado.
Los 0–0 guardados antes de este cambio carecen de información sobre ese cierre.
Se conservan mientras la federación no publique una corrección y se registra la
incidencia si la lectura actual tampoco los confirma.
Un torneo provincial descubierto sin categorías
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

Si la FAB devuelve HTTP 403 a GitHub Actions y la ficha pública del club se
puede consultar en el navegador, un mantenedor puede guardar esa página como
HTML y usarla para confirmar partidos pendientes. Desde la raíz del repositorio,
indica las fechas en que se jugaron los partidos, en orden día/mes/año.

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
