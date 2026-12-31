import unittest
from unittest.mock import patch

from teleimager.client import TeleImageClient, ZMQ_SubscriberManager


class ClientTopicTest(unittest.TestCase):
    @patch.object(ZMQ_SubscriberManager, "get_instance")
    def test_keyword_and_positional_topic_share_one_subscription(self, get_manager):
        manager = get_manager.return_value
        with patch.dict(TeleImageClient._instances, clear=True):
            camera = TeleImageClient(
                camera_topic="head", server_host="localhost", color_port=55555
            )
            try:
                self.assertIs(camera, TeleImageClient("head", "localhost", 55555))
                manager.subscribe.assert_called_once_with("localhost", 55555, request_bgr=False)
            finally:
                camera.close()
            self.assertNotIn("head", TeleImageClient._instances)

    def test_invalid_port_does_not_register_a_topic(self):
        with patch.dict(TeleImageClient._instances, clear=True):
            with self.assertRaisesRegex(ValueError, "head"):
                TeleImageClient(camera_topic="head", server_host="localhost", color_port=None)
            self.assertNotIn("head", TeleImageClient._instances)
