import threading
import unittest
from unittest.mock import Mock, patch

from teleimager.client import (
    ZMQ_PublisherManager,
    ZMQ_PublisherThread,
    ZMQ_SubscriberManager,
    ZMQ_SubscriberThread,
)


class SocketStartupTest(unittest.TestCase):
    def test_thread_start_is_not_socket_readiness(self):
        for operation in ("bind", "connect"):
            with self.subTest(operation=operation):
                entered = threading.Event()
                resume = threading.Event()
                context = Mock()

                def block_setup(address):
                    entered.set()
                    resume.wait(timeout=5)

                getattr(context.socket.return_value, operation).side_effect = block_setup
                if operation == "bind":
                    worker = ZMQ_PublisherThread(5555, context=context)
                else:
                    worker = ZMQ_SubscriberThread("localhost", 5555, context=context)
                with patch("teleimager.client.zmq.Poller") as poller:
                    poller.return_value.poll.side_effect = lambda *args, **kw: []
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(timeout=1))
                        self.assertFalse(worker.wait_for_start(timeout=0))
                        resume.set()
                        self.assertTrue(worker.wait_for_start(timeout=1))
                    finally:
                        resume.set()
                        worker.stop()
                self.assertFalse(worker.is_alive())

    def test_failed_bind_does_not_cache_a_publisher(self):
        with patch("teleimager.client.zmq.Context") as context:
            context.return_value.socket.return_value.bind.side_effect = OSError("in use")
            manager = ZMQ_PublisherManager()
            manager._publisher_threads = {}
            try:
                with self.assertRaises(ConnectionError):
                    manager.publish(b"test", 5555, "localhost")
                self.assertFalse(manager._publisher_threads)
            finally:
                manager.close()

    def test_failed_connect_stops_the_decoder(self):
        with patch("teleimager.client.zmq.Context") as context:
            context.return_value.socket.return_value.connect.side_effect = OSError("failed")
            manager = ZMQ_SubscriberManager()
            worker = ZMQ_SubscriberThread("localhost", 5555, manager._context, request_bgr=True)
            try:
                with patch("teleimager.client.ZMQ_SubscriberThread", return_value=worker):
                    with self.assertRaises(ConnectionError):
                        manager._create_subscriber_thread("localhost", 5555, request_bgr=True)
                self.assertFalse(worker._decoder_thread.is_alive())
            finally:
                worker.stop()
