"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import useSWR, { SWRConfig } from "swr";
import { AnimationPreferenceProvider } from "@/lib/animation-preference";
import { parseSessionPayload, type SessionData } from "@/lib/session-payload";
import {
  SESSION_WAKING_AFTER_MS,
  SessionCheckError,
  classifySessionStatus,
  isUnauthorizedError,
  parseRetryAfterMs,
  runSessionCheck,
  sessionAttemptTimeoutMs,
} from "@/lib/session-check";

export type { SessionData };

export type ActiveDataset = {
  id: string;
  filename: string;
  uploadedAt: string;
  rows: number;
  columns: string[];
  preview: Record<string, string | number | null>[];
  mapping: Record<string, string | null>;
  profile: Record<string, string[]>;
  quality: { missing_cells: number; columns_with_missing_values: number; duplicate_rows: number };
};

export type DatasetSummary = {
  id: string;
  filename: string;
  file_type: string;
  rows: number;
  size_bytes: number;
  created_at: string;
  validation_status: string;
};

type ApiError = Error & { status?: number };

const REQUEST_TIMEOUT_MS = 20000;

async function fetchJson<T>(url: string): Promise<T> {
  // A backend that is still booting (or unreachable) must never leave the UI
  // on the session screen forever. Abort and surface a retryable error instead.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  let response: Response;
  try {
    response = await fetch(url, { cache: "no-store", signal: controller.signal });
  } catch (reason) {
    const error = new Error(
      reason instanceof DOMException && reason.name === "AbortError"
        ? "The analytics service took too long to respond. Check that the Python API is running, then retry."
        : "The analytics service could not be reached. Check your connection and that the Python API is running, then retry.",
    ) as ApiError;
    error.status = 0;
    throw error;
  } finally {
    clearTimeout(timer);
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(payload.detail || "Could not load workspace data.") as ApiError;
    error.status = response.status;
    throw error;
  }
  return payload as T;
}

export { fetchJson };

export { parseSessionPayload } from "@/lib/session-payload";

export const SESSION_KEY = "/api/retailmind/auth/session";

/** At most one session re-check per this window after a data request 401s. */
const EXPIRY_RECHECK_INTERVAL_MS = 5_000;

/**
 * One session attempt under its own abort budget.
 *
 * Every failure is normalised into a SessionCheckError so the retry policy in
 * `runSessionCheck` can tell a sleeping backend (retry) from a rejected cookie
 * (never retry) without inspecting free-form messages.
 */
async function requestSession(url: string, attempt: number): Promise<SessionData> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), sessionAttemptTimeoutMs(attempt));
  try {
    const response = await fetch(url, {
      cache: "no-store",
      credentials: "same-origin",
      headers: { accept: "application/json" },
      signal: controller.signal,
    });
    if (!response.ok) {
      const { kind, retryable, message } = classifySessionStatus(response.status);
      // The proxy's Retry-After is authoritative for the pause that follows.
      throw new SessionCheckError(
        message,
        response.status,
        kind,
        retryable,
        parseRetryAfterMs(response.headers.get("retry-after")),
      );
    }
    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      throw new SessionCheckError(
        "The analytics service returned an unexpected response. Retry the check.",
        502,
        "invalid",
        false,
      );
    }
    try {
      return parseSessionPayload(payload);
    } catch {
      // A 2xx body that is not a session is a gateway/proxy problem, not a cold
      // start: retrying would repeat the same wrong answer.
      throw new SessionCheckError(
        "The analytics service returned an unexpected response. Retry the check.",
        502,
        "invalid",
        false,
      );
    }
  } catch (reason) {
    if (reason instanceof SessionCheckError) throw reason;
    const timedOut = reason instanceof DOMException && reason.name === "AbortError";
    const { kind, retryable, message } = classifySessionStatus(0);
    throw new SessionCheckError(
      timedOut
        ? "The analytics server is taking longer than usual to respond. It may still be waking up."
        : message,
      0,
      kind,
      retryable,
    );
  } finally {
    clearTimeout(timer);
  }
}

type DatasetContextValue = {
  dataset: ActiveDataset | null;
  datasets: DatasetSummary[];
  datasetsLoading: boolean;
  setDataset: (dataset: ActiveDataset | null) => void;
  resetDatasetSelection: () => void;
  refreshDatasets: () => Promise<unknown>;
};

/**
 * What the shell may show. `validating` and `waking` are both "no answer yet",
 * but only `waking` promises a slow cold start instead of a normal wait, and
 * `error` means the bounded retry budget is spent.
 */
export type SessionPhase = "validating" | "waking" | "ready" | "unauthenticated" | "error";

type SessionContextValue = {
  session: SessionData | null;
  sessionPhase: SessionPhase;
  sessionError: SessionCheckError | undefined;
  retrySession: () => Promise<unknown>;
};

const DatasetContext = createContext<DatasetContextValue | null>(null);
const SessionContext = createContext<SessionContextValue | null>(null);

const ACTIVE_DATASET_PREFIX = "retailmind_active_dataset";

function storageKeyFor(session: SessionData | undefined): string | null {
  return session ? `${ACTIVE_DATASET_PREFIX}:${session.user.id}` : null;
}

// The persisted dataset id is read from localStorage through an external store
// so it is never copied into React state inside an effect (which would trigger
// a cascading render on boot).
const activeDatasetListeners = new Set<() => void>();

function subscribeActiveDataset(listener: () => void): () => void {
  activeDatasetListeners.add(listener);
  const onStorage = (event: StorageEvent) => {
    if (!event.key || event.key.startsWith(ACTIVE_DATASET_PREFIX)) listener();
  };
  window.addEventListener("storage", onStorage);
  return () => {
    activeDatasetListeners.delete(listener);
    window.removeEventListener("storage", onStorage);
  };
}

function notifyActiveDatasetChange(): void {
  for (const listener of activeDatasetListeners) listener();
}

function readPersistedDatasetId(storageKey: string | null): string | null {
  if (!storageKey) return null;
  try {
    return window.localStorage.getItem(storageKey);
  } catch {
    return null;
  }
}

export function AppProviders({ children }: { children: ReactNode }) {
  const [slowStart, setSlowStart] = useState(false);
  const [retrying, setRetrying] = useState(false);
  /**
   * The cached session a data 401 was observed for. Storing the payload itself
   * (not a boolean) means a newly signed-in session is valid again on the very
   * next render, without an effect that could race the shell's redirect.
   */
  const [expiredSession, setExpiredSession] = useState<SessionData | null>(null);

  // Retries live inside the fetcher (bounded, with backoff) instead of SWR's
  // fixed-interval retry, so a cold start is retried a few times and then stops.
  const loadSession = useCallback(async () => {
    setRetrying(false);
    const result = await runSessionCheck<SessionData>({
      attempt: (attempt) => requestSession(SESSION_KEY, attempt),
      onRetry: () => setRetrying(true),
    });
    setRetrying(false);
    if (!result.ok) throw result.failure;
    return result.data;
  }, []);

  const { data: session, error: sessionError, isLoading: sessionLoading, mutate: revalidateSession } = useSWR<SessionData>(
    SESSION_KEY,
    loadSession,
    {
      // Focus and reconnect revalidation fired extra session requests on every
      // tab switch. The session is revalidated on sign-in, sign-out and retry.
      revalidateOnFocus: false,
      revalidateOnReconnect: false,
      dedupingInterval: 120000,
      shouldRetryOnError: false,
      errorRetryCount: 0,
    },
  );

  // A check that is still running after a couple of seconds is much more likely
  // to be a sleeping free instance than a slow database, so say so early. The
  // flag is only ever set from the timer callback (never synchronously in the
  // effect body), and a resolved session outranks it in `sessionPhase`.
  useEffect(() => {
    if (!sessionLoading || sessionError) return;
    const timer = setTimeout(() => setSlowStart(true), SESSION_WAKING_AFTER_MS);
    return () => clearTimeout(timer);
  }, [sessionError, sessionLoading]);

  const retrySession = useCallback(() => {
    setSlowStart(false);
    setRetrying(false);
    return revalidateSession();
  }, [revalidateSession]);

  // A 401 from any authenticated data request means the cookie expired while
  // the tab stayed open. Re-check the session so the shell can redirect to
  // sign-in instead of leaving the user on a page full of errors. Only a 401
  // qualifies: a 500, a 422 or a dropped connection is not a session decision,
  // and the throttle (plus SWR's own request deduping) keeps this to one extra
  // request even when several panels fail at once.
  const lastExpiryCheck = useRef(0);
  const handleDataError = useCallback((error: unknown) => {
    if (!isUnauthorizedError(error)) return;
    const now = Date.now();
    if (now - lastExpiryCheck.current < EXPIRY_RECHECK_INTERVAL_MS) return;
    lastExpiryCheck.current = now;
    setSlowStart(false);
    setRetrying(false);
    // The 401 itself is proof that the cookie is no longer valid. It has to be
    // recorded explicitly: SWR keeps the last successful session in its cache
    // when a revalidation fails, so without this the shell would stay "ready"
    // over a page full of errors. The re-check then replaces the stale entry
    // with the server's real answer.
    setExpiredSession(session ?? null);
    void revalidateSession().catch(() => undefined);
  }, [revalidateSession, session]);
  const swrConfig = useMemo(() => ({ onError: handleDataError }), [handleDataError]);

  const { data: datasetIndex, isLoading: datasetsLoading, mutate: refreshDatasets } = useSWR<{ datasets: DatasetSummary[] }>(
    session ? "/api/retailmind/datasets" : null,
    fetchJson,
    { revalidateOnFocus: true, dedupingInterval: 30000, keepPreviousData: true, shouldRetryOnError: false, onError: handleDataError },
  );
  const [datasetOverride, setDatasetOverride] = useState<ActiveDataset | null | undefined>(undefined);
  const storageKey = storageKeyFor(session);

  // Restore the dataset the user last chose. Keyed per user so one account can
  // never inherit another account's selection.
  const persistedId = useSyncExternalStore(
    subscribeActiveDataset,
    () => readPersistedDatasetId(storageKey),
    () => null,
  );

  // A stored id is trusted only while it still appears in this user's list, so
  // a deleted or foreign id silently falls back to the newest dataset.
  const validPersistedId = persistedId && datasetIndex?.datasets.some((entry) => entry.id === persistedId)
    ? persistedId
    : null;

  const defaultDatasetId = datasetOverride === undefined
    ? (validPersistedId ?? datasetIndex?.datasets[0]?.id)
    : undefined;

  const { data: savedDataset } = useSWR<{
    dataset_id: string;
    filename: string;
    created_at?: string | null;
    row_count: number;
    columns: string[];
    preview: ActiveDataset["preview"];
    mapping: ActiveDataset["mapping"];
    profile: ActiveDataset["profile"];
    quality: ActiveDataset["quality"];
  }>(
    session && defaultDatasetId ? `/api/retailmind/datasets/${encodeURIComponent(defaultDatasetId)}` : null,
    fetchJson,
    { revalidateOnFocus: false, dedupingInterval: 30000, keepPreviousData: true, shouldRetryOnError: false, onError: handleDataError },
  );

  const selectDataset = useCallback((next: ActiveDataset | null) => {
    setDatasetOverride(next);
    if (typeof window === "undefined" || !storageKey) return;
    try {
      if (next) window.localStorage.setItem(storageKey, next.id);
      else window.localStorage.removeItem(storageKey);
    } catch {
      /* The selection still applies to this session. */
    }
    notifyActiveDatasetChange();
  }, [storageKey]);

  const resetDatasetSelection = useCallback(() => {
    setDatasetOverride(undefined);
    if (typeof window === "undefined" || !storageKey) return;
    try {
      window.localStorage.removeItem(storageKey);
    } catch {
      /* The default dataset still applies. */
    }
    notifyActiveDatasetChange();
  }, [storageKey]);

  const datasetValue = useMemo(() => {
    const activeDataset: ActiveDataset | null = (sessionError as ApiError | undefined)?.status === 401
      ? null
      : datasetOverride === undefined
        ? savedDataset
          ? {
              id: savedDataset.dataset_id,
              filename: savedDataset.filename,
              uploadedAt: savedDataset.created_at ?? "",
              rows: savedDataset.row_count,
              columns: savedDataset.columns,
              preview: savedDataset.preview,
              mapping: savedDataset.mapping,
              profile: savedDataset.profile,
              quality: savedDataset.quality,
            }
          : null
        : datasetOverride;
    return {
      dataset: activeDataset,
      datasets: datasetIndex?.datasets ?? [],
      datasetsLoading,
      setDataset: selectDataset,
      resetDatasetSelection,
      refreshDatasets,
    };
  }, [datasetIndex?.datasets, datasetsLoading, datasetOverride, refreshDatasets, resetDatasetSelection, savedDataset, selectDataset, sessionError]);
  const sessionFailure = sessionError as SessionCheckError | undefined;
  const sessionExpired = Boolean(session) && expiredSession === session;
  const sessionPhase: SessionPhase = session && !sessionExpired
    ? "ready"
    : sessionExpired || sessionFailure?.status === 401
      ? "unauthenticated"
      : sessionFailure
        ? "error"
        : slowStart || retrying
          ? "waking"
          : "validating";
  const sessionValue = useMemo(() => ({
    // An expired session must never be handed out as valid: the sign-in page
    // keys its own redirect off this value and would bounce straight back into
    // the workspace.
    session: sessionExpired ? null : session ?? null,
    sessionPhase,
    sessionError: sessionFailure,
    retrySession: () => retrySession(),
  }), [session, sessionExpired, sessionPhase, sessionFailure, retrySession]);

  return (
    <AnimationPreferenceProvider>
      <SessionContext.Provider value={sessionValue}>
        <DatasetContext.Provider value={datasetValue}>
          <SWRConfig value={swrConfig}>{children}</SWRConfig>
        </DatasetContext.Provider>
      </SessionContext.Provider>
    </AnimationPreferenceProvider>
  );
}

export function useDataset() {
  const context = useContext(DatasetContext);
  if (!context) throw new Error("useDataset must be used inside AppProviders.");
  return context;
}

export function useSession() {
  const context = useContext(SessionContext);
  if (!context) throw new Error("useSession must be used inside AppProviders.");
  return context;
}
