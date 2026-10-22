import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { AtsAccount } from "@/lib/api/types";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { AtsAccountsCard } from "./ats-accounts-card";

const ACCOUNT: AtsAccount = {
  id: "00000000-0000-4000-8000-00000000bbbb",
  tenant: "cvshealth.wd1.myworkdayjobs.com",
  provider: "workday",
  email: "jordan@example.com",
  created_at: "2026-10-21T12:00:00Z",
  verified_at: "2026-10-21T12:03:00Z",
  last_used_at: null,
};

describe("AtsAccountsCard", () => {
  it("says when Teky hasn't made an account", async () => {
    renderWithProviders(<AtsAccountsCard />);
    expect(await screen.findByText("Teky hasn’t made any accounts yet.")).toBeInTheDocument();
  });

  it("shows a password only when asked, and hides it again", async () => {
    const asked: string[] = [];
    server.use(
      mockApi.get("/api/settings/ats-accounts", () => [ACCOUNT]),
      mockApi.post("/api/settings/ats-accounts/{account_id}/password", ({ request, params }) => {
        asked.push(`${String(params.account_id)} ${request.headers.get("content-type")}`);
        return { password: "Xy7!secret-pass-123" };
      }),
    );
    const { user } = renderWithProviders(<AtsAccountsCard />);

    const list = await screen.findByRole("list", { name: "Accounts" });
    expect(list).toHaveTextContent("cvshealth.wd1.myworkdayjobs.com");
    expect(list).toHaveTextContent("jordan@example.com");
    expect(within(list).getByText("Verified")).toBeInTheDocument();
    expect(list).not.toHaveTextContent("Xy7!secret-pass-123");
    expect(asked).toEqual([]);

    await user.click(
      screen.getByRole("button", {
        name: "Show the password for cvshealth.wd1.myworkdayjobs.com",
      }),
    );
    expect(
      await screen.findByLabelText("Password for cvshealth.wd1.myworkdayjobs.com"),
    ).toHaveTextContent("Xy7!secret-pass-123");
    expect(asked).toEqual([`${ACCOUNT.id} application/json`]);

    await user.click(
      screen.getByRole("button", {
        name: "Hide the password for cvshealth.wd1.myworkdayjobs.com",
      }),
    );
    expect(list).not.toHaveTextContent("Xy7!secret-pass-123");
  });
});
