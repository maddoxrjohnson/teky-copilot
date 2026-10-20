import { http, HttpResponse } from "msw";
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { makeHealth } from "@/test/fixtures";
import { apiUrl, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { HealthBadge } from "./health-badge";

describe("HealthBadge", () => {
  it("shows the api version when healthy", async () => {
    renderWithProviders(<HealthBadge />);
    expect(await screen.findByText("api 0.1.0")).toBeInTheDocument();
  });

  it("flags a degraded database", async () => {
    server.use(
      mockApi.get("/health", () => makeHealth({ status: "degraded", database: false }), 503),
    );
    renderWithProviders(<HealthBadge />);
    expect(await screen.findByText("database down")).toBeInTheDocument();
  });

  it("handles the api being offline", async () => {
    server.use(http.get(apiUrl("/health"), () => HttpResponse.error()));
    renderWithProviders(<HealthBadge />);
    expect(await screen.findByText("api unreachable")).toBeInTheDocument();
  });
});
