import ast
import graphlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.module_dependencies import backend_dependencies


class TestArchitecture(unittest.TestCase):
    def test_app_loads_with_local_storage_when_mongo_drivers_are_absent(self):
        program = """
import asyncio
import sys
sys.modules.update(dict.fromkeys(("motor", "motor.motor_asyncio", "pymongo", "pymongo.errors")))
from app.main import app
from app.core.mongo_client import mongo_store
asyncio.run(mongo_store.init_connection())
assert mongo_store.fallback_reason == "driver_not_installed"
"""
        result = subprocess.run(
            [sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "APP_ENV": "test", "MONGODB_STRICT_LIVE": "false"},
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_backend_import_boundaries(self):
        root = Path(__file__).resolve().parents[1]
        graph, violations = backend_dependencies(root)
        self.assertEqual(violations, [])
        graphlib.TopologicalSorter(graph).prepare()
        sessions = "backend/app/services/session_service.py"
        completion = "backend/app/services/interview_completion.py"
        answers = "backend/app/services/interview_answers.py"
        for operation in (sessions, completion, answers):
            self.assertTrue({sessions, completion, answers}.isdisjoint(graph[operation]), operation)

    def test_import_graph_keeps_relative_and_deferred_imports_and_flags_cross_layer_cycles(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = Path(directory) / "backend"
            services = backend / "app/services"
            services.mkdir(parents=True)
            (backend / "app/api.py").write_text("from app.services import first\n")
            (services / "first.py").write_text("def load():\n    from . import second\n")
            (services / "second.py").write_text("from app import api\n")
            graph, violations = backend_dependencies(backend)

        self.assertEqual(graph["backend/app/services/first.py"], ["backend/app/services/second.py"])
        self.assertEqual(violations, ["backend/app/services/second.py:1 imports app.api"])
        with self.assertRaises(graphlib.CycleError):
            graphlib.TopologicalSorter(graph).prepare()

    def test_session_responses_use_the_shared_projection(self):
        root = Path(__file__).resolve().parents[1] / "app"
        for source in root.rglob("*.py"):
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and ast.unparse(node.func) in {
                    "SessionResponse.model_validate", "SessionResponse",
                }:
                    self.assertEqual(source, root / "services/session_access.py", f"{source}:{node.lineno}")

    def test_interview_routes_do_not_write_documents_directly(self):
        source = Path(__file__).resolve().parents[1] / "app/api/v1/interview.py"
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module == "app.core.redis_client":
                self.assertNotIn("set_json", {alias.name for alias in node.names}, f"{source}:{node.lineno}")
            if isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "set_json", f"{source}:{node.lineno}")

    def test_research_pipeline_owns_receipted_event_dispatch(self):
        root = Path(__file__).resolve().parents[1] / "app"
        for source in root.rglob("*.py"):
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom) and node.module == "app.research.event_delivery":
                    if any(alias.name == "deliver_event_with_receipt" for alias in node.names):
                        self.assertEqual(source, root / "research/pipeline.py", f"{source}:{node.lineno}")

    def test_org_storage_keys_belong_to_their_domain_services(self):
        root = Path(__file__).resolve().parents[1] / "app"
        for source in root.rglob("*.py"):
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
                parts = node.values if isinstance(node, ast.JoinedStr) else [node]
                if not parts:
                    continue
                prefix = getattr(parts[0], "value", None)
                suffix = getattr(parts[-1], "value", None)
                if prefix == "user:" and suffix == ":org_mentor_sessions":
                    self.fail(f"{source}:{node.lineno} uses account-wide session sharing")
                if prefix == "org:mentor-share:":
                    self.assertEqual(source, root / "services/org_mentor_shares.py", f"{source}:{node.lineno}")
                if prefix in ("orgs:all", "org:invite_code:", "org:directory:") or (
                    prefix == "org:" and len(parts) == 2 and isinstance(parts[1], ast.FormattedValue)
                ):
                    self.assertIn(
                        source.relative_to(root).as_posix(),
                        {"services/org_directory.py", "core/migration.py", "core/mongo_client.py"},
                        f"{source}:{node.lineno}",
                    )
                if not isinstance(prefix, str) or not isinstance(suffix, str) or not prefix.startswith("org:"):
                    continue
                if suffix.endswith((":members", ":mentors")):
                    self.assertEqual(source, root / "services/org_memberships.py", f"{source}:{node.lineno}")
                if suffix.endswith(":workshops") or prefix.startswith(("org:workshop:", "org:workshop-completion:")):
                    self.assertEqual(source, root / "services/org_workshops.py", f"{source}:{node.lineno}")

    def test_committed_practice_events_are_not_dispatched_outside_the_session_record(self):
        root = Path(__file__).resolve().parents[1] / "app"
        names = {
            "case.step_completed", "negotiation.turn", "negotiation.turns", "reverse_qa.count",
            "coding.run", "coding.submit", "coding.explain_words",
            "question.invalid", "structured.category_score", "question.type",
            "revision.decision", "revision.submitted", "revision.probe_answered", "revision.feedback_shown",
        }
        for source in root.rglob("*.py"):
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "emit_server_event":
                    self.assertNotIn(source, {root / "services/coding_session.py", root / "services/revision_service.py"},
                                     f"{source}:{node.lineno}")
                    event = node.args[2] if len(node.args) >= 3 else None
                    if isinstance(event, ast.Constant):
                        self.assertNotIn(event.value, names, f"{source}:{node.lineno}")

    def test_account_and_session_updates_use_versioned_documents(self):
        root = Path(__file__).resolve().parents[1] / "app"
        creators = {
            ("services/auth_service.py", "register_user"): "f'user:{user_id}'",
            ("services/seed_service.py", "seed_demo_user_if_needed"): "f'user:{user_id}'",
            ("services/research_service.py", "submit_posttest_answer"): "f'session:{session_id}'",
            ("services/session_service.py", "create_interview_session"): "f'session:{session_id}'",
            ("services/seed_service.py", "seed_demo_sessions_if_needed"): "f'session:{session_id}'",
        }
        write_key_position = {"set_json": 1, "upsert_by_cache_key": 0, "update_nested_fields": 0}
        for source in root.rglob("*.py"):
            for function in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for call in ast.walk(function):
                    if not isinstance(call, ast.Call):
                        continue
                    name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
                    if name not in write_key_position:
                        continue
                    position = write_key_position[name]
                    key = next((arg.value for arg in call.keywords if arg.arg == "key"),
                               call.args[position] if len(call.args) > position else None)
                    parts = key.values if isinstance(key, ast.JoinedStr) else []
                    explicit_record_key = (
                        len(parts) == 2 and isinstance(parts[0], ast.Constant) and parts[0].value in ("user:", "session:")
                        and isinstance(parts[1], ast.FormattedValue)
                    ) or (
                        isinstance(key, ast.Constant) and isinstance(key.value, str)
                        and key.value.startswith(("user:", "session:")) and key.value.count(":") == 1
                    )
                    if explicit_record_key:
                        creation = creators.get((source.relative_to(root).as_posix(), function.name))
                        self.assertTrue(
                            name == "set_json" and ast.unparse(key) == creation,
                            f"{source}:{call.lineno} must update the document with update_cached_document",
                        )
