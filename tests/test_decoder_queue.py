import queue
from unittest import TestCase
from unittest.mock import Mock, patch

from teleimager import client


class DecoderWinsQueue(queue.Queue):
    """Let the decoder take the old frame just before the producer drops it."""

    def get_nowait(self):
        if not self.empty():
            super().get_nowait()
            self.task_done()
        return super().get_nowait()


class DecoderQueueTest(TestCase):
    def run_subscriber(self, pending, first_poll_has_frame):
        context = Mock()
        socket = context.socket.return_value
        socket.recv.side_effect = [b"first", b"next"] if first_poll_has_frame else [b"next"]
        subscriber = client.ZMQ_SubscriberThread("localhost", 1234, context=context)
        subscriber._request_bgr = True
        subscriber._bgr_decode_queue = pending
        pending.put_nowait(b"old")
        ready = [(socket, client.zmq.POLLIN)]
        polls = [ready if first_poll_has_frame else [], ready]

        def poll(timeout):
            events = polls.pop(0)
            if not polls:
                subscriber._running = False
            return events

        with patch.object(client.zmq, "Poller") as poller:
            poller.return_value.poll.side_effect = poll
            subscriber.run()
        self.assertEqual(polls, [])
        self.assertEqual(pending.get(block=False), b"next")
        pending.task_done()
        self.assertEqual(pending.unfinished_tasks, 0)
        socket.close.assert_called_once()

    def test_decoder_wins_during_delivery(self):
        self.run_subscriber(DecoderWinsQueue(maxsize=1), True)

    def test_decoder_wins_during_timeout(self):
        self.run_subscriber(DecoderWinsQueue(maxsize=1), False)

    def test_replaced_frames_are_marked_done(self):
        self.run_subscriber(queue.Queue(maxsize=1), True)
