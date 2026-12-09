"""Random Forest travel-time estimates using OSM attributes and synthetic congestion.

These predictions are project estimates, not observations or live traffic data.
"""

import hashlib
import os

import numpy as np

MODEL_DIR = os.path.join(os.path.dirname(__file__), "artifacts")
MODEL_FILE = os.path.join(MODEL_DIR, "travel_time_rf.joblib")
FEATURE_COLUMNS = ["length_m", "speed_kph", "highway_code", "road_type_code", "congestion_level"]
HIGHWAY_TYPES = [
    "motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link",
    "secondary", "secondary_link", "tertiary", "tertiary_link", "unclassified",
    "residential", "living_street", "service", "road", "other",
]
ROAD_TYPES = ["limited_access", "arterial", "collector", "local", "service", "other"]


def highway_code(highway):
    try:
        return HIGHWAY_TYPES.index(str(highway).lower())
    except ValueError:
        return HIGHWAY_TYPES.index("other")


def road_type_code(highway):
    highway = str(highway).lower()
    if highway in ("motorway", "motorway_link"):
        road_type = "limited_access"
    elif highway in ("trunk", "trunk_link", "primary", "primary_link"):
        road_type = "arterial"
    elif highway in ("secondary", "secondary_link", "tertiary", "tertiary_link"):
        road_type = "collector"
    elif highway == "service":
        road_type = "service"
    elif highway in ("unclassified", "residential", "living_street", "road"):
        road_type = "local"
    else:
        road_type = "other"
    return ROAD_TYPES.index(road_type)


def simulated_congestion(osm_id, highway, length_m, edge_key=0):
    """Return a stable 0..0.8 synthetic congestion level for reproducibility."""
    seed = f"{osm_id}|{highway}|{round(float(length_m), 2)}|{edge_key}".encode("utf-8")
    value = int(hashlib.sha256(seed).hexdigest()[:8], 16) / 0xFFFFFFFF
    # More dense local streets get a modestly higher simulated baseline.
    baseline = 0.12 if highway in ("motorway", "trunk") else 0.24
    return min(0.8, round(baseline + value * 0.44, 4))


def make_features(length_m, speed_kph, highway, congestion_level):
    values = [length_m, speed_kph, highway_code(highway), road_type_code(highway), congestion_level]
    result = np.asarray(values, dtype=float).reshape(1, -1)
    if not np.isfinite(result).all() or length_m <= 0 or speed_kph <= 0:
        raise ValueError("Road length and speed must be finite positive values.")
    if not 0 <= congestion_level <= 0.8:
        raise ValueError("Congestion level must be between 0 and 0.8.")
    return result


def load_model(path=MODEL_FILE):
    """Load a trained joblib model, or return None when no artifact exists."""
    if not os.path.isfile(path):
        return None
    import joblib
    return joblib.load(path)


def predict_travel_time(model, length_m, speed_kph, highway, congestion_level):
    """Predict edge travel time in seconds; model is a fitted sklearn regressor."""
    if model is None:
        raise ValueError("A trained travel-time model is required.")
    prediction = float(model.predict(make_features(length_m, speed_kph, highway, congestion_level))[0])
    if not np.isfinite(prediction) or prediction <= 0:
        raise ValueError("The model returned an invalid travel-time prediction.")
    return prediction
