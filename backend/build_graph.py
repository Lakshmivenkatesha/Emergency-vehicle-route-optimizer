
import os
import json
import math
import re
import fiona
import networkx as nx
from shapely.geometry import shape

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

GPKG_FILE = os.path.join(
    BASE_DIR,
    "data",
    "bengaluru.osm.pbf",
    "planet_77.396,12.793_77.954,13.207.gpkg"
)

GRAPH_FILE = os.path.join(BASE_DIR, "data", "bengaluru.graphml")

# Road types suitable for emergency vehicles
ALLOWED_ROADS = {
    "motorway", "motorway_link",
    "trunk", "trunk_link",
    "primary", "primary_link",
    "secondary", "secondary_link",
    "tertiary", "tertiary_link",
    "unclassified", "residential",
    "living_street", "service", "road"
}

# Estimated default speeds in km/h
SPEEDS = {
    "motorway": 80,
    "motorway_link": 40,
    "trunk": 60,
    "trunk_link": 40,
    "primary": 50,
    "primary_link": 35,
    "secondary": 40,
    "secondary_link": 30,
    "tertiary": 35,
    "tertiary_link": 25,
    "unclassified": 30,
    "residential": 25,
    "living_street": 10,
    "service": 15,
    "road": 25
}


def parse_tags(tag_string):
    tags = {}

    if not tag_string:
        return tags

    for item in tag_string.split(","):
        match = re.match(r'"([^"]+)"=>"([^"]*)"', item.strip())

        if match:
            tags[match.group(1)] = match.group(2)

    return tags


def haversine(lat1, lon1, lat2, lon2):
    radius = 6371000

    p1 = math.radians(lat1)
    p2 = math.radians(lat2)

    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)

    a = (
        math.sin(dp / 2) ** 2
        + math.cos(p1) * math.cos(p2)
        * math.sin(dl / 2) ** 2
    )

    return 2 * radius * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def get_speed(highway, tags):
    maxspeed = tags.get("maxspeed")

    if maxspeed:
        match = re.search(r"\d+(\.\d+)?", maxspeed)

        if match:
            speed = float(match.group())

            if "mph" in maxspeed.lower():
                speed *= 1.60934

            if speed > 0:
                return speed

    return SPEEDS.get(highway, 25)


def node_id(lon, lat):
    return f"{round(lon, 7)}_{round(lat, 7)}"


print("\n====================================")
print("BENGALURU ROAD NETWORK BUILDER")
print("====================================")

if not os.path.exists(GPKG_FILE):
    raise FileNotFoundError(GPKG_FILE)

print("\nGeoPackage found!")
print("Building directed road network...")

G = nx.MultiDiGraph()
G.graph["crs"] = "EPSG:4326"

processed = 0
skipped = 0

with fiona.open(GPKG_FILE, layer="lines") as source:

    total = len(source)

    print("Total line features:", total)

    for feature in source:

        props = feature["properties"]

        highway = props.get("highway")

        if not highway or highway not in ALLOWED_ROADS:
            skipped += 1
            continue

        tags = parse_tags(props.get("other_tags"))

        # Ignore roads marked private
        if tags.get("access") == "private":
            skipped += 1
            continue

        geom = shape(feature["geometry"])

        if geom.geom_type != "LineString":
            skipped += 1
            continue

        coords = list(geom.coords)

        if len(coords) < 2:
            skipped += 1
            continue

        speed = get_speed(highway, tags)

        oneway = tags.get("oneway", "").lower()

        for i in range(len(coords) - 1):

            lon1, lat1 = coords[i][:2]
            lon2, lat2 = coords[i + 1][:2]

            u = node_id(lon1, lat1)
            v = node_id(lon2, lat2)

            distance = haversine(lat1, lon1, lat2, lon2)

            if distance <= 0:
                continue

            travel_time = distance / (speed * 1000 / 3600)

            G.add_node(u, x=float(lon1), y=float(lat1))
            G.add_node(v, x=float(lon2), y=float(lat2))

            common = {
                "length": float(distance),
                "speed_kph": float(speed),
                "travel_time": float(travel_time),
                "highway": str(highway),
                "name": str(props.get("name") or ""),
                "osm_id": str(props.get("osm_id") or ""),
                "geometry": json.dumps([
                    [float(lon1), float(lat1)],
                    [float(lon2), float(lat2)]
                ])
            }

            # Forward direction
            if oneway != "-1":
                G.add_edge(u, v, **common)

            # Reverse direction, unless road is one-way
            if oneway not in ("yes", "true", "1"):
                reverse = common.copy()
                reverse["geometry"] = json.dumps([
                    [float(lon2), float(lat2)],
                    [float(lon1), float(lat1)]
                ])

                G.add_edge(v, u, **reverse)

        processed += 1

        if processed % 10000 == 0:
            print(f"Processed {processed} road features...")

print("\nRoad network construction completed!")

print("Nodes:", G.number_of_nodes())
print("Edges:", G.number_of_edges())
print("Processed road features:", processed)
print("Skipped features:", skipped)

if G.number_of_nodes() == 0 or G.number_of_edges() == 0:
    raise ValueError("Road network is empty!")

print("\nSaving GraphML file...")

os.makedirs(os.path.dirname(GRAPH_FILE), exist_ok=True)

nx.write_graphml(G, GRAPH_FILE)

print("\n====================================")
print("ROAD NETWORK CREATED SUCCESSFULLY!")
print("====================================")
print("Saved:", GRAPH_FILE)
print("Nodes:", G.number_of_nodes())
print("Edges:", G.number_of_edges())
