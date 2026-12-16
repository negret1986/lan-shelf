"""Exercise entry-point boundaries in a clean interpreter and an empty test volume."""
import ast
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path


class ArchitectureTests(unittest.TestCase):
    def test_application_dependencies_point_away_from_the_entrypoint_without_cycles(self):
        root = Path(__file__).resolve().parents[1]
        modules = {}
        for path in (root / "app").rglob("*.py"):
            name = ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
            modules[name] = path

        graph = {}
        external_packages = {}
        for name, path in modules.items():
            imports = set()
            package = name if path.name == "__init__.py" else name.rpartition(".")[0]
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    imports.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    source = resolve_name("." * node.level + (node.module or ""), package)
                    if source != package or path.name != "__init__.py":
                        imports.add(source)
                    imports.update(source + "." + alias.name for alias in node.names)
            graph[name] = imports.intersection(modules)
            packages = {source.partition(".")[0] for source in imports}
            external_packages[name] = packages - sys.stdlib_module_names - {"app"}
            self.assertNotIn("app.server", graph[name],
                             f"{name} imports the server entrypoint; import the owning module instead")
        try:
            for name in TopologicalSorter(graph).static_order():
                for dependency in graph[name]:
                    external_packages[name].update(external_packages[dependency])
        except CycleError as error:
            self.fail("Move the shared responsibility below both callers: " + " -> ".join(error.args[1]))
        self.assertFalse(external_packages["app.volume"],
                         f"Volume recovery needs only the standard library. Move these imports out of its "
                         f"dependencies: {sorted(external_packages['app.volume'])}")

    def test_volume_and_web_start_without_device_transport(self):
        script = textwrap.dedent("""
            import asyncio, os, sys
            from importlib.util import find_spec
            from pathlib import Path
            from app import volume

            root = Path(os.environ["DATA_DIR"])
            volume.enroll(root, initialize=True)
            assert "aiohttp" not in sys.modules, "volume init imported the web framework"

            from aiohttp import FormData
            from aiohttp.test_utils import TestClient, TestServer
            from app.server import create_app

            async def exercise():
                for archived in ("app.device_share", "app.device_admin"):
                    assert find_spec(archived) is None, f"{archived} is in the maintenance tree"
                try:
                    create_app(root / "unused", enable_device_api=True)
                except ValueError as error:
                    assert "retired" in str(error)
                else:
                    raise AssertionError("device API could be enabled")
                assert not (root / "unused").exists()

                app = create_app(root)
                def routes(application):
                    return {(route.method, route.resource.canonical) for route in application.router.routes()}
                assert routes(app) == routes(create_app(root, enable_device_api=False))
                assert not any(path == "/api/v2" or path.startswith("/api/v2/") for _, path in routes(app))
                async with TestClient(TestServer(app)) as client:
                    data = FormData()
                    data.add_field("file", b"fixture", filename="fixture.bin")
                    response = await client.post("/api/items", data=data, headers={"X-Lan-Share": "1"})
                    assert response.status == 201, await response.text()
                    page = await (await client.get("/api/shared")).json()
                    assert page["entries"][0]["name"] == "fixture.bin"
                    for method, path in (("GET", "/api/v2"), ("GET", "/api/v2/devices"),
                                         ("GET", "/api/v2/events"), ("POST", "/api/v2/pair"),
                                         ("PUT", "/api/v2/shared/note"), ("DELETE", "/api/v2/shared/entries/old")):
                        for headers in ({}, {"X-Lan-Share": "1", "Authorization": "Bearer fixture"}):
                            assert (await client.request(method, path, headers=headers)).status == 404

            asyncio.run(exercise())
        """)
        with tempfile.TemporaryDirectory() as root:
            env = dict(os.environ, DATA_DIR=root, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            result = subprocess.run([sys.executable, "-B", "-c", script], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
