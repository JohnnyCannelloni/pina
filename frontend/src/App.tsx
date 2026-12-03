/**
 * the routes:
 *
 *   /                                     my trips
 *   /trips/:tripId                        a trip, showing its first destination
 *   /trips/:tripId/destinations/:destId   a trip, showing that destination
 *
 * in production fastapi answers these paths with index.html (app/main.py),
 * so a reload or a shared link works.
 */

import { useEffect, useState } from "react";
import {
  BrowserRouter,
  Link,
  Route,
  Routes,
  useNavigate,
  useParams,
} from "react-router-dom";

import { ApiError, getTrip } from "./api";
import { TripPage } from "./TripPage";
import { TripsPage } from "./TripsPage";
import type { Trip } from "./types";

export function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<TripsPage />} />
        <Route path="/trips/:tripId" element={<TripRoute />} />
        <Route
          path="/trips/:tripId/destinations/:destinationId"
          element={<TripRoute />}
        />
        <Route path="*" element={<NotFound />} />
      </Routes>
    </BrowserRouter>
  );
}

/** loads the trip in the url and hands it to TripPage. */
function TripRoute() {
  const params = useParams();
  const navigate = useNavigate();
  const tripId = Number(params.tripId);
  const destinationId = params.destinationId
    ? Number(params.destinationId)
    : null;

  const [trip, setTrip] = useState<Trip | null>(null);
  const [error, setError] = useState<{ message: string; missing: boolean } | null>(
    null,
  );

  useEffect(() => {
    let active = true;
    setTrip(null);
    setError(null);
    if (!Number.isInteger(tripId)) {
      setError({ message: "", missing: true });
      return;
    }
    getTrip(tripId)
      .then((loaded) => {
        if (active) {
          setTrip(loaded);
        }
      })
      .catch((caught: unknown) => {
        if (active) {
          setError({
            message:
              caught instanceof Error ? caught.message : "Could not load the trip.",
            // 404 also covers another guest's trip, by design.
            missing: caught instanceof ApiError && caught.status === 404,
          });
        }
      });
    return () => {
      active = false;
    };
  }, [tripId]);

  if (error !== null) {
    return error.missing ? (
      <NotFound what="trip" />
    ) : (
      <main className="page">
        <p className="error" role="alert">
          <strong>Could not load the trip.</strong> {error.message}
        </p>
        <Link className="linkbutton" to="/">
          ← My trips
        </Link>
      </main>
    );
  }

  if (trip === null) {
    return (
      <main className="page">
        <p className="muted" role="status">
          Loading…
        </p>
      </main>
    );
  }

  return (
    <TripPage
      // a different trip starts fresh: its own destinations and selection.
      key={trip.id}
      trip={trip}
      destinationId={destinationId}
      onSelectDestination={(id, replace = false) =>
        navigate(
          id === null ? `/trips/${trip.id}` : `/trips/${trip.id}/destinations/${id}`,
          { replace },
        )
      }
      onTripChange={setTrip}
      onTripDeleted={() => navigate("/", { replace: true })}
    />
  );
}

function NotFound({ what = "page" }: { what?: string }) {
  return (
    <main className="page">
      <div className="empty" role="status">
        <p className="empty__title">This {what} doesn't exist.</p>
        <p className="empty__hint">
          <Link className="linkbutton" to="/">
            Go to my trips
          </Link>
        </p>
      </div>
    </main>
  );
}
