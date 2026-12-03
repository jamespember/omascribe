// Bundles src/ into the Python package, where the built files are committed
// so that installing Omascribe never needs Node.
import { cp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import * as esbuild from "esbuild";

const outdir = "../omascribe/gui/web";
await rm(outdir, { recursive: true, force: true });
const options = {
  entryPoints: { app: "src/app.js" },
  bundle: true,
  minify: !process.argv.includes("--watch"),
  format: "iife",
  target: "safari17",
  outdir,
  loader: { ".woff2": "file" },
  assetNames: "fonts/[name]",
  legalComments: "eof",
  logLevel: "info",
};
if (process.argv.includes("--watch")) {
  const context = await esbuild.context(options);
  await context.watch();
} else {
  const { metafile } = await esbuild.build({ ...options, metafile: true });
  await writeLicenses(Object.keys(metafile.inputs));
}
await cp("src/index.html", `${outdir}/index.html`);

/** The bundled packages' licences, which have to ship with the bundle. */
async function writeLicenses(inputs) {
  const packages = new Set(inputs.map((path) => path.match(/^node_modules\/(?:@[^/]+\/)?[^/]+/)?.[0]).filter(Boolean));
  const parts = [];
  for (const dir of [...packages].sort()) {
    const { name, version, license } = JSON.parse(await readFile(`${dir}/package.json`, "utf8"));
    const file = (await readdir(dir)).find((entry) => /^licen[sc]e/i.test(entry));
    parts.push(`${name} ${version} (${license})\n\n${file ? (await readFile(`${dir}/${file}`, "utf8")).trim() : ""}`.trim());
  }
  await writeFile(`${outdir}/LICENSES.txt`, parts.join(`\n\n${"-".repeat(72)}\n\n`) + "\n");
}
