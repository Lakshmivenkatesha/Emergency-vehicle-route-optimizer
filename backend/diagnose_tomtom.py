"""Make one credential-safe TomTom Flow diagnostic request for Bengaluru."""

import json
import os
import time
from pathlib import Path
from urllib.parse import quote_plus

import certifi
import requests
from dotenv import load_dotenv


backend_dir = Path(__file__).resolve().parent
process_key = os.environ.get("TOMTOM_API_KEY")
load_dotenv(backend_dir / ".env", override=False)
if not process_key:
    load_dotenv(backend_dir / "venv" / ".env", override=True)
api_key = os.getenv("TOMTOM_API_KEY", "").strip()
print(f"key_configured={bool(api_key)}")
if not api_key:
    print("state=key_missing")
    raise SystemExit(1)

endpoint = "https://api.tomtom.com/traffic/services/4/flowSegmentData/absolute/10/json"
params = {"point": "12.9756,77.6050", "unit": "KMPH", "key": api_key}
print("method=GET")
print(f"endpoint_path={endpoint.removeprefix('https://api.tomtom.com')}")
print(f"parameter_names={','.join(params.keys())}")
started = time.perf_counter()
try:
    response = requests.get(
        endpoint,
        params=params,
        headers={"Accept": "application/json", "User-Agent": "RouteGuardEmergencyRouting/1.0"},
        timeout=(4, 8),
        verify=certifi.where(),
    )
except requests.exceptions.Timeout:
    print(f"state=timeout\nresponse_time_seconds={time.perf_counter() - started:.3f}")
    raise SystemExit(2)
except requests.exceptions.SSLError:
    print(f"state=connection_error\nerror=TLS certificate verification failed\nresponse_time_seconds={time.perf_counter() - started:.3f}")
    raise SystemExit(3)
except requests.exceptions.RequestException as error:
    print(f"state=connection_error\nerror={type(error).__name__}\nresponse_time_seconds={time.perf_counter() - started:.3f}")
    raise SystemExit(3)

elapsed = time.perf_counter() - started
print(f"http_status={response.status_code}")
print(f"response_time_seconds={elapsed:.3f}")
body = response.text.replace(api_key, "[REDACTED]").replace(quote_plus(api_key), "[REDACTED]")
if not response.ok:
    state = "authentication_failed" if response.status_code in (401, 403) else "api_error"
    print(f"state={state}\nresponse_body={body[:800]}")
    raise SystemExit(4)

try:
    segment = response.json().get("flowSegmentData", {})
except (ValueError, AttributeError):
    print(f"state=api_error\nresponse_body={body[:800]}")
    raise SystemExit(5)

coordinates = segment.get("coordinates", {}).get("coordinate", [])
coordinates_valid = bool(coordinates) and all(
    -90 <= float(point["latitude"]) <= 90 and -180 <= float(point["longitude"]) <= 180
    for point in coordinates
)
print("state=connected")
print(json.dumps({
    "currentSpeed": segment.get("currentSpeed"),
    "freeFlowSpeed": segment.get("freeFlowSpeed"),
    "confidence": segment.get("confidence"),
    "roadClosure": segment.get("roadClosure"),
    "returned_coordinate_count": len(coordinates),
    "coordinates_valid": coordinates_valid,
}, sort_keys=True))
