# SPDX-License-Identifier: LGPL-2.1-or-later
"""Strict interpretation of FFprobe's *visible* displayed-video metadata.

FFprobe prints several AVFrameSideData types only as a label (or size/name);
matching labels are not proof that payloads match. Add a type only when the
fields below completely represent the semantics this gate is checking.
"""

from fractions import Fraction

from dovi_packets import require

_DOVI = "Dolby Vision Metadata"
_RAW_RPU = "Dolby Vision RPU Data"
_MATRIX = "Display Matrix"
_MASTERING = "Mastering display metadata"
_LIGHT = "Content light level metadata"
_AMBIENT = "Ambient viewing environment"
_AFD = "Active format description"
_PRIMARIES = frozenset(("red_x", "red_y", "green_x", "green_y", "blue_x",
                        "blue_y", "white_point_x", "white_point_y"))
_LUMINANCE = frozenset(("min_luminance", "max_luminance"))

# Re-encoding changes these codec-internal diagnostics by design. None is
# required to render a picture. Do not put SEI, ROI, captions or grain here.
_FRAME_DIAGNOSTICS = frozenset(("Motion vectors", "Video encoding parameters"))
_PACKET_DIAGNOSTICS = frozenset(("Quality stats", "CPB properties"))


def _matrix(text):
    rows = [r.partition(":") for r in text.strip().splitlines()]
    require(len(rows) == 3, "incomplete 3x3 display matrix")
    values = []
    for i, (offset, sep, row) in enumerate(rows):
        parts = row.split()
        require(sep and int(offset, 16) == i and len(parts) == 3,
                "malformed 3x3 display matrix")
        values.extend(map(int, parts))
    require(all(-(1 << 31) <= n < (1 << 31) for n in values), "invalid matrix coefficient")
    return tuple(values)


def _static(label, fields):
    """Return a normalized complete known payload, never a lossy summary."""
    keys = fields.keys()
    if label == _MATRIX:
        require("displaymatrix" in fields and keys <= {"displaymatrix", "rotation"}
                and isinstance(fields["displaymatrix"], str), "full display matrix required")
        # rotation is a rounded angle derived from these nine coefficients.
        return _matrix(fields["displaymatrix"])
    if label == _LIGHT or label == _AFD:
        expected = {"max_content", "max_average"} if label == _LIGHT else {"active_format"}
        maximum = 65535 if label == _LIGHT else 255
        require(keys == expected and all(type(v) is int and 0 <= v <= maximum for v in fields.values()),
                f"incomplete or invalid {label}")
        return fields
    if label == _MASTERING:
        require(keys in (_PRIMARIES, _LUMINANCE, _PRIMARIES | _LUMINANCE),
                "incomplete mastering display metadata")
    elif label == _AMBIENT:
        require(keys == {"ambient_illuminance", "ambient_light_x", "ambient_light_y"},
                "incomplete ambient viewing environment")
    else:
        raise ValueError(f"unsupported side data {label!r} (payload not verified)")
    try:
        require(all(isinstance(v, str) for v in fields.values()), "expected rational strings")
        values = {key: Fraction(value) for key, value in fields.items()}
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"invalid {label} rational") from exc
    require(all(v >= 0 and (not k.endswith(("_x", "_y")) or v <= 1)
                for k, v in values.items()), f"invalid {label} value")
    if "min_luminance" in values:
        require(values["min_luminance"] <= values["max_luminance"], "invalid mastering luminance range")
    return values


def _entry(record):
    require(isinstance(record, dict) and isinstance(record.get("side_data_type"), str),
            "unidentified side data")
    label = record["side_data_type"]
    return (_MATRIX if label == "3x3 displaymatrix" else label), record


def _store(known, label, record):
    require(label not in known, f"duplicate side data {label!r}")
    known[label] = _static(label, {k: v for k, v in record.items() if k != "side_data_type"})


def stream_defaults(records):
    """A frame may inherit static geometry/colour or repeat it explicitly."""
    out = {}
    for entry in records:
        label, record = _entry(entry)
        if label not in ("DOVI configuration record", "CPB properties"):
            _store(out, label, record)
    return out


def check_packet_metadata(packet, defaults):
    """Only redundant static declarations are supported at video packet scope.

    Do not guess how a packet-local, possibly stateful update maps onto a
    reordered/hidden display event. An unsupported update causes manual review.
    """
    require(not packet.get("tags"), "unsupported video packet metadata tags")
    static = {}
    for entry in packet.get("side_data_list", ()):
        label, record = _entry(entry)
        if label not in _PACKET_DIAGNOSTICS:
            _store(static, label, record)
            require(defaults.get(label) == static[label],
                    f"unsupported packet-local change to {label!r}")


def frame_metadata(frame, defaults):
    dolby, raw = None, False
    known = {}
    for entry in frame.get("side_data_list", ()):
        label, record = _entry(entry)
        if label == _DOVI:
            require(dolby is None and isinstance(record.get("components"), list)
                    and record["components"], "missing, duplicate or incomplete decoded Dolby metadata")
            dolby = record
        elif label == _RAW_RPU:
            # HEVC often exposes this extra buffer and AV1 does not. The real
            # per-display payload is validated independently by the C helper.
            require(not raw and record.keys() == {"side_data_type"}, "invalid duplicate/unknown raw RPU carrier")
            raw = True
        elif label not in _FRAME_DIAGNOSTICS:
            _store(known, label, record)
    require(dolby is not None, "missing decoded Dolby metadata")
    tags = frame.get("tags", {})
    require(isinstance(tags, dict) and all(isinstance(v, str) for v in tags.values()),
            "invalid displayed-frame metadata tags")
    return dolby, (defaults | known), tags
