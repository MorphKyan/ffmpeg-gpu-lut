"""Regression cases made from real encoded samples, for the two prototype clip layouts."""
import json
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
import argparse
from dovi_packets import DOLBY, obus
from verify import extradata, stream_info

def boxes(b, lo, hi):
    while lo < hi:
        n, t = struct.unpack_from(">I4s", b, lo)
        h = 8
        if n == 1:
            n, h = struct.unpack_from(">Q", b, lo + 8)[0], 16
        elif n == 0:
            n = hi - lo
        assert h <= n <= hi - lo
        yield t, lo, lo + h, lo + n
        lo += n


def child(b, box, name):
    return next(x for x in boxes(b, box[2], box[3]) if x[0] == name)


def samples(b, path, ffprobe):
    s=json.loads(subprocess.check_output([ffprobe,'-v','error','-select_streams','v:0','-show_entries','packet=pos,size','-of','json',str(path)]))
    for idx,x in enumerate(s['packets']):
        p,n=int(x['pos']),int(x['size'])
        packet=b[p:p+n]
        oo=[]
        cursor=0
        for typ,ext,body in obus(packet):
            from dovi_packets import leb
            _,payload=leb(packet, cursor + 1 + (ext is not None))
            end=payload+len(body)
            oo.append((typ,ext,bytes(body),packet[cursor:end]))
            cursor=end
        loc=p
        for typ,ext,data,full in oo:
            if typ==5 and data.startswith(b'\4'+DOLBY):
                yield idx,loc,full,oo
            loc+=len(full)

def resize_sample(b, idx, loc, oldn, new, *, expected_size=None):
    """Fixture only: one video, ordinary MP4 sample tables, either mdat header size."""
    delta = len(new) - oldn
    roots = list(boxes(b, 0, len(b)))
    moov = next(x for x in roots if x[0] == b"moov")
    _, start, content, end = next(x for x in roots if x[0] == b"mdat" and x[2] <= loc < x[3])
    assert delta and loc + oldn <= end
    u32 = lambda pos: struct.unpack_from(">I", b, pos)[0]
    if u32(start) == 1:
        struct.pack_into(">Q", b, start + 8, end - start + delta)
    elif u32(start) != 0:
        struct.pack_into(">I", b, start, end - start + delta)
    found = 0
    for track in (x for x in boxes(b, moov[2], moov[3]) if x[0] == b"trak"):
        md = child(b, track, b"mdia")
        st = child(b, child(b, md, b"minf"), b"stbl")
        offsets = next(x for x in boxes(b, st[2], st[3]) if x[0] in (b"stco", b"co64"))
        width = 4 if offsets[0] == b"stco" else 8
        count = u32(offsets[2] + 4)
        assert offsets[3] == offsets[2] + 8 + count * width
        for k in range(offsets[2] + 8, offsets[3], width):
            value = int.from_bytes(b[k:k+width], "big")
            if value > loc:
                b[k:k+width] = (value + delta).to_bytes(width, "big")
        h = child(b, md, b"hdlr")[2]
        if b[h+8:h+12] == b"vide":
            found += 1
            sz = child(b, st, b"stsz")[2]
            assert not u32(sz + 4) and idx < u32(sz + 8)
            slot = sz + 12 + idx * 4
            assert expected_size is None or u32(slot) == expected_size
            struct.pack_into(">I", b, slot, u32(slot) + delta)
    assert found == 1
    b[loc:loc+oldn] = new


def aux_sei_negative(src, encoded, ffprobe, helper, temp):
    """Prepend a real type-5 HEVC prefix SEI with a UUID and opaque payload."""
    doc = json.loads(subprocess.check_output([ffprobe, "-v", "error", "-select_streams", "v:0",
        "-read_intervals", "%+#1", "-show_entries", "packet=pos,size", "-of", "json", str(src)]))
    first = doc["packets"][0]
    info, _, _ = stream_info(ffprobe, Path(src), "hevc", 120)
    n = 1 + (extradata(info)[21] & 3)
    payload = b"0123456789ABCDEFarchive-frame-metadata-regression"
    nal = bytes((0x4e, 1, 5, len(payload))) + payload + b"\x80"
    data = bytearray(Path(src).read_bytes())
    resize_sample(data, 0, int(first["pos"]), 0, len(nal).to_bytes(n, "big") + nal,
                  expected_size=int(first["size"]))
    fixture = Path(temp) / "source-with-aux-sei.mp4"
    fixture.write_bytes(data)
    res = subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("verify.py")),
        "--ffprobe", ffprobe, "--compare", helper, str(fixture), str(encoded)], capture_output=True)
    assert res.returncode and b"User Data Unregistered SEI" in res.stderr, res.stderr[-1000:]
    print("supplemental HEVC user SEI: rejected;", res.stderr.decode().strip().splitlines()[-1])


def main(src,encoded,ffprobe,helper):
    data=Path(encoded).read_bytes()
    rows=list(samples(data,encoded,ffprobe)); idx,p,r,oo=rows[0]
    def bad(label,b):
        path=Path(tmp)/f'{label}.mp4'
        path.write_bytes(b)
        res=subprocess.run([sys.executable,'-I',str(Path(__file__).with_name('verify.py')), '--ffprobe', ffprobe, '--compare', helper, src, str(path)],capture_output=True)
        assert res.returncode, label+' unexpectedly passed'
        output=res.stderr.decode()
        assert any(x in output for x in ('duplicate Dolby','without preceding Dolby','not immediately before visible','metadata differs','Full Dolby metadata mismatch','orphan Dolby')),output[-700:]
        print(label,': rejected;',next(x.strip() for x in reversed(output.splitlines()) if 'Dolby' in x or 'metadata mismatch' in x))
    with tempfile.TemporaryDirectory() as tmp:
        aux_sei_negative(src, encoded, ffprobe, helper, tmp)
        b=bytearray(data);resize_sample(b,idx,p,len(r),r+r);bad('duplicate',b)
        b=bytearray(data);resize_sample(b,idx,p,len(r),b'');bad('missing',b)
        # Move the metadata after the frame it was attached to (same sample byte size).
        frame=next(full for typ,ext,body,full in oo if typ in (3,6) and body[0]&0x90)
        assert data[p:p+len(r)+len(frame)]==r+frame
        b=bytearray(data);b[p:p+len(r)+len(frame)]=frame+r;bad('misplaced',b)
        # Swap two distinct, equal-sized, per-frame metadata OBUs, preserving all offsets.
        for i,(_,a,ra,_) in enumerate(rows):
            match=next(((c,rc) for _,c,rc,_ in rows[i+1:] if len(ra)==len(rc) and ra!=rc),None)
            if match:
                c,rc=match;break
        assert match
        b=bytearray(data);b[a:a+len(ra)],b[c:c+len(rc)]=rc,ra;bad('reordered',b)

if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--ffprobe", default="ffprobe")
    ap.add_argument("--compare", required=True)
    args=ap.parse_args()
    main(args.input,args.output,args.ffprobe,args.compare)
