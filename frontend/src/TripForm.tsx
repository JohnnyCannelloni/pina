/**
 * create or edit a trip: a name and optional dates. the server checks the
 * same rules; checking here too gives an answer before the round trip.
 */

import { useState, type FormEvent } from "react";

import type { TripInput } from "./types";

interface TripFormProps {
  title: string;
  submitLabel: string;
  initial?: TripInput;
  onSubmit: (trip: TripInput) => Promise<void>;
  onCancel?: () => void;
}

const EMPTY: TripInput = { name: "", start_date: null, end_date: null };

export function TripForm({
  title,
  submitLabel,
  initial = EMPTY,
  onSubmit,
  onCancel,
}: TripFormProps) {
  const [name, setName] = useState(initial.name);
  const [start, setStart] = useState(initial.start_date ?? "");
  const [end, setEnd] = useState(initial.end_date ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // "YYYY-MM-DD" strings compare correctly as text.
  const datesOutOfOrder = start !== "" && end !== "" && end < start;
  const canSave = name.trim() !== "" && !datesOutOfOrder && !saving;

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    if (!canSave) {
      return;
    }
    setSaving(true);
    setError(null);
    try {
      await onSubmit({
        name: name.trim(),
        start_date: start || null,
        end_date: end || null,
      });
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not save.");
      setSaving(false);
    }
  }

  return (
    <form className="card tripform" onSubmit={handleSubmit}>
      <h2 className="form__title">{title}</h2>

      <label className="field">
        <span className="field__label">Name</span>
        <input
          className="field__input"
          type="text"
          value={name}
          maxLength={80}
          placeholder="e.g. Weekend in Rome"
          onChange={(event) => setName(event.target.value)}
          required
          autoFocus
        />
      </label>

      <div className="form__row tripform__dates">
        <label className="field field--grow">
          <span className="field__label">From (optional)</span>
          <input
            className="field__input"
            type="date"
            value={start}
            onChange={(event) => setStart(event.target.value)}
          />
        </label>
        <label className="field field--grow">
          <span className="field__label">To (optional)</span>
          <input
            className="field__input"
            type="date"
            value={end}
            min={start || undefined}
            onChange={(event) => setEnd(event.target.value)}
          />
        </label>
      </div>

      {datesOutOfOrder && (
        <p className="error" role="alert">
          The trip can't end before it starts.
        </p>
      )}
      {error !== null && (
        <p className="error" role="alert">
          <strong>Could not save.</strong> {error}
        </p>
      )}

      <div className="tripform__actions">
        <button type="submit" className="button" disabled={!canSave}>
          {saving ? "Saving…" : submitLabel}
        </button>
        {onCancel && (
          <button type="button" className="linkbutton" onClick={onCancel}>
            Cancel
          </button>
        )}
      </div>
    </form>
  );
}
