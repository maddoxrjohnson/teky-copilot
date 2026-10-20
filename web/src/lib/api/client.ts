import createClient from "openapi-fetch";

import type { paths } from "./schema";

export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

/** A full URL for links, iframes and images, which can't go through the fetch client. */
export function apiUrl(path: string) {
  return `${API_URL}${path}`;
}

export const api = createClient<paths>({
  baseUrl: API_URL,
  // Resolve fetch per call so test interceptors (MSW) patched after import still apply.
  fetch: (request) => globalThis.fetch(request),
});

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    /** The full error body, for the few errors that carry more than {detail, code}. */
    readonly body: unknown = null,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

type Result<T> = { data?: T; error?: unknown; response: Response };

/** Return the data of an openapi-fetch result or throw an ApiError built from the {detail, code} body. */
export async function unwrap<T>(result: Result<T> | Promise<Result<T>>): Promise<T> {
  const { data, error, response } = await result;
  if (error !== undefined || !response.ok) {
    const body = (error ?? {}) as { detail?: unknown; code?: unknown };
    throw new ApiError(
      response.status,
      typeof body.code === "string" ? body.code : "http_error",
      typeof body.detail === "string" ? body.detail : response.statusText || "Request failed",
      error ?? null,
    );
  }
  return data as T;
}
