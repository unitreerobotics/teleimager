import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import zmq

from teleimager import client


class RequestRetryTests(unittest.TestCase):
    def test_reuse_after_timeout_ignores_the_old_reply(self):
        context = zmq.Context()
        self.addCleanup(context.term)
        server = context.socket(zmq.REP)
        self.addCleanup(server.close, 0)
        server.setsockopt(zmq.RCVTIMEO, 2000)
        port = server.bind_to_random_port("tcp://127.0.0.1")

        requester = client.ZMQ_Requester("127.0.0.1", port)
        self.addCleanup(requester.close)
        poll = requester._poller.poll

        def reply_to_retry(timeout):
            self.assertEqual(server.recv(), b"GET_DATA")
            server.send_json({"camera": {"current": {}}})
            return poll(timeout)

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            client, "CONFIG_DIR", Path(tmp)
        ), patch.object(client, "CLIENT_CONFIG_PATH", Path(tmp) / "cameras.yaml"):
            # Return from the first poll before the server sends its reply.
            with patch.object(requester._poller, "poll", return_value=[]):
                self.assertEqual(requester.request(), (None, False))
            self.assertEqual(server.recv(), b"GET_DATA")
            server.send_json({"camera": {"old": {}}})

            with patch.object(requester._poller, "poll", side_effect=reply_to_retry):
                self.assertEqual(requester.request(), ({"current": {}}, True))
            self.assertEqual(requester._load_local_config(), {"current": {}})
