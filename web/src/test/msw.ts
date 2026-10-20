import { http, HttpResponse, type HttpResponseResolver } from "msw";

import { API_URL } from "@/lib/api/client";
import type { paths } from "@/lib/api/schema";

type Method = "get" | "post" | "put" | "patch" | "delete";
type PathsWith<M extends Method> = {
  [P in keyof paths]: paths[P][M] extends { responses: unknown } ? P : never;
}[keyof paths];

/** JSON body of the route's 2xx response, straight from the OpenAPI types. */
type SuccessBody<P extends keyof paths, M extends Method> = paths[P][M] extends {
  responses: infer R;
}
  ? {
      [S in keyof R]: S extends 200 | 201 | 202
        ? R[S] extends { content: { "application/json": infer B } }
          ? B
          : never
        : never;
    }[keyof R]
  : never;

type Resolver<P extends keyof paths, M extends Method> = (
  info: Parameters<HttpResponseResolver>[0],
) => SuccessBody<P, M> | Response | Promise<SuccessBody<P, M> | Response>;

/** "/api/jobs/{job_id}" -> "http://localhost:8000/api/jobs/:job_id" */
export function apiUrl(path: keyof paths) {
  return `${API_URL}${path.replace(/\{(\w+)\}/g, ":$1")}`;
}

function typed<M extends Method>(method: M) {
  return <P extends PathsWith<M>>(path: P, resolver: Resolver<P, M>, status = 200) =>
    http[method](apiUrl(path), async (info) => {
      const result = await resolver(info);
      return result instanceof Response ? result : HttpResponse.json(result, { status });
    });
}

/**
 * MSW handlers whose paths and response bodies are checked against the generated schema:
 *   mockApi.get("/api/jobs/{job_id}", ({ params }) => makeJobDetail({ id: params.job_id }))
 */
export const mockApi = {
  get: typed("get"),
  post: typed("post"),
  put: typed("put"),
  patch: typed("patch"),
  delete: typed("delete"),
};

export function apiError(status: number, code: string, detail: string) {
  return HttpResponse.json({ detail, code }, { status });
}
