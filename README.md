# PortableAssettoMap

Herramienta local, gratuita (coste 0 €) y sin Docker para generar **tramos punto a punto** (rally, montaña o *touge*) compatibles con **Assetto Corsa / Content Manager** a partir de un trazado real seleccionado sobre un mapa abierto.

Permite marcar waypoints en OpenStreetMap o vista satelital abierta (Esri World Imagery), obtener datos reales de carretera y elevación, suavizar el perfil longitudinal con splines (`scipy`), generar una malla 3D conducible en **Blender** (modo headless) y empaquetar un archivo `.zip` listo para pasar por **ksEditor**.

> **Alcance MVP:** Tramos punto a punto. No incluye rotondas complejas, puentes ni tráfico IA en esta versión.

---

## Arquitectura y estructura del proyecto

```text
PortableAssettoMap/
├── backend/
│   ├── __init__.py
│   ├── .env.example          # Plantilla de configuración local
│   ├── requirements.txt      # Dependencias Python (FastAPI, SciPy, Pillow, pytest...)
│   ├── models.py             # Esquemas Pydantic v2 de la API
│   ├── gis_pipeline.py       # Proyección ENU, Overpass/elevación, splines y modo demo offline
│   ├── ac_packager.py        # Generación de map.png, map.ini, surfaces.ini, ui_track.json y .zip
│   └── main.py               # API FastAPI y ejecución asíncrona de trabajos en segundo plano
├── blender_scripts/
│   └── generate_track.py     # Script headless de Blender (malla 3D, UVs, empties AC, export FBX)
├── frontend/
│   ├── .env.example          # Plantilla con VITE_API_BASE_URL
│   ├── package.json          # React 18 + Vite + Leaflet (sin Google Maps)
│   └── src/                  # Mapa interactivo, panel de control y seguimiento de trabajos
├── tests/                    # Suite automatizada con pytest (unitarios, Blender, API y contratos)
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

- `BLENDER_PATH`: ruta opcional al ejecutable de Blender (por ejemplo `C:\Program Files\Blender Foundation\Blender X.Y\blender.exe` en Windows o `/usr/bin/blender` en Linux). Si se deja vacía, el backend busca `blender` en el `PATH` del sistema.
- `JOBS_DIR`: carpeta donde se almacenan los artefactos temporales y `.zip` generados (relativa a `backend/` si no es absoluta).
- `API_HOST` / `API_PORT`: dirección y puerto de escucha de Uvicorn.
- `AC_KN5_EXPORTER_SCRIPT`: ruta opcional a un script exportador `.kn5` comunitario (ver sección *Hook opcional KN5*).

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

## Ejecución directa del script headless de Blender

Puedes probar o depurar la generación 3D de forma independiente usando un archivo `track_spec.json`:

```bash
blender --background --python blender_scripts/generate_track.py -- --input <track_spec.json> --output <output_dir>
```

El script genera:
- `<slug>.fbx` orientado para ksEditor (`axis_forward='-Z'`, `axis_up='Y'`, `FBX_SCALE_ALL`)
- Malla física de calzada **`1ROAD_asphalt`** y terreno/arcén perimetral **`1GRASS_terrain`** con `UVMap` repetible y materiales Principled BSDF
- Empties obligatorios de Assetto Corsa: `AC_START_0`, `AC_PIT_0`, `AC_TIME_0_L`, `AC_TIME_0_R`, `AC_TIME_1_L`, `AC_TIME_1_R`
- `blender_export_info.json` con metadatos de exportación y estado del hook `.kn5`

---

## Endpoints de la API

| Método | Ruta | Descripción |
| :--- | :--- | :--- |
| `GET` | `/health` | Estado del servidor y disponibilidad/ruta de Blender (`blender_available`, `blender_path`). |
| `POST` | `/generate` | Encola la generación asíncrona de un tramo (HTTP `202` con `job_id`). |
| `GET` | `/jobs/{job_id}` | Consulta progreso (`0`–`100`), estado (`queued`, `processing_gis`, `generating_3d`, `packaging`, `completed`, `failed`), métricas y `download_url`. |
| `GET` | `/jobs/{job_id}/download` | Descarga el paquete `application/zip` una vez completado el trabajo. |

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
  "offline_demo": false
}
```

### Modo demo offline

Si no dispones de conexión a internet o quieres probar el flujo sin límites de APIs públicas (Overpass / Open-Meteo / Open-Elevation):
- En la interfaz web, pulsa **"Cargar tramo demo (offline)"** o activa el checkbox de modo offline.
- En la API, envía `"offline_demo": true` (no requiere pasar `points`; utiliza un trazado determinista de montaña de ~2 km en la Sierra de Guadarrama y curva de elevación sintética suave).

---

## Cómo usar el `.zip` en Assetto Corsa / Content Manager

El archivo `.zip` contiene la estructura estándar `content/tracks/<slug>/`:

```text
content/tracks/<slug>/
├── <slug>.fbx             # Malla 3D lista para abrir en ksEditor
├── map.png                # Minimapa cenital sobre fondo transparente
├── README_KSEDITOR.txt    # Instrucciones rápidas en español
├── data/
│   ├── map.ini            # Escala y offsets sincronizados con map.png
│   └── surfaces.ini       # Superficies físicas (ROAD y GRASS)
└── ui/
    ├── ui_track.json      # Metadatos del tramo para Content Manager
    ├── preview.png        # Imagen de vista previa (1022x575)
    └── outline.png        # Silueta blanca del trazado (512x512)
```

### Pasos en ksEditor (exportar a `.kn5`)

1. Descomprime el `.zip` en una carpeta temporal o en la carpeta de instalación de Assetto Corsa.
2. Abre **`<slug>.fbx`** en **ksEditor**.
3. Verifica que las mallas físicas conservan el prefijo `1` (`1ROAD_asphalt`, `1GRASS_terrain`) y que los empties (`AC_START_0`, `AC_PIT_0`, `AC_TIME_0_L`, `AC_TIME_0_R`, `AC_TIME_1_L`, `AC_TIME_1_R`) están presentes sobre la calzada.
4. Ajusta shaders/texturas si deseas mayor detalle visual (por ejemplo, asfalto y césped con texturas reales).
5. Exporta el modelo como **`<slug>.kn5`** dentro de `content/tracks/<slug>/` (`File → Save KN5`).
6. Copia la carpeta `content/tracks/<slug>/` dentro de tu instalación de Assetto Corsa y ábrelo desde **Content Manager**.

### Hook modular opcional para exportación `.kn5`

`blender_scripts/generate_track.py` incluye la función `export_kn5_hook(output_dir, slug, spec)` para integrar exportadores comunitarios sin modificar el pipeline principal:

- Si defines `AC_KN5_EXPORTER_SCRIPT` en `backend/.env` apuntando a un script Python válido, el hook lo detecta e invoca.
- Si tienes instalado el addon de Blender **`io_scene_kn5`**, el hook queda preparado para utilizarlo.
- Si no hay ningún exportador `.kn5` configurado, la generación termina correctamente en estado `skipped` dejando el `.fbx` listo para **ksEditor**.

---

## Licencia y atribución

- Datos de mapas y trazados: © colaboradores de **OpenStreetMap** (Overpass API y tiles OSM).
- Imagen satelital: **Esri World Imagery** (uso abierto/atribución según proveedor).
- Elevación: APIs públicas abiertas (**Open-Meteo** / **Open-Elevation**) con fallback determinista offline.
