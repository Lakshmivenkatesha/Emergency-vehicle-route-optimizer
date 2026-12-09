"""Build a reproducible synthetic edge dataset, train and evaluate the RF model.

Usage (from backend): python train_travel_time_model.py [--max-edges 250000]
The target is generated from OSM speed estimates and synthetic congestion; it is
not measured traffic data.
"""

import argparse
import csv
import os
import random

import networkx as nx
import numpy as np
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.model_selection import train_test_split
import joblib

from travel_time_model import (
    FEATURE_COLUMNS, MODEL_DIR, MODEL_FILE,
    make_features, simulated_congestion,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRAPH_FILE = os.path.join(BASE_DIR, "data", "bengaluru.graphml")
DATASET_FILE = os.path.join(BASE_DIR, "datasets", "road_travel_time_synthetic.csv")


def collect_rows(graph, max_edges, seed):
    """Deterministically sample edges without retaining the full graph in memory."""
    rng = random.Random(seed)
    reservoir = []
    seen = 0
    for u, v, key, edge in graph.edges(keys=True, data=True):
        try:
            length = float(edge["length"])
            speed = float(edge["speed_kph"])
            if not np.isfinite(length) or not np.isfinite(speed) or length <= 0 or speed <= 0:
                continue
            highway = str(edge.get("highway", "other"))
            congestion = simulated_congestion(edge.get("osm_id", ""), highway, length, key)
            features = make_features(length, speed, highway, congestion)[0].tolist()
            # Generated target is a modeled scenario: estimated free-flow time
            # adjusted by synthetic congestion, never measured traffic.
            target_seconds = (length / (speed * 1000 / 3600)) / max(0.2, 1 - 0.68 * congestion)
            row = features + [target_seconds, highway]
        except (KeyError, TypeError, ValueError):
            continue
        seen += 1
        if len(reservoir) < max_edges:
            reservoir.append(row)
        else:
            index = rng.randrange(seen)
            if index < max_edges:
                reservoir[index] = row
    if not reservoir:
        raise ValueError("No valid road edges were available to create a dataset.")
    return reservoir, seen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--graph", default=GRAPH_FILE, help="Input GraphML road network")
    parser.add_argument("--dataset", default=DATASET_FILE, help="Output synthetic CSV dataset")
    parser.add_argument("--max-edges", type=int, default=250000, help="Maximum sampled edges")
    parser.add_argument("--seed", type=int, default=42, help="Sampling and split seed")
    parser.add_argument("--trees", type=int, default=120, help="Random Forest tree count")
    args = parser.parse_args()
    if args.max_edges < 20 or args.trees < 1:
        parser.error("--max-edges must be at least 20 and --trees must be positive")
    if not os.path.isfile(args.graph):
        raise FileNotFoundError(f"Road graph not found: {args.graph}")

    print(f"Loading road graph: {args.graph}")
    graph = nx.read_graphml(args.graph, force_multigraph=True)
    rows, eligible = collect_rows(graph, args.max_edges, args.seed)
    os.makedirs(os.path.dirname(os.path.abspath(args.dataset)), exist_ok=True)
    headers = FEATURE_COLUMNS + ["target_travel_time_seconds", "highway"]
    with open(args.dataset, "w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)
    print(f"Wrote {len(rows):,} synthetic samples ({eligible:,} eligible graph edges): {args.dataset}")

    values = np.asarray([row[:len(FEATURE_COLUMNS)] for row in rows], dtype=float)
    targets = np.asarray([row[-2] for row in rows], dtype=float)
    x_train, x_test, y_train, y_test = train_test_split(
        values, targets, test_size=0.2, random_state=args.seed
    )
    model = RandomForestRegressor(
        n_estimators=args.trees, random_state=args.seed, n_jobs=-1,
        min_samples_leaf=2, max_features=1.0,
    )
    print("Training RandomForestRegressor...")
    model.fit(x_train, y_train)
    predictions = model.predict(x_test)
    rmse = float(np.sqrt(mean_squared_error(y_test, predictions)))
    print(f"Held-out evaluation (synthetic labels): MAE={mean_absolute_error(y_test, predictions):.3f}s, RMSE={rmse:.3f}s, R2={r2_score(y_test, predictions):.4f}")
    os.makedirs(MODEL_DIR, exist_ok=True)
    joblib.dump(model, MODEL_FILE, compress=3)
    print(f"Saved model: {MODEL_FILE}")
    print("Evaluation measures fit to generated synthetic estimates, not real traffic accuracy.")


if __name__ == "__main__":
    main()
