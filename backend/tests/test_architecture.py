import ast
import graphlib
import unittest
from importlib.util import resolve_name
from pathlib import Path


class TestArchitecture(unittest.TestCase):
    def test_backend_import_boundaries(self):
        root = Path(__file__).resolve().parents[1]
        graph = {}
        for source in (root / "app").rglob("*.py"):
            module = ".".join(source.relative_to(root).with_suffix("").parts)
            package = module.rpartition(".")[0]
            module = module.removesuffix(".__init__")
            imports = set()
            graph[module] = imports

            def collect(node, deferred=False):
                if isinstance(node, ast.ImportFrom):
                    base = resolve_name("." * node.level + (node.module or ""), package)
                    targets = [base, *(f"{base}.{alias.name}" for alias in node.names)]
                elif isinstance(node, ast.Import):
                    targets = [alias.name for alias in node.names]
                else:
                    deferred = deferred or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    for child in ast.iter_child_nodes(node):
                        collect(child, deferred)
                    return
                for target in targets:
                    if module.startswith("app.services."):
                        self.assertFalse(target == "app.api" or target.startswith("app.api."),
                                         f"{module}:{node.lineno} imports {target}")
                    if not deferred and target != module:
                        imports.add(target)

            collect(ast.parse(source.read_text(encoding="utf-8")))

        resolved = {module: edges.intersection(graph) for module, edges in graph.items()}
        graphlib.TopologicalSorter(resolved).prepare()
