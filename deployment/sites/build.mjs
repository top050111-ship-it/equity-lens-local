import { spawnSync } from "node:child_process";
import { mkdir, readdir, readFile, writeFile } from "node:fs/promises";
import { join, resolve, extname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = fileURLToPath(new URL(".", import.meta.url));
const frontend = resolve(here, "../../frontend");
const types = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"};

export async function readAssets(root) {
  const assets = Object.create(null);
  for (const entry of await readdir(root, {recursive: true, withFileTypes: true})) {
    if (entry.isDirectory() || !types[extname(entry.name)]) continue;
    const path = join(entry.parentPath, entry.name);
    assets["/" + path.slice(root.length + 1)] = [types[extname(path)], (await readFile(path)).toString("base64")];
  }
  if (!assets["/hosted.html"]) throw new Error("Missing hosted frontend build");
  return assets;
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) {
  const args = process.argv.slice(2);
  if (args.length !== 0 && (args.length !== 2 || args[0] !== "--project-id" || !/^appgprj_[\w-]+$/.test(args[1]))) {
    throw new Error("Use --project-id with an approved Sites project ID");
  }
  const result = spawnSync(process.execPath, ["node_modules/vite/bin/vite.js", "build", "--config", "vite.hosted.config.ts"],
                           {cwd: frontend, stdio: "inherit"});
  if (result.status !== 0) throw new Error("Hosted React build failed");
  const assets = await readAssets(join(frontend, "dist-hosted"));
  const output = join(here, "dist/server");
  await mkdir(output, {recursive: true});
  const source = await readFile(join(here, "gateway.mjs"), "utf8");
  await writeFile(join(output, "index.js"), source + "\nexport default createGateway(" + JSON.stringify(assets) + ");\n");
  if (args.length) {
    const manifest = {...JSON.parse(await readFile(join(here, ".openai/hosting.template.json"), "utf8")), project_id: args[1]};
    await mkdir(join(here, "dist/.openai"), {recursive: true});
    const data = JSON.stringify(manifest, null, 2) + "\n";
    await writeFile(join(here, ".openai/hosting.json"), data);
    await writeFile(join(here, "dist/.openai/hosting.json"), data);
  }
}
