import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from main import Handler, initialize, transaction

LEAD = "demo-arnova-lead"
FIELD = "demo-belmara-field"
AUDITOR = "demo-arnova-auditor"


class MemorySocket:
    def __init__(self, request):
        self.request = request
        self.response = BytesIO()

    def makefile(self, mode, *_):
        return BytesIO(self.request)

    def sendall(self, data):
        self.response.write(data)


class QuietHandler(Handler):
    def log_message(self, *_):
        pass


class FoundationTest(unittest.TestCase):
    def setUp(self):
        directory = self.enter_temp_directory()
        env = patch.dict("os.environ", {"ARTHREACH_DB": str(Path(directory) / "test.db")})
        env.start()
        self.addCleanup(env.stop)
        initialize()

    def enter_temp_directory(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return directory.name

    def request(self, method, path, token=None, body=None):
        payload = json.dumps(body).encode() if body is not None else b""
        headers = [f"{method} {path} HTTP/1.0", f"Content-Length: {len(payload)}"]
        if token:
            headers.append(f"Authorization: Bearer {token}")
        wire = "\r\n".join(headers).encode() + b"\r\n\r\n" + payload
        socket = MemorySocket(wire)
        QuietHandler(socket, ("127.0.0.1", 0), None)
        headers, payload = socket.response.getvalue().split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(payload)

    def create(self, country, token):
        status, case = self.request("POST", "/cases", token, {"country": country})
        self.assertEqual(status, 201)
        return case["id"]

    def test_http_scope_close_and_audit(self):
        self.assertEqual(self.request("GET", "/cases")[0], 401)
        case_id = self.create("Arnova", LEAD)
        self.create("Belmara", FIELD)
        self.assertEqual(self.request("POST", "/cases", LEAD, {"country": "Belmara"})[0], 403)
        self.assertEqual([case["id"] for case in self.request("GET", "/cases", AUDITOR)[1]],
                         [case_id])
        self.assertEqual(len(self.request("GET", "/cases", "demo-admin")[1]), 2)
        counts = self.request("GET", "/case-counts", AUDITOR)[1]
        self.assertEqual([(row["country"], row["open_cases"]) for row in counts], [("Arnova", 1)])
        path = f"/cases/{case_id}/close"
        self.assertEqual(self.request("POST", path, FIELD)[0], 404)
        self.assertEqual(self.request("POST", path, AUDITOR)[0], 403)
        with ThreadPoolExecutor(max_workers=2) as workers:
            replies = list(workers.map(lambda _: self.request("POST", path, LEAD), range(2)))
        self.assertEqual(replies[0], replies[1])
        self.assertEqual(replies[0][0], 200)
        self.assertEqual(replies[0][1]["status"], "Closed")
        counts = self.request("GET", "/case-counts", "demo-admin")[1]
        self.assertEqual({row["country"]: row["open_cases"] for row in counts},
                         {"Arnova": 0, "Belmara": 1, "Calduria": 0})
        with transaction() as db:
            rows = db.execute("SELECT actor, action, entity_type, record_id FROM audit ORDER BY id")
            self.assertEqual([tuple(row) for row in rows if row["action"] == "close"],
                             [("arna-lead", "close", "Case", case_id)])
            db.execute("UPDATE records SET deleted_at = updated_at WHERE id = ?", (case_id,))
        self.assertEqual(self.request("GET", "/cases", LEAD), (200, []))
        self.assertEqual(self.request("POST", path, LEAD)[0], 404)
        self.assertEqual(self.request("GET", "/openapi.json")[1]["openapi"], "3.0.3")

    def test_projection_failure_rolls_back_case_and_audit(self):
        with transaction() as db:
            db.execute("DELETE FROM records WHERE id = 'Arnova'")
        self.assertEqual(self.request("POST", "/cases", LEAD, {"country": "Arnova"})[0], 500)
        self.assertEqual(self.request("GET", "/cases", LEAD), (200, []))
        with transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
