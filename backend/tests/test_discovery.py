import ast
from pathlib import Path
import unittest


class TestDiscovery(unittest.TestCase):
    def test_all_backend_test_files_are_discoverable_by_unittest(self):
        root = Path(__file__).resolve().parent
        for source in root.rglob("test_*.py"):
            for directory in source.relative_to(root).parents:
                if directory.parts:
                    self.assertTrue((root / directory / "__init__.py").exists(), str(directory))
            for node in ast.parse(source.read_text(encoding="utf-8")).body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertFalse(node.name.startswith("test_"), f"{source.name}:{node.lineno}")
