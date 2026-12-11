/**
 * one ask pina result: the place, why pina picked it (when ranked), a save
 * button, and its details when opened.
 */

import { useState } from "react";

import { saveSuggestion } from "./api";
import { PlaceInfo } from "./PlaceInfo";
import {
  CATEGORY_ICONS,
  CATEGORY_LABELS,
  FEATURE_LABELS,
  formatCuisine,
  type Place,
  type Suggestion,
} from "./types";

/** the summary line under a result: category, cuisine, a couple of features,
 *  and the street when known, which tells a chain's branches apart. */
function summary(result: Suggestion): string {
  const parts: string[] = [CATEGORY_LABELS[result.category]];
  const details = result.details;
  if (details) {
    if (details.cuisine.length > 0) {
      parts.push(details.cuisine.slice(0, 2).map(formatCuisine).join(", "));
    }
    parts.push(...details.features.slice(0, 2).map((f) => FEATURE_LABELS[f]));
    if (details.street) {
      parts.push(details.street);
    }
  }
  return parts.join(" · ");
}

/** one result row, compact until clicked. keeps its own saving state. */
export function AskResult({
  result,
  destinationId,
  destinationName,
  saved,
  expanded,
  onToggle,
  onSaved,
  onShowOnMap,
}: {
  result: Suggestion;
  destinationId: number;
  destinationName: string;
  saved: boolean;
  expanded: boolean;
  onToggle: () => void;
  onSaved: (place: Place) => void;
  onShowOnMap: (result: Suggestion) => void;
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSave() {
    setSaving(true);
    setError(null);
    try {
      // the same save as a map popup's.
      onSaved(await saveSuggestion(destinationId, result));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not save.");
    } finally {
      setSaving(false);
    }
  }

  const detailsId = `ask-details-${result.source_ref.replace("/", "-")}`;

  return (
    <li className={`ask__row${expanded ? " ask__row--open" : ""}`}>
      <div className="ask__rowhead">
        {/* save sits beside the toggle; a button can't contain a button. */}
        <button
          type="button"
          className="ask__toggle"
          aria-expanded={expanded}
          aria-controls={detailsId}
          onClick={onToggle}
        >
          <span className="place__icon" aria-hidden="true">
            {CATEGORY_ICONS[result.category]}
          </span>
          <span className="place__body">
            <span className="place__name">{result.name}</span>
            <span className="place__meta">{summary(result)}</span>
            {result.reason && (
              <span className="ask__reason">{result.reason}</span>
            )}
          </span>
          <span className="ask__chevron" aria-hidden="true">
            {expanded ? "▴" : "▾"}
          </span>
        </button>
        {saved ? (
          <span className="ask__saved">✓ Saved</span>
        ) : (
          <button
            type="button"
            className="linkbutton ask__save"
            onClick={handleSave}
            disabled={saving}
          >
            {saving ? "Saving…" : "Save"}
          </button>
        )}
      </div>

      {error !== null && (
        <span className="popup__error" role="alert">
          {error}
        </span>
      )}

      {expanded && (
        <div className="ask__details" id={detailsId}>
          <PlaceInfo
            name={result.name}
            near={destinationName}
            latitude={result.latitude}
            longitude={result.longitude}
            details={result.details}
            withoutSummary
          />
          <button
            type="button"
            className="linkbutton"
            onClick={() => onShowOnMap(result)}
          >
            Show on map
          </button>
        </div>
      )}
    </li>
  );
}
