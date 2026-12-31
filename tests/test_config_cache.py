from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import yaml
import zmq

from teleimager import client


class ConfigCacheTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = Path(directory.name) / "teleimager_client.yaml"
        paths = patch.multiple(client, CONFIG_DIR=self.cache.parent, CLIENT_CONFIG_PATH=str(self.cache))
        paths.start()
        self.addCleanup(paths.stop)
        with patch.object(zmq, "Context"), patch.object(zmq, "Poller"):
            self.requester = client.ZMQ_Requester("localhost", 60000)
        self.addCleanup(self.requester.close)
        self.requester._poller.poll.return_value = [(self.requester._socket, zmq.POLLIN)]
        self.old = {"camera": {"old": {}}}
        self.cache.write_text(yaml.safe_dump(self.old), encoding="utf-8")

    def test_cache_failure_keeps_the_live_result_and_previous_cache(self):
        self.requester._socket.recv_json.return_value = {"camera": {"live": {}}}
        with patch.object(client.yaml, "safe_dump", side_effect=OSError("disk full")):
            self.assertEqual(self.requester.request(), ({"live": {}}, True))
        self.assertEqual(yaml.safe_load(self.cache.read_text(encoding="utf-8")), self.old)
        self.assertEqual(list(self.cache.parent.iterdir()), [self.cache])

    def test_invalid_response_keeps_the_last_good_configuration(self):
        for reply in ({}, {"camera": None}, {"camera": []}, {"camera": {"bad": None}}):
            with self.subTest(reply=reply):
                self.requester._socket.recv_json.return_value = reply
                self.assertEqual(self.requester.request(), (self.old["camera"], False))

    def test_empty_camera_table_is_a_valid_update(self):
        self.requester._socket.recv_json.return_value = {"camera": {}}
        self.assertEqual(self.requester.request(), ({}, True))
        self.requester._poller.poll.return_value = []
        self.assertEqual(self.requester.request(), ({}, False))
