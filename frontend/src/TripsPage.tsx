/**
 * my trips: a welcome for first-time visitors, every trip as a card (map
 * cover, dates and status, what's saved), and a card to start a new one.
 */

import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";

import { createTrip, fetchTrips } from "./api";
import { TripCover } from "./TripCover";
import {
  formatTripDates,
  sortByTiming,
  timingLabel,
  tripTiming,
} from "./tripDates";
import { TripForm } from "./TripForm";
import {
  CATEGORY_ICONS,
  CATEGORY_LABELS,
  type Category,
  type TripInput,
  type TripSummary,
} from "./types";

const WELCOME_DISMISSED_KEY = "pina.welcomeDismissed";

export function TripsPage() {
  const navigate = useNavigate();
  const [trips, setTrips] = useState<TripSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);

  useEffect(() => {
    let active = true;
    fetchTrips()
      .then((loaded) => {
        if (active) {
          setTrips(sortByTiming(loaded));
        }
      })
      .catch((caught: unknown) => {
        if (active) {
          setError(
            caught instanceof Error ? caught.message : "Could not load trips.",
          );
        }
      });
    return () => {
      active = false;
    };
  }, []);

  async function handleCreate(input: TripInput) {
    const created = await createTrip(input);
    // straight into the new trip, to add its first destination.
    navigate(`/trips/${created.id}`);
  }

  const placeCount = trips?.reduce((sum, t) => sum + t.stats.place_count, 0) ?? 0;
  // the demo trip is the one whose destination comes with suggested questions.
  const demo =
    trips?.find((t) => t.destinations.some((d) => d.suggested_questions.length > 0)) ??
    null;

  return (
    <main className="page page--wide">
      <header className="page__header page__titlerow">
        <h1 className="page__title">My trips</h1>
        {trips !== null && trips.length > 0 && (
          <span className="muted trips__summary">
            {trips.length} trip{trips.length === 1 ? "" : "s"} · {placeCount} saved
            place{placeCount === 1 ? "" : "s"}
          </span>
        )}
      </header>

      <Welcome demoTripId={demo?.id ?? null} />

      {error !== null && (
        <p className="error" role="alert">
          <strong>Could not load your trips.</strong> {error}
        </p>
      )}

      {trips === null && error === null && (
        <p className="muted" role="status">
          Loading…
        </p>
      )}

      {(creating || trips?.length === 0) && (
        <TripForm
          title={trips?.length === 0 ? "Start your first trip" : "New trip"}
          submitLabel="Create trip"
          onSubmit={handleCreate}
          onCancel={trips?.length ? () => setCreating(false) : undefined}
        />
      )}

      {trips !== null && trips.length > 0 && (
        <ul className="trips">
          {trips.map((trip) => (
            <li key={trip.id}>
              <TripCard trip={trip} />
            </li>
          ))}
          {!creating && (
            <li>
              <button
                type="button"
                className="tripcard tripcard--new"
                onClick={() => {
                  setCreating(true);
                  window.scrollTo({ top: 0, behavior: "smooth" });
                }}
              >
                <span className="tripcard__plus" aria-hidden="true">
                  +
                </span>
                New trip
              </button>
            </li>
          )}
        </ul>
      )}
    </main>
  );
}

/** what pina is, for someone arriving from a link. dismissed for good. */
function Welcome({ demoTripId }: { demoTripId: number | null }) {
  const [dismissed, setDismissed] = useState(() => {
    try {
      return window.localStorage.getItem(WELCOME_DISMISSED_KEY) === "1";
    } catch {
      return false;
    }
  });

  if (dismissed) {
    return null;
  }

  function dismiss() {
    setDismissed(true);
    try {
      window.localStorage.setItem(WELCOME_DISMISSED_KEY, "1");
    } catch {
      // private mode: it just comes back next time.
    }
  }

  return (
    <section className="welcome" aria-labelledby="welcome-title">
      <button
        type="button"
        className="welcome__close"
        onClick={dismiss}
        aria-label="Dismiss the welcome"
      >
        ✕
      </button>
      <h2 id="welcome-title" className="welcome__title">
        Welcome to Pina
      </h2>
      <p className="welcome__lead">
        Plan trips around places worth going to. No signup — this browser has
        its own trips.
      </p>
      <ul className="welcome__points">
        <li>
          <span aria-hidden="true">🗺️</span> Real restaurants, cafés and sights
          from OpenStreetMap, on a live map
        </li>
        <li>
          <span aria-hidden="true">💬</span> Ask Pina in plain words — “sushi
          near Alfama”, then “only vegan ones”
        </li>
        <li>
          <span aria-hidden="true">⭐</span> Save places, mark the must-gos,
          see them on the map
        </li>
      </ul>
      {demoTripId !== null && (
        <Link className="button welcome__cta" to={`/trips/${demoTripId}`}>
          Try the Lisbon demo →
        </Link>
      )}
    </section>
  );
}

function TripCard({ trip }: { trip: TripSummary }) {
  const dates = formatTripDates(trip.start_date, trip.end_date);
  const timing = tripTiming(trip.start_date, trip.end_date);
  const { stats } = trip;
  const destinationNames = trip.destinations.map((d) => d.name).join(", ");
  const categories = (Object.keys(CATEGORY_ICONS) as Category[]).filter(
    (category) => (stats.by_category[category] ?? 0) > 0,
  );

  return (
    <Link
      className={`card tripcard${timing.kind === "ended" ? " tripcard--past" : ""}`}
      to={`/trips/${trip.id}`}
    >
      <TripCover destinations={trip.destinations} />

      <div className="tripcard__body">
        <span className="tripcard__name">{trip.name}</span>

        <span className="tripcard__when">
          {dates && <span className="tripcard__dates">{dates}</span>}
          <span className={`tripbadge tripbadge--${timing.kind}`}>
            {timingLabel(timing)}
          </span>
        </span>

        <span className="tripcard__meta">
          {trip.destinations.length === 0
            ? "No destinations yet"
            : destinationNames}
          {" · "}
          {stats.place_count} saved
        </span>

        {categories.length > 0 && (
          <span className="tripcard__stats">
            {categories.map((category) => (
              <span
                key={category}
                title={`${stats.by_category[category]} ${CATEGORY_LABELS[category]}`}
              >
                <span aria-hidden="true">{CATEGORY_ICONS[category]}</span>{" "}
                {stats.by_category[category]}
                <span className="sr-only"> {CATEGORY_LABELS[category]}</span>
              </span>
            ))}
            {stats.must_go_count > 0 && (
              <span className="tripcard__mustgo-count">
                ★ {stats.must_go_count} must-go
              </span>
            )}
          </span>
        )}

        {stats.must_go_names.length > 0 && (
          <ul className="tripcard__mustgos" aria-label="Must-go places">
            {stats.must_go_names.map((name) => (
              <li key={name}>★ {name}</li>
            ))}
          </ul>
        )}
      </div>
    </Link>
  );
}
