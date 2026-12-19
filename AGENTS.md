# AGENTS.md — Generador de tramos para Assetto Corsa

## Objetivo
Aplicación de escritorio local, gratuita y sin Docker que permite seleccionar una ruta punto a punto sobre un mapa abierto/satelital, descargar datos reales de trazado y elevación, generar una malla 3D conducible en Blender (modo headless) y empaquetar un `.zip` compatible con Assetto Corsa / Content Manager.

## Entorno y dependencias locales (sin Docker)
- **Requisitos del sistema:** Python 3.10+, Node.js 18+ (`npm`) y Blender instalado en local.
- **Ruta de Blender:** El backend buscará `blender` en el `PATH` del sistema o en la variable `BLENDER_PATH` definida en `backend/.env`.
- **Entorno Python:** Usar un entorno virtual aislado en `backend/.venv`.

## Stack obligatorio (coste 0 €)
- **Frontend (UI + Mapa):** React + Vite + Leaflet con capas gratuitas de OpenStreetMap y vista satelital abierta (ej. Esri World Imagery / ortofotos públicas con licencia abierta; NO usar Google Maps).
- **Backend local:** Python 3.10+ con FastAPI + Uvicorn (orquesta descargas, procesado GIS, ejecución de Blender en segundo plano y empaquetado `.zip`).
- **GIS y elevación:** OpenStreetMap (Overpass API) + APIs/fuentes abiertas de elevación, con suavizado de perfil longitudinal mediante splines (`scipy`).
- **Motor 3D:** Blender en modo headless (`blender --background --python ...`) para extruir la calzada, generar terreno perimetral, asignar UVs repetibles, materiales básicos y crear los empties obligatorios de Assetto Corsa.
- **Formato de salida:** Carpeta de circuito válida (`content/tracks/<slug>/`) comprimida en `.zip` con:
  - `ui/ui_track.json`
  - `data/surfaces.ini`
  - `map.png`
  - Modelo exportado (`.fbx` listo para ksEditor, más hook modular para integrar un exportador `.kn5` comunitario).

## Estructura del proyecto y arquitectura
- `frontend/` — Interfaz web con selector de ruta en mapa, parámetros del tramo y descarga.
- `backend/` — API FastAPI (`main.py`), pipeline GIS (`gis_pipeline.py`), empaquetador AC (`ac_packager.py`), `.env` y entorno virtual `.venv`.
- `blender_scripts/` — Script autónomo ejecutado por Blender (`generate_track.py`).
- `tests/` — Suite de pruebas automatizadas (`pytest`).

## Reglas de desarrollo y verificación
1. **Procesamiento asíncrono:** La generación 3D debe correr en segundo plano con seguimiento por estado (`POST /generate`, `GET /jobs/{id}`, `GET /jobs/{id}/download`).
2. **Resiliencia offline:** Incluir un modo de prueba/fallback determinista con un tramo de montaña de ejemplo para ejecutar tests y demostraciones sin depender de internet ni límites de API.
3. **Sin rutas hardcodeadas:** Usar rutas relativas o variables de configuración en `.env`.
4. **Alcance MVP:** Centrarse exclusivamente en tramos punto a punto (rally, montaña o *touge*). No implementar rotondas complejas, puentes ni tráfico IA en esta versión.
5. **Verificación obligatoria:** Ningún módulo se da por terminado sin pasar sus tests unitarios y de integración.