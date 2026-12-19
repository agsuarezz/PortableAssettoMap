# PortableAssettoMap

Herramienta local, gratuita (coste 0 €) y sin Docker para generar **tramos punto a punto** (rally, montaña o *touge*) listos para **Assetto Corsa / Content Manager** a partir de un trazado real seleccionado sobre un mapa abierto.

Permite marcar y arrastrar waypoints sobre OpenStreetMap o vista satelital abierta (Esri World Imagery), **seguir automáticamente carreteras reales vía OSRM**, detectar **rotondas reales vía Overpass (`junction=roundabout`)** con ajuste circular de respaldo, suavizar el perfil longitudinal con splines (`scipy`), construir la malla 3D conducible en **Blender** (modo headless) —incluidas **rotondas 3D**— y exportar de forma **directa y automática un `.kn5` v5** con texturas procedurales embebidas dentro de un `.zip` que **se arrastra directamente a Content Manager**, sin pasos manuales en ksEditor.

> **Alcance:** Tramos punto a punto con seguimiento automático de carreteras y rotondas reales. El archivo `.fbx` se sigue incluyendo como fuente opcional si deseas editar manualmente la geometría en Blender o ksEditor.

---

## Arquitectura y estructura del proyecto

```text
PortableAssettoMap/
├── backend/
│   ├── __init__.py
│   ├── .env.example          # Plantilla de configuración local
│   ├── requirements.txt      # Dependencias Python (FastAPI, SciPy, Pillow, pytest...)
│   ├── models.py             # Esquemas Pydantic v2 de la API (incl. /route/preview y campos V2)
│   ├── gis_pipeline.py       # Routing OSRM, detección de rotondas Overpass/círculo, ENU, splines y demo offline
│   ├── ac_packager.py        # Empaquetado CM: .kn5, models.ini, map.png, surfaces.ini (incl. KERB), ui_track.json y .zip
│   └── main.py               # API FastAPI y ejecución asíncrona de trabajos en segundo plano
├── blender_scripts/
│   ├── generate_track.py     # Script headless de Blender (calzada, terreno, rotondas 3D, empties AC, FBX y KN5)
│   └── kn5_exporter.py       # Exportador binario directo KN5 v5 con texturas PNG procedurales embebidas
├── frontend/
│   ├── .env.example          # Plantilla con VITE_API_BASE_URL
│   ├── package.json          # React 18 + Vite + Leaflet (sin Google Maps)
│   └── src/                  # Mapa interactivo, routing en vivo, overlays de rotondas y seguimiento de trabajos
├── tests/                    # Suite automatizada con pytest (41 tests: GIS, routing, Blender/KN5, API y contratos)
└── AGENTS.md                 # Especificación del proyecto
```

---

## Requisitos previos

- **Python 3.10+** con `pip`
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

Resultado verificado: **`41 passed`** (incluye exportación real headless a `.kn5` v5 en Blender, geometría de rotondas, alineación de empties AC, routing/preview mockeado y offline, empaquetado Content Manager, contratos y escaneo de rutas hardcodeadas).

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

## Selección inteligente de rutas y rotondas en la UI

- **Seguimiento real de carreteras (OSRM):** al colocar puntos sobre el mapa, el frontend llama a `POST /route/preview` con *debounce* y actualiza en tiempo real la polilínea para ajustarse al trazado vial real.
- **Toggle *Seguir carreteras / Trazado libre*:** permite alternar entre ajuste automático por carretera (OSRM) y línea directa entre waypoints.
- **Marcadores arrastrables:** puedes recolocar cualquier waypoint arrastrándolo en el mapa para recalcular la ruta y las rotondas detectadas.
- **Detección y overlays interactivos de rotondas:** el backend consulta **Overpass API** buscando vías con `junction=roundabout` dentro del entorno de la ruta y aplica un ajuste circular de respaldo sobre los pasos de rotonda de OSRM si Overpass no responde. En el mapa se muestran anillos ámbar interactivos e insignias `↻` con el radio y nombre de cada rotonda, además de un resumen en el panel de control.

---

## Ejecución directa del script headless de Blender

Puedes probar o depurar la generación 3D de forma independiente usando un archivo `track_spec.json`:

```bash
blender --background --python blender_scripts/generate_track.py -- --input <track_spec.json> --output <output_dir>
```

El script genera automáticamente:
- **`<slug>.kn5` (v5)** binario directo mediante `blender_scripts/kn5_exporter.py` (con materiales `ksPerPixel` y texturas PNG procedurales 256×256 embebidas: `asphalt.png`, `asphalt_roundabout.png`, `grass.png`, `kerb.png`)
- **`<slug>.fbx`** opcional orientado para Blender/ksEditor (`axis_forward='-Z'`, `axis_up='Y'`, `FBX_SCALE_ALL`)
- **Mallas físicas con prefijo `1`:**
  - `1ROAD_asphalt` (calzada principal)
  - `1GRASS_terrain` (terreno/arcén perimetral, rebajado bajo el entorno de cada rotonda)
  - `1ROAD_roundabout_<i>` (anillo de asfalto de cada rotonda detectada)
  - `1KERB_island_<i>` (bordillo/piano perimetral biselado de la isleta)
  - `1GRASS_island_<i>` (isleta central de césped)
- **Empties obligatorios de Assetto Corsa con orientación verificada** (eje local `+Z` alineado con el sentido de avance del tramo y `+Y` hacia arriba):
  - `AC_START_0`, `AC_PIT_0`, `AC_HOTLAP_START_0`, `AC_TIME_0_L`, `AC_TIME_0_R`, `AC_TIME_1_L`, `AC_TIME_1_R`
- **`blender_export_info.json`** con metadatos de exportación, mallas de rotonda y estado de la exportación `.kn5` (`builtin_ok` por defecto)

---

## Endpoints de la API

| Método | Ruta | Descripción |
| :--- | :--- | :--- |
| `GET` | `/health` | Estado del servidor y disponibilidad/ruta de Blender (`blender_available`, `blender_path`). |
| `POST` | `/route/preview` | Ajusta waypoints a carreteras reales (OSRM), detecta rotondas (Overpass o ajuste circular de respaldo) y devuelve la polilínea, distancia, fuente y rotondas. |
| `POST` | `/generate` | Encola la generación asíncrona de un tramo (HTTP `202` con `job_id`). Acepta opcionalmente `snap_to_road`, `routed_points` y `roundabouts`. |
| `GET` | `/jobs/{job_id}` | Consulta progreso (`0`–`100`), estado (`queued`, `processing_gis`, `generating_3d`, `packaging`, `completed`, `failed`), métricas (`kn5_exported`, `roundabout_count`, etc.) y `download_url`. |
| `GET` | `/jobs/{job_id}/download` | Descarga el paquete `application/zip` listo para Content Manager una vez completado el trabajo. |

Ejemplo de cuerpo para `POST /route/preview`:

```json
{
  "waypoints": [
    { "lat": 40.7850, "lon": -4.0010 },
    { "lat": 40.7900, "lon": -3.9950 }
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
  "offline_demo": false
}
```

### Modo demo offline

Si no dispones de conexión a internet o quieres probar el flujo sin depender de APIs públicas (OSRM / Overpass / Open-Meteo / Open-Elevation):
- En la interfaz web, pulsa **"Cargar tramo demo (offline)"** o activa el checkbox de modo offline.
- En la API, envía `"offline_demo": true` en `POST /route/preview` o `POST /generate` (no requiere pasar coordenadas; utiliza un trazado determinista de montaña de ~2 km con la rotonda de ejemplo `Rotonda Sierra` y una curva de elevación sintética suave).

---

## Cómo usar el `.zip` en Assetto Corsa / Content Manager

El archivo `.zip` contiene la estructura estándar `content/tracks/<slug>/`:

```text
content/tracks/<slug>/
├── <slug>.kn5             # Modelo binario KN5 v5 listo para jugar (texturas embebidas)
├── models.ini             # Manifiesto [MODEL_0] apuntando a <slug>.kn5
├── <slug>.fbx             # Archivo fuente opcional para edición manual en Blender o ksEditor
├── map.png                # Minimapa cenital sobre fondo transparente (incluye rotondas)
├── README_KSEDITOR.txt    # Instrucciones rápidas de instalación en español
├── data/
│   ├── map.ini            # Escala y offsets sincronizados con map.png
│   └── surfaces.ini       # Superficies físicas (KEY=ROAD, KEY=GRASS y KEY=KERB)
└── ui/
    ├── ui_track.json      # Metadatos del tramo para Content Manager (etiqueta roundabout si aplica)
    ├── preview.png        # Imagen de vista previa (1022x575, "Listo para Content Manager (.kn5)")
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
- Texturas PNG 256×256 procedurales sin costuras embebidas directamente en el `.kn5`: `asphalt.png`, `asphalt_roundabout.png`, `grass.png`, `kerb.png`.
- Materiales `ksPerPixel` (`ROAD_asphalt`, `ROAD_roundabout`, `GRASS_terrain`, `KERB_roundabout`) y división automática de mallas por debajo de 65.535 vértices.
- Superficie física `KEY=KERB` incluida en `data/surfaces.ini` para las isletas/bordillos de rotondas (`1KERB_island_<i>`).
- El `.fbx` se sigue generando y empaquetando como fuente opcional por si deseas retocar el tramo manualmente en Blender o ksEditor.

---

## Licencia y atribución

- Datos de mapas, trazados y rotondas: © colaboradores de **OpenStreetMap** (Overpass API y tiles OSM).
- Enrutado sobre carretera real: **OSRM** (perfil de conducción público).
- Imagen satelital: **Esri World Imagery** (uso abierto/atribución según proveedor).
- Elevación: APIs públicas abiertas (**Open-Meteo** / **Open-Elevation**) con fallback determinista offline.
