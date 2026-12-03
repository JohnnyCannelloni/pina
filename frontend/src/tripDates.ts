/**
 * trip dates for display: "12–15 Mar 2027", "28 Mar – 2 Apr 2027",
 * "From 12 Mar 2027". the api sends plain "YYYY-MM-DD" dates.
 */

const DAY_MONTH_YEAR = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
});
const DAY_MONTH = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
});
const DAY = new Intl.DateTimeFormat("en-GB", { day: "numeric" });

/** "2027-03-12" as a local date. new Date("2027-03-12") would be utc
 *  midnight, which shows as the 11th west of greenwich. */
function parse(value: string): Date {
  const [year, month, day] = value.split("-").map(Number);
  return new Date(year ?? 1970, (month ?? 1) - 1, day ?? 1);
}

export function formatTripDates(
  start: string | null,
  end: string | null,
): string | null {
  if (start && end) {
    const from = parse(start);
    const to = parse(end);
    if (start === end) {
      return DAY_MONTH_YEAR.format(from);
    }
    if (from.getFullYear() !== to.getFullYear()) {
      return `${DAY_MONTH_YEAR.format(from)} – ${DAY_MONTH_YEAR.format(to)}`;
    }
    if (from.getMonth() !== to.getMonth()) {
      return `${DAY_MONTH.format(from)} – ${DAY_MONTH_YEAR.format(to)}`;
    }
    return `${DAY.format(from)}–${DAY_MONTH_YEAR.format(to)}`;
  }
  if (start) {
    return `From ${DAY_MONTH_YEAR.format(parse(start))}`;
  }
  if (end) {
    return `Until ${DAY_MONTH_YEAR.format(parse(end))}`;
  }
  return null;
}

/** where a trip is in time, for its badge and its place on my trips. */
export type TripTiming =
  | { kind: "now" }
  | { kind: "upcoming"; days: number }
  | { kind: "ended" }
  | { kind: "undated" };

/** today as "YYYY-MM-DD" in the viewer's own time zone. */
export function todayIso(now: Date = new Date()): string {
  const month = String(now.getMonth() + 1).padStart(2, "0");
  const day = String(now.getDate()).padStart(2, "0");
  return `${now.getFullYear()}-${month}-${day}`;
}

const DAY_MS = 24 * 60 * 60 * 1000;

export function tripTiming(
  start: string | null,
  end: string | null,
  today: string = todayIso(),
): TripTiming {
  // "YYYY-MM-DD" strings compare correctly as text.
  if (start !== null && today < start) {
    const days = Math.round((parse(start).getTime() - parse(today).getTime()) / DAY_MS);
    return { kind: "upcoming", days };
  }
  if (end !== null && today > end) {
    return { kind: "ended" };
  }
  if (start !== null) {
    // started, and not over (or no end date).
    return { kind: "now" };
  }
  return { kind: "undated" };
}

export function timingLabel(timing: TripTiming): string {
  switch (timing.kind) {
    case "now":
      return "Now";
    case "ended":
      return "Ended";
    case "undated":
      return "No dates yet";
    case "upcoming":
      return timing.days === 1 ? "Tomorrow" : `In ${timing.days} days`;
  }
}

/** on my trips: happening now, then upcoming (soonest first), then undated,
 *  then ended (most recent first). stable within each group. */
export function sortByTiming<T extends { start_date: string | null; end_date: string | null }>(
  trips: T[],
  today: string = todayIso(),
): T[] {
  const rank = (trip: T): [number, number] => {
    const timing = tripTiming(trip.start_date, trip.end_date, today);
    switch (timing.kind) {
      case "now":
        return [0, 0];
      case "upcoming":
        return [1, timing.days];
      case "undated":
        return [2, 0];
      case "ended":
        // later end first.
        return [3, -parse(trip.end_date ?? today).getTime()];
    }
  };
  return trips
    .map((trip, index) => ({ trip, index, key: rank(trip) }))
    .sort((a, b) => a.key[0] - b.key[0] || a.key[1] - b.key[1] || a.index - b.index)
    .map(({ trip }) => trip);
}
