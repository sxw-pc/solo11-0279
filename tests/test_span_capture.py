import unittest

from tools.capture_probe import exercise, verify


class SpanCaptureTest(unittest.TestCase):
    def test_native_independent_cases(self):
        verify(exercise())
