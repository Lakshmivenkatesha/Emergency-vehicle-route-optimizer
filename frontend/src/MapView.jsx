import { useEffect, useMemo } from "react";
import { latLngBounds } from "leaflet";
import {
  CircleMarker,
  MapContainer,
  Polyline,
  Popup,
  TileLayer,
  useMap,
  useMapEvents,
} from "react-leaflet";
import "leaflet/dist/leaflet.css";

function MapClickHandler({ onLocationSelect, disabled }) {
  useMapEvents({
    click(event) {
      if (disabled) return;
      onLocationSelect([event.latlng.lat, event.latlng.lng]);
    },
  });
  return null;
}

function FitMapToRoute({ points }) {
  const map = useMap();
  useEffect(() => {
    if (!points.length) return;
    if (points.length === 1) {
      map.setView(points[0], Math.max(map.getZoom(), 14));
      return;
    }
    map.fitBounds(latLngBounds(points), { padding: [34, 34], maxZoom: 15 });
  }, [map, points]);
  return null;
}

function MapView({
  source,
  destination,
  route,
  routeColor = "#1769aa",
  routeDashArray,
  trafficEvents,
  liveTrafficSegments = [],
  liveIncidents = [],
  disabled = false,
  onLocationSelect,
}) {
  const hasRoute = Array.isArray(route) && route.length > 1;
  const viewportPoints = useMemo(() => (
    hasRoute ? route : [source, destination].filter(Boolean)
  ), [hasRoute, route, source, destination]);

  return (
    <MapContainer
      center={[12.9716, 77.5946]}
      zoom={12}
      minZoom={3}
      scrollWheelZoom
      preferCanvas
      className="leaflet-map"
    >
      <TileLayer
        attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
        url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
      />
      <FitMapToRoute points={viewportPoints} />
      <MapClickHandler onLocationSelect={onLocationSelect} disabled={disabled} />

      {hasRoute && (
        <Polyline positions={route} pathOptions={{ color: routeColor, weight: 6, opacity: 0.96, dashArray: routeDashArray }} />
      )}

      {liveTrafficSegments.map((segment, index) => {
        const ratio = segment.free_flow_speed_kph ? segment.current_speed_kph / segment.free_flow_speed_kph : 1;
        const color = segment.road_closure ? "#7f1d1d" : ratio >= 0.85 ? "#1d9b62" : ratio >= 0.65 ? "#e0a21b" : ratio >= 0.4 ? "#ea7a21" : "#d83c43";
        return <Polyline key={`live-flow-${index}`} positions={segment.coordinates || []} pathOptions={{ color, weight: 7, opacity: 0.9 }}>
          <Popup><strong>TomTom live flow</strong><br />{segment.current_speed_kph} km/h current<br />{segment.free_flow_speed_kph} km/h free flow<br />Confidence: {Math.round((segment.confidence || 0) * 100)}%{segment.road_closure && <><br /><strong>Road closure reported</strong></>}</Popup>
        </Polyline>;
      })}

      {liveIncidents.map((incident) => {
        const positions = incident.geometry_type === "LineString"
          ? incident.coordinates.map(([lon, lat]) => [lat, lon])
          : [[incident.coordinates[1], incident.coordinates[0]]];
        const closed = [7, 8].includes(incident.icon_category);
        const color = closed ? "#7f1d1d" : incident.icon_category === 1 ? "#dc4e55" : "#e49a27";
        return positions.length > 1
          ? <Polyline key={`live-incident-${incident.id}`} positions={positions} pathOptions={{ color, weight: 5, dashArray: "6 5", opacity: 0.95 }}><Popup><strong>{incident.type}</strong><br />{incident.description}<br />{incident.road_name || "TomTom reported incident"}<br />Source: TomTom live</Popup></Polyline>
          : <CircleMarker key={`live-incident-${incident.id}`} center={positions[0]} radius={8} pathOptions={{ color: "#fff", weight: 2, fillColor: color, fillOpacity: 0.95 }}><Popup><strong>{incident.type}</strong><br />{incident.description}<br />Source: TomTom live</Popup></CircleMarker>;
      })}

      {source && (
        <CircleMarker center={source} radius={9} pathOptions={{ color: "#fff", weight: 3, fillColor: "#16a36a", fillOpacity: 1 }}>
          <Popup><strong>Emergency vehicle start</strong><br />{source[0].toFixed(5)}, {source[1].toFixed(5)}</Popup>
        </CircleMarker>
      )}
      {destination && (
        <CircleMarker center={destination} radius={9} pathOptions={{ color: "#fff", weight: 3, fillColor: "#dc4e55", fillOpacity: 1 }}>
          <Popup><strong>Emergency destination</strong><br />{destination[0].toFixed(5)}, {destination[1].toFixed(5)}</Popup>
        </CircleMarker>
      )}

      {trafficEvents.map((event, index) => {
        const color = event.type === "roadblock" ? "#303b4b" : event.type === "accident" ? "#dc4e55" : "#e49a27";
        return (
          <CircleMarker
            key={event.id || `${event.type}-${index}`}
            center={event.location}
            radius={10}
            pathOptions={{ color: "#fff", weight: 3, fillColor: color, fillOpacity: 1 }}
          >
            <Popup><strong>{event.type}</strong>{event.type !== "roadblock" && ` · ${event.level}`}<br />Simulated road event</Popup>
          </CircleMarker>
        );
      })}
    </MapContainer>
  );
}

export default MapView;
