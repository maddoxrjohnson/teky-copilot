import { makeAnalytics, makeAppSettings, makeHealth, makeSavedQuestions, page } from "./fixtures";
import { mockApi } from "./msw";

/** Baseline: a healthy API with nothing in it. Override per test with server.use(...). */
export const handlers = [
  mockApi.get("/health", () => makeHealth()),
  mockApi.get("/api/review-items", () => page([])),
  mockApi.get("/api/applications", () => page([])),
  mockApi.get("/api/jobs", () => page([])),
  mockApi.get("/api/ratings/next", () => ({ job: null, band: null, rated: 0, target: 60 })),
  mockApi.get("/api/outreach-drafts", () => page([])),
  mockApi.get("/api/events", () => page([])),
  mockApi.get("/api/companies", () => page([])),
  mockApi.get("/api/companies/{company_id}/contacts", () => []),
  mockApi.get("/api/copilot/pairings", () => []),
  mockApi.get("/api/copilot/waiting", () => []),
  mockApi.get("/api/copilot/extension", () => ({
    latest_version: null,
    download_url: "http://localhost:3000/teky-copilot.zip",
  })),
  mockApi.get("/api/settings", () => makeAppSettings()),
  mockApi.get("/api/settings/ats-accounts", () => []),
  mockApi.get("/api/answers/questions", () => makeSavedQuestions()),
  mockApi.get("/api/analytics", () => makeAnalytics()),
  mockApi.get("/api/resume/import", () => ({
    status: "none" as const,
    uploaded_at: null,
    error: null,
    master: null,
    profile: null,
    warnings: [],
    confirmed: false,
  })),
  // Set up already, so the shell doesn't send tests to the wizard.
  mockApi.get("/api/onboarding", () => ({
    resume: true,
    profile: true,
    preferences: true,
    gmail: true,
    extension: true,
    resume_pdf: true,
  })),
];
