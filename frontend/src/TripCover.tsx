/**
 * a trip card's cover: a small, still map fitted to all its destinations,
 * with a dot on each. it can't be dragged or zoomed; the whole card is the
 * link to the trip.
 */

import type { LatLngBoundsExpression } from "leaflet";
import { CircleMarker, MapContainer, TileLayer } from "react-leaflet";

import { OSM_ATTRIBUTION, OSM_TILE_URL } from "./mapConfig";
import type { Destination } from "./types";

/** keeps a city filling the cover rather than zooming to its streets. */
const MAX_COVER_ZOOM = 12;

export function TripCover({ destinations }: { destinations: Destination[] }) {
  if (destinations.length === 0) {
    return (
      <div className="tripcover tripcover--empty" aria-hidden="true">
        <span>🧭</span>
      </div>
    );
  }

  // every destination's area, so a two-city trip shows both.
  const bounds: LatLngBoundsExpression = [
    [Math.min(...destinations.map((d) => d.south)), Math.min(...destinations.map((d) => d.west))],
    [Math.max(...destinations.map((d) => d.north)), Math.max(...destinations.map((d) => d.east))],
  ];

  return (
    <div className="tripcover" aria-hidden="true">
      <MapContainer
        className="tripcover__map"
        bounds={bounds}
        boundsOptions={{ padding: [12, 12], maxZoom: MAX_COVER_ZOOM }}
        // quarter steps, so the fit is tight instead of a whole zoom level out.
        zoomSnap={0.25}
        // a picture, not a map to use.
        dragging={false}
        zoomControl={false}
        scrollWheelZoom={false}
        doubleClickZoom={false}
        touchZoom={false}
        boxZoom={false}
        keyboard={false}
        attributionControl
      >
        <TileLayer url={OSM_TILE_URL} attribution={OSM_ATTRIBUTION} />
        {destinations.map((destination) => (
          <CircleMarker
            key={destination.id}
            center={[destination.latitude, destination.longitude]}
            radius={6}
            pathOptions={{
              color: "#ffffff",
              weight: 2,
              fillColor: "#0f766e",
              fillOpacity: 1,
            }}
            interactive={false}
          />
        ))}
      </MapContainer>
    </div>
  );
}
