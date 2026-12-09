
import atexit
import ctypes
import hashlib
import os
from pathlib import Path
from dotenv import load_dotenv

# Load backend/.env before importing modules that read environment variables.
BACKEND_ENV_FILE = Path(__file__).resolve().with_name(".env")
VENV_ENV_FILE = Path(__file__).resolve().parent / "venv" / ".env"
PROCESS_TOMTOM_API_KEY = os.environ.get("TOMTOM_API_KEY")
load_dotenv(dotenv_path=BACKEND_ENV_FILE, override=False)
# A key maintained in the active backend environment takes precedence over a
# stale backend/.env value; an explicitly injected process key remains highest.
if not PROCESS_TOMTOM_API_KEY:
    load_dotenv(dotenv_path=VENV_ENV_FILE, override=True)

import math
import logging
import json
import time
from urllib.parse import urlencode
from urllib.request import Request as UrlRequest, urlopen
from itertools import islice

import networkx as nx
from scipy.spatial import KDTree
import numpy as np

from travel_time_model import (
    load_model,
    make_features,
    simulated_congestion,
)
import tomtom_traffic

from flask import Flask, request, jsonify
from flask_cors import CORS


# ==========================================
# CONFIGURATION
# ==========================================

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

GRAPH_FILE = os.path.join(
    BASE_DIR,
    "data",
    "bengaluru.graphml"
)

app = Flask(__name__)
CORS(app)

logging.basicConfig(level=logging.INFO)
TOMTOM_API_KEY_CONFIGURED = bool(os.getenv("TOMTOM_API_KEY", "").strip())
logging.info("TomTom Traffic API key configured: %s", TOMTOM_API_KEY_CONFIGURED)
atexit.register(logging.info, "Emergency route backend shutting down")

# Global variables
G = None
GRAPH_EDGE_COUNT = None
NODE_IDS = []
NODE_TREE = None
TRAVEL_TIME_MODEL = None
PREDICTION_ACTIVE = False
ACTIVE_ROUTE_CONTEXT = None

TRAFFIC_LEVEL_MULTIPLIERS = {
    "congestion": {"low": 1.25, "medium": 1.6, "high": 2.2},
    "accident": {"low": 1.5, "medium": 2.2, "high": 3.25},
}
MAX_TRAFFIC_EVENTS = 20
GEOCODER_CACHE = {}
GEOCODER_CACHE_TTL_SECONDS = 3600
BENGALURU_BOUNDS = (77.396, 12.793, 77.954, 13.207)


def attach_predicted_edge_times(graph, model):
    """Attach model-estimated edge costs in batches; leaves original costs intact."""
    batch_size = 50000
    prediction_fallbacks = 0
    prediction_fallback_errors = 0
    edge_iterator = iter(graph.edges(keys=True, data=True))
    while True:
        batch = list(islice(edge_iterator, batch_size))
        if not batch:
            break
        features = []
        valid_edges = []
        for u, v, key, edge in batch:
            try:
                length = float(edge["length"])
                speed = float(edge.get("speed_kph", 0))
                highway = str(edge.get("highway", "other"))
                congestion = simulated_congestion(edge.get("osm_id", ""), highway, length, key)
                features.append(make_features(length, speed, highway, congestion)[0])
                valid_edges.append((u, v, key))
            except (KeyError, TypeError, ValueError):
                # Keep routing weights complete if any individual OSM record is malformed.
                try:
                    edge["predicted_travel_time"] = float(edge["travel_time"])
                except (KeyError, TypeError, ValueError):
                    prediction_fallback_errors += 1
                prediction_fallbacks += 1
                continue
        if not features:
            continue
        predictions = model.predict(np.asarray(features, dtype=float))
        for edge_ref, prediction in zip(valid_edges, predictions):
            prediction = float(prediction)
            if math.isfinite(prediction) and prediction > 0:
                u, v, key = edge_ref
                graph[u][v][key]["predicted_travel_time"] = prediction
            else:
                u, v, key = edge_ref
                graph[u][v][key]["predicted_travel_time"] = float(graph[u][v][key]["travel_time"])
    if prediction_fallbacks:
        logging.warning(
            "Travel-time prediction used OSM fallback for %d edges; %d lacked a usable fallback weight",
            prediction_fallbacks, prediction_fallback_errors,
        )


def route_identifier(source, destination, algorithm, route_nodes):
    identity = json.dumps(
        {"source": source, "destination": destination, "algorithm": algorithm, "route_nodes": list(route_nodes)},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(identity).hexdigest()[:16]


# ==========================================
# HAVERSINE DISTANCE
# ==========================================

def haversine(lat1, lon1, lat2, lon2):

    R = 6371000

    p1 = math.radians(lat1)
    p2 = math.radians(lat2)

    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)

    a = (
        math.sin(dp / 2) ** 2
        + math.cos(p1) * math.cos(p2)
        * math.sin(dl / 2) ** 2
    )

    return 2 * R * math.atan2(
        math.sqrt(a),
        math.sqrt(1 - a)
    )


def startup_memory_snapshot_mb():
    """Return best-effort process/system memory diagnostics without graph scans."""
    try:
        if os.name == "nt":
            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatusEx()
            status.dwLength = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                snapshot = {
                    "total_ram_mb": round(status.ullTotalPhys / (1024 * 1024)),
                    "available_ram_mb": round(status.ullAvailPhys / (1024 * 1024)),
                }
                class ProcessMemoryCounters(ctypes.Structure):
                    _fields_ = [
                        ("cb", ctypes.c_ulong),
                        ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t),
                    ]

                counters = ProcessMemoryCounters()
                counters.cb = ctypes.sizeof(counters)
                get_current_process = ctypes.windll.kernel32.GetCurrentProcess
                get_current_process.restype = ctypes.c_void_p
                get_process_memory = ctypes.windll.psapi.GetProcessMemoryInfo
                get_process_memory.argtypes = [
                    ctypes.c_void_p, ctypes.POINTER(ProcessMemoryCounters), ctypes.c_ulong,
                ]
                get_process_memory.restype = ctypes.c_int
                if get_process_memory(
                    get_current_process(),
                    ctypes.byref(counters), counters.cb,
                ):
                    snapshot["process_working_set_mb"] = round(
                        counters.WorkingSetSize / (1024 * 1024)
                    )
                return snapshot
        else:
            with open("/proc/self/status", encoding="ascii") as proc_status:
                values = {}
                for line in proc_status:
                    if line.startswith(("VmRSS:", "VmHWM:")):
                        key, value, _unit = line.split()
                        values[key.rstrip(":").lower() + "_mb"] = round(int(value) / 1024)
            return values
    except (OSError, AttributeError, ValueError, TypeError):
        logging.debug("Startup memory snapshot unavailable", exc_info=True)
    return {}


# ==========================================
# LOAD ROAD NETWORK AND KDTree
# ==========================================

def load_graph():

    global G, NODE_IDS, NODE_TREE, TRAVEL_TIME_MODEL, PREDICTION_ACTIVE, GRAPH_EDGE_COUNT

    if not os.path.exists(GRAPH_FILE):
        raise FileNotFoundError(
            f"Graph file not found: {GRAPH_FILE}"
        )

    graph_file_size_mb = os.path.getsize(GRAPH_FILE) / (1024 * 1024)
    load_started = time.perf_counter()
    parse_memory_before = startup_memory_snapshot_mb()
    logging.info(
        "Startup GraphML parse start pid=%d file_mb=%.1f memory=%s",
        os.getpid(), graph_file_size_mb, parse_memory_before,
    )

    try:
        loaded_graph = nx.read_graphml(
            GRAPH_FILE,
            force_multigraph=True
        )
    except Exception:
        logging.exception(
            "Startup GraphML parse failed after %.1fs pid=%d memory_after=%s",
            time.perf_counter() - load_started, os.getpid(), startup_memory_snapshot_mb(),
        )
        raise

    graph_load_seconds = time.perf_counter() - load_started

    parse_memory_after = startup_memory_snapshot_mb()
    logging.info(
        "Startup GraphML parse done seconds=%.1f nodes=%d memory_before=%s memory_after=%s",
        graph_load_seconds, loaded_graph.number_of_nodes(), parse_memory_before, parse_memory_after,
    )

    extraction_started = time.perf_counter()
    extraction_memory_before = startup_memory_snapshot_mb()
    node_ids = list(loaded_graph.nodes())

    node_coordinates = [
        (
            float(loaded_graph.nodes[node]["x"]),
            float(loaded_graph.nodes[node]["y"])
        )
        for node in node_ids
    ]
    extraction_seconds = time.perf_counter() - extraction_started
    extraction_memory_after = startup_memory_snapshot_mb()
    logging.info(
        "Startup coordinate extraction done seconds=%.1f nodes=%d memory_before=%s memory_after=%s",
        extraction_seconds, len(node_ids), extraction_memory_before, extraction_memory_after,
    )

    index_started = time.perf_counter()
    index_memory_before = startup_memory_snapshot_mb()
    node_tree = KDTree(node_coordinates)
    index_seconds = time.perf_counter() - index_started
    index_memory_after = startup_memory_snapshot_mb()
    logging.info(
        "Startup KDTree construction done seconds=%.1f nodes=%d memory_before=%s memory_after=%s",
        index_seconds, len(node_ids), index_memory_before, index_memory_after,
    )

    model = None
    prediction_active = False
    try:
        model = load_model()
        if model is not None:
            logging.warning("Random Forest artifact loaded but excluded from routing: its training targets are synthetic, not observed traffic.")
        else:
            logging.warning("No trained travel-time model found; using existing estimated travel_time weights.")
    except Exception:
        logging.exception("Could not initialize travel-time model; using existing estimated weights.")
        model = None

    # Assign globals after successful construction
    G = loaded_graph
    GRAPH_EDGE_COUNT = None
    NODE_IDS = node_ids
    NODE_TREE = node_tree
    TRAVEL_TIME_MODEL = model
    PREDICTION_ACTIVE = prediction_active

    logging.info(
        "Bengaluru road network ready pid=%d total_startup_seconds=%.1f nodes=%d",
        os.getpid(), time.perf_counter() - load_started, loaded_graph.number_of_nodes(),
    )


# ==========================================
# GET GRAPH
# ==========================================

def get_graph():

    graph = G

    if graph is None:
        raise RuntimeError("Road network is not loaded.")

    return graph


# ==========================================
# FIND NEAREST NODE
# ==========================================

def find_nearest_node(longitude, latitude):

    if NODE_TREE is None or not NODE_IDS:
        raise RuntimeError("KDTree is not initialized.")

    _, index = NODE_TREE.query(
        [longitude, latitude]
    )

    return NODE_IDS[int(index)]


MAX_ROUTE_SNAP_DISTANCE_M = 1000


def nearest_node_with_distance(longitude, latitude):
    """Return the nearest OSM node and its true ground distance from a point."""
    node = find_nearest_node(longitude, latitude)
    attrs = get_graph().nodes[node]
    distance = haversine(latitude, longitude, float(attrs["y"]), float(attrs["x"]))
    return node, distance


def diagnose_unreachable(graph, source_node, destination_node):
    """Classify a failed directed route without computing whole-graph components."""
    try:
        if nx.has_path(graph, destination_node, source_node):
            return "directionality", "A directed route exists in the reverse direction; one-way roads prevent travel in the requested direction."
    except nx.NodeNotFound:
        return "node_missing", "A snapped road node is missing from the loaded graph."
    return "connectivity", "The snapped road nodes are in disconnected graph components."


def edge_signature(u, v, edge):
    """Identify the physical OSM segment, shared by its forward/reverse edges."""
    endpoints = tuple(sorted((str(u), str(v))))
    return str(edge.get("osm_id", "")), endpoints


def point_to_segment_distance_m(lon, lat, x1, y1, x2, y2):
    """Approximate local meter distance from a point to a lon/lat segment."""
    meters_per_lat = 111320.0
    meters_per_lon = 111320.0 * math.cos(math.radians(lat))
    px, py = (lon * meters_per_lon, lat * meters_per_lat)
    ax, ay = (x1 * meters_per_lon, y1 * meters_per_lat)
    bx, by = (x2 * meters_per_lon, y2 * meters_per_lat)
    dx, dy = bx - ax, by - ay
    length_squared = dx * dx + dy * dy
    fraction = 0.0 if length_squared == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_squared))
    return math.hypot(px - (ax + fraction * dx), py - (ay + fraction * dy))


def locate_affected_segment(graph, longitude, latitude):
    """Snap to the nearest segment incident to the nearest graph node."""
    nearest_node = find_nearest_node(longitude, latitude)
    candidates = {}
    invalid_candidate_count = 0
    incident = list(graph.out_edges(nearest_node, keys=True, data=True))
    incident.extend(graph.in_edges(nearest_node, keys=True, data=True))
    for u, v, _key, edge in incident:
        try:
            first = graph.nodes[u]
            second = graph.nodes[v]
            distance = point_to_segment_distance_m(
                longitude, latitude,
                float(first["x"]), float(first["y"]),
                float(second["x"]), float(second["y"]),
            )
            signature = edge_signature(u, v, edge)
            previous = candidates.get(signature)
            if previous is None or distance < previous["distance_m"]:
                candidates[signature] = {
                    "signature": signature,
                    "distance_m": distance,
                    "road_name": str(edge.get("name") or edge.get("highway") or "Unnamed road"),
                    "highway": str(edge.get("highway", "unknown")),
                    "length_m": float(edge.get("length", 0)),
                }
        except (KeyError, TypeError, ValueError):
            invalid_candidate_count += 1
            continue
    if invalid_candidate_count:
        logging.debug("Traffic event snapping skipped %d incident edges with invalid data", invalid_candidate_count)
    if not candidates:
        raise ValueError("No road segment could be identified near this traffic event.")
    selected = min(candidates.values(), key=lambda candidate: candidate["distance_m"])
    if selected["distance_m"] > 500:
        raise ValueError("Traffic event is too far from a mapped road (maximum snap distance is 500 m).")
    return selected


def validate_traffic_events(raw_events):
    if raw_events is None:
        return []
    if not isinstance(raw_events, list):
        raise ValueError("traffic_events must be a list.")
    if len(raw_events) > MAX_TRAFFIC_EVENTS:
        raise ValueError(f"A maximum of {MAX_TRAFFIC_EVENTS} traffic events is supported per route request.")
    events = []
    for index, event in enumerate(raw_events):
        if not isinstance(event, dict):
            raise ValueError(f"Traffic event {index + 1} must be an object.")
        event_type = str(event.get("type", "")).lower()
        if event_type not in ("congestion", "accident", "roadblock"):
            raise ValueError(f"Traffic event {index + 1} type must be congestion, accident or roadblock.")
        location = event.get("location")
        if not isinstance(location, (list, tuple)) or len(location) != 2:
            raise ValueError(f"Traffic event {index + 1} location must be [latitude, longitude].")
        try:
            lat, lon = map(float, location)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"Traffic event {index + 1} coordinates must be numeric.")
        if not math.isfinite(lat) or not math.isfinite(lon) or not -90 <= lat <= 90 or not -180 <= lon <= 180:
            raise ValueError(f"Traffic event {index + 1} coordinates are invalid.")
        level = str(event.get("level", "medium")).lower()
        if level not in ("low", "medium", "high"):
            raise ValueError(f"Traffic event {index + 1} level must be Low, Medium or High.")
        events.append({"type": event_type, "level": level, "location": [lat, lon]})
    return events


def directed_edge_signature(u, v, edge):
    return f"{u}|{v}|{edge.get('osm_id', '')}"


def edge_travel_cost(u, v, edge, weight_name, event_effects, live_effects):
    event = event_effects.get(edge_signature(u, v, edge), {})
    live = live_effects.get(directed_edge_signature(u, v, edge), {})
    if event.get("blocked") or live.get("road_closure"):
        return None
    try:
        base = float(edge.get(weight_name, edge.get("travel_time", 1)))
    except (TypeError, ValueError, OverflowError):
        base = 1.0
    if not math.isfinite(base) or base <= 0:
        try:
            base = float(edge.get("travel_time", 1))
        except (TypeError, ValueError, OverflowError):
            base = 1.0
    if not math.isfinite(base) or base <= 0:
        base = 1.0
    # Keep every edge at or above the 300 km/h lower-bound used by A*.
    # OSM maxspeed tags can contain implausibly high values; without this floor,
    # the straight-line-time heuristic could overestimate a path and lose its
    # admissibility guarantee.
    length_m = max(0.0, float(edge.get("length", 0)))
    base = max(base, length_m / (300 * 1000 / 3600))
    try:
        live_seconds = float(live.get("travel_time_seconds", 0))
    except (TypeError, ValueError, OverflowError):
        live_seconds = 0
    if live.get("source") == "tomtom_live" and math.isfinite(live_seconds) and live_seconds > 0:
        base = max(0.01, live_seconds)
    try:
        extra = float(live.get("extra_time_seconds", 0))
    except (TypeError, ValueError, OverflowError):
        extra = 0
    if not math.isfinite(extra) or extra < 0:
        extra = 0
    try:
        multiplier = float(event.get("multiplier", 1.0))
    except (TypeError, ValueError, OverflowError):
        multiplier = 1.0
    if not math.isfinite(multiplier) or multiplier <= 0:
        multiplier = 1.0
    return max(0.01, (base + extra) * multiplier)


def route_edge_cost(weight_name, event_effects, live_effects=None):
    """Return a NetworkX multigraph weight callback for this request's events."""
    live_effects = live_effects or {}
    def cost(u, v, parallel_edges):
        costs = []
        for edge in parallel_edges.values():
            value = edge_travel_cost(u, v, edge, weight_name, event_effects, live_effects)
            if value is not None:
                costs.append(value)
        return min(costs) if costs else None
    return cost


def find_route(graph, source_node, destination_node, algorithm, weight_callback):
    if algorithm == "dijkstra":
        return nx.shortest_path(
            graph, source=source_node, target=destination_node,
            weight=weight_callback, method="dijkstra",
        )
    return nx.astar_path(
        graph, source=source_node, target=destination_node,
        heuristic=astar_heuristic, weight=weight_callback,
    )


def summarize_route(graph, route, weight_name, event_effects, live_effects=None):
    live_effects = live_effects or {}
    coordinates = [[float(graph.nodes[node]["y"]), float(graph.nodes[node]["x"])] for node in route]
    total_distance = 0.0
    total_time = 0.0
    for u, v in zip(route[:-1], route[1:]):
        parallel_edges = graph.get_edge_data(u, v) or {}
        usable = []
        for key, edge in parallel_edges.items():
            value = edge_travel_cost(u, v, edge, weight_name, event_effects, live_effects)
            if value is not None:
                usable.append((value, key, edge))
        if not usable:
            raise RuntimeError("Calculated route contains a blocked road segment.")
        cost, _key, edge = min(usable, key=lambda entry: entry[0])
        total_distance += float(edge.get("length", 0))
        total_time += cost
    return {
        "coordinates": coordinates,
        "distance_km": round(total_distance / 1000, 2),
        "travel_time_minutes": round(total_time / 60, 2),
        "average_speed_kph": round((total_distance / total_time) * 3.6, 1) if total_time > 0 else 0,
        "total_nodes": len(route),
        "live_edges": sum(1 for u, v in zip(route[:-1], route[1:]) if any(
            directed_edge_signature(u, v, edge) in live_effects
            for edge in (graph.get_edge_data(u, v) or {}).values()
        )),
    }


def traffic_summary_for_route(graph, route, live_effects, provider_status, manual_events, event_effects=None):
    event_effects = event_effects or {}
    live_distance = 0.0
    total_distance = 0.0
    live_edge_count = 0
    speeds = []
    free_speeds = []
    confidences = []
    closed_edges = 0
    measured_delay_seconds = 0.0
    delay_calculation_errors = 0
    for u, v in zip(route[:-1], route[1:]):
        edges = graph.get_edge_data(u, v) or {}
        candidates = []
        for edge in edges.values():
            cost = edge_travel_cost(u, v, edge, "travel_time", event_effects, live_effects)
            if cost is not None:
                candidates.append((cost, edge))
        if not candidates and edges:
            # Keep closed links in the route-distance denominator on the
            # diagnostic blocked-route response.
            candidates = [(float(edge.get("travel_time", 1)), edge) for edge in edges.values()]
        if candidates:
            _cost, edge = min(candidates, key=lambda item: item[0])
            length = max(0.0, float(edge.get("length", 0)))
            total_distance += length
            live = live_effects.get(directed_edge_signature(u, v, edge))
            if live and live.get("source") == "tomtom_live":
                live_distance += length
                live_edge_count += 1
            if live and live.get("road_closure"):
                closed_edges += 1
            if live and live.get("source") == "tomtom_live":
                edge_length = float(edge.get("length", 0))
                try:
                    current_speed = float(live.get("current_speed_kph", 0))
                except (TypeError, ValueError, OverflowError):
                    current_speed = 0
                try:
                    free_speed = float(live.get("free_flow_speed_kph", 0))
                except (TypeError, ValueError, OverflowError):
                    free_speed = 0
                if math.isfinite(current_speed) and current_speed > 0:
                    speeds.append((current_speed, edge_length))
                if math.isfinite(free_speed) and free_speed > 0:
                    free_speeds.append((free_speed, edge_length))
                confidences.append((live.get("confidence", 0), edge_length))
                try:
                    free_seconds = edge_length / (float(live["free_flow_speed_kph"]) * 1000 / 3600)
                    measured_delay_seconds += max(0.0, float(live["travel_time_seconds"]) - free_seconds)
                except (KeyError, TypeError, ValueError, ZeroDivisionError):
                    delay_calculation_errors += 1
    total_edges = max(0, len(route) - 1)
    if delay_calculation_errors:
        logging.debug("Traffic delay calculation skipped for %d matched edges with incomplete speed data", delay_calculation_errors)
    live_fraction = live_distance / total_distance if total_distance else 0
    weighted_speed = lambda values: round(sum(speed * length for speed, length in values) / sum(length for _, length in values), 1) if values and sum(length for _, length in values) else None
    current_speed = weighted_speed(speeds)
    free_speed = weighted_speed(free_speeds)
    confidence = weighted_speed(confidences)
    if closed_edges:
        severity = "Severe"
    elif current_speed is None or not free_speed:
        severity = "Unknown"
    else:
        ratio = current_speed / free_speed
        severity = "Low" if ratio >= 0.85 else "Moderate" if ratio >= 0.65 else "Heavy" if ratio >= 0.4 else "Severe"
    return {
        "traffic_status": severity,
        "current_speed_kph": current_speed,
        "free_flow_speed_kph": free_speed,
        "average_match_confidence": confidence,
        "measured_traffic_delay_minutes": round(measured_delay_seconds / 60, 2),
        "live_matched_edges": live_edge_count,
        "estimated_edges": max(0, total_edges - live_edge_count),
        "route_segment_count": total_edges,
        "route_edge_count": total_edges,
        "live_matched_distance_m": round(live_distance, 1),
        "route_edges": total_edges,
        "live_coverage_percent": round(live_fraction * 100, 1),
        "estimated_coverage_percent": round(max(0.0, 1.0 - live_fraction) * 100, 1),
        "live_distance_km": round(live_distance / 1000, 2),
        "estimated_distance_km": round(max(0, total_distance - live_distance) / 1000, 2),
        "coverage_basis": "route_distance",
        "closed_edges": closed_edges,
        "live_incident_count": sum(1 for incident in provider_status.get("incidents", []) if incident.get("matched_graph_edges", 0) > 0),
        "traffic_updated_at": provider_status.get("last_update"),
        "live_data_available": live_distance > 0,
        "live_data_status": provider_status.get("message"),
        "provider": "TomTom Traffic API" if live_distance > 0 else None,
        "manual_simulation_count": len(manual_events),
    }


# ==========================================
# HEALTH CHECK
# ==========================================

@app.route("/")
def home():

    return jsonify({
        "message": "Emergency Route Optimization API",
        "status": "running"
    })


@app.route("/api/health")
def health():

    global GRAPH_EDGE_COUNT

    graph = G

    if graph is None:
        return jsonify({
            "status": "starting",
            "graph_loaded": False
        })

    # The dashboard displays this value. NetworkX computes it by traversing
    # adjacency, so compute it only once on demand instead of during startup
    # and on every health poll.
    if GRAPH_EDGE_COUNT is None:
        GRAPH_EDGE_COUNT = graph.number_of_edges()

    return jsonify({
        "status": "healthy",
        "graph_loaded": True,
        "nodes": graph.number_of_nodes(),
        "edges": GRAPH_EDGE_COUNT,
        "kdtree_loaded": NODE_TREE is not None,
        "travel_time_model_loaded": TRAVEL_TIME_MODEL is not None,
        "travel_time_model_used_for_routing": False,
        "travel_time_data": "osm_speed_estimates_live_overlays_when_matched"
    })


@app.route("/api/geocode")
def geocode():
    """Proxy a small, Bengaluru-bounded Photon search for location autocomplete."""
    query = " ".join(request.args.get("q", "").split())
    if len(query) < 3 or len(query) > 120:
        return jsonify({"results": []})

    cache_key = query.casefold()
    cached = GEOCODER_CACHE.get(cache_key)
    now = time.time()
    if cached and cached[0] > now:
        return jsonify({"results": cached[1]})

    params = urlencode({
        "q": query,
        "lat": 12.9716,
        "lon": 77.5946,
        "limit": 8,
        "lang": "en",
        "bbox": ",".join(map(str, BENGALURU_BOUNDS)),
    })
    upstream = UrlRequest(
        f"https://photon.komoot.io/api/?{params}",
        headers={"User-Agent": "RouteGuardEmergencyRouting/1.0 (Bengaluru location search)"},
    )
    try:
        with urlopen(upstream, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        logging.exception("Photon location search failed")
        return jsonify({"message": "Location search is temporarily unavailable."}), 502

    west, south, east, north = BENGALURU_BOUNDS
    results = []
    invalid_feature_count = 0
    for feature in payload.get("features", []):
        try:
            lon, lat = map(float, feature["geometry"]["coordinates"][:2])
            if not (west <= lon <= east and south <= lat <= north):
                continue
            props = feature.get("properties", {})
            name = props.get("name") or props.get("street") or "Unnamed place"
            area = props.get("district") or props.get("locality") or props.get("suburb") or props.get("county")
            city = props.get("city") or props.get("county") or "Bengaluru"
            results.append({
                "id": feature.get("properties", {}).get("osm_id", f"{lat},{lon}"),
                "name": name,
                "area": area,
                "city": city,
                "label": ", ".join(part for part in (name, area, city) if part),
                "lat": lat,
                "lon": lon,
            })
        except (KeyError, TypeError, ValueError):
            invalid_feature_count += 1
            continue

    if invalid_feature_count:
        logging.debug("Photon response skipped %d malformed location features", invalid_feature_count)

    GEOCODER_CACHE[cache_key] = (now + GEOCODER_CACHE_TTL_SECONDS, results)
    if len(GEOCODER_CACHE) > 500:
        for expired_key, (expires_at, _value) in list(GEOCODER_CACHE.items()):
            if expires_at <= now:
                GEOCODER_CACHE.pop(expired_key, None)
        while len(GEOCODER_CACHE) > 500:
            GEOCODER_CACHE.pop(next(iter(GEOCODER_CACHE)))
    return jsonify({"results": results})


# ==========================================
# A* HEURISTIC
# ==========================================

def astar_heuristic(node1, node2):

    graph = get_graph()

    n1 = graph.nodes[node1]
    n2 = graph.nodes[node2]

    distance = haversine(
        float(n1["y"]),
        float(n1["x"]),
        float(n2["y"]),
        float(n2["x"])
    )

    # Conservative lower-bound travel speed
    return distance / (300 * 1000 / 3600)


# ==========================================
# ROUTE CALCULATION
# ==========================================

@app.route("/api/route", methods=["POST"])
def calculate_route():

    try:

        graph = get_graph()

        data = request.get_json(silent=True) or {}

        if not isinstance(data, dict):
            return jsonify({
                "status": "error",
                "message": "Request body must be a JSON object."
            }), 400

        source = data.get("source")
        destination = data.get("destination")

        algorithm = str(
            data.get("algorithm", "dijkstra")
        ).lower()

        try:
            traffic_events = validate_traffic_events(data.get("traffic_events", []))
        except ValueError as validation_error:
            return jsonify({"status": "error", "message": str(validation_error)}), 400

        # Validate coordinates
        if not isinstance(source, (list, tuple)) or len(source) != 2:
            return jsonify({
                "status": "error",
                "message": "Source must be [latitude, longitude]."
            }), 400

        if not isinstance(destination, (list, tuple)) or len(destination) != 2:
            return jsonify({
                "status": "error",
                "message": "Destination must be [latitude, longitude]."
            }), 400

        try:
            source_lat, source_lon = map(float, source)
            dest_lat, dest_lon = map(float, destination)
        except (TypeError, ValueError, OverflowError):
            return jsonify({
                "status": "error",
                "message": "Coordinates must contain numeric latitude and longitude values."
            }), 400

        values = [
            source_lat,
            source_lon,
            dest_lat,
            dest_lon
        ]

        if not all(math.isfinite(value) for value in values):
            return jsonify({
                "status": "error",
                "message": "Coordinates must be finite numbers."
            }), 400

        if not (
            -90 <= source_lat <= 90
            and -180 <= source_lon <= 180
            and -90 <= dest_lat <= 90
            and -180 <= dest_lon <= 180
        ):
            return jsonify({
                "status": "error",
                "message": "Invalid coordinates."
            }), 400

        if algorithm not in ["dijkstra", "astar"]:
            return jsonify({
                "status": "error",
                "message": "Algorithm must be dijkstra or astar."
            }), 400

        # The optional RF training pipeline uses synthetic labels; routing uses OSM estimates
        # unless a directed edge has a confidently matched live TomTom observation.
        route_weight = "travel_time"

        # Find nearest road nodes
        source_node, source_snap_m = nearest_node_with_distance(source_lon, source_lat)
        destination_node, destination_snap_m = nearest_node_with_distance(dest_lon, dest_lat)

        if max(source_snap_m, destination_snap_m) > MAX_ROUTE_SNAP_DISTANCE_M:
            far_endpoint = "source" if source_snap_m >= destination_snap_m else "destination"
            far_distance = max(source_snap_m, destination_snap_m)
            return jsonify({
                "status": "error",
                "message": f"The {far_endpoint} is {far_distance:.0f} m from the nearest mapped road. Choose a location within {MAX_ROUTE_SNAP_DISTANCE_M} m of the road network.",
                "diagnostic": "snap_too_far",
                "source_snap_distance_m": round(source_snap_m, 1),
                "destination_snap_distance_m": round(destination_snap_m, 1),
                "algorithm": algorithm,
            }), 422

        # First compute the unaffected baseline, then recalculate with event costs.
        try:
            baseline_route = find_route(
                graph, source_node, destination_node, algorithm,
                route_edge_cost(route_weight, {}),
            )
        except nx.NetworkXNoPath:
            diagnostic, message = diagnose_unreachable(graph, source_node, destination_node)
            logging.warning(
                "Route failed before traffic algorithm=%s source_node=%s destination_node=%s diagnostic=%s",
                algorithm, source_node, destination_node, diagnostic,
            )
            return jsonify({
                "status": "error", "message": message, "diagnostic": diagnostic,
                "source_node": source_node, "destination_node": destination_node,
                "source_snap_distance_m": round(source_snap_m, 1),
                "destination_snap_distance_m": round(destination_snap_m, 1),
                "traffic_applied": False, "algorithm": algorithm,
            }), 404
        baseline = summarize_route(graph, baseline_route, route_weight, {})
        normalized_source = [source_lat, source_lon]
        normalized_destination = [dest_lat, dest_lon]
        baseline_route_id = route_identifier(normalized_source, normalized_destination, algorithm, baseline_route)
        traffic_update = tomtom_traffic.refresh_for_route(
            graph, baseline_route, force=bool(data.get("force_traffic", False)), route_id=baseline_route_id
        )
        live_effects = traffic_update["effects"]

        event_effects = {}
        event_results = []
        baseline_segments = {
            edge_signature(u, v, edge)
            for u, v in zip(baseline_route[:-1], baseline_route[1:])
            for edge in (min(
                (edge for edge in (graph.get_edge_data(u, v) or {}).values()),
                key=lambda item: float(item.get(route_weight, item.get("travel_time", 1))),
            ),)
        }
        for event in traffic_events:
            try:
                segment = locate_affected_segment(
                    graph, event["location"][1], event["location"][0]
                )
            except ValueError as event_error:
                return jsonify({"status": "error", "message": str(event_error)}), 400

            signature = segment["signature"]
            effect = event_effects.setdefault(signature, {"multiplier": 1.0, "blocked": False, "types": []})
            if event["type"] == "roadblock":
                effect["blocked"] = True
            else:
                effect["multiplier"] *= TRAFFIC_LEVEL_MULTIPLIERS[event["type"]][event["level"]]
            effect["multiplier"] = min(effect["multiplier"], 12.0)
            effect["types"].append(event["type"])
            event_results.append({
                **event,
                "road_name": segment["road_name"],
                "highway": segment["highway"],
                "snap_distance_m": round(segment["distance_m"], 1),
                "affected_length_m": round(segment["length_m"], 1),
                "on_original_route": signature in baseline_segments,
            })

        updated_weight = route_edge_cost(route_weight, event_effects, live_effects)
        try:
            updated_route = find_route(
                graph, source_node, destination_node, algorithm, updated_weight
            )
        except nx.NetworkXNoPath:
            blocked_traffic = traffic_summary_for_route(
                graph, baseline_route, live_effects, traffic_update["status"], traffic_events, event_effects
            )
            return jsonify({
                "status": "error",
                "message": "The OSM route exists, but no route remains after applying matched live closures and simulated roadblocks.",
                "diagnostic": "traffic_blockage",
                "traffic_applied": True,
                "source_node": source_node,
                "destination_node": destination_node,
                "source_snap_distance_m": round(source_snap_m, 1),
                "destination_snap_distance_m": round(destination_snap_m, 1),
                "algorithm": algorithm,
                "original_route_coordinates": baseline["coordinates"],
                "original_travel_time_minutes": baseline["travel_time_minutes"],
                "original_distance_km": baseline["distance_km"],
                "traffic_events": event_results,
                "travel_time_basis": "tomtom_live_plus_osm_estimates" if blocked_traffic["live_data_available"] else "estimated_from_osm_speed",
                "traffic_data_type": "tomtom_live_plus_osm_estimates" if blocked_traffic["live_data_available"] else "osm_estimate_fallback",
                "prediction_is_real_traffic": blocked_traffic["live_data_available"],
                "traffic": blocked_traffic,
                "traffic_provider_status": traffic_update["status"],
                "live_traffic_segments": traffic_update["segments"],
                "live_incidents": traffic_update["incidents"],
                "reroute_reason": "Roadblock events disconnected the selected route in this simulation.",
            }), 409

        updated = summarize_route(graph, updated_route, route_weight, event_effects, live_effects)
        route_changed = baseline_route != updated_route
        reasons = []
        for event in event_results:
            if event["on_original_route"]:
                label = event["type"].replace("_", " ")
                description = label.title() if event["type"] == "roadblock" else f"{event['level'].title()} {label}"
                reasons.append(f"{description} on {event['road_name']}")
        if route_changed:
            reroute_reason = "Updated route selected due to " + "; ".join(reasons or (["live traffic or road closure data"] if live_effects else ["simulated traffic event costs"])) + "."
        elif traffic_events:
            reroute_reason = "Route recalculated with the simulated events; the original path remains the lowest-time available route."
        else:
            reroute_reason = "No simulated traffic events; the baseline route is active."

        route_traffic = traffic_summary_for_route(
            graph, updated_route, live_effects, traffic_update["status"], traffic_events, event_effects
        )
        measured_eta_available = route_traffic["live_data_available"]

        route_id = route_identifier(normalized_source, normalized_destination, algorithm, updated_route)
        route_edge_count = max(0, len(updated_route) - 1)
        route_traffic["route_id"] = route_id
        route_traffic["route_edge_count"] = route_edge_count
        traffic_update["status"]["route_id"] = route_id
        traffic_update["status"]["route_edge_count"] = route_edge_count
        logging.info(
            "Route request complete route_id=%s algorithm=%s source=(%.6f,%.6f) destination=(%.6f,%.6f) route_edges=%d distance_km=%.2f eta_min=%.2f live_edges=%d live_coverage_pct=%.1f rerouted=%s",
            route_id, algorithm, source_lat, source_lon, dest_lat, dest_lon,
            route_edge_count, updated["distance_km"], updated["travel_time_minutes"],
            route_traffic["live_matched_edges"], route_traffic["live_coverage_percent"], route_changed,
        )

        result = {
            "status": "success",
            "route_id": route_id,
            "route_edge_count": route_edge_count,
            "algorithm": algorithm,
            "distance_km": updated["distance_km"],
            "travel_time_minutes": updated["travel_time_minutes"],
            "average_speed_kph": updated["average_speed_kph"],
            "time_difference_minutes": round(updated["travel_time_minutes"] - baseline["travel_time_minutes"], 2),
            "original_distance_km": baseline["distance_km"],
            "original_travel_time_minutes": baseline["travel_time_minutes"],
            "updated_distance_km": updated["distance_km"],
            "updated_travel_time_minutes": updated["travel_time_minutes"],
            "reroute_reason": reroute_reason,
            "route_changed": route_changed,
            "traffic_events": event_results,
            "travel_time_basis": "tomtom_live_plus_osm_estimates" if measured_eta_available else "estimated_from_osm_speed",
            "traffic_data_type": "tomtom_live_plus_osm_estimates" if measured_eta_available else "osm_estimate_fallback",
            "prediction_is_real_traffic": measured_eta_available,
            "traffic": route_traffic,
            "traffic_provider_status": traffic_update["status"],
            "live_traffic_segments": traffic_update["segments"],
            "live_incidents": traffic_update["incidents"],
            "manual_traffic_events": event_results,
            "coordinates": updated["coordinates"],
            "updated_route_coordinates": updated["coordinates"],
            "original_route_coordinates": baseline["coordinates"],
            "total_nodes": updated["total_nodes"]
        }
        global ACTIVE_ROUTE_CONTEXT
        ACTIVE_ROUTE_CONTEXT = {
            "request": {"source": [source_lat, source_lon], "destination": [dest_lat, dest_lon], "algorithm": algorithm, "traffic_events": data.get("traffic_events", [])},
            "route_nodes": updated_route,
            "route_id": route_id,
            "result": result,
            "revision": tomtom_traffic.snapshot_token(),
            "event_effects": event_effects,
        }
        return jsonify(result)

    except nx.NetworkXNoPath:

        return jsonify({
            "status": "error",
            "message": "No directed road route was found for this request.",
            "diagnostic": "unclassified_no_path"
        }), 404

    except nx.NodeNotFound:

        return jsonify({
            "status": "error",
            "message": "Source or destination node was not found."
        }), 404

    except Exception as error:
        logging.exception("Route calculation failed")

        return jsonify({
            "status": "error",
            "message": str(error)
        }), 500


@app.route("/api/traffic/status", methods=["GET"])
def traffic_status():
    return jsonify(tomtom_traffic.status())


@app.route("/api/traffic/diagnostics", methods=["GET"])
def traffic_diagnostics():
    """Read-only inspection of the active route and fresh cached Flow geometry."""
    if G is None:
        return jsonify({"status": "error", "message": "Road network is not loaded."}), 503
    if not ACTIVE_ROUTE_CONTEXT:
        return jsonify({"status": "error", "message": "No active calculated route is available."}), 404
    context = ACTIVE_ROUTE_CONTEXT
    request_data = context["request"]
    route_id = context.get("route_id") or route_identifier(
        request_data["source"], request_data["destination"], request_data["algorithm"], context["route_nodes"]
    )
    report = tomtom_traffic.route_matching_diagnostics(
        G,
        context["route_nodes"],
        request_data["source"],
        request_data["destination"],
    )
    report["route_distance_km"] = context["result"].get("updated_distance_km", context["result"].get("distance_km"))
    report["route_segment_count"] = max(0, len(context["route_nodes"]) - 1)
    report["route_id"] = route_id
    if request.args.get("compact") == "1":
        compact_samples = []
        counted_flow_probes = set()
        matched_edge_ids = set()
        rejected_candidates = 0
        rejection_counts = {}
        nearest_distances = []
        missing_flow_samples = 0
        for index, sample in enumerate(report["representative_samples"], start=1):
            has_measurement = bool(sample.get("cache_probe_lat_lon"))
            if not has_measurement:
                missing_flow_samples += 1
                compact_samples.append({
                    "sample": index,
                    "route_edge_id": sample.get("route_edge_id"),
                    "route_coordinate_lat_lon": sample.get("sampled_route_coordinate_lat_lon"),
                "flow_status": "missing_flow_data",
                    "nearest_flow_measurement": None,
                    "nearest_match": None,
                    "rejection_reason": sample.get("reason") or "no corresponding fresh cached Flow response",
                })
                continue

            probe = sample.get("cache_probe_lat_lon")
            probe_key = tuple(probe) if probe else ("sample", index)
            candidates = sample.get("nearest_route_edges_and_rejections", [])
            nearest = candidates[0] if candidates else None
            nearest_reason = "; ".join(nearest.get("rejection_reasons", [])) if nearest and nearest.get("rejection_reasons") else "none" if nearest else "no comparable route geometry"
            if not sample.get("cache_hit"):
                distance = sample.get("cache_probe_to_sample_m")
                far_reason = f"nearest cached Flow probe is {distance}m from this route sample (>150m); response may be from another road"
                nearest_reason = f"{nearest_reason}; {far_reason}" if nearest_reason != "none" else far_reason
            compact_samples.append({
                "sample": index,
                "route_edge_id": sample.get("route_edge_id"),
                "route_coordinate_lat_lon": sample.get("sampled_route_coordinate_lat_lon"),
                "flow_status": "flow_data_not_corresponding" if not sample.get("cache_hit") else "geometry_match" if nearest and nearest.get("accepted_by_current_criteria") else "geometry_mismatch" if nearest else "flow_geometry_unusable",
                "nearest_flow_measurement": {
                    "probe_lat_lon": probe,
                    "probe_to_route_sample_m": sample.get("cache_probe_to_sample_m"),
                    "coordinate_count": len(sample.get("flow_response_coordinates_lat_lon", [])),
                    "first_coordinate_lat_lon": (sample.get("flow_response_coordinates_lat_lon") or [None])[0],
                    "last_coordinate_lat_lon": (sample.get("flow_response_coordinates_lat_lon") or [None])[-1],
                    "current_speed_kph": sample.get("current_speed_kph"),
                    "confidence": sample.get("confidence"),
                    "road_closure": sample.get("road_closure"),
                },
                "nearest_match": {
                    "route_edge_id": nearest.get("route_edge_id"),
                    "projected_distance_m": nearest.get("flow_to_route_min_m"),
                    "route_to_flow_mean_m": nearest.get("route_to_flow_mean_m"),
                    "route_to_flow_max_m": nearest.get("route_to_flow_max_m"),
                    "direction_signed_cosine": nearest.get("direction_signed_cosine"),
                    "direction_angle_degrees": nearest.get("direction_angle_degrees"),
                    "direction_match": nearest.get("current_matcher_direction_accepts"),
                    "forward_direction_match": nearest.get("forward_direction_accepts"),
                } if nearest else None,
                "rejection_reason": nearest_reason,
            })

            if probe_key in counted_flow_probes:
                continue
            counted_flow_probes.add(probe_key)
            for candidate in candidates:
                if candidate.get("accepted_by_current_criteria"):
                    matched_edge_ids.add(candidate.get("route_edge_id"))
                    continue
                rejected_candidates += 1
                reasons = candidate.get("rejection_reasons") or ["unspecified_rejection"]
                for reason in reasons:
                    rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
            if nearest and nearest.get("flow_to_route_min_m") is not None:
                nearest_distances.append(float(nearest["flow_to_route_min_m"]))

        result = {
            "route_id": route_id,
            "route_edge_count": report["route_segment_count"],
            "route_candidate_edge_count": report["route_candidate_edge_count"],
            "route_distance_km": report["route_distance_km"],
            "total_route_edge_count": report["route_segment_count"],
            "cached_tomtom_flow_responses": report["cached_flow_responses_total"],
            "fresh_cached_tomtom_flow_responses": report["fresh_cached_flow_responses"],
            "route_edges_successfully_matched": len(matched_edge_ids),
            "rejected_candidates": rejected_candidates,
            "rejection_counts_by_reason": rejection_counts,
            "missing_flow_samples": missing_flow_samples,
            "geometry_mismatch_samples": sum(1 for item in compact_samples if item["flow_status"] in ("flow_data_not_corresponding", "geometry_mismatch", "flow_geometry_unusable")),
            "nearest_match_distance_m": {
                "minimum": round(min(nearest_distances), 2) if nearest_distances else None,
                "maximum": round(max(nearest_distances), 2) if nearest_distances else None,
                "average": round(sum(nearest_distances) / len(nearest_distances), 2) if nearest_distances else None,
                "sample_count": len(nearest_distances),
            },
            "distance_method": report["distance_method"],
            "coordinate_reference_system": report["coordinate_reference_system"],
            "coordinate_order": {
                "route_geometry": report["route_geometry_coordinate_order"],
                "TomTom_API": "[longitude, latitude]; cached and reported coordinates are labeled latitude/longitude",
            },
            "representative_samples": compact_samples,
            "api_requests_made": 0,
        }
        logging.info(
            "Compact read-only TomTom diagnostics route_id=%s route_segments=%d cached_flow=%d matched_edges=%d rejected_candidates=%d api_requests=0",
            route_id,
            result["total_route_edge_count"],
            result["cached_tomtom_flow_responses"],
            result["route_edges_successfully_matched"],
            result["rejected_candidates"],
        )
        return jsonify(result)
    logging.info(
        "Read-only TomTom diagnostics generated route_id=%s route_edges=%d route_candidates=%d fresh_cached_flow=%d sample_locations=%d api_requests=0",
        route_id,
        report["route_edge_count"],
        report["route_candidate_edge_count"],
        report["fresh_cached_flow_responses"],
        len(report["representative_samples"]),
    )
    return jsonify(report)


@app.route("/api/traffic/refresh", methods=["POST"])
def refresh_traffic_route():
    """Refresh provider data for the active route and reroute only when weights change."""
    global ACTIVE_ROUTE_CONTEXT
    if G is None:
        return jsonify({"message": "Road network is not loaded."}), 503
    if not ACTIVE_ROUTE_CONTEXT:
        return jsonify({"changed": False, "message": "Calculate a route first.", "traffic": tomtom_traffic.status()})
    data = request.get_json(silent=True) or {}
    if data.get("source") and data.get("destination"):
        requested_route = {
            "source": data["source"],
            "destination": data["destination"],
            "algorithm": data.get("algorithm", "dijkstra"),
            "traffic_events": data.get("traffic_events", []),
        }
        if any(requested_route.get(key) != ACTIVE_ROUTE_CONTEXT["request"].get(key) for key in ("source", "destination", "algorithm", "traffic_events")):
            with app.test_request_context("/api/route", method="POST", json=requested_route):
                calculated = calculate_route()
            response = calculated[0] if isinstance(calculated, tuple) else calculated
            route_result = response.get_json() if hasattr(response, "get_json") else response
            traffic = route_result.get("traffic") if isinstance(route_result, dict) else tomtom_traffic.status()
            return jsonify({"changed": True, "route": route_result, "traffic": traffic})
        ACTIVE_ROUTE_CONTEXT["request"] = requested_route
    context = ACTIVE_ROUTE_CONTEXT
    current_route_id = context.get("route_id") or route_identifier(
        context["request"]["source"], context["request"]["destination"],
        context["request"]["algorithm"], context["route_nodes"],
    )
    context["route_id"] = current_route_id
    before = tomtom_traffic.snapshot_token()
    traffic_update = tomtom_traffic.refresh_for_route(
        G, context["route_nodes"], force=bool(data.get("force", False)), route_id=current_route_id
    )
    after = tomtom_traffic.snapshot_token()
    if before == after:
        result = dict(context["result"])
        result["traffic_provider_status"] = traffic_update["status"]
        result["live_traffic_segments"] = traffic_update["segments"]
        result["live_incidents"] = traffic_update["incidents"]
        result["traffic"] = traffic_summary_for_route(
            G, context["route_nodes"], traffic_update["effects"],
            traffic_update["status"], context["request"].get("traffic_events", []),
            context.get("event_effects"),
        )
        result["route_id"] = current_route_id
        result["route_edge_count"] = max(0, len(context["route_nodes"]) - 1)
        result["traffic"]["route_id"] = current_route_id
        result["traffic"]["route_edge_count"] = max(0, len(context["route_nodes"]) - 1)
        traffic_update["status"]["route_id"] = current_route_id
        traffic_update["status"]["route_edge_count"] = max(0, len(context["route_nodes"]) - 1)
        logging.info(
            "Traffic poll complete route_id=%s route_edges=%d flow_requests=%d flow_responses=%d flow_failures=%d live_edges=%d live_coverage_pct=%.1f",
            current_route_id, max(0, len(context["route_nodes"]) - 1),
            traffic_update["status"].get("flow_requests_made", 0),
            traffic_update["status"].get("unique_flow_segments", 0),
            traffic_update["status"].get("flow_failures", 0),
            result["traffic"]["live_matched_edges"], result["traffic"]["live_coverage_percent"],
        )
        context["result"] = result
        if traffic_update["request_status"] == "error":
            return jsonify({"ok": False, "changed": False, "message": traffic_update["status"].get("message", "TomTom traffic refresh failed."), "route": result, "traffic": result["traffic"]}), 502
        return jsonify({"changed": False, "route": result, "traffic": result["traffic"]})

    with app.test_request_context("/api/route", method="POST", json=context["request"]):
        calculated = calculate_route()
    response = calculated[0] if isinstance(calculated, tuple) else calculated
    route_result = response.get_json() if hasattr(response, "get_json") else response
    status_code = calculated[1] if isinstance(calculated, tuple) else 200
    traffic = route_result.get("traffic") if isinstance(route_result, dict) else tomtom_traffic.status()
    if traffic_update["request_status"] == "error":
        return jsonify({"ok": False, "changed": False, "message": traffic_update["status"].get("message", "TomTom traffic refresh failed."), "route": route_result, "traffic": traffic}), 502
    return jsonify({"changed": isinstance(route_result, dict) and route_result.get("status") == "success", "route": route_result, "traffic": traffic})


# ==========================================
# START SERVER
# ==========================================

if __name__ == "__main__":

    load_graph()
    logging.info("Emergency route backend starting address=http://127.0.0.1:5000")

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        threaded=True
    )
