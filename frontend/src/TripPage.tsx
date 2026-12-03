/**
 * a trip: its header, its destinations, a switcher, and the add form. the
 * selected destination comes from the url (so links and the back button
 * work); this owns that destination's detail (bounds and sync state), which
 * both SyncStatus and DestinationPage need.
 */

import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";

import { AddDestination } from "./AddDestination";
import { deleteDestination, deleteTrip, getDestination, updateTrip } from "./api";
import { DestinationPage } from "./DestinationPage";
import { SyncStatus } from "./SyncStatus";
import { formatTripDates } from "./tripDates";
import { TripForm } from "./TripForm";
import type { DestinationDetail, Trip, TripInput } from "./types";

interface TripPageProps {
  trip: Trip;
  /** from the url; null or unknown shows the first destination. */
  destinationId: number | null;
  /** change the url to this destination (or none). */
  onSelectDestination: (id: number | null, replace?: boolean) => void;
  onTripChange: (trip: Trip) => void;
  onTripDeleted: () => void;
}

export function TripPage({
  trip,
  destinationId,
  onSelectDestination,
  onTripChange,
  onTripDeleted,
}: TripPageProps) {
  // kept locally so adding a destination doesn't refetch the trip.
  const [destinations, setDestinations] = useState(trip.destinations);
  const selectedId = destinations.some((d) => d.id === destinationId)
    ? destinationId
    : (destinations[0]?.id ?? null);

  // full detail for the selected destination; the trip list only has a summary.
  const [detail, setDetail] = useState<DestinationDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (selectedId === null) {
      setDetail(null);
      return;
    }

    let active = true;
    // clear first, so the previous city's map and banner don't flash.
    setDetail(null);
    setError(null);

    getDestination(selectedId)
      .then((fresh) => {
        if (active) {
          setDetail(fresh);
        }
      })
      .catch((caught: unknown) => {
        if (active) {
          setError(
            caught instanceof Error
              ? caught.message
              : "Could not load this destination.",
          );
        }
      });

    return () => {
      active = false;
    };
  }, [selectedId]);

  // stable, since SyncStatus uses it as an effect dependency.
  const handleDetailUpdate = useCallback((fresh: DestinationDetail) => {
    setDetail(fresh);
    // keep the switcher's copy in step.
    setDestinations((current) =>
      current.map((destination) =>
        destination.id === fresh.id ? { ...destination, ...fresh } : destination,
      ),
    );
  }, []);

  function handleCreated(created: DestinationDetail) {
    setDestinations((current) => [...current, created]);
    // jump to the new city.
    onSelectDestination(created.id);
  }

  /** delete after the user confirmed. state changes only once the api succeeds. */
  async function handleDeleteDestination(destinationId: number) {
    try {
      await deleteDestination(destinationId);
    } catch (caught) {
      window.alert(
        caught instanceof Error
          ? caught.message
          : "Could not delete the destination.",
      );
      return;
    }

    const remaining = destinations.filter((d) => d.id !== destinationId);
    setDestinations(remaining);
    // show the next destination, or the empty state. replace: the deleted
    // one's url shouldn't stay in the back history.
    onSelectDestination(remaining[0]?.id ?? null, true);
  }

  return (
    <main className="page">
      <TripHeader
        trip={trip}
        destinationCount={destinations.length}
        onChange={onTripChange}
        onDeleted={onTripDeleted}
      />

      <header className="page__header">
        {destinations.length > 1 && (
          <nav className="destinations" aria-label="Destinations">
            {destinations.map((destination) => (
              <button
                key={destination.id}
                type="button"
                className={`destchip${
                  destination.id === selectedId ? " destchip--active" : ""
                }`}
                onClick={() => onSelectDestination(destination.id)}
                aria-current={destination.id === selectedId}
              >
                {destination.name}
              </button>
            ))}
          </nav>
        )}
      </header>

      {detail !== null && (
        <SyncStatus destination={detail} onUpdate={handleDetailUpdate} />
      )}

      {error !== null && (
        <p className="error" role="alert">
          <strong>Could not load this destination.</strong> {error}
        </p>
      )}

      {detail !== null ? (
        <DestinationPage
          destination={detail}
          onDelete={handleDeleteDestination}
        />
      ) : (
        error === null &&
        selectedId !== null && (
          <p className="muted" role="status">
            Loading {destinations.find((d) => d.id === selectedId)?.name ?? ""}…
          </p>
        )
      )}

      {destinations.length === 0 && (
        <div className="empty" role="status">
          <p className="empty__title">No destinations yet.</p>
          <p className="empty__hint">
            Add a city and Pina will find its restaurants, cafés and sights for
            you.
          </p>
        </div>
      )}

      <div className="page__actions">
        <AddDestination
          tripId={trip.id}
          tripName={trip.name}
          onCreated={handleCreated}
        />
      </div>
    </main>
  );
}

/** the trip's name and dates, with edit and delete. */
function TripHeader({
  trip,
  destinationCount,
  onChange,
  onDeleted,
}: {
  trip: Trip;
  /** the live count; trip.destinations is from when the page loaded. */
  destinationCount: number;
  onChange: (trip: Trip) => void;
  onDeleted: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const dates = formatTripDates(trip.start_date, trip.end_date);

  async function handleSave(input: TripInput) {
    onChange(await updateTrip(trip.id, input));
    setEditing(false);
  }

  async function handleDelete() {
    const count = destinationCount;
    const also =
      count > 0
        ? ` This also deletes its ${count} destination${count === 1 ? "" : "s"} and their saved places.`
        : "";
    if (!window.confirm(`Delete ${trip.name}?${also}`)) {
      return;
    }
    try {
      await deleteTrip(trip.id);
    } catch (caught) {
      window.alert(
        caught instanceof Error ? caught.message : "Could not delete the trip.",
      );
      return;
    }
    onDeleted();
  }

  if (editing) {
    return (
      <div className="tripbar tripbar--editing">
        <TripForm
          title="Edit trip"
          submitLabel="Save"
          initial={{
            name: trip.name,
            start_date: trip.start_date,
            end_date: trip.end_date,
          }}
          onSubmit={handleSave}
          onCancel={() => setEditing(false)}
        />
        <button
          type="button"
          className="linkbutton tripbar__delete"
          onClick={() => void handleDelete()}
        >
          Delete this trip
        </button>
      </div>
    );
  }

  return (
    <div className="tripbar">
      <Link className="linkbutton tripbar__back" to="/">
        ← My trips
      </Link>
      <div className="tripbar__title">
        <span className="tripbar__name">{trip.name}</span>
        {dates && <span className="tripbar__dates">{dates}</span>}
        <button
          type="button"
          className="linkbutton"
          onClick={() => setEditing(true)}
        >
          Edit trip
        </button>
      </div>
    </div>
  );
}
