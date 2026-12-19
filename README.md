# PortableAssettoMap

Herramienta local, gratuita (coste 0 €) y sin Docker para generar **tramos punto a punto** (rally, montaña o *touge*) listos para **Assetto Corsa / Content Manager** a partir de un trazado real seleccionado sobre un mapa abierto.

Permite marcar y arrastrar waypoints sobre OpenStreetMap, **ortofoto IGN PNOA-MA (España e Islas Canarias)** o vista satelital abierta (Esri World Imagery), **seguir automáticamente carreteras reales vía OSRM** (con lectura de **carriles dinámicos 1–4**), detectar **rotondas reales vía Overpass (`junction=roundabout`)** con ajuste circular de respaldo, obtener **elevación de alta precisión LiDAR (IGN MDT05 5 m)** en cascada automática —y opcionalmente refinar suelo, edificios y árboles con una **nube de puntos real PNOA-LiDAR (`.laz`/`.las`) del CNIG**—, suavizar el perfil longitudinal con splines (`scipy`), construir la malla 3D conducible en **Blender** (modo headless) —incluidas **rotondas 3D, terreno 2D con ortofoto satelital, edificios del Catastro con 3 estilos reales y entorno 3D realista**— y exportar de forma **directa y automática un `.kn5` v5** junto con **configuración visual CSP (`extension/ext_config.ini`)** dentro de un `.zip` que **se arrastra directamente a Content Manager**, sin pasos manuales en ksEditor.

> **Alcance:** Tramos punto a punto con seguimiento automático de carreteras, carriles dinámicos (1–4), rotondas reales, terreno 2D ortofotográfico, entorno 3D realista, importación opcional de PNOA-LiDAR y mejoras visuales CSP. El archivo `.fbx` se sigue incluyendo como fuente opcional si deseas editar manualmente la geometría en Blender o ksEditor.

---

## Novedades clave (V5 — CSP Visual Overhaul, carriles dinámicos, Catastro limpio y PNOA-LiDAR)

- **CSP Visual Overhaul (`extension/ext_config.ini`):** el `.zip` incluye automáticamente la extensión para **Custom Shaders Patch (CSP)** con texturas procedurales 512×512 sin costuras (`terrain_detail.png`), normal maps (`terrain_detail_nm.png`, `asphalt_nm.png`), **`[GRASS_FX]`** (vegetación 3D en márgenes), **`[LIGHT_SERIES_0]`** (luces nocturnas en farolas) y **`[RAIN_FX]`** (lluvia y charcos).
- **Carriles dinámicos (1 a 4):** lectura automática de `lanes` en los pasos de **OSRM** con transiciones coseno suaves de ancho por tramo (`1ROAD_asphalt`, `1ROAD_asphalt_1lane`, `1ROAD_asphalt_3lane`, `1ROAD_asphalt_4lane`) y texturas de asfalto 512×512 específicas por número de carriles.
- **Edificios del Catastro limpios + 3 estilos reales desde PNOA:** filtrado automático de patios/piscinas con `0` plantas explícitas, edificios en ruinas/demolidos y astillas geométricas (`< 12 m²`), además de muestreo del color real del tejado desde la ortofoto PNOA para asignar 3 estilos (`canarian_white`, `terracotta_warm`, `industrial_slate`).
- **Importador opcional de nubes de puntos PNOA-LiDAR (`.laz` / `.las` del CNIG):** nuevo endpoint `POST /lidar/upload` y selector opcional en el panel lateral; conversor UTM↔WGS84 puro en **NumPy** (`EPSG:4083` REGCAN95 Canarias UTM 28N, `ETRS89` UTM 29N/30N/31N, sin `pyproj` ni `gdal`) que refina el relieve del suelo (**Clase 2**), las alturas exactas de los edificios (**Clase 6**) y extrae árboles reales (**Clase 5**).

### Base V4 (Catastro real, terreno en 2 zonas e iluminación AC)

- **Edificios reales de la D.G. del Catastro (INSPIRE WFS):** descarga directa de huellas oficiales en España e Islas Canarias (`building_source: "catastro_es"`, sin API key) con altura derivada de `numberOfFloorsAboveGround`, respaldo automático a Overpass fuera de España y zócalo inferior de **`-2.5 m`** para asentarlos sin flotar en laderas.
- **Terreno en 2 zonas sin enterrar la carretera:** `1GRASS_terrain` (cinta conforme a cada estación de `5 m` desde el borde del arcén con mezcla coseno hacia el LiDAR) + `1GRASS_terrain_far` (malla LiDAR lejana con recorte total de **`45 m`** alrededor del eje de la calzada y **`30 m`** en rotondas).
- **Calibración de iluminación y UV DirectX para Assetto Corsa / Pure / Sol:** corrección de eje **`v_dx = 1 - v`** en la exportación KN5, *tone-mapping* con micro-grano en la ortofoto PNOA (evita quemado blanco), materiales `ksPerPixel` calibrados (`GRASS_terrain`: `ksAmbient=0.18`, `ksDiffuse=0.22`) y árboles orgánicos multi-copa (`TREE_trunks` + `TREE_canopies`).
- **Filtro de puentes y barrancos en el LiDAR:** `_bridge_narrow_dips` corrige cortes estrechos del modelo *bare-earth* IGN MDT05 (puentes/barrancos) preservando puertos, crestas y valles amplios, combinado con un suavizado longitudinal refinado (`55 * sm`).

### Base V3 (España e Islas Canarias en alto detalle)

- **Elevación de alta precisión para España e Islas Canarias:** cascada automática **IGN MDT05 (LiDAR 5 m)** vía WCS (`servicios.idee.es/wcs-inspire/mdt`, sin API key) → **EU-DEM 25 m** → **Open-Meteo** → **Open-Elevation** → fallback determinista. Incluye corrección de muestreo uniforme sobre longitud de arco real y rampas suaves en rotondas (eliminando picos irreales >30%).
- **Terreno 2D real + Ortofoto satelital IGN PNOA-MA (15–25 cm):** descarga concurrente de teselas WMTS de `ign.es/wmts/pnoa-ma` (con respaldo automático a **Esri World Imagery** y textura procedural offline), embebida directamente dentro del `.kn5` (`terrain_ortho.png`) y mapeada UV sobre la malla de terreno real.
- **Entorno 3D realista:** arcenes de grava (`1GRAVEL_shoulder`, `KEY=GRAVEL`), biondas/guardarraíles en curvas (`1WALL_guardrail`, `KEY=WALL`), edificios extruidos reales desde **Catastro España** (INSPIRE WFS) o OpenStreetMap (`1WALL_buildings` + `ROOF_buildings` con zócalo `-2.5 m`), árboles orgánicos multi-copa (`TREE_trunks` + `TREE_canopies`), paneles chevron de curva (`SIGN_chevrons`), farolas urbanas y en rotondas (`LAMP_posts`), pórticos de salida/meta (`GANTRY_start` / `GANTRY_finish`) y textura de asfalto **512×512**.
- **Frontend enriquecido:** selector de 3 capas **`Mapa | PNOA España | Esri`**, toggles independientes para **`Terreno 2D + Ortofoto satelital`** (`include_ortho`) y **`Entorno 3D realista`** (`include_scenery`), e indicadores del trabajo con `elevation_source`, `ortho_source`, `building_source` (`Catastro España` / `OpenStreetMap`), recuento de **edificios** y **árboles**.

---

## Arquitectura y estructura del proyecto

```text
PortableAssettoMap/
├── backend/
│   ├── __init__.py
│   ├── .env.example          # Plantilla de configuración local
│   ├── requirements.txt      # Dependencias Python (FastAPI, SciPy, Pillow, laspy, lazrs, python-multipart, pytest...)
│   ├── models.py             # Esquemas Pydantic v2 (incl. /route/preview, /lidar/upload y campos V5)
│   ├── gis_pipeline.py       # Routing OSRM + carriles dinámicos, rotondas Overpass, cascada IGN MDT05/EU-DEM, splines y demo offline
│   ├── lidar_pipeline.py     # Importador PNOA-LiDAR (.laz/.las), conversor UTM↔WGS84 NumPy y refinado suelo/edificios/árboles
│   ├── scenery_pipeline.py   # Malla de terreno 2D, ortofoto WMTS PNOA/Esri, Catastro filtrado + 3 estilos por tejado y entorno 3D
│   ├── ac_packager.py        # Empaquetado CM: .kn5, extension/ext_config.ini + mapas CSP 512×512, models.ini, map.png, surfaces.ini, ui_track.json y .zip
│   └── main.py               # API FastAPI (incl. POST /lidar/upload) y ejecución asíncrona de trabajos en segundo plano
├── blender_scripts/
│   ├── generate_track.py     # Script headless de Blender (calzada multicarril, terreno 2D, rotondas 3D, edificios en 3 estilos, entorno 3D, empties AC, FBX y KN5)
│   └── kn5_exporter.py       # Exportador binario directo KN5 v5 con asfalto 512×512 multicarril, ortofoto y texturas de entorno embebidas
├── frontend/
│   ├── .env.example          # Plantilla con VITE_API_BASE_URL
│   ├── package.json          # React 18 + Vite + Leaflet (sin Google Maps)
│   └── src/                  # Selector 3 capas, carga opcional PNOA-LiDAR, toggles V3, routing, badge CSP y carriles máx.
├── tests/                    # Suite automatizada con pytest (72 tests: GIS/IGN, LiDAR/carriles/Catastro, CSP/ortofoto/entorno, Blender/KN5, API y contratos)
└── AGENTS.md                 # Especificación del proyecto
```

---

## Requisitos previos

- **Python 3.10+** con `pip` (las dependencias `laspy`, `lazrs` y `python-multipart` se instalan desde `backend/requirements.txt` para soportar archivos `.laz`/`.las` y subidas multipart)
- **Node.js 18+** y `npm`
- **Blender 3.6+, 4.x o 5.x** instalado en local (añadido al `PATH` o configurado mediante `BLENDER_PATH`)

---

## Configuración local

### 1. Backend (`backend/.env`)

Copia la plantilla `backend/.env.example` a `backend/.env` y ajusta los valores si lo necesitas:

```env
BLENDER_PATH=
JOBS_DIR=jobs
API_HOST=127.0.0.1
API_PORT=8000
AC_KN5_EXPORTER_SCRIPT=
```

- `BLENDER_PATH`: ruta opcional al ejecutable de Blender (por ejemplo `<ruta-a-blender>/blender.exe` en Windows o `<ruta-a-blender>/blender` en Linux/macOS). Si se deja vacía, el backend busca `blender` en el `PATH` del sistema.
- `JOBS_DIR`: carpeta donde se almacenan los artefactos temporales y `.zip` generados (relativa a `backend/` si no es absoluta).
- `API_HOST` / `API_PORT`: dirección y puerto de escucha de Uvicorn.
- `AC_KN5_EXPORTER_SCRIPT`: ruta opcional a un exportador `.kn5` externo alternativo (ver sección *Exportación automática a `.kn5` v5*).

### 2. Frontend (`frontend/.env`, opcional)

Por defecto el frontend apunta a `http://localhost:8000`. Para usar otro host o puerto, copia `frontend/.env.example` a `frontend/.env`:

```env
VITE_API_BASE_URL=http://localhost:8000
```

---

## Instalación y arranque en local

### Windows (PowerShell)

**1. Backend**

```powershell
python -m venv backend\.venv
backend\.venv\Scripts\python.exe -m pip install --upgrade pip
backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
backend\.venv\Scripts\uvicorn.exe backend.main:app --reload --port 8000
```

**2. Frontend** (en otra terminal)

```powershell
cd frontend
npm install
npm run dev
```

Abre la aplicación en **`http://localhost:5173`**.

**3. Tests automatizados**

```powershell
backend\.venv\Scripts\python.exe -m pytest -v
```

Resultado verificado: **`72 passed, 0 failed`** (incluye exportación real headless a `.kn5` v5 en Blender con calzada multicarril variable, terreno en 2 zonas sin intrusiones sobre la calzada, 3 estilos de edificio, UV DirectX y calibración `GRASS_terrain`, importador PNOA-LiDAR `.las`/`.laz` con refinado de suelo/edificios/árboles, filtro de patios de Catastro España, extensión CSP `ext_config.ini` con texturas 512×512, filtro `_bridge_narrow_dips`, cascada IGN MDT05 LiDAR 5 m y parser GeoTIFF, regresión de 6 rotondas en Gran Canaria, descarga/cosido de teselas PNOA, empaquetado Content Manager, contratos y escaneo de rutas hardcodeadas).

### Linux / macOS

**1. Backend**

```bash
python3 -m venv backend/.venv
backend/.venv/bin/python -m pip install --upgrade pip
backend/.venv/bin/python -m pip install -r backend/requirements.txt
backend/.venv/bin/uvicorn backend.main:app --reload --port 8000
```

**2. Frontend** (en otra terminal)

```bash
cd frontend
npm install
npm run dev
```

Abre la aplicación en **`http://localhost:5173`**.

**3. Tests automatizados**

```bash
backend/.venv/bin/python -m pytest -v
```

### Build de producción del frontend

```bash
cd frontend
npm run build
```

---

## Mapa, capas abiertas, routing y opciones en la UI

- **Selector de 3 capas base:** **`Mapa | PNOA España | Esri`** para alternar entre OpenStreetMap, la ortofoto oficial **IGN PNOA-MA** (WMTS `OI.OrthoimageCoverage`, hasta zoom 20) y **Esri World Imagery**.
- **Seguimiento real de carreteras (OSRM):** al colocar o arrastrar waypoints sobre el mapa, el frontend llama a `POST /route/preview` con *debounce* y actualiza en tiempo real la polilínea para ajustarse al trazado vial real.
- **Toggle *Seguir carreteras / Trazado libre*:** alterna entre ajuste automático por carretera (OSRM) y línea directa entre waypoints.
- **Toggles V3:**
  - **`Terreno 2D + Ortofoto satelital`** (`include_ortho`, activado por defecto): construye la malla de terreno real con ortofoto PNOA/Esri (o procedural offline) embebida en el `.kn5`.
  - **`Entorno 3D realista`** (`include_scenery`, activado por defecto): añade arcenes de grava, biondas, edificios OSM, árboles, paneles chevron, farolas y pórticos de salida/meta.
- **Detección y overlays interactivos de rotondas:** el backend consulta **Overpass API** (`junction=roundabout`) con ajuste circular de respaldo sobre pasos de rotonda de OSRM. El mapa muestra anillos ámbar interactivos e insignias `↻` con el radio y nombre de cada rotonda.
- **Tarjeta opcional `Nube de puntos PNOA-LiDAR (.laz / .las)`:** permite subir una tesela oficial del CNIG (`.las`/`.laz`) para refinar relieve, edificios y árboles; muestra nombre del archivo, número de puntos, CRS detectado, badge `RGB` (si aplica), chips de clases (`Suelo`, `Edif.`, `Veg.`) y botón para quitarla.
- **Indicadores de trabajo completado:** muestra la insignia **`CSP listo (GrassFX + Detail)`**, **Carriles máx.** (`max_lanes`), la fuente real de elevación (`IGN MDT05 (5m)`, `EU-DEM (25m)`, `Open-Meteo`, `Open-Elevation`, `Demo offline`, `Fallback`), la fuente de ortofoto (`IGN PNOA`, `Esri Satélite`, `Procedural`), el entorno 3D con **edificios** (`Catastro España` u `OpenStreetMap`) y **árboles**, y el resumen **`LiDAR PNOA aplicado`** (`lidar_buildings_refined` edificios refinados, `lidar_trees_count` árboles LiDAR) cuando se adjunta una tesela `.laz`/`.las`.

---

## Importador opcional de PNOA-LiDAR (`.laz` / `.las` del CNIG)

Si quieres máxima fidelidad real en España o Islas Canarias, puedes descargar una tesela **PNOA-LiDAR** gratuita del **Centro de Descargas del CNIG** y cargarla desde el panel lateral antes de generar el tramo (sin necesidad de instalar `pyproj`, `gdal` ni `lastools`):

1. Accede al **Centro de Descargas del CNIG** (`centrodedescargas.cnig.es`) → **Modelos Digitales de Elevaciones** → **PNOA-LiDAR** (1ª, 2ª o 3ª cobertura).
2. Localiza la zona de tu tramo en el mapa interactivo (o por hoja MTN50 / municipio) y descarga el archivo `.laz` (comprimido) o `.las` correspondiente.
3. En **PortableAssettoMap**, abre la tarjeta **Nube de puntos PNOA-LiDAR (.laz / .las)** en el panel lateral y selecciona el archivo descargado (límite de subida: **500 MB**).
4. El backend (`backend/lidar_pipeline.py`) detecta automáticamente el huso UTM (`EPSG:4083` REGCAN95 Canarias UTM 28N, `ETRS89` UTM 29N/30N/31N), realiza la conversión UTM↔WGS84 en **NumPy puro** y aplica:
   - **Clase 2 (Suelo):** refina la malla `terrain_grid` mediante mediana por celda.
   - **Clase 6 (Edificios):** ajusta la altura exacta de cada huella del Catastro / OSM usando el percentil 90 (`[3.2 m, 48.0 m]`).
   - **Clase 5 (Vegetación alta):** extrae árboles reales fuera de calzada, rotondas y edificios (espaciado mínimo `6 m`, máximo `300`; sustituye los árboles procedurales cuando se detectan al menos `10`).

---

## Pipeline de elevación de alta precisión, carriles dinámicos y terreno 2D

1. **Cascada de elevación automática y carriles OSRM** (`backend/gis_pipeline.py`):
   - **Carriles dinámicos (1 a 4):** extrae el atributo `lanes` de cada tramo devuelto por OSRM y aplica rampas coseno suaves de anchura por estación (`lane_profile`).
   - **España e Islas Canarias (`is_in_spain_or_canaries`):** consulta prioritaria a **IGN MDT05 (LiDAR 5 m)** vía WCS (`servicios.idee.es/wcs-inspire/mdt`, sin API key) con muestreo bilineal GeoTIFF y relleno de *nodata*.
   - **Respaldo regional:** **EU-DEM 25 m**.
   - **Respaldos globales:** **Open-Meteo** → **Open-Elevation** → **fallback determinista**.
   - **Suavizado, puentes y rotondas:** remuestreo uniforme sobre longitud de arco real, filtro `_bridge_narrow_dips` sobre recortes estrechos de puentes/barrancos en el LiDAR *bare-earth*, suavizado longitudinal refinado (`55 * sm`) y nivelado de rotondas con rampas coseno suaves (eliminando saltos irreales >30%).
2. **Ortofoto satelital, edificios Catastro limpios + 3 estilos y terreno en 2 zonas** (`backend/scenery_pipeline.py`):
   - Descarga concurrente de teselas Web Mercator WMTS de **IGN PNOA-MA** (`ign.es/wmts/pnoa-ma`, 15–25 cm), con *tone-mapping* y micro-grano sutil para evitar quemado blanco, y respaldo automático a **Esri World Imagery** o textura procedural offline.
   - Edificios reales vía **D.G. del Catastro (INSPIRE WFS)** en España e Islas Canarias (`building_source: "catastro_es"`, alturas por `numberOfFloorsAboveGround`), filtrando patios/piscinas con `0` plantas explícitas, ruinas/demolidos y astillas (`< 12 m²`), con respaldo a **Overpass** fuera de España.
   - Muestreo del color de tejado sobre la ortofoto PNOA (norte-arriba) para asignar 3 estilos (`canarian_white`, `terracotta_warm`, `industrial_slate`).
   - El archivo `terrain_ortho.png` generado se embebe directamente en el `.kn5` y se proyecta con UV DirectX (`v_dx = 1 - v`) sobre `1GRASS_terrain` (cinta conforme al arcén por estación de 5 m con mezcla coseno al LiDAR) y `1GRASS_terrain_far` (malla LiDAR lejana con recorte de 45 m al eje y 30 m en rotondas).

---

## Ejecución directa del script headless de Blender

Puedes probar o depurar la generación 3D de forma independiente usando un archivo `track_spec.json`:

```bash
blender --background --python blender_scripts/generate_track.py -- --input <track_spec.json> --output <output_dir>
```

El script genera automáticamente:
- **`<slug>.kn5` (v5)** binario directo mediante `blender_scripts/kn5_exporter.py` (con materiales `ksPerPixel`, asfalto **512×512**, ortofoto `terrain_ortho.png` y texturas de entorno embebidas)
- **`<slug>.fbx`** opcional orientado para Blender/ksEditor (`axis_forward='-Z'`, `axis_up='Y'`, `FBX_SCALE_ALL`)
- **Mallas físicas (prefijo `1`) y visuales de entorno 3D:**
  - `1ROAD_asphalt`, `1ROAD_asphalt_1lane`, `1ROAD_asphalt_3lane`, `1ROAD_asphalt_4lane` (calzada multicarril variable con texturas de asfalto 512×512 por número de carriles)
  - `1GRAVEL_shoulder` (arcenes laterales de grava, `KEY=GRAVEL`)
  - `1GRASS_terrain` (cinta conforme al arcén por estación de `5 m` con mezcla coseno hacia el LiDAR y UV DirectX `v_dx = 1 - v` para ortofoto PNOA/Esri/procedural)
  - `1GRASS_terrain_far` (malla LiDAR lejana con recorte de `45 m` respecto al eje de la calzada y `30 m` en rotondas)
  - `1ROAD_roundabout_<i>`, `1KERB_island_<i>`, `1GRASS_island_<i>` (rotondas 3D con bordillo biselado e isleta de césped)
  - `1WALL_guardrail` (biondas/guardarraíles en curvas exteriores, `KEY=WALL`)
  - `1WALL_buildings`/`ROOF_buildings` (`canarian_white`), `1WALL_buildings_warm`/`ROOF_buildings_tile` (`terracotta_warm`) y `1WALL_buildings_ind`/`ROOF_buildings_ind` (`industrial_slate`) — edificios extruidos del Catastro/OSM en 3 estilos según tejado PNOA, con zócalo de `-2.5 m` en pendientes
  - `TREE_trunks` y `TREE_canopies` (árboles orgánicos multi-copa en zonas libres)
  - `SIGN_chevrons` (paneles chevron de curva)
  - `LAMP_posts` (farolas urbanas y en rotondas)
  - `GANTRY_start`, `GANTRY_finish` y `GANTRY_posts` (pórticos de salida y meta)
- **Empties obligatorios de Assetto Corsa con orientación verificada** (eje local `+Z` alineado con el sentido de avance del tramo y `+Y` hacia arriba):
  - `AC_START_0`, `AC_PIT_0`, `AC_HOTLAP_START_0`, `AC_TIME_0_L`, `AC_TIME_0_R`, `AC_TIME_1_L`, `AC_TIME_1_R`
- **`blender_export_info.json`** con metadatos de exportación, modo de terreno (`grid`/`skirt`), `ortho_embedded`, `scenery_meshes` y estado `.kn5`

---

## Endpoints de la API

| Método | Ruta | Descripción |
| :--- | :--- | :--- |
| `GET` | `/health` | Estado del servidor y disponibilidad/ruta de Blender (`blender_available`, `blender_path`). |
| `POST` | `/route/preview` | Ajusta waypoints a carreteras reales (OSRM), detecta rotondas (Overpass o ajuste circular de respaldo) y devuelve la polilínea, distancia, fuente y rotondas. |
| `POST` | `/lidar/upload` | Sube una tesela opcional PNOA-LiDAR (`.las`/`.laz`, multipart, máx. 500 MB) con `ref_lat`/`ref_lon` opcionales; devuelve `lidar_id`, número de puntos, CRS detectado, `has_rgb` y conteos de clases (`2`, `5`, `6`). |
| `POST` | `/generate` | Encola la generación asíncrona de un tramo (HTTP `202` con `job_id`). Acepta `snap_to_road`, `routed_points`, `roundabouts`, `include_ortho`, `include_scenery` y `lidar_id`. |
| `GET` | `/jobs/{job_id}` | Consulta progreso (`0`–`100`), estado (`queued`, `processing_gis`, `generating_3d`, `packaging`, `completed`, `failed`), métricas (`kn5_exported`, `roundabout_count`, `elevation_source`, `ortho_source`, `building_source`, `building_count`, `tree_count`, `max_lanes`, `lidar_used`, `lidar_buildings_refined`, `lidar_trees_count`) y `download_url`. |
| `GET` | `/jobs/{job_id}/download` | Descarga el paquete `application/zip` listo para Content Manager una vez completado el trabajo. |

Ejemplo de cuerpo para `POST /route/preview`:

```json
{
  "waypoints": [
    { "lat": 27.911037, "lon": -15.405578 },
    { "lat": 27.9165, "lon": -15.4015 }
  ],
  "snap_to_road": true,
  "offline_demo": false
}
```

Ejemplo de cuerpo para `POST /generate`:

```json
{
  "name": "Tramo Sierra Ejemplo",
  "points": [
    { "lat": 40.7850, "lon": -4.0010 },
    { "lat": 40.7900, "lon": -3.9950 }
  ],
  "road_width": 7.0,
  "elevation_smoothing": 0.5,
  "snap_to_road": true,
  "include_ortho": true,
  "include_scenery": true,
  "lidar_id": null,
  "offline_demo": false
}
```

### Modo demo offline

Si no dispones de conexión a internet o quieres probar el flujo sin depender de APIs públicas (OSRM / Overpass / IGN / EU-DEM / Open-Meteo / Open-Elevation):
- En la interfaz web, pulsa **"Cargar tramo demo (offline)"** o activa el checkbox de modo offline.
- En la API, envía `"offline_demo": true` en `POST /route/preview` o `POST /generate` (no requiere pasar coordenadas; utiliza un trazado determinista de montaña de ~2 km con la rotonda `Rotonda Sierra`, terreno 2D con ortofoto procedural y entorno 3D determinista).

---

## Cómo usar el `.zip` en Assetto Corsa / Content Manager

El archivo `.zip` contiene la estructura estándar `content/tracks/<slug>/`:

```text
content/tracks/<slug>/
├── <slug>.kn5             # Modelo binario KN5 v5 listo para jugar (ortofoto + texturas embebidas)
├── models.ini             # Manifiesto [MODEL_0] apuntando a <slug>.kn5
├── <slug>.fbx             # Archivo fuente opcional para edición manual en Blender o ksEditor
├── map.png                # Minimapa cenital sobre fondo transparente (incluye rotondas)
├── README_KSEDITOR.txt    # Instrucciones rápidas de instalación en español
├── data/
│   ├── map.ini            # Escala y offsets sincronizados con map.png
│   └── surfaces.ini       # Superficies físicas (ROAD, GRASS, KERB, GRAVEL y WALL)
├── extension/
│   ├── ext_config.ini     # Configuración CSP ([GRASS_FX], [LIGHT_SERIES_0], [RAIN_FX], shaders de detalle)
│   ├── terrain_detail.png     # Textura de detalle de terreno 512×512 sin costuras
│   ├── terrain_detail_nm.png  # Normal map de terreno 512×512
│   └── asphalt_nm.png         # Normal map de asfalto 512×512
└── ui/
    ├── ui_track.json      # Metadatos del tramo para Content Manager (tags csp/lidar, elevación/ortofoto y entorno)
    ├── preview.png        # Imagen de vista previa (1022x575)
    └── outline.png        # Silueta blanca del trazado (512x512, incluye rotondas)
```

### Instalación directa en Content Manager (sin ksEditor)

1. Descarga el `.zip` desde la interfaz (`Descargar .ZIP listo para Content Manager`) o vía `GET /jobs/{job_id}/download`.
2. **Arrastra el archivo `.zip` directamente sobre la ventana de Content Manager** (o descomprime `content/tracks/<slug>/` dentro de tu carpeta de instalación de Assetto Corsa).
3. Pulsa **Install** en Content Manager.
4. Selecciona el circuito en modo **Practice** o **Hotlap** y sal a rodar.

### Exportación automática a `.kn5` v5

`blender_scripts/kn5_exporter.py` genera el `.kn5` v5 de forma nativa en Python + Blender (sin dependencias externas ni herramientas de pago):
- Cabecera `sc6969` versión 5 con árbol de nodos recursivo (`TrackRoot`).
- Texturas base embebidas (`asphalt.png`, `asphalt_1lane.png`, `asphalt_3lane.png`, `asphalt_4lane.png` a **512×512** con grano, huellas y marcas viales; `asphalt_roundabout.png`, `grass.png`, `kerb.png`), más `terrain_ortho.png` embebida tal cual cuando se activa la ortofoto satelital.
- Materiales `ksPerPixel` calibrados para Assetto Corsa / Pure / Sol (`GRASS_terrain`: `ksAmbient=0.18`, `ksDiffuse=0.22`), UV DirectX (`v_dx = 1 - v`), 3 estilos de edificio (`canarian_white`, `terracotta_warm`, `industrial_slate`) y texturas procedurales sin costuras para grava, biondas, troncos/copas de árboles, paneles chevron, farolas y pórticos de salida/meta.
- Superficies físicas en `data/surfaces.ini`: `KEY=ROAD`, `KEY=GRASS`, `KEY=KERB`, `KEY=GRAVEL` y `KEY=WALL`.
- División automática de mallas por debajo de 65.535 vértices; el `.fbx` se sigue empaquetando como fuente opcional.

---

## Licencia y atribución

- Datos de mapas, trazados, edificios y rotondas: © colaboradores de **OpenStreetMap** (Overpass API y tiles OSM).
- Enrutado sobre carretera real: **OSRM** (perfil de conducción público).
- Elevación LiDAR 5 m, ortofoto aérea y nubes de puntos PNOA-LiDAR en España e Islas Canarias: © **Instituto Geográfico Nacional (IGN) / CNIG / PNOA-MA / IDEE** (CC-BY 4.0, servicios WCS `servicios.idee.es/wcs-inspire/mdt`, WMTS `ign.es/wmts/pnoa-ma` y Centro de Descargas `centrodedescargas.cnig.es`).
- Edificios y parcelas en España e Islas Canarias: © **Dirección General del Catastro (INSPIRE WFS)**.
- Imagen satelital de respaldo: **Esri World Imagery** (uso abierto/atribución según proveedor).
- Elevación de respaldo: **EU-DEM (25 m)**, **Open-Meteo** y **Open-Elevation** con fallback determinista offline.
