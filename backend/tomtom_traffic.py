"""Quota-aware TomTom traffic fetches and conservative matching to OSM edges.

Flow Segment Data lookups are sampled along the selected route and cached.
Unmatched graph edges retain their OSM estimate.
"""

import json
import hashlib
import logging
import math
import os
import threading
import time
import requests
import certifi
from datetime import datetime, timezone
from urllib.parse import quote_plus, urlencode


FLOW_MONTHLY_BUDGET = int(os.getenv("TOMTOM_FLOW_MONTHLY_BUDGET", "18000"))
INCIDENT_MONTHLY_BUDGET = int(os.getenv("TOMTOM_INCIDENT_MONTHLY_BUDGET", "2200"))
FLOW_MIN_INTERVAL_SECONDS = int(os.getenv("TOMTOM_FLOW_MIN_INTERVAL_SECONDS", "150"))
INCIDENT_MIN_INTERVAL_SECONDS = int(os.getenv("TOMTOM_INCIDENT_MIN_INTERVAL_SECONDS", "1250"))
FLOW_CACHE_TTL_SECONDS = int(os.getenv("TOMTOM_FLOW_CACHE_TTL_SECONDS", "900"))
INCIDENT_CACHE_TTL_SECONDS = int(os.getenv("TOMTOM_INCIDENT_CACHE_TTL_SECONDS", "1200"))
FLOW_SAMPLE_SPACING_M = int(os.getenv("TOMTOM_FLOW_SAMPLE_SPACING_M", "250"))
FLOW_MAX_SAMPLES = int(os.getenv("TOMTOM_FLOW_MAX_SAMPLES", "8"))
USAGE_FILE = os.path.join(os.path.dirname(__file__), "cache", "tomtom_usage.json")

_LOCK = threading.RLock()
_FLOW_CACHE = {}
_INCIDENT_CACHE = {}
_LAST_FLOW_CALL = 0.0
_LAST_INCIDENT_CALL = 0.0
_ROUTE_CURSOR = 0
_LAST_STATUS = {"configured": bool(os.getenv("TOMTOM_API_KEY")), "available": False, "state": "idle", "message": "Live traffic has not been requested."}
_LIVE_EFFECTS = {}
_LIVE_INCIDENTS = {}
_LAST_UPDATE_ISO = None
_USAGE_LOAD_WARNING_EMITTED = False


class TomTomAPIError(RuntimeError):
    def __init__(self, category, message, status_code=None, response_body=None):
        super().__init__(message)
        self.category = category
        self.status_code = status_code
        self.response_body = response_body


def _safe_response_body(body, api_key):
    return (body or "").replace(api_key, "[REDACTED]").replace(quote_plus(api_key), "[REDACTED]")[:800]


def _provider_bool(value):
    if isinstance(value, str):
        return value.strip().casefold() in ("true", "1", "yes")
    return bool(value)


def _error_details(error):
    return {
        "state": error.category,
        "message": str(error),
        "http_status": error.status_code,
        "response_body": error.response_body,
    }


def _fresh_flow_cache(cached, now=None):
    now = time.time() if now is None else now
    return cached if cached and now - cached.get("fetched_at", 0) <= FLOW_CACHE_TTL_SECONDS else None


def _month_key():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _load_usage():
    global _USAGE_LOAD_WARNING_EMITTED
    try:
        with open(USAGE_FILE, "r", encoding="utf-8") as source:
            data = json.load(source)
        if data.get("month") == _month_key():
            return data
    except FileNotFoundError:
        pass  # First use creates a fresh monthly counter file.
    except (OSError, ValueError, TypeError) as error:
        if not _USAGE_LOAD_WARNING_EMITTED:
            logging.warning("TomTom usage counter could not be read; starting a fresh in-memory counter (%s)", type(error).__name__)
            _USAGE_LOAD_WARNING_EMITTED = True
    return {"month": _month_key(), "flow_calls": 0, "incident_calls": 0}


def _save_usage(usage):
    os.makedirs(os.path.dirname(USAGE_FILE), exist_ok=True)
    temporary = USAGE_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as output:
        json.dump(usage, output)
    os.replace(temporary, USAGE_FILE)


def usage_status():
    with _LOCK:
        usage = _load_usage()
        return {
            "flow_calls": usage["flow_calls"],
            "flow_budget": FLOW_MONTHLY_BUDGET,
            "incident_calls": usage["incident_calls"],
            "incident_budget": INCIDENT_MONTHLY_BUDGET,
        }


def _tomtom_json(url, connect_timeout=4, read_timeout=8):
    api_key = os.getenv("TOMTOM_API_KEY", "").strip()
    if not api_key:
        raise TomTomAPIError("key_missing", "TomTom API key is missing.")
    separator = "&" if "?" in url else "?"
    request_url = f"{url}{separator}{urlencode({'key': api_key})}"
    for attempt in range(3):
        try:
            response = requests.get(
                request_url,
                headers={"Accept": "application/json", "User-Agent": "RouteGuardEmergencyRouting/1.0"},
                timeout=(connect_timeout, read_timeout),
                verify=certifi.where(),
            )
            body = _safe_response_body(response.text, api_key)
            if response.status_code in (401, 403):
                raise TomTomAPIError("authentication_failed", f"TomTom authentication failed (HTTP {response.status_code}).", response.status_code, body)
            if response.status_code == 429:
                raise TomTomAPIError("rate_limited", "TomTom traffic quota or request-rate limit was reached (HTTP 429).", 429, body)
            if response.status_code >= 500 and attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
                continue
            if not response.ok:
                raise TomTomAPIError("api_error", f"TomTom Traffic API returned HTTP {response.status_code}.", response.status_code, body)
            try:
                return response.json()
            except requests.exceptions.JSONDecodeError as error:
                raise TomTomAPIError("api_error", "TomTom returned an invalid JSON response.", response.status_code, body) from error
        except TomTomAPIError:
            raise
        except requests.exceptions.SSLError as error:
            raise TomTomAPIError("connection_error", "TomTom TLS certificate verification failed.") from error
        except requests.exceptions.Timeout as error:
            if attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
                continue
            raise TomTomAPIError("timeout", "TomTom Traffic API request timed out after retries.") from error
        except requests.exceptions.ConnectionError as error:
            if attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
                continue
            raise TomTomAPIError("connection_error", f"TomTom Traffic API connection failed ({type(error).__name__}).") from error
        except requests.exceptions.RequestException as error:
            raise TomTomAPIError("connection_error", f"TomTom Traffic API request failed ({type(error).__name__}).") from error
    raise TomTomAPIError("api_error", "TomTom Traffic API failed after retries.")


def _point_key(point):
    return f"{float(point[0]):.5f},{float(point[1]):.5f}"


def _fetch_flow(point, force=False):
    global _LAST_FLOW_CALL, _LAST_STATUS
    key = _point_key(point)
    now = time.time()
    cached = _FLOW_CACHE.get(key)
    if cached and not force and now - cached["fetched_at"] < FLOW_CACHE_TTL_SECONDS:
        return cached, "cached"
    if not os.getenv("TOMTOM_API_KEY", "").strip():
        _LAST_STATUS = {"configured": False, "available": False, "state": "key_missing", "message": "TomTom API key is missing."}
        return None, "unconfigured"
    if now - _LAST_FLOW_CALL < FLOW_MIN_INTERVAL_SECONDS:
        return _fresh_flow_cache(cached, now), "throttled"

    with _LOCK:
        now = time.time()
        cached = _FLOW_CACHE.get(key)
        if cached and not force and now - cached["fetched_at"] < FLOW_CACHE_TTL_SECONDS:
            return cached, "cached"
        if now - _LAST_FLOW_CALL < FLOW_MIN_INTERVAL_SECONDS:
            return _fresh_flow_cache(cached, now), "throttled"
        usage = _load_usage()
        if usage["flow_calls"] >= FLOW_MONTHLY_BUDGET:
            _LAST_STATUS = {"configured": True, "available": False, "state": "api_error", "message": "TomTom Flow monthly request budget reached; using estimates."}
            return _fresh_flow_cache(cached, now), "budget"
        _LAST_FLOW_CALL = now
        usage["flow_calls"] += 1
        _save_usage(usage)

    lat, lon = map(float, point)
    params = urlencode({"point": f"{lat},{lon}", "unit": "KMPH"})
    url = f"https://api.tomtom.com/traffic/services/4/flowSegmentData/absolute/10/json?{params}"
    try:
        payload = _tomtom_json(url)
        data = payload.get("flowSegmentData") or {}
        coordinates = data.get("coordinates", {}).get("coordinate", [])
        segment = {
            "current_speed_kph": float(data["currentSpeed"]),
            "free_flow_speed_kph": float(data["freeFlowSpeed"]),
            "current_travel_time_seconds": float(data["currentTravelTime"]),
            "free_flow_travel_time_seconds": float(data["freeFlowTravelTime"]),
            "confidence": float(data.get("confidence", 0)),
            "road_closure": _provider_bool(data.get("roadClosure", False)),
            # TomTom geometry is GeoJSON order [longitude, latitude]. Internally
            # keep [latitude, longitude] to match probes and graph node coords.
            "coordinates": [[float(item["latitude"]), float(item["longitude"])] for item in coordinates],
            "probe": [lat, lon],
            "fetched_at": now,
            "source": "tomtom_live",
        }
        if not segment["coordinates"] or (segment["current_speed_kph"] <= 0 and not segment["road_closure"]):
            raise TomTomAPIError("connected_no_match", "TomTom returned no usable flow segment for this road.")
        _FLOW_CACHE[key] = segment
        _LAST_STATUS = {"configured": True, "available": True, "state": "live_matched", "message": "TomTom flow data received; route geometry matching is pending."}
        logging.debug(
            "TomTom Flow response received probe=(%.6f,%.6f) current_speed_kph=%.1f confidence=%.3f road_closure=%s geometry_points=%d",
            lat, lon, segment["current_speed_kph"],
            segment["confidence"], segment["road_closure"], len(segment["coordinates"]),
        )
        return segment, "updated"
    except Exception as error:
        detail = _error_details(error) if isinstance(error, TomTomAPIError) else {"state": "api_error", "message": str(error), "http_status": None, "response_body": None}
        logging.warning("TomTom Flow lookup failed: state=%s http_status=%s message=%s", detail["state"], detail["http_status"], detail["message"])
        _LAST_STATUS = {"configured": True, "available": detail["state"] == "connected_no_match", **detail}
        request_status = "no_match" if detail["state"] == "connected_no_match" else "error"
        return _fresh_flow_cache(cached), request_status


def _route_probes(route_edges):
    """Return representative (lat, lon) probes spaced by route distance."""
    samples = []
    invalid_geometry_count = 0
    for edge in route_edges:
        try:
            geometry = json.loads(edge["data"].get("geometry", "[]"))
            if len(geometry) >= 2:
                (lon1, lat1), (lon2, lat2) = geometry[0], geometry[-1]
                point = ((lat1 + lat2) / 2, (lon1 + lon2) / 2)
                try:
                    length = max(0.0, float(edge["data"].get("length", 0)))
                except (TypeError, ValueError, OverflowError):
                    length = 0.0
                samples.append((point, length))
        except (TypeError, ValueError, json.JSONDecodeError):
            invalid_geometry_count += 1
            continue
    if invalid_geometry_count:
        logging.debug("TomTom route sampling skipped %d edges with invalid geometry", invalid_geometry_count)
    if not samples:
        return []
    # Deduplicate parallel edges and nearby probes (TomTom returns a whole road
    # segment around each point, so dense probes repeat the same road data).
    distinct = []
    for point, length in samples:
        if not any(_distance_to_segment_m(point, (existing[0][1], existing[0][0]), (existing[0][1], existing[0][0])) < 55 for existing in distinct):
            distinct.append((point, length))
    total_length = sum(length for _point, length in distinct)
    spacing_count = max(1, math.ceil(total_length / max(1, FLOW_SAMPLE_SPACING_M)))
    target_count = min(FLOW_MAX_SAMPLES, len(distinct), spacing_count)
    selected = []
    for index in range(target_count):
        target_distance = total_length * (index + 0.5) / target_count
        walked = 0.0
        selected_sample = distinct[-1][0]
        for point, length in distinct:
            if walked + length >= target_distance:
                selected_sample = point
                break
            walked += length
        if selected_sample not in selected:
            selected.append(selected_sample)
    return selected


def _route_probe(route_edges):
    """Backward-compatible first representative probe."""
    probes = _route_probes(route_edges)
    return probes[0] if probes else None


def _advance_route_probe():
    global _ROUTE_CURSOR
    with _LOCK:
        _ROUTE_CURSOR += 1


def _distance_to_segment_m(point, first, second):
    lat, lon = point
    meters_lon = 111320 * math.cos(math.radians(lat))
    px, py = lon * meters_lon, lat * 111320
    ax, ay = first[0] * meters_lon, first[1] * 111320
    bx, by = second[0] * meters_lon, second[1] * 111320
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    fraction = 0 if not length2 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / length2))
    return math.hypot(px - ax - fraction * dx, py - ay - fraction * dy)


def _log_flow_rejection(route_edges, segment, reason):
    shape = segment.get("coordinates", [])
    probe = segment.get("probe", [0, 0])
    provider_segments = list(zip(shape[:-1], shape[1:]))
    nearest_key, nearest_distance = None, float("inf")
    invalid_geometry_count = 0
    for edge in route_edges:
        try:
            geometry = json.loads(edge["data"].get("geometry", "[]"))
            points = [(float(lat), float(lon)) for lon, lat in geometry]
            distances = [min(_distance_to_segment_m(point, (line[0][1], line[0][0]), (line[1][1], line[1][0])) for line in provider_segments) for point in points] if provider_segments else []
            distance = sum(distances) / len(distances) if distances else float("inf")
            if distance < nearest_distance:
                nearest_key, nearest_distance = edge.get("directed_key"), distance
        except (TypeError, ValueError, IndexError, json.JSONDecodeError):
            invalid_geometry_count += 1
            continue
    distance_label = f"{nearest_distance:.1f}" if math.isfinite(nearest_distance) else "unknown"
    logging.debug("TomTom Flow segment rejected probe=(%.6f,%.6f) nearest_edge=%s distance_m=%s reason=%s invalid_route_geometries=%d", probe[0], probe[1], nearest_key, distance_label, reason, invalid_geometry_count)


def _match_flow_to_route(route_edges, segment):
    """Return only route-directed edges geometrically aligned with returned flow."""
    shape = segment["coordinates"]
    if len(shape) < 2:
        _log_flow_rejection(route_edges, segment, "missing_geometry")
        return {}
    try:
        confidence = float(segment.get("confidence", 0))
        speed = float(segment.get("current_speed_kph", 0))
        free_speed = float(segment.get("free_flow_speed_kph", 0))
    except (TypeError, ValueError, OverflowError):
        _log_flow_rejection(route_edges, segment, "invalid_measurements")
        return {}
    # Do not turn a provider response into a measured ETA unless the speed is
    # usable and TomTom reports a reasonably confident road match.
    if not math.isfinite(confidence) or not 0 <= confidence <= 1 or confidence < 0.5:
        _log_flow_rejection(route_edges, segment, "low_or_invalid_confidence")
        return {}
    closed = bool(segment.get("road_closure", False))
    travel_time = segment.get("current_travel_time_seconds", 0)
    try:
        travel_time = float(travel_time)
    except (TypeError, ValueError, OverflowError):
        travel_time = 0
    if not math.isfinite(travel_time) or travel_time <= 0:
        travel_time = 0
    valid_speed = math.isfinite(speed) and speed > 0
    valid_free_speed = math.isfinite(free_speed) and free_speed > 0
    if not closed and not valid_speed and travel_time <= 0:
        _log_flow_rejection(route_edges, segment, "invalid_speed")
        return {}
    provider_segments = list(zip(shape[:-1], shape[1:]))
    flow_length_m = sum(math.hypot((b[1]-a[1])*111320*math.cos(math.radians((a[0]+b[0])/2)), (b[0]-a[0])*111320) for a, b in provider_segments)
    probe_point = segment.get("probe", [0, 0])
    matched = {}
    rejection_counts = {}
    invalid_geometry_count = 0
    for edge in route_edges:
        try:
            geometry = json.loads(edge["data"].get("geometry", "[]"))
            if len(geometry) < 2:
                invalid_geometry_count += 1
                continue
            (lon1, lat1), (lon2, lat2) = geometry[0], geometry[-1]
            midpoint = ((lat1 + lat2) / 2, (lon1 + lon2) / 2)
            # Compare the complete OSM polyline vertices against the complete
            # TomTom polyline, rather than comparing one endpoint midpoint.
            osm_shape = [(float(lat), float(lon)) for lon, lat in geometry]
            distances = [min(_distance_to_segment_m(point, (pair[0][1], pair[0][0]), (pair[1][1], pair[1][0])) for pair in provider_segments) for point in osm_shape]
            distance = sum(distances) / len(distances)
            worst_distance = max(distances)
            nearest_segment = min(provider_segments, key=lambda pair: _distance_to_segment_m(midpoint, (pair[0][1], pair[0][0]), (pair[1][1], pair[1][0])))
            rejection = "matched"
            if distance > 35 or worst_distance > 65:
                rejection = "geometry_distance"
            edge_dx, edge_dy = (lon2 - lon1) * math.cos(math.radians(midpoint[0])), lat2 - lat1
            flow_dx = (nearest_segment[1][1] - nearest_segment[0][1]) * math.cos(math.radians(midpoint[0]))
            flow_dy = nearest_segment[1][0] - nearest_segment[0][0]
            norm = math.hypot(edge_dx, edge_dy) * math.hypot(flow_dx, flow_dy)
            aligned = bool(norm and abs((edge_dx * flow_dx + edge_dy * flow_dy) / norm) >= 0.65)
            if rejection == "matched" and not aligned:
                rejection = "direction_mismatch"
            if rejection != "matched":
                rejection_counts[rejection] = rejection_counts.get(rejection, 0) + 1
                continue
            key = edge["directed_key"]
            length = float(edge["data"].get("length", 0))
            if not math.isfinite(length) or length <= 0:
                rejection_counts["invalid_edge_length"] = rejection_counts.get("invalid_edge_length", 0) + 1
                continue
            effective_speed = min(speed, 250.0) if valid_speed else min(free_speed, 250.0) if valid_free_speed else 0
            provider_seconds = travel_time
            live_seconds = 0.0 if closed else provider_seconds * (length / flow_length_m) if provider_seconds > 0 and flow_length_m > 0 else length / (effective_speed * 1000 / 3600)
            matched[key] = {
                "travel_time_seconds": live_seconds,
                "current_speed_kph": speed,
                "free_flow_speed_kph": free_speed if valid_free_speed else None,
                "confidence": confidence,
                "road_closure": segment["road_closure"],
                "source": "tomtom_live",
                "segment_coordinates": shape,
                "road_name": str(edge["data"].get("name") or "Unnamed road"),
                "fetched_at": segment["fetched_at"],
            }
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            invalid_geometry_count += 1
            continue
    if rejection_counts or invalid_geometry_count:
        logging.debug(
            "TomTom geometry matching probe=(%.6f,%.6f) matched_edges=%d rejected_candidates=%d reasons=%s invalid_geometries=%d",
            probe_point[0], probe_point[1], len(matched), sum(rejection_counts.values()), rejection_counts, invalid_geometry_count,
        )
    return matched


def route_matching_diagnostics(graph, route_nodes, source, destination, representative_count=5):
    """Inspect the active route and fresh Flow cache without issuing requests."""
    from pyproj import CRS, Transformer

    route_edges = []
    for u, v in zip(route_nodes[:-1], route_nodes[1:]):
        for key, data in (graph.get_edge_data(u, v) or {}).items():
            try:
                geometry = json.loads(data.get("geometry", "[]"))
            except (TypeError, ValueError, json.JSONDecodeError):
                geometry = []
            route_edges.append({
                "u": str(u), "v": str(v), "key": str(key),
                "directed_key": f"{u}|{v}|{data.get('osm_id', '')}",
                "osm_id": str(data.get("osm_id", "")),
                "name": str(data.get("name", "")),
                "node_coordinates_lat_lon": [
                    [float(graph.nodes[u]["y"]), float(graph.nodes[u]["x"])],
                    [float(graph.nodes[v]["y"]), float(graph.nodes[v]["x"])],
                ],
                "geometry_lon_lat": geometry,
                "length_m": float(data.get("length", 0) or 0),
                "_data": data,
            })

    # One representative edge per route segment for sampling. Keep parallel
    # edges separately for matching diagnostics, but do not let them distort
    # selected-route sampling or route-distance fractions.
    representative_edges = []
    for u, v in zip(route_nodes[:-1], route_nodes[1:]):
        parallel = [edge for edge in route_edges if edge["u"] == str(u) and edge["v"] == str(v)]
        if parallel:
            representative_edges.append(min(parallel, key=lambda edge: float(edge["_data"].get("travel_time", float("inf")) or float("inf"))))

    # Select five route-edge coordinates at evenly spaced selected-route
    # distance fractions. A point comes from the edge geometry, not an endpoint guess.
    edge_lengths = [max(0.0, edge["length_m"]) for edge in representative_edges]
    route_length = sum(edge_lengths)
    samples = []
    for sample_index in range(min(representative_count, len(representative_edges))):
        target = route_length * (sample_index + 0.5) / min(representative_count, len(representative_edges))
        walked = 0.0
        selected = representative_edges[-1]
        for edge, length in zip(representative_edges, edge_lengths):
            if walked + length >= target:
                selected = edge
                break
            walked += length
        shape = selected["geometry_lon_lat"]
        if shape:
            lon, lat = shape[len(shape) // 2]
            samples.append({
                "sampled_route_coordinate_lat_lon": [lat, lon],
                "route_edge_id": selected["directed_key"],
                "route_edge_geometry_lon_lat": shape,
            })

    now = time.time()
    with _LOCK:
        cached_values = list(_FLOW_CACHE.values())
    fresh_cache = [item for item in cached_values if now - item.get("fetched_at", 0) <= FLOW_CACHE_TTL_SECONDS]

    def projected_distance_functions(center_lat, center_lon):
        local_crs = CRS.from_proj4(
            f"+proj=aeqd +lat_0={center_lat:.10f} +lon_0={center_lon:.10f} +datum=WGS84 +units=m +no_defs"
        )
        transformer = Transformer.from_crs("EPSG:4326", local_crs, always_xy=True)
        def project(line):
            return [transformer.transform(float(lon), float(lat)) for lon, lat in line]
        def point_to_line(point, line):
            px, py = transformer.transform(float(point[1]), float(point[0]))
            projected = project(line)
            best = float("inf")
            for (ax, ay), (bx, by) in zip(projected[:-1], projected[1:]):
                dx, dy = bx - ax, by - ay
                length2 = dx * dx + dy * dy
                fraction = 0.0 if not length2 else max(0.0, min(1.0, ((px-ax)*dx + (py-ay)*dy)/length2))
                best = min(best, math.hypot(px-ax-fraction*dx, py-ay-fraction*dy))
            return best
        return point_to_line, transformer

    flow_reports = []
    for sample in samples:
        sample_point = sample["sampled_route_coordinate_lat_lon"]
        if not fresh_cache:
            flow_reports.append({**sample, "cache_hit": False, "reason": "no fresh cached Flow response; no request made"})
            continue
        cached = min(fresh_cache, key=lambda item: _haversine_m(sample_point, item.get("probe", sample_point)))
        cache_distance = _haversine_m(sample_point, cached.get("probe", sample_point))
        flow_shape_lat_lon = cached.get("coordinates", [])
        flow_shape_lon_lat = [[lon, lat] for lat, lon in flow_shape_lat_lon]
        center_lat, center_lon = sample_point
        point_to_line, transformer = projected_distance_functions(center_lat, center_lon)
        provider_segments = list(zip(flow_shape_lat_lon[:-1], flow_shape_lat_lon[1:]))
        candidates = []
        confidence = float(cached.get("confidence", 0) or 0)
        speed = float(cached.get("current_speed_kph", 0) or 0)
        travel_time = float(cached.get("current_travel_time_seconds", 0) or 0)
        for edge in route_edges:
            edge_shape = edge["geometry_lon_lat"]
            if len(edge_shape) < 2 or len(flow_shape_lon_lat) < 2:
                continue
            route_to_flow = [point_to_line([lat, lon], flow_shape_lon_lat) for lon, lat in edge_shape]
            # Cached TomTom points are already [latitude, longitude]; keep
            # that order when asking point_to_line to project them.
            flow_to_route = [point_to_line([lat, lon], edge_shape) for lat, lon in flow_shape_lat_lon]
            midpoint_lon = sum(point[0] for point in edge_shape) / len(edge_shape)
            midpoint_lat = sum(point[1] for point in edge_shape) / len(edge_shape)
            midpoint = [midpoint_lat, midpoint_lon]
            nearest_flow = min(
                provider_segments,
                key=lambda pair: point_to_line(midpoint, [[pair[0][1], pair[0][0]], [pair[1][1], pair[1][0]]]),
            )
            (x1, y1), (x2, y2) = transformer.transform(edge_shape[0][0], edge_shape[0][1]), transformer.transform(edge_shape[-1][0], edge_shape[-1][1])
            (fx1, fy1), (fx2, fy2) = transformer.transform(nearest_flow[0][1], nearest_flow[0][0]), transformer.transform(nearest_flow[1][1], nearest_flow[1][0])
            route_vector = (x2-x1, y2-y1)
            flow_vector = (fx2-fx1, fy2-fy1)
            norm = math.hypot(*route_vector) * math.hypot(*flow_vector)
            signed_cosine = (route_vector[0]*flow_vector[0] + route_vector[1]*flow_vector[1]) / norm if norm else 0.0
            average_route_to_flow = sum(route_to_flow) / len(route_to_flow)
            maximum_route_to_flow = max(route_to_flow)
            minimum_flow_to_route = min(flow_to_route)
            reasons = []
            if not 0.5 <= confidence <= 1:
                reasons.append("confidence_below_0.5_or_invalid")
            if not (speed > 0 or travel_time > 0) and not cached.get("road_closure"):
                reasons.append("invalid_speed_and_travel_time")
            if average_route_to_flow > 35 or maximum_route_to_flow > 65:
                reasons.append("geometry_threshold_exceeded: average>35m or max>65m")
            if abs(signed_cosine) < 0.65:
                reasons.append("direction_cosine_below_0.65")
            if edge["length_m"] <= 0:
                reasons.append("invalid_route_edge_length")
            candidates.append({
                "route_edge_id": edge["directed_key"],
                "osm_id": edge["osm_id"],
                "route_to_flow_mean_m": round(average_route_to_flow, 2),
                "route_to_flow_max_m": round(maximum_route_to_flow, 2),
                "flow_to_route_min_m": round(minimum_flow_to_route, 2),
                "direction_signed_cosine": round(signed_cosine, 4),
                "direction_angle_degrees": round(math.degrees(math.acos(max(-1, min(1, signed_cosine)))), 2),
                "current_matcher_direction_accepts": abs(signed_cosine) >= 0.65,
                "forward_direction_accepts": signed_cosine >= 0.65,
                "accepted_by_current_criteria": not reasons,
                "rejection_reasons": reasons,
            })
        candidates.sort(key=lambda item: item["flow_to_route_min_m"])
        flow_reports.append({
            **sample,
            "cache_hit": cache_distance <= 150,
            "cache_probe_lat_lon": cached.get("probe"),
            "cache_probe_to_sample_m": round(cache_distance, 2),
            "flow_response_coordinates_lat_lon": flow_shape_lat_lon,
            "flow_response_coordinates_lon_lat": flow_shape_lon_lat,
            "current_speed_kph": cached.get("current_speed_kph"),
            "confidence": cached.get("confidence"),
            "road_closure": cached.get("road_closure"),
            "nearest_route_edges_and_rejections": candidates,
            "reason": None if cache_distance <= 150 else "nearest fresh cached Flow probe is over 150m away; no request made",
        })

    for edge in route_edges:
        edge.pop("_data", None)
    return {
        "source_lat_lon": source,
        "destination_lat_lon": destination,
        "coordinate_reference_system": "WGS84 / EPSG:4326",
        "route_geometry_coordinate_order": "[longitude, latitude]",
        "route_node_coordinate_order": "[latitude, longitude]",
        "tomtom_response_coordinate_order_from_api": "[longitude, latitude] (normalized cache also includes [latitude, longitude])",
        "distance_method": "WGS84 azimuthal equidistant projection (EPSG:4326 to local AEQD meters)",
        "route_edge_count": max(0, len(route_nodes) - 1),
        "route_candidate_edge_count": len(route_edges),
        "route_edges": route_edges,
        "first_five_route_edges": route_edges[:5],
        "representative_samples": flow_reports,
        "cached_flow_responses_total": len(cached_values),
        "fresh_cached_flow_responses": len(fresh_cache),
        "api_requests_made": 0,
    }


def _haversine_m(first, second):
    lat1, lon1 = map(math.radians, first)
    lat2, lon2 = map(math.radians, second)
    dlat, dlon = lat2-lat1, lon2-lon1
    a = math.sin(dlat/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin(dlon/2)**2
    return 6371008.8 * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))


def _fetch_incidents(route_edges, force=False):
    global _LAST_INCIDENT_CALL, _LAST_STATUS
    if not route_edges or not os.getenv("TOMTOM_API_KEY", "").strip():
        return [], "unconfigured" if not os.getenv("TOMTOM_API_KEY", "").strip() else "unavailable"
    points = []
    invalid_route_geometries = 0
    for edge in route_edges:
        try:
            coordinates = json.loads(edge["data"].get("geometry", "[]"))
            points.extend((float(lat), float(lon)) for lon, lat in coordinates)
        except (TypeError, ValueError, json.JSONDecodeError):
            invalid_route_geometries += 1
            continue
    if invalid_route_geometries:
        logging.debug("TomTom incident request skipped %d route edges with invalid geometry", invalid_route_geometries)
    if not points:
        return [], "unavailable"
    margin = 0.012
    south, north = min(point[0] for point in points) - margin, max(point[0] for point in points) + margin
    west, east = min(point[1] for point in points) - margin, max(point[1] for point in points) + margin
    # Incident endpoint accepts at most a 10,000 km² rectangle.
    mean_latitude = (north + south) / 2
    if (north - south) * 111.32 * (east - west) * 111.32 * math.cos(math.radians(mean_latitude)) > 9500:
        return [], "area_too_large"
    cache_key = f"{west:.3f},{south:.3f},{east:.3f},{north:.3f}"
    now = time.time()
    cached = _INCIDENT_CACHE.get(cache_key)
    if cached and not force and now - cached["fetched_at"] < INCIDENT_CACHE_TTL_SECONDS:
        return cached["incidents"], "cached"
    if now - _LAST_INCIDENT_CALL < INCIDENT_MIN_INTERVAL_SECONDS:
        return (cached or {}).get("incidents", []), "throttled"

    with _LOCK:
        now = time.time()
        cached = _INCIDENT_CACHE.get(cache_key)
        if cached and not force and now - cached["fetched_at"] < INCIDENT_CACHE_TTL_SECONDS:
            return cached["incidents"], "cached"
        if now - _LAST_INCIDENT_CALL < INCIDENT_MIN_INTERVAL_SECONDS:
            return (cached or {}).get("incidents", []), "throttled"
        usage = _load_usage()
        if usage["incident_calls"] >= INCIDENT_MONTHLY_BUDGET:
            return (cached or {}).get("incidents", []), "budget"
        _LAST_INCIDENT_CALL = now
        usage["incident_calls"] += 1
        _save_usage(usage)

    bbox = f"{west},{south},{east},{north}"
    fields = "{incidents{type,geometry{type,coordinates},properties{iconCategory,magnitudeOfDelay,delay,events{description,code},from,to,roadNumbers}}}"
    url = "https://api.tomtom.com/traffic/services/5/incidentDetails?" + urlencode({
        "bbox": bbox, "fields": fields, "language": "en-GB", "timeValidityFilter": "present",
    })
    try:
        payload = _tomtom_json(url)
        incidents = payload.get("incidents", [])
        _INCIDENT_CACHE[cache_key] = {"incidents": incidents, "fetched_at": now}
        return incidents, "updated"
    except Exception as error:
        detail = _error_details(error) if isinstance(error, TomTomAPIError) else {"state": "api_error", "message": str(error), "http_status": None, "response_body": None}
        logging.warning("TomTom incident lookup failed: state=%s http_status=%s message=%s", detail["state"], detail["http_status"], detail["message"])
        _LAST_STATUS = {"configured": True, "available": False, **detail}
        return (cached or {}).get("incidents", []), "error"


def refresh_for_route(graph, route_nodes, force=False, route_id=None):
    """Fetch sparse route flow and incidents, then return matched edge effects."""
    global _LAST_UPDATE_ISO, _LAST_STATUS
    route_edges = []
    for u, v in zip(route_nodes[:-1], route_nodes[1:]):
        for key, data in (graph.get_edge_data(u, v) or {}).items():
            route_edges.append({
                "u": u, "v": v, "key": key, "data": data,
                "directed_key": f"{u}|{v}|{data.get('osm_id', '')}",
            })
    if not route_edges:
        return {"effects": {}, "segments": [], "incidents": [], "status": status(), "request_status": "unavailable"}

    probes = _route_probes(route_edges)
    if probes:
        with _LOCK:
            offset = _ROUTE_CURSOR % len(probes)
        probes = probes[offset:] + probes[:offset]
    flows = []
    request_statuses = []
    for probe in probes:
        flow_item, state = _fetch_flow(probe, force=force)
        request_statuses.append(state)
        if flow_item:
            flows.append(flow_item)
    flow = flows[0] if flows else None
    flow_request_status = next((state for state in request_statuses if state == "updated"), request_statuses[0] if request_statuses else "unavailable")
    # Keep retrying the same distance-spaced probe while provider throttling
    # prevents a request. Advance only when a valid cached or fresh response is
    # available, so 60 s client refreshes do not skip quota slots.
    if flows:
        _advance_route_probe()
    effects = {}
    for flow_item in flows:
        effects.update(_match_flow_to_route(route_edges, flow_item))
    incidents, incident_request_status = _fetch_incidents(route_edges, force=force)
    # Only apply an incident to graph edges that overlap its returned geometry closely.
    matched_incidents = []
    for item in incidents:
        props = item.get("properties", {})
        geometry = item.get("geometry", {})
        coords = geometry.get("coordinates", [])
        if not coords:
            continue
        incident_lines = list(zip(coords[:-1], coords[1:])) if geometry.get("type") == "LineString" else []
        incident_point = coords if geometry.get("type") == "Point" else None
        category = int(props.get("iconCategory", 0) or 0)
        magnitude = int(props.get("magnitudeOfDelay", 0) or 0)
        description = "; ".join(event.get("description", "") for event in props.get("events", []) if event.get("description"))
        incident_id = str(props.get("id") or f"{geometry.get('type')}:{coords[0]}")
        matched_candidates = []
        invalid_incident_geometries = 0
        for edge in route_edges:
            try:
                road_geometry = json.loads(edge["data"].get("geometry", "[]"))
                if len(road_geometry) < 2:
                    continue
                (lon1, lat1), (lon2, lat2) = road_geometry[0], road_geometry[-1]
                midpoint = ((lat1 + lat2) / 2, (lon1 + lon2) / 2)
                if incident_point:
                    distance = _distance_to_segment_m((incident_point[1], incident_point[0]), (lon1, lat1), (lon2, lat2))
                    aligned = True
                elif incident_lines:
                    nearest = min(incident_lines, key=lambda line: _distance_to_segment_m(midpoint, (line[0][1], line[0][0]), (line[1][1], line[1][0])))
                    distance = _distance_to_segment_m(midpoint, (nearest[0][1], nearest[0][0]), (nearest[1][1], nearest[1][0]))
                    edge_dx = (lon2 - lon1) * math.cos(math.radians(midpoint[0]))
                    edge_dy = lat2 - lat1
                    flow_dx = (nearest[1][0] - nearest[0][0]) * math.cos(math.radians(midpoint[0]))
                    flow_dy = nearest[1][1] - nearest[0][1]
                    norm = math.hypot(edge_dx, edge_dy) * math.hypot(flow_dx, flow_dy)
                    aligned = bool(norm and abs((edge_dx * flow_dx + edge_dy * flow_dy) / norm) >= 0.65)
                else:
                    continue
                if distance > 18 or not aligned:
                    continue
                matched_candidates.append((distance, edge["directed_key"]))
            except (TypeError, ValueError, IndexError, json.JSONDecodeError):
                invalid_incident_geometries += 1
                continue
        if invalid_incident_geometries:
            logging.debug("TomTom incident geometry matching skipped %d malformed route geometries incident_id=%s", invalid_incident_geometries, incident_id)

        closure = category in (7, 8) or magnitude >= 4 or "closed" in description.casefold()
        delay_seconds = max(0, int(props.get("delay", 0) or 0))
        if incident_point and matched_candidates:
            nearest_distance = min(distance for distance, _key in matched_candidates)
            matched_candidates = [candidate for candidate in matched_candidates if candidate[0] <= nearest_distance + 3]
        matched_keys = [key for _distance, key in matched_candidates]
        for key in matched_keys:
            effect = effects.setdefault(key, {"source": "tomtom_live_incident", "fetched_at": time.time()})
            if closure:
                effect["road_closure"] = True
            elif delay_seconds:
                effect["extra_time_seconds"] = max(effect.get("extra_time_seconds", 0), delay_seconds / max(1, len(matched_keys)))
        matched_incidents.append({
            "id": incident_id,
            "type": {1: "Accident", 6: "Congestion", 7: "Lane closed", 8: "Road closed", 9: "Road works"}.get(category, f"Incident {category}"),
            "icon_category": category,
            "magnitude": magnitude,
            "description": description or "Traffic incident",
            "coordinates": coords,
            "geometry_type": geometry.get("type"),
            "road_name": ", ".join(props.get("roadNumbers", [])) or props.get("from", ""),
            "matched_graph_edges": len(matched_keys),
            "matched_edge_keys": matched_keys,
            "source": "tomtom_live_incident",
            "fetched_at": time.time(),
        })

    with _LOCK:
        _LIVE_EFFECTS.update(effects)
        for key, effect in list(_LIVE_EFFECTS.items()):
            ttl = INCIDENT_CACHE_TTL_SECONDS if effect.get("source") == "tomtom_live_incident" else FLOW_CACHE_TTL_SECONDS
            if time.time() - effect.get("fetched_at", 0) > ttl:
                _LIVE_EFFECTS.pop(key, None)
        for key, incident in list(_LIVE_INCIDENTS.items()):
            if time.time() - incident.get("fetched_at", 0) > INCIDENT_CACHE_TTL_SECONDS:
                _LIVE_INCIDENTS.pop(key, None)
        _LIVE_INCIDENTS.update({item["id"]: item for item in matched_incidents})
        if flow_request_status == "updated" or incident_request_status == "updated":
            _LAST_UPDATE_ISO = datetime.now(timezone.utc).isoformat()
        live_effects = dict(_LIVE_EFFECTS)
        route_keys = {edge["directed_key"] for edge in route_edges}
        live_segments_by_key = {}
        for key in route_keys:
            effect = live_effects.get(key, {})
            coordinates = effect.get("segment_coordinates")
            if coordinates:
                live_segments_by_key[tuple(tuple(point) for point in coordinates)] = {
                    "coordinates": coordinates,
                    "current_speed_kph": effect.get("current_speed_kph"),
                    "free_flow_speed_kph": effect.get("free_flow_speed_kph"),
                    "confidence": effect.get("confidence"),
                    "road_closure": effect.get("road_closure", False),
                    "fetched_at": effect.get("fetched_at"),
                }
        live_segments = list(live_segments_by_key.values())
        live_incidents = [
            {key: value for key, value in incident.items() if key != "matched_edge_keys"}
            for incident in _LIVE_INCIDENTS.values()
            if route_keys.intersection(incident.get("matched_edge_keys", []))
        ]

    matched_flow_edges = sum(1 for effect in effects.values() if effect.get("source") == "tomtom_live")
    if flow and not matched_flow_edges:
        _LAST_STATUS = {"configured": True, "available": True, "state": "connected_no_match", "message": "TomTom Flow data received; no route geometry matched, so this route has no live coverage."}
    elif matched_flow_edges:
        _LAST_STATUS = {"configured": True, "available": True, "state": "live_matched", "message": "TomTom live traffic matched to route segments."}
    traffic_status = status()
    traffic_status.update({
        "route_id": route_id,
        "route_edge_count": max(0, len(route_nodes) - 1),
        "flow_request_status": flow_request_status,
        "incident_request_status": incident_request_status,
        "matched_live_edges": matched_flow_edges,
        "api_connected": bool(_LAST_STATUS.get("configured") and _LAST_STATUS.get("available")),
        "flow_data_received": bool(flows),
        "geometry_matching_pending": not bool(flows),
        "geometry_matching_status": "matched" if matched_flow_edges else "no_route_coverage" if flows else "pending",
        "no_route_coverage": not bool(matched_flow_edges),
        "flow_samples_considered": len(probes),
        "flow_requests_made": sum(1 for state in request_statuses if state in ("updated", "error", "no_match")),
        "flow_failures": sum(1 for state in request_statuses if state in ("error", "no_match")),
        "unique_flow_segments": len({hashlib.sha256(json.dumps(item.get("coordinates", []), sort_keys=True).encode()).hexdigest() for item in flows}),
        "route_edges": max(0, len(route_nodes) - 1),
        "route_candidate_edges": len(route_edges),
        "segments": live_segments,
        "incidents": live_incidents,
        "last_update": _LAST_UPDATE_ISO,
    })
    request_status = "error" if "error" in (flow_request_status, incident_request_status) else flow_request_status
    flow_requests = sum(1 for state in request_statuses if state in ("updated", "error", "no_match"))
    flow_failures = sum(1 for state in request_statuses if state in ("error", "no_match"))
    logging.info(
        "Traffic refresh route_id=%s route_edges=%d flow_requests=%d flow_responses=%d flow_failures=%d incident_status=%s live_edges=%d",
        route_id or "unknown", max(0, len(route_nodes) - 1), flow_requests, len(flows), flow_failures,
        incident_request_status, matched_flow_edges,
    )
    return {"effects": live_effects, "segments": traffic_status["segments"], "incidents": live_incidents, "status": traffic_status, "request_status": request_status}


def status():
    with _LOCK:
        return {
            **_LAST_STATUS,
            "configured": bool(os.getenv("TOMTOM_API_KEY", "").strip()),
            "usage": usage_status(),
        }


def snapshot_token():
    """A stable revision token for deciding whether an automatic reroute is warranted."""
    with _LOCK:
        normalized = {
            key: {
                "seconds": round(float(value.get("travel_time_seconds", 0)) / 5) * 5 if math.isfinite(float(value.get("travel_time_seconds", 0))) else "closed",
                "closure": bool(value.get("road_closure")),
                "extra": round(float(value.get("extra_time_seconds", 0)) / 5) * 5,
            }
            for key, value in sorted(_LIVE_EFFECTS.items())
        }
        incidents = sorted((key, value.get("icon_category"), value.get("magnitude")) for key, value in _LIVE_INCIDENTS.items())
        encoded = json.dumps({"effects": normalized, "incidents": incidents}, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

