"""List local application imports, or inspect one file's direct dependencies and importers."""

import argparse
import ast
import json
import subprocess
from importlib.util import resolve_name
from pathlib import Path


def backend_dependencies(backend):
    sources = {}
    imports = {}
    violations = []
    for source in sorted((backend / "app").rglob("*.py")):
        name = ".".join(source.relative_to(backend).with_suffix("").parts)
        package = name.rpartition(".")[0]
        module = name.removesuffix(".__init__")
        file = source.relative_to(backend.parent).as_posix()
        sources[module] = file
        imports[file] = set()
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"), filename=str(source))):
            if isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package)
                targets = [base, *(f"{base}.{alias.name}" for alias in node.names)]
            elif isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            else:
                continue
            for target in targets:
                if module.startswith("app.services.") and (target == "app.api" or target.startswith("app.api.")):
                    violations.append(f"{file}:{node.lineno} imports {target}")
                if target != module:
                    imports[file].add(target)

    graph = {
        file: sorted(sources[target] for target in targets if target in sources)
        for file, targets in imports.items()
    }
    return graph, violations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", help="repository-relative module path")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[2]
    graph, _ = backend_dependencies(repo / "backend")
    frontend = subprocess.check_output(["node", str(repo / "scripts/module-dependencies.mjs")], text=True)
    graph.update(json.loads(frontend))
    result = graph
    if args.file is not None:
        file = Path(args.file).as_posix()
        if file not in graph:
            parser.error(f"unknown module: {file}")
        result = {
            "file": file,
            "dependencies": graph[file],
            "importers": sorted(source for source, targets in graph.items() if file in targets),
        }
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
