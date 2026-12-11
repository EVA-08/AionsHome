"""The retired /api/memories write routes must stay gone (#33).

Reading, digest, compression and source selection still own parts of the
``/api/memories`` path space, so the removed write verbs answer with the
framework's method/path result: 405 where the collection path still exists
for GET, 404 where nothing is registered at all.
"""

import sys
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from routes import memories as memory_routes


class RemovedMemoryWriteRoutesTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(memory_routes.router)
        self.client = TestClient(app)

    def test_create_route_is_gone(self):
        response = self.client.post(
            "/api/memories", json={"content": "old write path", "type": "event"}
        )
        self.assertEqual(response.status_code, 405)

    def test_update_route_is_gone(self):
        response = self.client.put(
            "/api/memories/mem-1", json={"content": "old write path"}
        )
        self.assertEqual(response.status_code, 404)

    def test_kind_toggle_route_is_gone(self):
        response = self.client.patch(
            "/api/memories/mem-1/kind", json={"memory_kind": "daily"}
        )
        self.assertEqual(response.status_code, 404)

    def test_delete_route_is_gone(self):
        response = self.client.delete("/api/memories/mem-1")
        self.assertEqual(response.status_code, 404)

    def test_unresolved_toggle_route_is_gone(self):
        response = self.client.patch("/api/memories/mem-1/unresolved")
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
