import * as esbuild from "esbuild";
import { execFileSync } from "node:child_process";
import { cpSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";

const watch = process.argv.includes("--watch");
const store = process.argv.includes("--store");

rmSync("dist", { recursive: true, force: true });
cpSync("public", "dist", { recursive: true });

const options = {
  entryPoints: { popup: "src/popup/popup.ts", inject: "src/page/inject.ts" },
  outdir: "dist",
  bundle: true,
  format: "iife",
  target: "chrome120",
  minify: !watch,
  sourcemap: watch ? "inline" : false,
  logLevel: "info",
};

if (watch) {
  const ctx = await esbuild.context(options);
  await ctx.watch();
} else {
  await esbuild.build(options);
}

if (store) {
  // The Web Store assigns its own ID and rejects a manifest with a "key"; the unpacked build
  // keeps it so the extension's ID stays fixed there.
  const manifest = JSON.parse(readFileSync("dist/manifest.json", "utf8"));
  delete manifest.key;
  rmSync("dist-store", { recursive: true, force: true });
  mkdirSync("dist-store/stage", { recursive: true });
  cpSync("dist", "dist-store/stage", { recursive: true });
  writeFileSync("dist-store/stage/manifest.json", JSON.stringify(manifest, null, 2) + "\n");
  const zip = resolve("dist-store", `teky-copilot-${manifest.version}.zip`);
  execFileSync("zip", ["-r", "-X", zip, "."], { cwd: "dist-store/stage", stdio: "inherit" });
  rmSync("dist-store/stage", { recursive: true, force: true });
  console.log(`Wrote ${zip}`);
}
