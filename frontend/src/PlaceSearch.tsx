/**
 * find a map place by name, for when you already know what you want.
 *
 *   typing -> (300 ms pause) -> searchPlaces() -> GET /api/destinations/{id}/search
 *   -> onResults(results), which DestinationPage keeps so the map can draw them
 *
 * results use ask pina's row, so saving and "show on map" work the same way.
 * only places in pina's map data can be found or saved.
 */

import { useEffect, useMemo, useState } from "react";

import { searchPlaces } from "./api";
import { AskResult } from "./AskResult";
import type { DestinationDetail, Place, Suggestion } from "./types";

/** the backend rejects shorter searches. */
const MIN_LENGTH = 2;

/** wait this long after the last keystroke, so typing sends one request. */
const DEBOUNCE_MS = 300;

interface PlaceSearchProps {
  destination: DestinationDetail;
  /** saved places, to mark results that are already saved. */
  places: Place[];
  /** the latest results; null when there's no search. */
  results: Suggestion[] | null;
  /** must keep the same identity between renders (useCallback). */
  onResults: (results: Suggestion[] | null) => void;
  onSaved: (place: Place) => void;
  onShowOnMap: (result: Suggestion) => void;
}

export function PlaceSearch({
  destination,
  places,
  results,
  onResults,
  onSaved,
  onShowOnMap,
}: PlaceSearchProps) {
  const [query, setQuery] = useState("");
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // one row open at a time, as in ask pina.
  const [expandedRef, setExpandedRef] = useState<string | null>(null);

  const savedRefs = useMemo(
    () => new Set(places.map((place) => place.source_ref)),
    [places],
  );

  const trimmed = query.trim();

  useEffect(() => {
    setError(null);
    setExpandedRef(null);
    if (trimmed.length < MIN_LENGTH) {
      setSearching(false);
      onResults(null);
      return;
    }

    // abort the previous request, so a slow answer can't replace a newer one.
    const controller = new AbortController();
    setSearching(true);
    const timer = window.setTimeout(async () => {
      try {
        const found = await searchPlaces(
          destination.id,
          trimmed,
          controller.signal,
        );
        onResults(found);
      } catch (caught) {
        if (!controller.signal.aborted) {
          setError(caught instanceof Error ? caught.message : "Search failed.");
          onResults(null);
        }
      } finally {
        if (!controller.signal.aborted) {
          setSearching(false);
        }
      }
    }, DEBOUNCE_MS);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
    // onResults must be stable (useCallback in the parent), or every render
    // would search again.
  }, [trimmed, destination.id, onResults]);

  return (
    <div className="card search">
      <label className="field__label" htmlFor="place-search">
        Find a place by name
      </label>
      <input
        id="place-search"
        className="field__input"
        type="search"
        value={query}
        maxLength={80}
        placeholder={`e.g. a café or restaurant in ${destination.name}`}
        onChange={(event) => setQuery(event.target.value)}
        autoComplete="off"
      />

      {searching && (
        <p className="muted" role="status">
          Searching…
        </p>
      )}

      {error !== null && (
        <p className="error" role="alert">
          {error}
        </p>
      )}

      {!searching && results !== null && results.length === 0 && (
        <p className="muted" role="status">
          No places named “{trimmed}” in {destination.name}. Only places on
          Pina's map can be saved.
        </p>
      )}

      {!searching && results !== null && results.length > 0 && (
        <ul className="places search__results">
          {results.map((result) => (
            <AskResult
              key={result.source_ref}
              result={result}
              destinationId={destination.id}
              destinationName={destination.name}
              saved={savedRefs.has(result.source_ref)}
              expanded={expandedRef === result.source_ref}
              onToggle={() =>
                setExpandedRef((current) =>
                  current === result.source_ref ? null : result.source_ref,
                )
              }
              onSaved={onSaved}
              onShowOnMap={onShowOnMap}
            />
          ))}
        </ul>
      )}
    </div>
  );
}
