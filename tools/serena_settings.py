"""Works out what Serena is shown in place of a checkout's TypeScript settings files, so that it sees every file git lists."""

import os

NAMES = ("tsconfig.json", "jsconfig.json")
TYPESCRIPT = (".ts", ".tsx", ".mts", ".cts")
JAVASCRIPT = (".js", ".jsx", ".mjs", ".cjs")
DECLARATIONS = (".d.ts", ".d.mts", ".d.cts")


def nearest(folders, file):
    """The nearest folder above FILE that is one of FOLDERS, or None."""
    while file != (file := os.path.dirname(file)):
        if file in folders:
            return file
    return None


def above(files):
    """Every folder that holds one of FILES, at any depth."""
    found = set()
    for file in files:
        while file != (file := os.path.dirname(file)):
            found.add(file)
    return found


def widened(root, files, ignored, facts):
    """What to show in place of each settings file.

    FILES and IGNORED are full paths: what git lists, and the code files it ignores. FACTS are what typescript_settings.cjs says.
    """
    folders = {os.path.dirname(f) for f in files if os.path.basename(f) in NAMES}
    listed, shown, leaves_out = above(files), {}, False
    for own in facts["settings"]:
        folder, had, config = os.path.dirname(own["file"]), set(own["files"]), own["config"]
        ends = TYPESCRIPT + JAVASCRIPT if own["js"] else TYPESCRIPT
        left = [os.path.relpath(f, folder) for f in files if f.endswith(ends) and f not in had and nearest(folders, f) == folder]
        leaves_out = leaves_out or bool(left)
        include = config.get("include", [] if "files" in config else ["**/*"])
        more = sorted({f"{top}/**/*" if rest else top for top, _, rest in (f.partition("/") for f in left)} - set(include))
        took = above(had)
        built = own["out"] if own["out"] not in took else None  # a package may build into the folder its sources are in
        # The package's own exclude goes, and it may have kept these out. A rename must not write in a file that git wouldn't show as changed.
        # Each is named by the highest folder that holds nothing git lists and nothing the package took in, so a new file beside it changes nothing.
        held, unseen = listed | took, {built} - {None}
        for f in ignored:
            if f.endswith(ends) and f not in had and nearest(folders, f) == folder:
                while (up := os.path.dirname(f)) not in held:
                    f = up
                unseen.add(f)
        nested = sorted(os.path.relpath(f, folder) for f in folders if f.startswith(f"{folder}/"))
        # Every package's names lead to its source. With that, a package's own rootDir and composite report files that aren't theirs.
        names = {name: [to] for name, to in facts["names"].items()}
        options = {**config.get("compilerOptions", {}), "paths": {**own["paths"], **names}, "rootDir": root, "composite": False}
        shown[own["file"]] = {**config, "compilerOptions": options, "include": include + more, "exclude": ["**/node_modules", *sorted(os.path.relpath(f, folder) for f in unseen), *nested]}
    return shown if leaves_out or len(shown) > 1 else {}


def to_open(root, held):
    """Which of the HELD files to open so that TypeScript loads every package that holds a name, those that load most first.

    One TypeScript file loads all of its package. A JavaScript file or a declaration may be outside its package's settings,
    and a file with no settings above it is on its own, so each of those is opened itself.
    """
    first, alone = {}, []
    settled = {d for d in above(held) if any(os.path.isfile(os.path.join(root, d, n)) for n in NAMES)}
    for f in held:
        package = nearest(settled, f)
        if f.endswith(TYPESCRIPT) and not f.endswith(DECLARATIONS) and package is not None:
            first.setdefault(package, f)
        else:
            alone.append(f)
    return [*first.values(), *alone]
