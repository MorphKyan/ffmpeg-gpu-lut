# SPDX-License-Identifier: LGPL-2.1-or-later
import json
from pathlib import Path
import tempfile
import unittest
from fractions import Fraction

from dovi_packets import Av1Events, DOLBY, hevc_events, leb, obus, unwrap
from probe_stream import probe_chunks, records
from side_data import check_packet_metadata, frame_metadata, stream_defaults
from verify import HLG, compare_frames, compare_process, display_frames

PICTURE = {**HLG, "width": 3840, "height": 2160}
META = {"side_data_type": "Dolby Vision Metadata", "components": [{"foo": 1}]}


def packet(pos=0, size=1):
    return {"type": "packet", "pos": str(pos), "size": str(size)}


def frame(pts=0, pos=0):
    return {"type": "frame", "pts": pts, "pkt_pos": str(pos),
            **PICTURE, "duration": 1, "interlaced_frame": 0, "side_data_list": [META]}


class StreamTests(unittest.TestCase):
    def test_json_chunk_boundaries(self):
        data = [{"type": "packet"}, {"type": "frame", "data": ["\\,[]{}", "杜比"]}]
        encoded = json.dumps({"packets_and_frames": data}, ensure_ascii=False).encode()
        for n in (1, 11, 32, len(encoded)):
            self.assertEqual(list(records(encoded[i:i+n] for i in range(0, len(encoded), n))), data)

    def test_packet_only_envelope(self):
        self.assertEqual(list(records([b'{"packets":[{"pts":8}]}'], "packets")), [{"pts": 8}])

    def test_invalid_json(self):
        for data in (b"", b'{"packets_and_frames":[{}', b'{"packets_and_frames":[{}]}\ntrailing',
                     b'{"packets_and_frames":[{},]}'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                list(records([data]))

    def stream(self, rows, events=lambda b: [b], limit=4):
        with tempfile.TemporaryFile() as fp:
            fp.write(b"abcd")
            fp.flush()
            return list(display_frames(rows, fp, events, PICTURE, 4, limit))

    def test_reordered_packets_and_repeated_extent(self):
        out = self.stream([packet(2), packet(0), frame(0, 0), packet(2), frame(1, 2), frame(2, 2)])
        self.assertEqual([x[-1] for x in out], [b"a", b"c", b"c"])

    def test_fail_closed_packet_frame_join(self):
        for rows in ([frame()], [packet()], [packet(), frame(), frame(1)], [packet(3, 2)],
                     [packet(-1)], [packet(), packet(), frame(), frame(0)],
                     [packet(), {**frame(), "side_data_list": [META, META]}],
                     [packet(), {**frame(), "width": 1}],
                     [packet(), {**frame(), "interlaced_frame": 1}],
                     [packet(), {k:v for k,v in frame().items() if k != "interlaced_frame"}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.stream(rows)
        with self.assertRaisesRegex(ValueError, "window exceeded"):
            self.stream([packet()] * 8, limit=2)
        self.assertEqual(self.stream([packet()] * 100, events=lambda _: ()), [])

    def test_compare_every_display_event(self):
        m = (META, {}, {})
        a = (1, 1, m, b"x")
        b = (2, 2, m, b"y")
        written=[]
        self.assertEqual(compare_frames([a], [b], Fraction(1, 30), Fraction(1, 60),
                                        lambda x,y: written.append((x,y))), 1)
        self.assertEqual(written, [(b"x", b"y")])
        for changed in ([], [b,b], [(3, 2, m, b"y")], [(2, 1, m, b"y")],
                        [(2, 2, ({**META, "nested": [1]}, {}, {}), b"y")],
                        [(2, 2, (META, {"light": 1}, {}), b"y")],
                        [(2, 2, (META, {}, {"tag":"value"}), b"y")]):
            with self.assertRaises(ValueError):
                compare_frames([a], changed, Fraction(1,30), Fraction(1,60), lambda *_: None)

    def test_opaque_and_unknown_metadata_fail_even_if_labels_match(self):
        for extra in ({"side_data_type": "H.26[45] User Data Unregistered SEI message"},
                      {"side_data_type": "ATSC A53 Part 4 Closed Captions"},
                      {"side_data_type": "ICC profile", "name": "same", "size": 10},
                      {"side_data_type": "future format", "data": "same"},
                      {"side_data_type": "Content light level metadata", "max_content": 0},
                      {"side_data_type": "3x3 displaymatrix", "rotation": 90}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.stream([packet(), {**frame(), "side_data_list": [META, extra]}])
        with self.assertRaisesRegex(ValueError, "unidentified"):
            self.stream([packet(), {**frame(), "side_data_list": [META, {}]}])
        opaque = {"side_data_type": "Dolby Vision RPU Data"}
        with self.assertRaisesRegex(ValueError, "raw RPU"):
            self.stream([packet(), {**frame(), "side_data_list": [META, opaque, opaque]}])

    def test_compare_effective_colour_orientation_and_frame_tags(self):
        matrix = {"side_data_type": "Display Matrix", "rotation": 90,
                  "displaymatrix": "\n00000000: 0 -65536 0\n00000001: 65536 0 0\n00000002: 0 0 1073741824\n"}
        frame_matrix = {**matrix, "side_data_type":"3x3 displaymatrix"}
        cll = {"side_data_type": "Content light level metadata", "max_content": 1000, "max_average": 400}
        mdcv = {"side_data_type":"Mastering display metadata", "min_luminance":"0/1", "max_luminance":"2000/2"}
        raw = {"side_data_type": "Dolby Vision RPU Data"}
        debug = [{"side_data_type": kind} for kind in ("Motion vectors", "Video encoding parameters")]
        defaults = stream_defaults([matrix, cll, mdcv])
        def record(rows, tags=None):
            return {**frame(), "side_data_list": [META, *rows], "tags": tags or {}}
        inherited = frame_metadata(record([raw, *debug], {"camera":"A"}), defaults)
        explicit = frame_metadata(record([frame_matrix, cll, {**mdcv, "max_luminance":"1000/1"}],
                                         {"camera":"A"}), {})
        self.assertEqual(inherited, explicit)
        # A matrix flip/translation is not detected by checking a rotation angle alone.
        changed = {**frame_matrix, "displaymatrix": matrix["displaymatrix"].replace("1073741824", "536870912")}
        for extra, tags in (([changed, cll, mdcv], {"camera":"A"}),
                            ([frame_matrix, {**cll,"max_content":999}, mdcv], {"camera":"A"}),
                            ([frame_matrix, cll, mdcv], {"camera":"B"})):
            m = frame_metadata(record(extra, tags), {})
            with self.assertRaisesRegex(ValueError, "at frame 0"):
                compare_frames([(0, 1, inherited, b"s")], [(0, 1, m, b"o")],
                               Fraction(1), Fraction(1), lambda *_: None)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            frame_metadata(record([cll, cll]), {})
        with self.assertRaisesRegex(ValueError, "incomplete mastering"):
            frame_metadata(record([{**mdcv, "red_x":"1/2"}]), {})

    def test_unhandled_packet_local_data_fails_closed(self):
        cll = {"side_data_type": "Content light level metadata", "max_content": 1000, "max_average": 400}
        defaults = stream_defaults([cll])
        check_packet_metadata({**packet(), "side_data_list": [cll, {"side_data_type": "Quality stats"}]}, defaults)
        with self.assertRaisesRegex(ValueError, "packet-local"):
            check_packet_metadata({**packet(), "side_data_list": [{**cll,"max_content":999}]}, defaults)
        with self.assertRaisesRegex(ValueError, "unsupported"):
            self.stream([{**packet(), "side_data_list": [{"side_data_type":"New Extradata"}]}, frame()])

    def test_sample_parser(self):
        with self.assertRaises(ValueError): leb(b"\x80"*8,0)
        with self.assertRaises(ValueError): list(obus(b"\x04"))
        # One hidden frame in a normal sequence; no display event and no RPU.
        parser = Av1Events(b"\x81\x00\x00\x00\x0a\x01\x00")
        self.assertEqual(list(parser(b"\x1a\x01\x00")), [])
        for bad in (b"\x1a\x01\x80", b"\x32\x01\x10", b"\x0a\x01\x08", b"\x1a\xff"):
            with self.assertRaises(ValueError): list(parser(bad))
        with self.assertRaises(ValueError): unwrap(DOLBY + b"\x80")
        for n in (1, 2, 4):
            payload=b"\x7c\x01\x19\x11\x00\x00\x03\x02"
            pkt=len(payload).to_bytes(n,"big")+payload
            self.assertEqual(list(hevc_events(pkt,n)), [b"\x11\x00\x00\x02"])
            with self.assertRaises(ValueError): list(hevc_events(pkt+pkt,n))
            with self.assertRaises(ValueError): list(hevc_events(pkt[:-1],n))

    def test_probe_and_helper_failures(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/"local"
            def script(body):
                path.write_text("#!/bin/sh\n"+body+"\n")
                path.chmod(0o700)
                return str(path)
            for body in ("printf ok; exit 1", "printf bad >&2", "exec sleep 5"):
                with self.subTest(body=body), self.assertRaises((ValueError, TimeoutError)):
                    with probe_chunks(script(body), [], path, .15) as chunks:
                        list(chunks)
            with self.assertRaises(TimeoutError):
                with compare_process(script("exec sleep 5"), .1) as write:
                    for _ in range(100):
                        write(b"x"*8000, b"y"*8000)


if __name__ == "__main__":
    unittest.main()
