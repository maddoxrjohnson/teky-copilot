import { ExternalLinkIcon } from "lucide-react";

export const STORE_URL =
  "https://chromewebstore.google.com/detail/teky-copilot/ajhmepdlddpcmblfhkaehlehncpfcgpa";

export function InstallExtension() {
  return (
    <div className="space-y-4">
      <a
        href={STORE_URL}
        target="_blank"
        rel="noreferrer"
        className="inline-flex items-center gap-2 font-medium underline underline-offset-4"
      >
        <ExternalLinkIcon aria-hidden className="size-4" />
        Get Teky Copilot from the Chrome Web Store
      </a>
      <ol className="list-decimal space-y-1 pl-5" aria-label="Install steps">
        <li>Open the link and click Add to Chrome.</li>
        <li>
          If you installed a downloaded copy before, open{" "}
          <span className="font-mono">chrome://extensions</span> and click Remove on that one, so
          Chrome has a single Teky Copilot.
        </li>
        <li>
          Come back here, click Pair the extension, and paste the connection code into the
          extension’s Connection code box.
        </li>
      </ol>
      <p>Chrome updates it on its own from the Web Store.</p>
    </div>
  );
}

export function UpdateExtension() {
  return (
    <ol className="list-decimal space-y-1 pl-5" aria-label="Update steps">
      <li>Chrome installs new versions from the Web Store on its own, usually within a day.</li>
      <li>
        To get it now, open <span className="font-mono">chrome://extensions</span>, turn on
        Developer mode and click Update.
      </li>
    </ol>
  );
}
