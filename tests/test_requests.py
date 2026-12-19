import json
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import Mock

from renderpauser import Controller, make_handler


class RequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctrl = Mock(spec=Controller)
        cls.ctrl.snapshot.return_value = {"status": "idle"}
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.ctrl, "test"))
        cls.thread = threading.Thread(target=cls.server.serve_forever, args=(0.02,))
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.ctrl.reset_mock(side_effect=True)

    def post(self, body, path="/api/start", **extra):
        host, port = self.server.server_address
        headers = {"Origin": f"http://{host}:{port}", "Content-Type": "application/json", **extra}
        conn = HTTPConnection(host, port, timeout=2)
        try:
            conn.request("POST", path, body, headers)
            response = conn.getresponse()
            return response.status, json.load(response)
        finally:
            conn.close()

    def test_valid_start(self):
        settings = {"steps": "6", "dry_run": False}
        body = json.dumps({"settings": settings, "shots": ["shot-01"]})
        self.assertEqual(self.post(body), (200, {"status": "idle"}))
        self.ctrl.start.assert_called_once_with(settings, ["shot-01"])

    def test_invalid_payloads_leave_queue_untouched(self):
        for body in (b"{", b"\xff", b"null", b"[]", b'{"settings":null}', b'{"shots":"shot-01"}',
                     b'{"shots":[{}]}', b'{"settings":{"dry_run":"false"}}'):
            with self.subTest(body=body):
                self.assertEqual(self.post(body)[0], 400)
        self.ctrl.start.assert_not_called()

    def test_invalid_lengths_rejected_before_reading(self):
        for length, status in (("bad", 400), ("-1", 400), ("1048577", 413)):
            with self.subTest(length=length):
                self.assertEqual(self.post(b"{}", **{"Content-Length": length})[0], status)
        self.ctrl.start.assert_not_called()

    def test_origin_is_checked_before_body(self):
        self.assertEqual(self.post(b"{", Origin="http://example.org")[0], 403)
        self.ctrl.start.assert_not_called()

    def test_controller_conflicts(self):
        self.ctrl.pause.side_effect = ValueError("Queue is idle.")
        self.assertEqual(self.post(b"{}", "/api/pause"), (409, {"error": "Queue is idle."}))

    def test_unknown_route(self):
        self.assertEqual(self.post(b"{}", "/api/other")[0], 404)
        self.assertEqual(self.ctrl.mock_calls, [])
