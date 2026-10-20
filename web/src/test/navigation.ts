import { useSyncExternalStore } from "react";

/**
 * In-memory stand-in for next/navigation so URL-synced components re-render on router.replace:
 *   vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));
 */
// Next hands back the same searchParams object until the URL changes; hooks depending on it rely on that.
let current = snapshot("http://localhost/");
const listeners = new Set<() => void>();

function snapshot(href: string, base?: string) {
  const url = new URL(href, base);
  return { url, searchParams: url.searchParams };
}

function navigate(href: string) {
  current = snapshot(href, current.url.href);
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function useCurrent() {
  return useSyncExternalStore(subscribe, () => current);
}

const router = {
  push: navigate,
  replace: navigate,
  back: () => {},
  refresh: () => {},
  prefetch: () => {},
};

export const memoryRouter = {
  /** Start a test at this path, e.g. "/jobs?q=rust". */
  reset(href = "/") {
    current = snapshot(href, "http://localhost/");
    listeners.clear();
  },
  get pathname() {
    return current.url.pathname;
  },
  get searchParams() {
    return current.searchParams;
  },
};

export const nextNavigationMock = {
  useRouter: () => router,
  usePathname: () => useCurrent().url.pathname,
  useSearchParams: () => useCurrent().searchParams,
  useParams: () => ({}),
};
