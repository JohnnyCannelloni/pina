/**
 * load data when a page opens, and again when its inputs change.
 *
 * the same few lines every page needs: start loading, keep the result or the
 * error, and ignore an answer that arrives after the page moved on (left, or
 * switched to another trip or destination). `setData` lets the page update
 * what it loaded, e.g. after saving or deleting, without fetching again.
 */

import {
  useCallback,
  useEffect,
  useState,
  type DependencyList,
  type SetStateAction,
} from "react";

interface Loaded<T> {
  data: T | null;
  /** the error thrown by `load`, e.g. an ApiError with its status. */
  error: Error | null;
  loading: boolean;
}

export function useLoad<T>(
  load: () => Promise<T>,
  deps: DependencyList,
): Loaded<T> & { setData: (update: SetStateAction<T | null>) => void } {
  const [state, setState] = useState<Loaded<T>>({
    data: null,
    error: null,
    loading: true,
  });

  useEffect(() => {
    let active = true;
    // clear first, so the previous trip or city doesn't flash.
    setState({ data: null, error: null, loading: true });
    load().then(
      (data) => {
        if (active) {
          setState({ data, error: null, loading: false });
        }
      },
      (caught: unknown) => {
        if (active) {
          const error =
            caught instanceof Error ? caught : new Error("Could not load.");
          setState({ data: null, error, loading: false });
        }
      },
    );
    return () => {
      active = false;
    };
    // `load` is a new function every render; `deps` says when it really changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  const setData = useCallback((update: SetStateAction<T | null>) => {
    setState((current) => ({
      ...current,
      data:
        typeof update === "function"
          ? (update as (previous: T | null) => T | null)(current.data)
          : update,
    }));
  }, []);

  return { ...state, setData };
}
