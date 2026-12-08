const EXACT_VERSION = /^\d+\.\d+\.\d+$/;

export interface Manifest {
  dependencies?: Record<string, string>;
  devDependencies?: Record<string, string>;
}

export function isExactVersion(spec: string): boolean {
  return EXACT_VERSION.test(spec);
}

export function unpinned(manifest: Manifest): string[] {
  const entries = [
    ...Object.entries(manifest.dependencies ?? {}),
    ...Object.entries(manifest.devDependencies ?? {}),
  ];
  return entries
    .filter(([, spec]) => !isExactVersion(spec))
    .map(([name, spec]) => `${name}@${spec}`);
}
