import unittest

from teleimager.client import TripleRingBuffer


class FrameSequenceTest(unittest.TestCase):
    def test_wait_and_read(self):
        buffer = TripleRingBuffer()
        self.assertEqual(buffer.wait_and_read(0, timeout=0), (0, None))
        for i in range(1, 8):
            buffer.write(f"frame {i}")
        seq, frame = buffer.wait_and_read(0, timeout=0)
        self.assertEqual((seq, frame), (7, "frame 7"))
        self.assertEqual(buffer.wait_and_read(seq, timeout=0), (seq, None))
        buffer.write("frame 8")
        self.assertEqual(buffer.wait_and_read(seq, timeout=0), (8, "frame 8"))
