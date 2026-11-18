import { DownloadIcon } from "lucide-react";

export function InstallExtension() {
  return (
    <div className="space-y-4">
      <DownloadLink href="/teky-copilot.zip" />
      <ol className="list-decimal space-y-1 pl-5" aria-label="Install steps">
        <li>
          Open the downloaded file and choose Extract all, into a folder you keep. Chrome runs the
          extension from that folder, so don’t delete it.
        </li>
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
      <p>
        To update later, unzip the new download over that same folder, replacing its files, then
        click the reload arrow on Teky Copilot in{" "}
        <span className="font-mono">chrome://extensions</span>. Keep one folder, so Chrome never has
        two copies.
      </p>
    </div>
  );
}

export function UpdateExtension({ href }: { href: string }) {
  return (
    <div className="space-y-2">
      <DownloadLink href={href} label="Download the new version" />
      <ol className="list-decimal space-y-1 pl-5" aria-label="Update steps">
        <li>Unzip it over the same folder you installed from, replacing the files there.</li>
        <li>
          Open <span className="font-mono">chrome://extensions</span> and click the reload arrow on
          Teky Copilot.
        </li>
      </ol>
    </div>
  );
}

function DownloadLink({
  href,
  label = "Download the extension",
}: {
  href: string;
  label?: string;
}) {
  return (
    <a
      href={href}
      download
      className="inline-flex items-center gap-2 font-medium underline underline-offset-4"
    >
      <DownloadIcon aria-hidden className="size-4" />
      {label}
    </a>
  );
}
