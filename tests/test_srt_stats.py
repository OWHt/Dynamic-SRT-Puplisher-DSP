import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from srt_stats import callers_from_text, read_callers, select_primary  # noqa: E402

# Echte Ausgabe von srtsink "stats".to_string() (GStreamer 1.24.2) mit einem verbundenen Caller.
REAL = (
    r'application/x-srt-statistics, callers=(GValueArray)< "application/x-srt-statistics\,\ '
    r'packets-sent\=\(gint64\)714\,\ packets-sent-lost\=\(int\)0\,\ packets-retransmitted\=\(int\)2\,\ '
    r'packet-ack-received\=\(int\)119\,\ bytes-sent\=\(guint64\)921395\,\ bytes-retransmitted\=\(guint64\)0\,\ '
    r'bytes-sent-dropped\=\(guint64\)0\,\ packets-sent-dropped\=\(int\)1\,\ '
    r'send-rate-mbps\=\(double\)1.8441740526264963\,\ negotiated-latency-ms\=\(int\)300\,\ '
    r'bandwidth-mbps\=\(double\)892.98000000000002\,\ rtt-ms\=\(double\)0.017999999999999999\,\ '
    r'caller-address\=\(GSocketAddress\)NULL\;" >, bytes-sent-total=(guint64)889979;'
)
TWO = REAL.replace('" >,', '", "application/x-srt-statistics\\,\\ packets-sent\\=\\(gint64\\)900\\,\\ '
                   'rtt-ms\\=\\(double\\)40\\;" >,')
NONE = "application/x-srt-statistics, bytes-sent-total=(guint64)0;"

# Der ursprüngliche Regex des Projekts (zum Nachweis des Fehlers)
OLD_RE = re.compile(r"([a-z][a-z0-9-]*)\\*=\\*\(\w+\)([-+]?[0-9.]+(?:[eE][-+]?[0-9]+)?)")


class FakeStruct:
    def __init__(self, fields, text=""):
        self.f, self.text = fields, text

    def n_fields(self):
        return len(self.f)

    def nth_field_name(self, i):
        return list(self.f)[i]

    def get_value(self, name):
        return self.f.get(name)

    def to_string(self):
        return self.text


class TextParserTests(unittest.TestCase):
    def test_old_regex_never_saw_packets_sent(self):
        found = {n for n, _ in OLD_RE.findall(REAL)}
        self.assertNotIn("packets-sent", found)  # Regression-Nachweis: alter Code sah nie einen Client

    def test_new_text_parser_reads_escaped_fields(self):
        callers = callers_from_text(REAL)
        self.assertEqual(len(callers), 1)
        c = callers[0]
        self.assertEqual(c["packets-sent"], 714)
        self.assertEqual(c["packets-retransmitted"], 2)
        self.assertEqual(c["packets-sent-dropped"], 1)
        self.assertEqual(c["bytes-sent"], 921395)
        self.assertAlmostEqual(c["rtt-ms"], 0.018, places=3)
        self.assertNotIn("bytes-sent-total", c)

    def test_no_caller(self):
        self.assertEqual(callers_from_text(NONE), [])

    def test_two_callers(self):
        callers = callers_from_text(TWO)
        self.assertEqual([c["packets-sent"] for c in callers], [714, 900])


class StructureReaderTests(unittest.TestCase):
    def test_reads_nested_structures(self):
        inner = FakeStruct({"packets-sent": 10, "rtt-ms": 55.5, "caller-address": object()})
        outer = FakeStruct({"callers": [inner], "bytes-sent-total": 5})
        callers = read_callers(outer)
        self.assertEqual(callers, [{"packets-sent": 10.0, "rtt-ms": 55.5}])

    def test_no_callers_field(self):
        self.assertEqual(read_callers(FakeStruct({"bytes-sent-total": 0})), [])
        self.assertEqual(read_callers(None), [])

    def test_falls_back_to_text_when_structure_access_fails(self):
        class Broken(FakeStruct):
            def get_value(self, name):
                raise TypeError("alte PyGObject-Version")

        callers = read_callers(Broken({}, REAL))
        self.assertEqual(callers[0]["packets-sent"], 714)

    def test_primary_is_longest_connected_not_first(self):
        callers = [{"packets-sent": 472.0}, {"packets-sent": 712.0}]
        self.assertEqual(select_primary(callers)["packets-sent"], 712.0)
        self.assertIsNone(select_primary([]))


if __name__ == "__main__":
    unittest.main()
