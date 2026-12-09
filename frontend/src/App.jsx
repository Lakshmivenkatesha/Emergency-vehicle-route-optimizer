import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import axios from "axios";
import {
  Activity,
  AlertCircle,
  Ambulance,
  ArrowDownRight,
  ArrowUpRight,
  Check,
  Clock3,
  Crosshair,
  Gauge,
  LoaderCircle,
  MapPin,
  Navigation,
  RotateCcw,
  Route as RouteIcon,
  ShieldAlert,
  TrafficCone,
  X,
} from "lucide-react";
import MapView from "./MapView";
import "./App.css";

const API_BASE = (import.meta.env.VITE_API_BASE_URL || "http://127.0.0.1:5000").replace(/\/$/, "");
const MAX_EVENTS = 20;
const EMPTY_ROUTE = [];
const TRAFFIC_REFRESH_MS = Math.max(30000, Number(import.meta.env.VITE_TRAFFIC_REFRESH_SECONDS || 60) * 1000);

const eventMeta = {
  congestion: { label: "Congestion", icon: TrafficCone, color: "amber" },
  accident: { label: "Accident", icon: AlertCircle, color: "rose" },
  roadblock: { label: "Roadblock", icon: ShieldAlert, color: "slate" },
};

function coordinateLabel(point) {
  return point ? `${point[0].toFixed(5)}, ${point[1].toFixed(5)}` : "Click the map to choose";
}

function LocationSearch({ label, value, onChange, onSelect }) {
  const [suggestions, setSuggestions] = useState([]);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState("");
  const [open, setOpen] = useState(false);
  const searchId = useId();

  useEffect(() => {
    const query = value.trim();
    if (query.length < 3) {
      setSuggestions([]);
      setLoading(false);
      setMessage(query ? "Type at least 3 characters" : "");
      return undefined;
    }
    let cancelled = false;
    const timer = window.setTimeout(async () => {
      setLoading(true);
      setMessage("");
      try {
        const response = await axios.get(`${API_BASE}/api/geocode`, { params: { q: query }, timeout: 10000 });
        if (cancelled) return;
        setSuggestions(response.data.results || []);
        setMessage(response.data.results?.length ? "" : "No matching Bengaluru locations found");
      } catch {
        if (!cancelled) {
          setSuggestions([]);
          setMessage("Location search is unavailable. Please try again.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }, 450);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [value]);

  return (
    <div className="search-field">
      <label htmlFor={searchId}>{label}</label>
      <div className="search-input-wrap">
        <MapPin size={16} aria-hidden="true" />
        <input id={searchId} value={value} placeholder={`Search Bengaluru ${label.toLowerCase()}`} autoComplete="off"
          onFocus={() => setOpen(true)} onBlur={() => window.setTimeout(() => setOpen(false), 150)}
          onChange={(event) => { onChange(event.target.value); setOpen(true); }}
          onKeyDown={(event) => { if (event.key === "Escape") setOpen(false); }}
          aria-autocomplete="list" aria-expanded={open && (suggestions.length > 0 || Boolean(message))} />
        {loading && <LoaderCircle className="spin search-spinner" size={16} aria-label="Searching" />}
        {value && <button type="button" className="search-clear" onMouseDown={(event) => event.preventDefault()} onClick={() => { onChange(""); setSuggestions([]); setMessage(""); setOpen(false); }} aria-label={`Clear ${label}`}><X size={16} /></button>}
      </div>
      {open && (suggestions.length > 0 || message) && (
        <div className="search-suggestions" role="listbox" aria-label={`${label} suggestions`}>
          {suggestions.map((place) => (
            <button type="button" role="option" key={`${place.id}-${place.lat}-${place.lon}`} className="search-suggestion"
              onMouseDown={(event) => event.preventDefault()} onClick={() => { onSelect(place); setSuggestions([]); setMessage(""); setOpen(false); }}>
              <MapPin size={15} /><span><strong>{place.name}</strong><small>{[place.area, place.city].filter(Boolean).join(", ")}</small></span>
            </button>
          ))}
          {!suggestions.length && <div className="search-message" role="status">{loading ? "Searching locations…" : message}</div>}
          <div className="geocoder-attribution">Search by Photon · © OpenStreetMap contributors</div>
        </div>
      )}
    </div>
  );
}

function App() {
  const [source, setSource] = useState(null);
  const [destination, setDestination] = useState(null);
  const [sourceSearch, setSourceSearch] = useState("");
  const [destinationSearch, setDestinationSearch] = useState("");
  const [activeTarget, setActiveTarget] = useState("source");
  const [trafficEvents, setTrafficEvents] = useState([]);
  const [eventType, setEventType] = useState("congestion");
  const [eventLevel, setEventLevel] = useState("medium");
  const [routeInfo, setRouteInfo] = useState(null);
  const [algorithm, setAlgorithm] = useState("dijkstra");
  const [loadingAlgorithm, setLoadingAlgorithm] = useState(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [health, setHealth] = useState(null);
  const [healthError, setHealthError] = useState(false);
  const [trafficRefreshing, setTrafficRefreshing] = useState(false);
  const [trafficRefreshError, setTrafficRefreshError] = useState("");
  const eventSequence = useRef(0);
  const trafficRefreshInFlight = useRef(false);

  const refreshHealth = useCallback(async () => {
    try {
      const response = await axios.get(`${API_BASE}/api/health`, { timeout: 7000 });
      setHealth(response.data);
      setHealthError(false);
    } catch {
      setHealthError(true);
      setHealth(null);
    }
  }, []);

  useEffect(() => {
    const initialCheck = window.setTimeout(refreshHealth, 0);
    const timer = window.setInterval(refreshHealth, 30000);
    return () => {
      window.clearTimeout(initialCheck);
      window.clearInterval(timer);
    };
  }, [refreshHealth]);

  function handleMapClick(position) {
    if (loadingAlgorithm) return;
    if (activeTarget === "source") {
      setSource(position);
      setSourceSearch(`${position[0].toFixed(5)}, ${position[1].toFixed(5)}`);
      setRouteInfo(null);
      setActiveTarget("destination");
    } else if (activeTarget === "destination") {
      setDestination(position);
      setDestinationSearch(`${position[0].toFixed(5)}, ${position[1].toFixed(5)}`);
      setRouteInfo(null);
    } else {
      if (trafficEvents.length >= MAX_EVENTS) {
        setError(`You can add at most ${MAX_EVENTS} simulated events.`);
        return;
      }
      const newEvent = {
        id: `sim-event-${++eventSequence.current}`,
        type: eventType,
        level: eventLevel,
        location: position,
      };
      const nextEvents = [...trafficEvents, newEvent];
      setTrafficEvents(nextEvents);
      setRouteInfo(null);
      setError("");
      if (source && destination) {
        calculateRoute(algorithm, nextEvents);
      } else {
        setNotice(`${eventMeta[eventType].label} added. Choose a start and destination, then calculate a route.`);
      }
      return;
    }
    setError("");
    setNotice("");
  }

  function selectSearchLocation(target, place) {
    const position = [place.lat, place.lon];
    if (target === "source") {
      setSource(position);
      setSourceSearch(place.label);
    } else {
      setDestination(position);
      setDestinationSearch(place.label);
    }
    setRouteInfo(null);
    setError("");
    setNotice("Location updated. Calculate a route to apply the new location.");
    setActiveTarget(target === "source" ? "destination" : "source");
  }

  function changeSearch(target, value) {
    if (target === "source") {
      setSourceSearch(value);
      setSource(null);
    } else {
      setDestinationSearch(value);
      setDestination(null);
    }
    setRouteInfo(null);
    setError("");
    setNotice("");
  }

  async function calculateRoute(selectedAlgorithm = algorithm, events = trafficEvents) {
    if (!source || !destination) {
      setError("Choose both a starting point and destination on the map before routing.");
      return;
    }

    setAlgorithm(selectedAlgorithm);
    setLoadingAlgorithm(selectedAlgorithm);
    setError("");
    setNotice("");
    setRouteInfo(null);
    try {
      const response = await axios.post(`${API_BASE}/api/route`, {
        source,
        destination,
        algorithm: selectedAlgorithm,
        traffic_events: events.map(({ type, level, location }) => ({ type, level, location })),
      }, { timeout: 120000 });
      setRouteInfo(response.data);
      setTrafficRefreshError("");
      if (events.length > 0) {
        setNotice(`Route recalculated with ${events.length} simulated event${events.length === 1 ? "" : "s"}.`);
      } else if (selectedAlgorithm) {
        setNotice(response.data.traffic?.live_data_available
          ? "Route calculated with matched live traffic and OSM fallback estimates."
          : "Route calculated with OSM speed estimates; live traffic is unavailable or unmatched.");
      }
      refreshHealth();
    } catch (requestError) {
      const payload = requestError.response?.data;
      if (payload?.original_route_coordinates) {
        setRouteInfo({ ...payload, coordinates: [] });
      }
      setError(
        payload?.message ||
        (requestError.code === "ECONNABORTED"
          ? "The route request timed out. Try a closer destination or use Dijkstra."
          : "Could not reach the routing service. Check that the Flask backend is running."),
      );
      setNotice("");
    } finally {
      setLoadingAlgorithm(null);
    }
  }

  const refreshTraffic = useCallback(async (force = false) => {
    if (!source || !destination || trafficRefreshInFlight.current || loadingAlgorithm) return;
    trafficRefreshInFlight.current = true;
    setTrafficRefreshing(true);
    try {
      const response = await axios.post(`${API_BASE}/api/traffic/refresh`, {
        source,
        destination,
        algorithm,
        traffic_events: trafficEvents.map(({ type, level, location }) => ({ type, level, location })),
        force,
      }, { timeout: 120000 });
      if (response.data.route) setRouteInfo(response.data.route);
      setTrafficRefreshError("");
    } catch (requestError) {
      setTrafficRefreshError(requestError.response?.data?.message || "Could not refresh traffic data.");
    } finally {
      trafficRefreshInFlight.current = false;
      setTrafficRefreshing(false);
    }
  }, [source, destination, algorithm, trafficEvents, loadingAlgorithm]);

  useEffect(() => {
    if (!routeInfo || routeInfo.status !== "success" || !source || !destination) return undefined;
    const timer = window.setInterval(() => refreshTraffic(false), TRAFFIC_REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [routeInfo?.status, source, destination, refreshTraffic]);

  function resetSimulation() {
    setTrafficEvents([]);
    setRouteInfo(null);
    setError("");
    setNotice("");
    setActiveTarget("source");
    if (source && destination) calculateRoute(algorithm, []);
  }

  function clearLocations() {
    setSource(null);
    setDestination(null);
    setSourceSearch("");
    setDestinationSearch("");
    setTrafficEvents([]);
    setRouteInfo(null);
    setError("");
    setNotice("");
    setActiveTarget("source");
  }

  function removeEvent(id) {
    const remainingEvents = trafficEvents.filter((event) => event.id !== id);
    setTrafficEvents(remainingEvents);
    setRouteInfo(null);
    setError("");
    if (source && destination) calculateRoute(algorithm, remainingEvents);
    else setNotice("Event removed. Choose route locations to recalculate.");
  }

  const highestSeverity = useMemo(() => {
    const rank = { low: 1, medium: 2, high: 3 };
    const eventsWithSeverity = trafficEvents.filter((event) => event.type !== "roadblock");
    return eventsWithSeverity.reduce((highest, event) => (
      rank[event.level] > rank[highest] ? event.level : highest
    ), "low");
  }, [trafficEvents]);

  const apiConnected = Boolean(health?.graph_loaded);
  const routeIsBlocked = routeInfo?.status === "error";
  const routeChanged = Boolean(routeInfo?.route_changed);
  const hasRouteComparison = routeInfo?.status === "success"
    && routeInfo?.traffic_events?.length > 0
    && routeInfo?.original_route_coordinates?.length > 1
    && routeInfo?.coordinates?.length > 1;
  const originalTime = routeInfo?.original_travel_time_minutes ?? routeInfo?.travel_time_minutes;
  const updatedTime = routeInfo?.updated_travel_time_minutes ?? routeInfo?.travel_time_minutes;
  const difference = routeInfo?.time_difference_minutes ?? 0;
  const differenceLabel = routeIsBlocked
    ? "No route found"
    : Math.abs(difference) < 0.005
    ? "No time change"
    : difference > 0
      ? `${difference.toFixed(2)} min lost`
      : `${Math.abs(difference).toFixed(2)} min saved`;
  const routeReady = source && destination;
  const trafficSegments = routeInfo?.live_traffic_segments || [];
  const liveIncidents = routeInfo?.live_incidents || [];
  const trafficLevelClass = ({ Low: "low", Moderate: "moderate", Heavy: "heavy", Severe: "severe" })[routeInfo?.traffic?.traffic_status] || "unknown";
  const trafficProviderState = routeInfo?.traffic_provider_status?.state || (routeInfo?.traffic_provider_status?.configured === false ? "key_missing" : "idle");
  const trafficProviderStateLabel = ({
    key_missing: "API key missing",
    authentication_failed: "Authentication failed",
    timeout: "API timeout",
    connection_error: "Connection error",
    connected_no_match: "API connected; no route coverage",
    live_matched: "Live route segments matched",
    api_error: "TomTom API error",
    rate_limited: "TomTom rate limit reached",
    idle: "Waiting for a TomTom request",
  })[trafficProviderState] || "TomTom status unavailable";

  return (
    <main className="app-shell">
      <header className="topbar">
        <a className="brand" href="#top" aria-label="RouteGuard dashboard home">
          <span className="brand-mark"><Ambulance size={23} strokeWidth={2.2} /></span>
          <span><strong>RouteGuard</strong><small>Emergency mobility system</small></span>
        </a>
        <div className="topbar-right">
          <span className="simulation-pill"><span className="pulse-dot" /> Simulation mode</span>
          <div className={`api-status ${apiConnected ? "is-online" : "is-offline"}`}>
            <span className="status-dot" />
            {apiConnected ? "Routing API online" : healthError ? "API unavailable" : "Loading network…"}
          </div>
        </div>
      </header>

      <section className="page-heading" id="top">
        <div>
          <div className="eyebrow"><Activity size={14} /> DISPATCH CONTROL CENTER</div>
          <h1>Emergency route optimization</h1>
          <p>Plan a response route, simulate road conditions, and compare the rerouted journey.</p>
        </div>
        <button className="button button-quiet reset-top" onClick={resetSimulation} disabled={Boolean(loadingAlgorithm)}>
          <RotateCcw size={16} /> Reset simulation
        </button>
      </section>

      <section className="dashboard-grid">
        <aside className="control-column">
          <section className="panel route-panel">
            <div className="panel-heading">
              <div className="panel-icon blue-icon"><Navigation size={17} /></div>
              <div><h2>Route setup</h2><p>Choose locations and routing method</p></div>
            </div>

            <div className="location-list">
              <button className={`location-row ${activeTarget === "source" ? "is-selected" : ""}`} onClick={() => { setActiveTarget("source"); setNotice(""); }} disabled={Boolean(loadingAlgorithm)}>
                <span className="location-pin source-pin"><span /></span>
                <span className="location-copy"><small>STARTING POINT</small><strong>{coordinateLabel(source)}</strong></span>
                {source && <Check size={16} className="location-check" />}
              </button>
              <span className="location-connector" />
              <button className={`location-row ${activeTarget === "destination" ? "is-selected" : ""}`} onClick={() => { setActiveTarget("destination"); setNotice(""); }} disabled={Boolean(loadingAlgorithm)}>
                <span className="location-pin destination-pin"><span /></span>
                <span className="location-copy"><small>EMERGENCY DESTINATION</small><strong>{coordinateLabel(destination)}</strong></span>
                {destination && <Check size={16} className="location-check" />}
              </button>
            </div>

            <div className="map-instruction"><Crosshair size={15} /> {activeTarget === "event" ? "Click near a road to add the selected event" : `Click the map to set the ${activeTarget}`}</div>

            <div className="divider" />
            <div className="field-label">ROUTING ALGORITHM</div>
            <div className="algorithm-buttons">
              <button className={`algorithm-button ${algorithm === "dijkstra" ? "active" : ""}`} onClick={() => calculateRoute("dijkstra")} disabled={Boolean(loadingAlgorithm) || !routeReady}>
                {loadingAlgorithm === "dijkstra" ? <LoaderCircle className="spin" size={17} /> : <RouteIcon size={17} />}
                <span><strong>Dijkstra</strong><small>Shortest-time path</small></span>
              </button>
              <button className={`algorithm-button ${algorithm === "astar" ? "active" : ""}`} onClick={() => calculateRoute("astar")} disabled={Boolean(loadingAlgorithm) || !routeReady}>
                {loadingAlgorithm === "astar" ? <LoaderCircle className="spin" size={17} /> : <Navigation size={17} />}
                <span><strong>A* Search</strong><small>Heuristic guided</small></span>
              </button>
            </div>
            {!routeReady && <p className="inline-hint">Search for or click the map to choose both locations.</p>}
          </section>

          <section className="panel traffic-panel">
            <div className="panel-heading">
              <div className="panel-icon amber-icon"><TrafficCone size={17} /></div>
              <div><h2>Traffic simulation</h2><p>Add conditions to specific road segments</p></div>
            </div>
            <label className="form-label" htmlFor="event-type">Event type</label>
            <select id="event-type" className="form-select" value={eventType} onChange={(event) => setEventType(event.target.value)}>
              <option value="congestion">Congestion</option>
              <option value="accident">Accident</option>
              <option value="roadblock">Roadblock</option>
            </select>

            <div className="severity-heading"><span className="form-label">CONGESTION / INCIDENT LEVEL</span><span className="level-value">{eventType === "roadblock" ? "Full closure" : eventLevel}</span></div>
            <div className="severity-control" role="group" aria-label="Congestion level">
              {["low", "medium", "high"].map((level) => (
                <button key={level} className={`severity-option ${eventLevel === level ? `selected ${level}` : ""}`} onClick={() => setEventLevel(level)} disabled={eventType === "roadblock"}>
                  <span className={`severity-bars ${level}`}><i /><i /><i /></span>{level}
                </button>
              ))}
            </div>

            <button className={`button button-event ${activeTarget === "event" ? "event-mode-active" : ""}`} onClick={() => { setActiveTarget("event"); setError(""); setNotice("Click a road on the map to add the selected event."); }} disabled={trafficEvents.length >= MAX_EVENTS || Boolean(loadingAlgorithm)}>
              <MapPin size={16} /> {trafficEvents.length >= MAX_EVENTS ? "Event limit reached" : activeTarget === "event" ? "Click the map to add event" : "Place event on map"}
            </button>
            <p className="field-note">Choose an event, press the button, then click a road on the map. It will be added and the route recalculated automatically when both locations are set.</p>

            <div className="event-list-heading"><span>Active events</span><span className="count-badge">{trafficEvents.length}/{MAX_EVENTS}</span></div>
            {trafficEvents.length ? (
              <ul className="event-list">
                {trafficEvents.map((event) => {
                  const meta = eventMeta[event.type] || eventMeta.congestion;
                  const EventIcon = meta.icon;
                  return (
                    <li className="event-item" key={event.id}>
                      <span className={`event-icon ${meta.color}`}><EventIcon size={15} /></span>
                      <span className="event-copy"><strong>{meta.label}</strong><small>{event.type === "roadblock" ? "Road closure" : `${event.level} level`} · {event.location[0].toFixed(3)}, {event.location[1].toFixed(3)}</small></span>
                      <button className="icon-button remove-event" onClick={() => removeEvent(event.id)} aria-label={`Remove ${meta.label}`} disabled={Boolean(loadingAlgorithm)}><X size={15} /></button>
                    </li>
                  );
                })}
              </ul>
            ) : (
              <div className="empty-events"><span><Check size={14} /></span>No traffic events added</div>
            )}
          </section>
        </aside>

        <section className="workspace-column">
          <section className="panel map-panel">
            <div className="location-searches">
              <LocationSearch label="Source Location" value={sourceSearch} onChange={(value) => changeSearch("source", value)} onSelect={(place) => selectSearchLocation("source", place)} />
              <LocationSearch label="Destination Location" value={destinationSearch} onChange={(value) => changeSearch("destination", value)} onSelect={(place) => selectSearchLocation("destination", place)} />
            </div>
            <div className="map-header">
              <div><div className="map-title-row"><h2>{hasRouteComparison ? "Original and updated routes" : "Interactive route map"}</h2><span className="map-city"><MapPin size={13} /> Bengaluru</span></div><p>Search above or click the map to choose locations; click the map to place an event</p></div>
              <button className="button button-quiet clear-button" onClick={clearLocations} disabled={Boolean(loadingAlgorithm)}><X size={15} /> Clear locations</button>
            </div>
            <div className={`map-frame ${hasRouteComparison ? "comparison-frame" : "single-frame"}`}>
              {hasRouteComparison ? (
                <div className="map-side-by-side">
                  <article className="route-map-card">
                    <header className="route-map-header"><span><i className="route-swatch original-swatch" />Original route</span><strong>{routeInfo.original_travel_time_minutes} min · {routeInfo.original_distance_km} km</strong></header>
                    <div className="route-map-area"><MapView source={source} destination={destination} route={routeInfo.original_route_coordinates} routeColor="#f29c38" routeDashArray="10 9" trafficEvents={trafficEvents} liveTrafficSegments={trafficSegments} liveIncidents={liveIncidents} disabled={Boolean(loadingAlgorithm)} onLocationSelect={handleMapClick} /><div className="map-legend"><span><i className="legend-source" /> Start</span><span><i className="legend-destination" /> Destination</span><span><i className="legend-event" /> Event</span></div></div>
                  </article>
                  <article className="route-map-card">
                    <header className="route-map-header"><span><i className="route-swatch updated-swatch" />{routeChanged ? "Updated alternative" : "Updated route (unchanged)"}</span><strong>{routeInfo.updated_travel_time_minutes} min · {routeInfo.updated_distance_km} km</strong></header>
                    <div className="route-map-area"><MapView source={source} destination={destination} route={routeInfo.coordinates} routeColor="#1769aa" trafficEvents={trafficEvents} liveTrafficSegments={trafficSegments} liveIncidents={liveIncidents} disabled={Boolean(loadingAlgorithm)} onLocationSelect={handleMapClick} /><div className="map-legend"><span><i className="legend-source" /> Start</span><span><i className="legend-destination" /> Destination</span><span><i className="legend-event" /> Event</span></div></div>
                  </article>
                </div>
              ) : (
                <div className="single-map-area">
                  <MapView
                    source={source}
                    destination={destination}
                    route={routeInfo?.coordinates?.length ? routeInfo.coordinates : routeInfo?.original_route_coordinates || EMPTY_ROUTE}
                    routeColor={routeIsBlocked ? "#f29c38" : "#1769aa"}
                    routeDashArray={routeIsBlocked ? "10 9" : undefined}
                    trafficEvents={trafficEvents}
                    liveTrafficSegments={trafficSegments}
                    liveIncidents={liveIncidents}
                    disabled={Boolean(loadingAlgorithm)}
                    onLocationSelect={handleMapClick}
                  />
                  <div className="map-legend">
                    <span><i className="legend-source" /> Start</span><span><i className="legend-destination" /> Destination</span>
                    <span><i className={routeIsBlocked ? "legend-original" : "legend-updated"} />{routeIsBlocked ? "Original route" : "Route"}</span>
                    <span><i className="legend-event" /> Event</span>
                  </div>
                </div>
              )}
              {loadingAlgorithm && <div className="map-loading"><LoaderCircle className="spin" size={20} /> Calculating {loadingAlgorithm === "astar" ? "A*" : "Dijkstra"} route…</div>}
            </div>
            <div className="map-footer"><span><span className={`selection-indicator ${activeTarget}`} /> Map action: <strong>{activeTarget === "event" ? `place ${eventMeta[eventType].label.toLowerCase()}` : `select ${activeTarget}`}</strong></span><span>© OpenStreetMap contributors</span></div>
          </section>

          {(error || routeIsBlocked || notice) && (
            <div className={`message-banner ${error ? "error-message" : routeIsBlocked ? "warning-message" : "success-message"}`} role={error || routeIsBlocked ? "alert" : "status"}>
              {error || routeIsBlocked ? <AlertCircle size={18} /> : <Check size={18} />}<span>{error || routeInfo?.message || notice}</span>
              <button className="icon-button" onClick={() => { setError(""); setNotice(""); }} aria-label="Dismiss message"><X size={16} /></button>
            </div>
          )}

          <section className="panel results-panel">
            <div className="results-heading">
              <div className="panel-heading compact-heading">
                <div className="panel-icon green-icon"><Gauge size={17} /></div>
                <div><h2>Route summary</h2><p>{routeInfo ? `Calculated with ${routeInfo.algorithm === "astar" ? "A* Search" : "Dijkstra"}` : "Route metrics will appear after calculation"}</p></div>
              </div>
              {routeInfo && !routeIsBlocked && <button className="button button-quiet traffic-refresh-button" onClick={() => refreshTraffic(true)} disabled={trafficRefreshing || Boolean(loadingAlgorithm)}><RotateCcw size={14} className={trafficRefreshing ? "spin" : ""} />{trafficRefreshing ? "Refreshing" : "Refresh traffic"}</button>}
              {routeInfo && !routeIsBlocked && <span className={`result-status ${routeChanged ? "rerouted" : "clear-route"}`}><span />{routeChanged ? "Rerouted" : "Route ready"}</span>}
            </div>

            {routeInfo ? (
              <>
                <div className="metric-grid">
                  <article className="metric-card distance-metric"><span className="metric-icon"><RouteIcon size={16} /></span><small>TOTAL DISTANCE</small><strong>{routeInfo.updated_distance_km ?? routeInfo.distance_km ?? "—"}<em> km</em></strong><span className="metric-sub">Updated route</span></article>
                  <article className="metric-card time-metric"><span className="metric-icon"><Clock3 size={16} /></span><small>{routeInfo.traffic?.live_data_available ? "LIVE + ESTIMATED ETA" : "ESTIMATED ETA · OSM FALLBACK"}</small><strong>{updatedTime ?? "—"}<em> min</em></strong><span className="metric-sub">Implied average {routeInfo.average_speed_kph ?? "—"} km/h</span></article>
                  <article className="metric-card original-metric"><span className="metric-icon"><Navigation size={16} /></span><small>OSM BASELINE TIME</small><strong>{originalTime ?? "—"}<em> min</em></strong><span className="metric-sub">Before traffic overlays</span></article>
                  <article className={`metric-card difference-metric ${difference > 0 ? "time-lost" : difference < 0 ? "time-saved" : ""}`}><span className="metric-icon">{difference > 0 ? <ArrowUpRight size={16} /> : difference < 0 ? <ArrowDownRight size={16} /> : <Check size={16} />}</span><small>TIME SAVED / LOST</small><strong>{differenceLabel}</strong><span className="metric-sub">Compared with original route</span></article>
                </div>
                <div className="reroute-explanation">
                  <div className="explanation-icon"><Activity size={17} /></div>
                  <div><small>REROUTING REASON</small><p>{routeInfo.reroute_reason || (routeChanged ? "Traffic conditions changed the preferred route." : "The original route remains the fastest available path.")}</p></div>
                </div>
                <div className="summary-meta">
                  <span><span className="meta-dot algorithm-dot" /> Algorithm <strong>{routeInfo.algorithm === "astar" ? "A* Search" : "Dijkstra"}</strong></span>
                  <span>TomTom API <strong>{routeInfo.traffic_provider_status?.api_connected ?? routeInfo.traffic_provider_status?.available ? "Connected" : trafficProviderStateLabel}</strong></span>
                  <span>Flow data <strong>{routeInfo.traffic_provider_status?.flow_data_received ? "Received" : "Not received"}</strong></span>
                  <span>Geometry matching <strong>{routeInfo.traffic_provider_status?.geometry_matching_pending ? "Pending" : routeInfo.traffic_provider_status?.no_route_coverage ? "No route coverage" : "Matched"}</strong></span>
                  <span><span className="meta-dot model-dot" /> Time basis <strong>{routeInfo.traffic?.live_data_available ? `TomTom live + OSM fallback (${routeInfo.traffic.live_coverage_percent}% matched)` : "OSM speed estimate"}</strong></span>
                  <span>Traffic <strong className={`traffic-level ${trafficLevelClass}`}>{routeInfo.traffic?.traffic_status || "Unknown"}</strong></span>
                  {routeInfo.traffic?.current_speed_kph && <span>Current / free-flow <strong>{routeInfo.traffic.current_speed_kph} / {routeInfo.traffic.free_flow_speed_kph || "—"} km/h</strong></span>}
                  {routeInfo.traffic && <span>Coverage <strong>{routeInfo.traffic.live_coverage_percent}% live / {routeInfo.traffic.estimated_coverage_percent}% estimated · {routeInfo.traffic.live_distance_km} / {routeInfo.traffic.estimated_distance_km} km</strong></span>}
                  {routeInfo.traffic && <span>Segments <strong>{routeInfo.traffic.live_matched_edges} live / {routeInfo.traffic.estimated_edges} estimated</strong></span>}
                  {routeInfo.traffic?.average_match_confidence != null && <span>TomTom match confidence <strong>{Math.round(routeInfo.traffic.average_match_confidence * 100)}%</strong></span>}
                  {routeInfo.traffic && <span>Measured traffic delay <strong>{routeInfo.traffic.measured_traffic_delay_minutes} min on matched segments</strong></span>}
                  <span>Live incidents <strong>{routeInfo.traffic?.live_incident_count ?? 0}</strong></span>
                  <span>Updated <strong>{routeInfo.traffic?.traffic_updated_at ? new Date(routeInfo.traffic.traffic_updated_at).toLocaleTimeString() : "No live update"}</strong></span>
                </div>
                <p className="data-disclaimer">{routeInfo.traffic?.live_data_available ? "TomTom measurements apply only to confidently matched segments; unmatched edges retain OSM estimates. Manual events are simulated separately." : "No live TomTom measurements were matched. This route uses OSM speed estimates; manual events, when present, are simulated separately."}</p>
                {(!routeInfo.traffic?.live_data_available || routeInfo.traffic.live_coverage_percent < 50) && <p className="traffic-provider-note" role="status">{routeInfo.traffic?.live_data_available ? "Low live coverage: most of this ETA uses estimated OSM road speeds." : "No valid live speed measurements cover this route. This ETA is an OSM speed estimate, not a current-traffic prediction."}</p>}
                {(trafficRefreshError || routeInfo.traffic_provider_status?.message) && <p className="traffic-provider-note" role="status">{trafficRefreshError || routeInfo.traffic_provider_status.message}</p>}
              </>
            ) : (
              <div className="empty-summary"><span className="empty-summary-icon"><Clock3 size={20} /></span><div><strong>Ready to calculate a route</strong><p>Select locations on the map, then choose Dijkstra or A* Search.</p></div></div>
            )}
          </section>
        </section>
      </section>

      <section className="conditions-grid">
        <article className="panel condition-card">
          <div className="condition-icon blue-icon"><Activity size={17} /></div>
          <div><small>SIMULATION STATUS</small><strong>{trafficEvents.length ? routeInfo ? "Traffic events applied" : "Pending traffic events" : "Normal road conditions"}</strong><span>{trafficEvents.length ? routeInfo ? `${routeInfo.traffic_events?.length ?? trafficEvents.length} event${trafficEvents.length === 1 ? "" : "s"} snapped to road segments` : `${trafficEvents.length} configured · calculate route to apply` : "No simulated disruptions applied"}</span></div>
          <span className={`condition-tag ${trafficEvents.length ? "tag-active" : "tag-normal"}`}>{trafficEvents.length ? trafficEvents.some((event) => event.type !== "roadblock") ? `${highestSeverity} intensity` : "Full closure" : "Normal"}</span>
        </article>
        <article className="panel condition-card">
          <div className="condition-icon amber-icon"><TrafficCone size={17} /></div>
          <div><small>EVENT BREAKDOWN</small><strong>{trafficEvents.filter((event) => event.type === "congestion").length} congestion · {trafficEvents.filter((event) => event.type === "accident").length} accidents</strong><span>{trafficEvents.filter((event) => event.type === "roadblock").length} roadblocks · per-request simulation</span></div>
        </article>
        <article className="panel condition-card network-card">
          <div className={`condition-icon ${apiConnected ? "green-icon" : "rose-icon"}`}><Activity size={17} /></div>
          <div><small>ROAD NETWORK</small><strong>{apiConnected ? `${Number(health.nodes || 0).toLocaleString()} nodes · ${Number(health.edges || 0).toLocaleString()} edges` : "Waiting for backend"}</strong><span>{apiConnected ? "Synthetic-label ML excluded; OSM fallback used for unmatched edges" : "Start Flask to load network status"}</span></div>
          {apiConnected && <span className="condition-tag tag-normal">Graph active</span>}
        </article>
      </section>

      <footer className="app-footer"><span><Ambulance size={14} /> RouteGuard · Emergency Route Optimization System</span><span>Academic simulation · Not for operational dispatch</span></footer>
    </main>
  );
}

export default App;
