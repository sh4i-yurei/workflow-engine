// node typescript_settings.cjs ROOT TYPESCRIPT < NUL-separated files, relative to ROOT
// Says as JSON what TypeScript makes of a checkout's settings files. It decides nothing: tools/serena_settings.py does.
const fs = require("fs"), path = require("path");
const [root, typescript] = process.argv.slice(2), ts = require(typescript);
const files = fs.readFileSync(0, "utf8").split("\0").filter(Boolean).map((f) => path.join(root, f));
const read = new Set();
const sys = { ...ts.sys, readFile: (f, e) => (read.add(path.resolve(f)), ts.sys.readFile(f, e)) };
const settings = [], built = new Map(); // built file -> its source
for (const file of files.filter((f) => /^[jt]sconfig\.json$/.test(path.basename(f)))) {
  const { config, error } = ts.readConfigFile(file, sys.readFile);
  if (error || !config) continue; // Serena reads it as it is
  const parsed = ts.parseJsonConfigFileContent(config, sys, path.dirname(file), undefined, file);
  settings.push({ file, config, parsed });
  if (parsed.options.outDir)
    for (const f of parsed.fileNames.filter((f) => !/\.d\.[cm]?ts$/.test(f)))
      try { for (const out of ts.getOutputFileNames(parsed, f, false)) built.set(out, f); } catch {} // outside rootDir: it has no built file
}
const folders = new Set(); // every folder that a build would make
for (const f of built.keys()) for (let d = path.dirname(f); d.length > root.length && !folders.has(d); d = path.dirname(d)) folders.add(d);
const packages = new Map(), twice = new Set();
for (const file of files.filter((f) => path.basename(f) === "package.json")) {
  let own;
  try { own = JSON.parse(sys.readFile(file)); } catch { continue; }
  if (typeof own?.name !== "string") continue;
  if (packages.has(own.name)) twice.add(own.name);
  packages.set(own.name, { folder: path.dirname(file), exports: own.exports });
}
for (const name of twice) packages.delete(name);
// Resolving goes as if every package were linked into node_modules and built.
const real = (f) => {
  const m = f.match(/^(.*?)\/node_modules\/((?:@[^/]+\/)?[^/]+)(\/.*)?$/), own = m && packages.get(m[2]);
  return own ? own.folder + (m[3] ?? "") : f;
};
const host = {
  readFile: (f) => sys.readFile(real(f)),
  fileExists: (f) => built.has(real(f)) || ts.sys.fileExists(real(f)),
  directoryExists: (f) => /\/node_modules(\/@[^/]+)?$/.test(f) || folders.has(real(f)) || ts.sys.directoryExists(real(f)),
};
const how = { moduleResolution: ts.ModuleResolutionKind.Bundler, module: ts.ModuleKind.ESNext }, names = {};
for (const [name, { exports }] of packages) {
  const keys = exports && typeof exports === "object" && Object.keys(exports).some((k) => k.startsWith(".")) ? Object.keys(exports) : ["."];
  for (const key of keys) {
    const at = ts.resolveModuleName(name + key.slice(1), path.join(root, "x.ts"), how, host).resolvedModule;
    if (at) names[name + key.slice(1)] = built.get(real(at.resolvedFileName)) ?? real(at.resolvedFileName);
  }
}
process.stdout.write(JSON.stringify({
  names,
  read: [...read],
  settings: settings.map(({ file, config, parsed: { options, fileNames } }) => ({
    file, config, files: fileNames, js: Boolean(options.allowJs ?? options.checkJs), out: options.outDir ?? null,
    paths: Object.fromEntries(Object.entries(options.paths ?? {}).map(([k, to]) => [k, to.map((t) => path.resolve(options.baseUrl ?? options.pathsBasePath ?? path.dirname(file), t)).map((t) => built.get(t) ?? t)])),
  })),
}));
