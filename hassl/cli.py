import argparse
import os, json, glob, sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, Tuple, List
from .parser.loader import load_grammar_text
from .parser.transform import HasslTransformer
from .ast.nodes import Program, Alias, Schedule, TemplateDecl
from lark import Lark
from .semantics import analyzer as sem_analyzer
from .semantics.analyzer import analyze
from .codegen import generate as codegen_generate

def parse_hassl(text: str) -> Program:
    grammar = load_grammar_text()
    parser = Lark(grammar, start="start", parser="lalr", maybe_placeholders=False)
    tree = parser.parse(text)
    program = HasslTransformer().transform(tree)
    return program


def _normalize_module(importing_pkg: str, mod: str) -> str:
    """
    Resolve Python-like relative module notation to an absolute dotted id.
    Examples (importing_pkg='home.addie.automations'):
      '.shared'   -> 'home.addie.shared'
      '..shared'  -> 'home.shared'
      'std.shared' (absolute) stays 'std.shared'
    """
    if not mod:
        return mod
    if not mod.startswith("."):
        return mod  # already absolute
    # Count leading dots
    i = 0
    while i < len(mod) and mod[i] == ".":
        i += 1
    rel = mod[i:]  # tail after dots (may be '')
    base_parts = (importing_pkg or "").split(".")
    # Pop one level per dot
    up = i - 1  # '.x' means stay at same depth + replace last segment -> up=0
    if up > 0 and up <= len(base_parts):
        base_parts = base_parts[:len(base_parts) - up]
    elif up > len(base_parts):
        base_parts = []
    if rel:
        return ".".join([p for p in base_parts if p] + [rel])
    return ".".join([p for p in base_parts if p])

def _derive_package_name(prog: Program, src_path: Path, module_root: Path | None) -> str:
    """
    If the source did not declare `package`, derive one from the path:
    - If module_root is given and src_path is under it: use relative path (dots)
    - Else: use file stem
    """
    if getattr(prog, "package", None):
        return prog.package  # declared
    if module_root:
        try:
            rel = src_path.resolve().relative_to(module_root.resolve())
            parts = list(rel.with_suffix("").parts)
            if parts:
                return ".".join(parts)
        except Exception:
            pass
    return src_path.stem

def _collect_public_exports(prog: Program, pkg: str) -> Dict[Tuple[str,str,str], object]:
    """
    Build (pkg, kind, name) -> node for public alias/schedule in a single Program.
    Accepts both Schedule nodes and transformer dicts {"type":"schedule_decl",...}.
    """
    out: Dict[Tuple[str,str,str], object] = {}
    # Aliases
    for s in prog.statements:
        if isinstance(s, Alias):
            if not getattr(s, "private", False):
                out[(pkg, "alias", s.name)] = s
    # Schedules (either dicts from transformer or Schedule nodes)
    for s in prog.statements:
        if isinstance(s, Schedule):
            if not getattr(s, "private", False):
                out[(pkg, "schedule", s.name)] = s
        elif isinstance(s, dict) and s.get("type") == "schedule_decl" and not s.get("private", False):
            name = s.get("name")
            if isinstance(name, str) and name.strip():
                out[(pkg, "schedule", name)] = Schedule(name=name, clauses=s.get("clauses", []) or [], private=False)

        # Templates (public only)
    for s in prog.statements:
        if isinstance(s, TemplateDecl) and not getattr(s, "private", False):
            out[(pkg, "template", s.name)] = s
            
    return out

def _scan_hassl_files(path: Path) -> List[Path]:
    if path.is_file():
        return [path]
    return sorted(Path(p) for p in glob.glob(str(path / "**" / "*.hassl"), recursive=True))

def _module_to_path(module_root: Path, module: str) -> Path:
    return (module_root / Path(module.replace(".", "/"))).with_suffix(".hassl")

def _ensure_imports_loaded(programs, module_root: Path, verbose: bool = True):
    """If imported packages aren't parsed yet, try to load their .hassl files from module_root."""
    # Track both package names (from parsed files) and module ids (from import statements)
    known_pkgs = {pkg for _, _, pkg in programs}
    seen_modules: set[tuple[str, str]] = set()  # (importer namespace, requested module)
    seen_paths: set[Path] = set(p for p, _, _ in programs)

    added = True
    while added:
        added = False
        # iterate over a snapshot; we'll append to programs
        for importer_path, prog, importer_pkg in list(programs):
            for imp in getattr(prog, "imports", []) or []:
                if not isinstance(imp, dict) or imp.get("type") != "import":
                    continue

                raw_mod = imp.get("module", "")
                if not raw_mod or not module_root:
                    continue

                abs_mod = _normalize_module(importer_pkg, raw_mod)

                # Imports inside a top-level namespace may omit that namespace:
                # `common.schedules` from `home.hall.automation` resolves to
                # `home.common.schedules`, while already-absolute imports such as
                # `std.shared` still resolve from module_root unchanged.
                module_candidates: List[str] = []
                if not raw_mod.startswith(".") and importer_pkg:
                    namespace = importer_pkg.split(".", 1)[0]
                    if namespace and not abs_mod.startswith(namespace + "."):
                        module_candidates.append(f"{namespace}.{abs_mod}")
                module_candidates.append(abs_mod)
                module_candidates = list(dict.fromkeys(module_candidates))
                attempt_key = (importer_pkg.split(".", 1)[0], abs_mod)

                # guard: avoid re-trying the same module or self-import
                if attempt_key in seen_modules or importer_pkg in module_candidates:
                    continue

                # The namespaced form may already be among the entry files (for
                # example, home/hall/aliases.hassl in a hall directory build).
                if any(mod in known_pkgs for mod in module_candidates):
                    seen_modules.add(attempt_key)
                    continue

                found = next(
                    (
                        (mod, _module_to_path(module_root, mod))
                        for mod in module_candidates
                        if _module_to_path(module_root, mod).exists()
                    ),
                    None,
                )
                if found is None:
                    tried = ", ".join(
                        str(_module_to_path(module_root, mod)) for mod in module_candidates
                    )
                    if verbose:
                        print(f"[hasslc] Autoload candidate MISS for '{abs_mod}': {tried}")
                    seen_modules.add(attempt_key)  # mark as tried to avoid spamming
                    continue
                resolved_mod, candidate = found

                if candidate in seen_paths:
                    # We’ve already parsed this exact file; mark its module and move on
                    if verbose:
                        print(f"[hasslc] Autoload candidate SKIP (already loaded) for '{resolved_mod}': {candidate}")
                    seen_modules.add(attempt_key)
                    continue

                if verbose:
                    print(f"[hasslc] Autoload candidate FOUND for '{resolved_mod}': {candidate}")
                with open(candidate, "r", encoding="utf-8") as f:
                    text = f.read()

                p = parse_hassl(text)
                # prefer declared package; otherwise bind to module id
                pkg_name = p.package or resolved_mod
                p.package = pkg_name

                programs.append((candidate, p, pkg_name))
                known_pkgs.add(pkg_name)
                seen_modules.add(attempt_key)
                seen_paths.add(candidate)
                added = True

def _parse_args(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    command = "compile"
    if raw and raw[0] in ("validate", "explain"):
        command = raw.pop(0)

    description = {
        "compile": "HASSL Compiler",
        "validate": "Validate HASSL source without generating YAML",
        "explain": "Explain resolved HASSL behavior without generating YAML",
    }[command]
    prog = "hasslc" if command == "compile" else f"hasslc {command}"
    ap = argparse.ArgumentParser(prog=prog, description=description)
    ap.add_argument("input", help="Input .hassl file OR directory")
    ap.add_argument("--module-root", default=None, help="Optional root to derive package names from paths")
    ap.add_argument(
        "--include-dependencies",
        action="store_true",
        help="Include autoloaded dependency packages in output or reports",
    )
    if command == "compile":
        ap.add_argument("-o", "--out", default="./packages/out", help="Output directory root for HA package(s)")
        ap.add_argument(
            "--debug-ir",
            action="store_true",
            help="Write namespaced IR and export-index JSON diagnostics",
        )
    else:
        ap.add_argument(
            "--json",
            action="store_true",
            help="Write the validation or explanation report as JSON",
        )
    args = ap.parse_args(raw)
    args.command = command
    return args

def _import_candidates(importer_pkg: str, raw_mod: str) -> List[str]:
    abs_mod = _normalize_module(importer_pkg, raw_mod)
    candidates: List[str] = []
    if not raw_mod.startswith(".") and importer_pkg:
        namespace = importer_pkg.split(".", 1)[0]
        if namespace and not abs_mod.startswith(namespace + "."):
            candidates.append(f"{namespace}.{abs_mod}")
    candidates.append(abs_mod)
    return list(dict.fromkeys(candidates))

def _validate_programs(programs, all_ir, entry_paths):
    errors: List[str] = []
    warnings: List[str] = []
    entries = [(path, prog, pkg) for path, prog, pkg in programs if path.resolve() in entry_paths]

    package_paths = defaultdict(list)
    slug_packages = defaultdict(set)
    for path, _prog, pkg in entries:
        package_paths[pkg].append(path)
        slug_packages[pkg.replace(".", "_")].add(pkg)
    for pkg, paths in sorted(package_paths.items()):
        if len(paths) > 1:
            joined = ", ".join(str(path) for path in paths)
            errors.append(f"package '{pkg}' is declared by multiple entry files: {joined}")
    for slug, packages in sorted(slug_packages.items()):
        if len(packages) > 1:
            errors.append(
                f"packages {', '.join(sorted(packages))} generate the same output namespace '{slug}'"
            )

    known_packages = {pkg for _path, _prog, pkg in programs}
    public_names = Counter()
    for path, prog, pkg in programs:
        for imp in getattr(prog, "imports", []) or []:
            if not isinstance(imp, dict) or imp.get("type") != "import":
                continue
            raw_mod = imp.get("module", "")
            if raw_mod and not any(candidate in known_packages for candidate in _import_candidates(pkg, raw_mod)):
                warnings.append(f"{path}: imported package '{raw_mod}' was not found")
        for statement in prog.statements:
            if isinstance(statement, Alias) and not statement.private:
                public_names[(pkg, "alias", statement.name)] += 1
            elif isinstance(statement, Schedule) and not statement.private:
                public_names[(pkg, "schedule", statement.name)] += 1
            elif isinstance(statement, TemplateDecl) and not statement.private:
                public_names[(pkg, "template", statement.name)] += 1
    for (pkg, kind, name), count in sorted(public_names.items()):
        if count > 1:
            errors.append(f"package '{pkg}' exports duplicate {kind} '{name}'")

    selected_ir = [item for item in all_ir if item[0].resolve() in entry_paths]
    for path, pkg, ir in selected_ir:
        sync_counts = Counter(sync.name for sync in ir.syncs)
        rule_counts = Counter(rule.name for rule in ir.rules)
        for name, count in sorted(sync_counts.items()):
            if count > 1:
                errors.append(f"{path}: duplicate sync name '{name}'")
        for name, count in sorted(rule_counts.items()):
            if count > 1:
                errors.append(f"{path}: duplicate rule name '{name}'")
        for sync in ir.syncs:
            if len(sync.members) != len(set(sync.members)):
                errors.append(f"{path}: sync '{sync.name}' contains duplicate members")
            missing_inverts = sorted(set(sync.invert) - set(sync.members))
            if missing_inverts:
                errors.append(
                    f"{path}: sync '{sync.name}' inverts non-member entities: {', '.join(missing_inverts)}"
                )
            if not sync.properties:
                errors.append(
                    f"{path}: sync '{sync.name}' ({sync.kind}) resolves to no synchronizable properties"
                )

    counts = {
        "source_files": len(entries),
        "packages": len({pkg for _path, _prog, pkg in entries}),
        "aliases": sum(len(ir.aliases) for _path, _pkg, ir in selected_ir),
        "syncs": sum(len(ir.syncs) for _path, _pkg, ir in selected_ir),
        "rules": sum(len(ir.rules) for _path, _pkg, ir in selected_ir),
        "schedules": sum(
            len(set(ir.schedules or {}) | set(ir.schedules_windows or {}))
            for _path, _pkg, ir in selected_ir
        ),
    }
    return errors, warnings, counts

def _print_validation(errors, warnings, counts, as_json: bool):
    report = {"valid": not errors, "errors": errors, "warnings": warnings, "counts": counts}
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        state = "Valid" if not errors else "Validation failed"
        print(
            f"{state}: {counts['source_files']} source file(s), {counts['packages']} package(s), "
            f"{counts['aliases']} alias(es), {counts['syncs']} sync(s), "
            f"{counts['rules']} rule(s), {counts['schedules']} schedule(s)"
        )
        for message in errors:
            print(f"ERROR: {message}")
        for message in warnings:
            print(f"WARNING: {message}")
    if errors:
        raise SystemExit(1)

def _sync_policy(sync, prop: str) -> str:
    if prop == "onoff":
        return "all available members; unavailable members recover from the proxy"
    if sync.kind == "shared":
        return "active only while every member reports support"
    if sync.kind == "all":
        return "sent only to members that report support"
    return "sent only to members that report support"

def _print_explanation(all_ir, entry_paths, include_dependencies: bool, as_json: bool):
    selected = [
        (path, pkg, ir) for path, pkg, ir in all_ir
        if include_dependencies or path.resolve() in entry_paths
    ]
    if as_json:
        print(json.dumps([
            {"path": str(path), "package": pkg, "ir": ir.to_dict()}
            for path, pkg, ir in selected
        ], indent=2))
        return

    for index, (path, pkg, ir) in enumerate(selected):
        if index:
            print()
        print(f"Package {pkg}")
        print(f"  Source: {path}")
        if ir.aliases:
            print("  Aliases:")
            for name, entity in sorted(ir.aliases.items()):
                print(f"    {name} = {entity}")
        if ir.syncs:
            print("  Syncs:")
            for sync in ir.syncs:
                props = [prop.name for prop in sync.properties]
                print(f"    {sync.name} ({sync.kind})")
                print(f"      Members: {', '.join(sync.members)}")
                if sync.invert:
                    print(f"      Inverted: {', '.join(sync.invert)}")
                print(f"      Candidate properties: {', '.join(props) if props else 'none'}")
                for prop in props:
                    print(f"      {prop}: {_sync_policy(sync, prop)}")
                if "onoff" in props:
                    print("      Startup: restored proxies reconcile to available members")
        if ir.rules:
            print("  Rules:")
            for rule in ir.rules:
                details = [f"{len(rule.clauses)} behavior clause(s)"]
                if rule.schedule_uses:
                    details.append("schedules: " + ", ".join(rule.schedule_uses))
                if rule.arm_when:
                    details.append("armed")
                print(f"    {rule.name}: {'; '.join(details)}")
        schedule_names = sorted(set((ir.schedules or {})) | set((ir.schedules_windows or {})))
        if schedule_names:
            print("  Schedules:")
            for name in schedule_names:
                legacy = len((ir.schedules or {}).get(name, []))
                windows = len((ir.schedules_windows or {}).get(name, []))
                print(f"    {name}: {legacy} legacy clause(s), {windows} window(s)")
        if ir.holidays:
            print("  Holiday sets: " + ", ".join(sorted(ir.holidays)))
        if not (ir.aliases or ir.syncs or ir.rules or schedule_names or ir.holidays):
            print("  No generated behavior")

def main(argv=None):
    args = _parse_args(argv)
    if args.command == "compile":
        print("[hasslc] Using CLI file:", __file__)

    in_path = Path(args.input)
    module_root = Path(args.module_root).resolve() if args.module_root else None

    src_files = _scan_hassl_files(in_path)
    if not src_files:
        raise SystemExit(f"[hasslc] No .hassl files found in {in_path}")
    entry_paths = {path.resolve() for path in src_files}

    # Pass 0: parse all and assign/derive package names
    programs: List[tuple[Path, Program, str]] = []
    for p in src_files:
        with open(p, "r", encoding="utf-8") as f:
            text = f.read()
        prog = parse_hassl(text)
        pkg_name = _derive_package_name(prog, p, module_root)
        try:
            prog.package = pkg_name
        except Exception:
            pass
        programs.append((p, prog, pkg_name))

    # auto-load any missing imports from --module_root
    _ensure_imports_loaded(programs, module_root, verbose=args.command == "compile")
    
    # Pass 1: collect public exports across all programs
    GLOBAL_EXPORTS: Dict[Tuple[str,str,str], object] = {}
    for path, prog, pkg in programs:
        GLOBAL_EXPORTS.update(_collect_public_exports(prog, pkg))

    # publish global exports to analyzer
    sem_analyzer.GLOBAL_EXPORTS = GLOBAL_EXPORTS

    # Pass 2: analyze each program with global view
    all_ir = []
    for path, prog, pkg in programs:
        if args.command == "compile":
            print(f"[hasslc] Parsing {path}  (package: {pkg})")
            print("[hasslc] AST:", json.dumps(prog.to_dict(), indent=2))
        try:
            ir = analyze(prog)
        except (ValueError, KeyError) as exc:
            raise SystemExit(
                f"[hasslc] ERROR in {path} (package: {pkg}): {exc}"
            ) from None
        if args.command == "compile":
            print("[hasslc] IR:", json.dumps(ir.to_dict(), indent=2))
        all_ir.append((path, pkg, ir))

    errors, warnings, counts = _validate_programs(programs, all_ir, entry_paths)
    if args.command == "validate":
        _print_validation(errors, warnings, counts, args.json)
        return
    if args.command == "explain":
        if errors:
            _print_validation(errors, warnings, counts, args.json)
        _print_explanation(all_ir, entry_paths, args.include_dependencies, args.json)
        return

    out_root = Path(args.out)
    os.makedirs(out_root, exist_ok=True)

    # Emit every namespaced fragment directly into the requested directory.
    # Home Assistant package include directories expect package YAML files at
    # this level rather than in compiler-created subdirectories.
    for path, pkg, ir in all_ir:
        if path.resolve() not in entry_paths and not args.include_dependencies:
            print(
                f"[hasslc] Dependency {pkg} analyzed for imports; "
                "not emitted (compile/deploy it separately)"
            )
            continue
        pkg_slug = pkg.replace(".", "_")
        # Both package and rule emitters need the same namespace now that the
        # output directory itself no longer supplies one.
        setattr(ir, "package", pkg_slug)
        print(f"[hasslc] Output directory (flat): {out_root}")
        codegen_generate(ir, str(out_root), package_slug=pkg_slug)
        if args.debug_ir:
            with open(out_root / f"DEBUG_ir_{pkg_slug}.json", "w", encoding="utf-8") as dbg:
                dbg.write(json.dumps(ir.to_dict(), indent=2))
        print(f"[hasslc] Package {pkg} written to {out_root}")

    # Optionally write the cross-project export table for compiler debugging.
    if args.debug_ir:
        def _kind(v):
            if isinstance(v, Alias): return "Alias"
            if isinstance(v, Schedule): return "Schedule"
            if isinstance(v, TemplateDecl): return "Template"
            return type(v).__name__
        printable = {f"{k[0]}::{k[1]}::{k[2]}": _kind(v) for k, v in GLOBAL_EXPORTS.items()}
        with open(out_root / "DEBUG_exports.json", "w", encoding="utf-8") as fp:
            json.dump(printable, fp, indent=2)
        print(f"[hasslc] Global exports index written to {out_root / 'DEBUG_exports.json'}")

if __name__ == "__main__":
    main()
