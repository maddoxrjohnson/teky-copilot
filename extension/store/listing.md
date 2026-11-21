# Chrome Web Store listing: Teky Copilot

Visibility: Unlisted. Privacy policy: https://maddox.teky.example.com/privacy

## Short description (max 132 characters)

Fills the job application form you have open from your own Teky server. You review it and press Submit yourself.

(112 characters.)

## Category

Productivity (alternative: Workflow & Planning).

## Detailed description

Teky Copilot is the browser half of Teky, a self-hosted job-application assistant. Teky finds jobs, scores them against your profile and prepares an application. You approve it in the Teky dashboard. The extension then fills in the real application form on the company's site from those approved answers.

It needs your own Teky server. You pair it once by pasting a connection code from your Teky dashboard. Without a server it does nothing.

What it does, only when you click a button in its popup:

- Reads the form on the tab you have open and fills in the answers you already approved, including attaching your resume. It highlights anything it could not answer so you can finish it.
- "Send this job to Teky": sends the job's title, company, location and description from the listing you are viewing, so Teky can score it and prepare an application.
- Types a draft networking note you approved into the LinkedIn note or message box you have opened.

What it does not do:

- It never presses Submit, Next, Apply or Send. You review the form and submit it yourself.
- On LinkedIn, Indeed, Handshake and Hiring Cafe it only types into fields. It does not pick dropdown options or tick boxes there.
- It sends data only to your own Teky server. No analytics, no telemetry, no ads, no third parties.
- It loads no remote code.

Teky Copilot is not affiliated with LinkedIn, Indeed, Handshake or Hiring Cafe.

## Single purpose

Fill in the job application form the user has open with answers they approved in their own Teky server, and let them review and submit it themselves.

## Permission justifications

**activeTab**: The extension reads and fills the form on the tab the user is looking at, and only after they click a button in the popup. activeTab gives it temporary access to that one tab for that click, so it needs no host permissions and has no access to any other tab or site.

**scripting**: After a click in the popup, the extension calls `chrome.scripting.executeScript` on the active tab to inject its own packaged script (`inject.js`) and then run one function from it: read the form's fields, type the approved answers into them, read the job listing, or insert an approved note. Nothing is injected in the background or on any page the user has not clicked on. All injected code ships inside the extension package.

**storage**: `chrome.storage.local` holds the pairing settings the user pasted in: `baseUrl` (the address of their Teky server), `token` (the pairing token), and `accessId` and `accessSecret` (a Cloudflare Access service token, only when their server sits behind Cloudflare Access). `chrome.storage.session` holds, for a few minutes, which Teky job a tab's listing was sent as (`sent:<tab id>`), so the company Apply page that opens from it can be tied to the same job. Session storage is cleared when the browser closes.

No host permissions are requested. Requests go to the user's own server, whose address differs per user.

## Remote code

Remote code: No. The extension does not load or run code from any remote source; every script is bundled in the package. There is no `eval`, no remotely hosted script and no WebAssembly.

## Data usage disclosure

Categories to tick:

- Personally identifiable information: the form's fields and the answers filled in (name, contact details and similar that the user's own form asks for). Sent only to the user's own Teky server.
- Authentication information: the pairing token and the optional Cloudflare Access service token the user pasted in. Stored in the browser and sent only to the user's own Teky server, as request headers.
- Website content: the job listing text, the form's field labels and options, and the page's address and title. Sent only to the user's own Teky server.

Not collected: health information, financial and payment information, personal communications, location, web history, user activity (no keystroke, click or scroll tracking).

Certifications (all three apply, tick all):

1. I do not sell or transfer user data to third parties, outside of the approved use cases.
2. I do not use or transfer user data for purposes that are unrelated to my item's single purpose.
3. I do not use or transfer user data to determine creditworthiness or for lending purposes.

## Privacy policy URL

https://maddox.teky.example.com/privacy

## Test instructions for the reviewer

The extension needs a paired Teky server, which is self-hosted and has no public sign-up. Without a connection code the popup shows "Not connected" and offers no actions. A reviewer cannot pair without being given a server; provide a demo server's connection code in the submission's test-instructions field if the review asks for one.
