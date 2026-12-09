# Emergency Vehicle Route Optimization

A Bengaluru-focused web application for exploring emergency vehicle routes on an OpenStreetMap-derived road network. The Flask backend calculates routes and can account for simulated incidents and optional TomTom live traffic. The React frontend displays routes and incidents on an interactive map.

## Features

- Route calculation with Dijkstra and A*.
- Interactive Leaflet map for choosing start and destination points.
- Location search through the backend geocoder.
- Simulated congestion, accidents, and roadblocks, with route recalculation.
- Optional TomTom traffic flow and incident data when an API key is configured.
- Optional Random Forest travel-time estimates. The included training workflow uses synthetic labels, not observed traffic; these predictions are not real traffic measurements.
- Health endpoint at `http://127.0.0.1:5000/api/health`.

## Technologies

- **Frontend:** React, Vite, Axios, Leaflet, React Leaflet.
- **Backend:** Python, Flask, NetworkX, SciPy KDTree, NumPy, OSMnx, Fiona, Shapely, scikit-learn.
- **Road data:** OpenStreetMap (OSM).

## Prerequisites

- Python 3.10 or newer (the backend dependencies include compiled geospatial packages; use a supported Python version for their available wheels).
- Node.js and npm.
- The Bengaluru GraphML road network at `data/bengaluru.graphml`.

## Bengaluru GraphML file

The GraphML file is a large local data artifact (about 631 MiB) and is intentionally excluded from ordinary Git tracking. Obtain the project’s Bengaluru network file from your project data source or generate it from compatible Bengaluru OSM data.

The backend expects the result at:

```text
data/bengaluru.graphml
```

The existing builder, `backend/build_graph.py`, reads a GeoPackage roads layer named `lines` from:

```text
data/bengaluru.osm.pbf/planet_77.396,12.793_77.954,13.207.gpkg
```

Place a compatible extract at that path before using the builder. The builder writes `data/bengaluru.graphml`; back up any existing graph first because running the builder replaces that output. Do not commit large OSM extracts or the generated GraphML. Follow OpenStreetMap attribution and licensing requirements for any OSM-derived data you distribute.

## Environment variables

Copy `.env.example` to `backend/.env` and replace the TomTom placeholder only if live traffic is needed. The backend loads `backend/.env`; a process-level `TOMTOM_API_KEY` also works. Without a key, routing and simulated incidents remain available, but live traffic is unavailable.

| Variable | Purpose |
| --- | --- |
| `TOMTOM_API_KEY` | Optional TomTom key for live traffic features. |
| `VITE_API_BASE_URL` | Optional frontend backend URL; defaults to `http://127.0.0.1:5000`. Set in `frontend/.env.local` if needed. |
| `VITE_TRAFFIC_REFRESH_SECONDS` | Optional frontend traffic refresh interval; defaults to 60 seconds. |
| `TOMTOM_FLOW_MONTHLY_BUDGET`, `TOMTOM_INCIDENT_MONTHLY_BUDGET` | Optional request budgets. |
| `TOMTOM_FLOW_MIN_INTERVAL_SECONDS`, `TOMTOM_INCIDENT_MIN_INTERVAL_SECONDS` | Optional minimum request intervals. |
| `TOMTOM_FLOW_CACHE_TTL_SECONDS`, `TOMTOM_INCIDENT_CACHE_TTL_SECONDS` | Optional traffic cache durations. |
| `TOMTOM_FLOW_SAMPLE_SPACING_M`, `TOMTOM_FLOW_MAX_SAMPLES` | Optional flow sampling controls. |

Never commit real `.env` files or API keys. `.env.example` contains placeholders and is safe to copy as a starting point.

## Backend setup

From the project root, create and activate a virtual environment, then install dependencies:

```powershell
py -m venv backend/venv
backend/venv/Scripts/Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r backend/requirements.txt
```

Confirm `data/bengaluru.graphml` is in place, then start Flask from the project root:

```powershell
python backend/app.py
```

The backend uses port `5000` by default. Check `http://127.0.0.1:5000/api/health` to confirm it started.

## Frontend setup

In a second terminal:

```powershell
cd frontend
npm install
npm run dev
```

Open the local URL printed by Vite (usually `http://localhost:5173`). The frontend defaults to the backend at `http://127.0.0.1:5000`.

For a production bundle, run `npm run build` from `frontend`; output is written to `frontend/dist/` and is ignored by Git.

## Optional travel-time model

The model workflow is described in [ML_GUIDE.md](ML_GUIDE.md). It can create `datasets/road_travel_time_synthetic.csv` and `backend/artifacts/travel_time_rf.joblib`; these generated data/model artifacts are excluded from Git. Training labels are synthetic and must not be interpreted as measured traffic.
