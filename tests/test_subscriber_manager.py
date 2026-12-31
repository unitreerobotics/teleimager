from unittest import TestCase
from unittest.mock import Mock, patch

from teleimager import client


class SubscriberManagerTest(TestCase):
    def setUp(self):
        class Manager(client.ZMQ_SubscriberManager):
            _instance = None
            _subscriber_threads = {}

        self.manager = Manager
        contexts = patch.object(client.zmq, "Context", side_effect=Mock)
        contexts.start()
        self.addCleanup(contexts.stop)

    def test_last_close_after_reopening(self):
        first = self.manager.get_instance()
        first.close()
        second = self.manager.get_instance()
        self.assertIsNot(second, first)
        second.close()
        self.assertIsNone(self.manager._instance)
        second._context.term.assert_called_once_with()

    def test_closed_manager_cannot_release_its_replacement(self):
        first = self.manager.get_instance()
        first.close()
        second = self.manager.get_instance()
        first.close()
        first._context.term.assert_called_once_with()
        self.assertIs(self.manager._instance, second)
        second.close()

    def test_replacing_one_of_two_owners(self):
        first = self.manager.get_instance()
        second = self.manager.get_instance()
        first.close()
        replacement = self.manager.get_instance()
        self.assertIs(replacement, second)
        second.close()
        self.assertIs(self.manager._instance, replacement)
        replacement._context.term.assert_not_called()
        replacement.close()
        replacement._context.term.assert_called_once_with()
