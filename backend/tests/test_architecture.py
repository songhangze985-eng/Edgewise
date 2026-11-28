import ast
from pathlib import Path
import unittest


class TestArchitecture(unittest.TestCase):
    def test_business_services_do_not_import_http_routes(self):
        services = Path(__file__).resolve().parents[1] / "app" / "services"
        for source in services.rglob("*.py"):
            tree = ast.parse(source.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    modules = [f"{node.module}.{alias.name}" for alias in node.names]
                elif isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                else:
                    continue
                for module in modules:
                    self.assertFalse(module == "app.api" or module.startswith("app.api."),
                                     f"{source.name}:{node.lineno} imports {module}")
