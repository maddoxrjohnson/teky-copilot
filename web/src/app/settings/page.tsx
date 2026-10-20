import type { Metadata } from "next";

import { PageHeader } from "@/components/page-header";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";

export const metadata: Metadata = { title: "Settings" };

const reviewModes = [
  { name: "Applications", key: "review_mode_apply" },
  { name: "Email outreach", key: "review_mode_email" },
  { name: "LinkedIn outreach", key: "review_mode_linkedin" },
];

const modes = [
  { value: "all", description: "Everything waits for your approval." },
  { value: "low_confidence", description: "Only items Teky is unsure about wait for you." },
  { value: "none", description: "Nothing waits; items go out on their own." },
];

const planned = [
  "Search preferences: target roles, locations, workplace, and the minimum fit score worth tailoring for.",
  "Companies to watch or ignore, and how often their careers pages are rechecked.",
  "Connected accounts, such as the Gmail label job alerts are read from.",
];

export default function SettingsPage() {
  return (
    <>
      <PageHeader title="Settings" description="Search preferences and integrations." />
      <div className="max-w-3xl space-y-6">
        <p
          role="note"
          className="bg-muted/50 text-muted-foreground rounded-lg border px-3 py-2 text-sm"
        >
          The API doesn’t expose settings yet, so nothing here can be read or changed from the
          dashboard. For now they live in the backend’s <code>TEKY_*</code> environment variables.
        </p>

        <Card>
          <CardHeader>
            <CardTitle>Review modes</CardTitle>
            <CardDescription>
              How much goes through the review queue before leaving the machine. Every channel
              defaults to <strong>all</strong>.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <ul className="divide-y rounded-lg border">
              {reviewModes.map((mode) => (
                <li key={mode.key} className="flex items-center justify-between gap-4 px-3 py-2">
                  <div>
                    <p className="font-medium">{mode.name}</p>
                    <p className="text-muted-foreground text-xs">
                      <code>TEKY_{mode.key.toUpperCase()}</code>
                    </p>
                  </div>
                  <Badge variant="secondary">Default: all</Badge>
                </li>
              ))}
            </ul>
            <dl className="grid gap-x-4 gap-y-1 text-sm sm:grid-cols-[auto_1fr]">
              {modes.map((mode) => (
                <div key={mode.value} className="contents">
                  <dt>
                    <code>{mode.value}</code>
                  </dt>
                  <dd className="text-muted-foreground">{mode.description}</dd>
                </div>
              ))}
            </dl>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Coming later</CardTitle>
          </CardHeader>
          <CardContent>
            <ul className="text-muted-foreground list-disc space-y-1 pl-5 text-sm">
              {planned.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          </CardContent>
        </Card>
      </div>
    </>
  );
}
