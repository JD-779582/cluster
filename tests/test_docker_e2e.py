"""Opt-in create/status/delete smoke test for a real Linux Docker daemon."""
import http.client
import json
import os
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer


RUN_DOCKER_E2E = os.environ.get("NEXORADAR_DOCKER_E2E") == "1"
os.environ.setdefault("NODE_TOKEN", "local-e2e-test-token")
os.environ.setdefault("NODE_ID", "local-e2e-test-node")
os.environ.setdefault("NODE_PUBLIC_IP", "127.0.0.1")

from node_agent import Docker, Handler, instance_inspection


@unittest.skipUnless(RUN_DOCKER_E2E, "set NEXORADAR_DOCKER_E2E=1 on a disposable Docker test node")
class DockerEndToEndTests(unittest.TestCase):
    def test_create_query_and_delete_instance(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        instance_id = "e2e-" + uuid.uuid4().hex
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=45)
        try:
            payload = json.dumps({"instance_id": instance_id})
            connection.request("POST", "/v1/instances", payload, {
                "Authorization": "Bearer local-e2e-test-token",
                "Content-Type": "application/json",
            })
            response = connection.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, 201, data)
            self.assertTrue(9000 <= data["port"] <= 25000)

            connection.request("GET", f"/v1/instances/{instance_id}", headers={"Authorization": "Bearer local-e2e-test-token"})
            response = connection.getresponse()
            status = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertEqual(status["container_id"], data["container_id"])
            self.assertEqual(status["status"], "running")

            connection.request("DELETE", f"/v1/instances/{instance_id}", headers={"Authorization": "Bearer local-e2e-test-token"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertTrue(json.loads(response.read())["deleted"])
        finally:
            docker = Docker()
            status, content = instance_inspection(docker, instance_id)
            if status == 200:
                docker.request("DELETE", f"/containers/{json.loads(content)['Id']}?force=true&v=true")
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
