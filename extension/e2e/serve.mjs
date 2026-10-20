// Serves the synthetic job-board pages on localhost, so the suite never touches a real board.
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { extname, join, normalize } from "node:path";

const root = join(import.meta.dirname, "pages");
const port = Number(process.env.PAGES_PORT ?? 8301);
const types = { ".html": "text/html; charset=utf-8", ".js": "text/javascript" };

createServer(async (request, response) => {
  const path = normalize(new URL(request.url ?? "/", "http://localhost").pathname);
  try {
    const body = await readFile(join(root, path === "/" ? "index.html" : path));
    response.writeHead(200, { "Content-Type": types[extname(path)] ?? "text/plain" });
    response.end(body);
  } catch {
    response.writeHead(404).end("not found");
  }
}).listen(port, "localhost");
