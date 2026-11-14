import { DownloadIcon } from "lucide-react";

export function InstallExtension() {
  return (
    <div className="space-y-4">
      <a
        href="/teky-copilot.zip"
        download
        className="inline-flex items-center gap-2 font-medium underline underline-offset-4"
      >
        <DownloadIcon aria-hidden className="size-4" />
        Download the extension
      </a>
      <ol className="list-decimal space-y-1 pl-5" aria-label="Install steps">
        <li>Open the downloaded file and choose Extract all, so you get a normal folder.</li>
        <li>
          In Chrome, type <span className="font-mono">chrome://extensions</span> into the address
          bar and press Enter.
        </li>
        <li>Turn on Developer mode, in the top right corner.</li>
        <li>Click Load unpacked and pick the folder you extracted.</li>
        <li>
          Come back here, click Pair the extension, and paste the connection code into the
          extension’s Connection code box.
        </li>
      </ol>
    </div>
  );
}
