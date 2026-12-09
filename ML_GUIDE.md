# Random Forest travel-time estimates

The route backend can use a `RandomForestRegressor` to estimate edge travel times and use those costs when finding a route. Dijkstra and A* remain available. If no trained model artifact is present, both algorithms continue to use the existing `travel_time` values from the GraphML network.

## Data meaning

The road attributes (length, road class, and speed) come from the local OSM-derived graph. Where OSM provides no max speed, `build_graph.py` assigns a default speed estimate by road class. The training script creates a **synthetic congestion level** and generates the target travel time using the estimated free-flow time adjusted by that synthetic level. These are not real traffic observations, historical travel times, or live traffic conditions. The reported evaluation metrics describe how well the model fits a held-out portion of those generated synthetic labels; they do not measure real-world accuracy.

At runtime the same deterministic congestion simulation is applied to each edge. The API reports whether route time comes from the Random Forest plus simulated congestion or from the original OSM speed estimate, and always sets `prediction_is_real_traffic` to `false`.

## Install and train

From the repository root, activate your Python environment and install backend requirements:

```powershell
python -m pip install -r backend/requirements.txt
```

The GraphML file at `data/bengaluru.graphml` must exist. Generate the reproducible CSV dataset, evaluate the model on a held-out split, and save the model artifact:

```powershell
cd backend
python train_travel_time_model.py
```

This writes `datasets/road_travel_time_synthetic.csv` and `backend/artifacts/travel_time_rf.joblib`. By default, it samples up to 250,000 road edges. For a smaller/faster run:

```powershell
python train_travel_time_model.py --max-edges 50000 --trees 80
```

The CSV is generated from the graph each time and is not committed as a large generated file. The script prints MAE, RMSE, and R² on held-out **synthetic** labels.

## Run the backend and frontend

Start Flask from the repository root (it loads the existing graph and automatically loads the model artifact if present):

```powershell
python backend/app.py
```

In a second terminal:

```powershell
cd frontend
npm install
npm run dev
```

Check `http://127.0.0.1:5000/api/health` for `travel_time_model_loaded`. A value of `false` means routing remains operational with the existing estimated speed weights. Route responses include `travel_time_basis`, `traffic_data_type`, and `prediction_is_real_traffic` so clients can describe the estimate accurately.

## Simulate incidents and reroute

On the map, choose an event type (congestion, accident, or roadblock), choose Low, Medium, or High, select **Place event on map**, then click near the affected road. The event appears in the active-event list and, when start and destination are set, the route is recalculated automatically. Add up to 20 events; choose Dijkstra or A* to compare algorithms. The backend snaps each event to the nearest road segment (up to 500 m), computes the baseline route, then runs the selected algorithm again using event-adjusted edge costs. Congestion and accidents multiply that segment's estimated/predicted time; a roadblock removes that physical segment in both directions for that request. Events are request-scoped and do not modify the loaded graph.

The result shows the original and updated paths on separate side-by-side maps, with times, distance, time difference, and the reason for rerouting. **Reset simulation** removes all event effects and recalculates the baseline route. Incident effects are simulated values configured in the UI; they do not represent live traffic.
