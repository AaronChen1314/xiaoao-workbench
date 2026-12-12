"""Zero-dependency pure-Python QR Code SVG data-URL generator (Byte mode, ECC L)."""
from __future__ import annotations

import base64
import html

_EXP = [0] * 512
_LOG = [0] * 256
_v = 1
for _i in range(255):
    _EXP[_i] = _v
    _LOG[_v] = _i
    _v <<= 1
    if _v & 0x100:
        _v ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]

# (version, total_codewords, data_codewords_L, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data, align_coords)
_VERSIONS = [
    (1, 26, 19, 7, 1, 19, 0, 0, ()),
    (2, 44, 34, 10, 1, 34, 0, 0, (6, 18)),
    (3, 70, 55, 15, 1, 55, 0, 0, (6, 22)),
    (4, 100, 80, 20, 1, 80, 0, 0, (6, 26)),
    (5, 134, 108, 26, 1, 108, 0, 0, (6, 30)),
    (6, 172, 136, 18, 2, 68, 0, 0, (6, 34)),
    (7, 196, 156, 20, 2, 78, 0, 0, (6, 22, 38)),
    (8, 242, 194, 24, 2, 97, 0, 0, (6, 24, 42)),
    (9, 292, 232, 30, 2, 116, 0, 0, (6, 26, 46)),
    (10, 346, 274, 18, 2, 68, 2, 69, (6, 28, 50)),
]

# Format info for ECC Level L (01) and Mask 0..7 (15-bit BCH + XOR 0x5412)
_FORMAT_L = (0x77C4, 0x72F3, 0x7DAA, 0x789D, 0x662F, 0x6318, 0x6C41, 0x6976)
_VERSION_BITS = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
    10: 0x0A4D3,
}


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(ec_len: int) -> list[int]:
    poly = [1]
    for i in range(ec_len):
        nxt = [0] * (len(poly) + 1)
        root = _EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


def _pick_version(payload: bytes):
    for row in _VERSIONS:
        ver, _tot, cap, *_ = row
        hdr_bytes = 2 if ver <= 9 else 3
        if len(payload) + hdr_bytes <= cap:
            return row
    return None


def _encode_bits(payload: bytes, ver_row) -> list[int]:
    ver, _tot, data_cap, ec_len, b1, k1, b2, k2, _align = ver_row
    bits: list[int] = []

    def push(val: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(payload), 8 if ver <= 9 else 16)
    for byte in payload:
        push(byte, 8)

    max_bits = data_cap * 8
    term = min(4, max_bits - len(bits))
    push(0, term)
    while len(bits) % 8:
        bits.append(0)
    pad_bytes = (0xEC, 0x11)
    idx = 0
    while len(bits) < max_bits:
        push(pad_bytes[idx % 2], 8)
        idx += 1

    codewords = [0] * data_cap
    for i in range(data_cap):
        v = 0
        for b in range(8):
            v = (v << 1) | bits[i * 8 + b]
        codewords[i] = v

    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, length in ((b1, k1), (b2, k2)):
        for _ in range(count):
            blk = codewords[offset:offset + length]
            offset += length
            data_blocks.append(blk)
            ec_blocks.append(_rs_encode(blk, ec_len))

    interleaved: list[int] = []
    max_data = max(len(b) for b in data_blocks)
    for col in range(max_data):
        for blk in data_blocks:
            if col < len(blk):
                interleaved.append(blk[col])
    for col in range(ec_len):
        for blk in ec_blocks:
            interleaved.append(blk[col])

    out_bits: list[int] = []
    for cw in interleaved:
        for shift in range(7, -1, -1):
            out_bits.append((cw >> shift) & 1)
    return out_bits


def _build_matrix(ver: int, align_coords: tuple[int, ...], bits: list[int]) -> list[list[int]]:
    size = ver * 4 + 17
    mat = [[-1] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def set_mod(r: int, c: int, dark: int, reserve: bool = True) -> None:
        mat[r][c] = 1 if dark else 0
        if reserve:
            reserved[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dark = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                else:
                    dark = 0
                set_mod(r, c, 1 if dark else 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    for ar in align_coords:
        for ac in align_coords:
            if reserved[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)
                    set_mod(ar + dr, ac + dc, 1 if dark else 0)

    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        if not reserved[6][i]:
            set_mod(6, i, bit)
        if not reserved[i][6]:
            set_mod(i, 6, bit)

    # Dark module & reserve format/version areas
    set_mod(size - 8, 8, 1)
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True
    if ver in _VERSION_BITS:
        vbits = _VERSION_BITS[ver]
        for i in range(18):
            b = (vbits >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            set_mod(r, c, b)
            set_mod(c, r, b)

    # Data placement
    idx = 0
    c = size - 1
    up = True
    while c > 0:
        if c == 6:
            c -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for dc in (0, -1):
                cc = c + dc
                if not reserved[r][cc]:
                    bit = bits[idx] if idx < len(bits) else 0
                    idx += 1
                    mat[r][cc] = bit
        c -= 2
        up = not up

    # Choose best mask (0..7) using penalty score
    best_mat = None
    best_score = 10**9
    for mask_id in range(8):
        cand = [row[:] for row in mat]
        for r in range(size):
            for col in range(size):
                if reserved[r][col]:
                    continue
                flip = (
                    (r + col) % 2 == 0 if mask_id == 0 else
                    r % 2 == 0 if mask_id == 1 else
                    col % 3 == 0 if mask_id == 2 else
                    (r + col) % 3 == 0 if mask_id == 3 else
                    (r // 2 + col // 3) % 2 == 0 if mask_id == 4 else
                    ((r * col) % 2 + (r * col) % 3) == 0 if mask_id == 5 else
                    (((r * col) % 2 + (r * col) % 3) % 2) == 0 if mask_id == 6 else
                    (((r + col) % 2 + (r * col) % 3) % 2) == 0
                )
                if flip:
                    cand[r][col] ^= 1
        f = _FORMAT_L[mask_id]
        for i in range(6):
            b = (f >> (14 - i)) & 1
            cand[8][i] = b
            cand[size - 1 - i][8] = b
        cand[8][7] = (f >> 8) & 1
        cand[8][8] = (f >> 7) & 1
        cand[7][8] = (f >> 6) & 1
        cand[size - 7][8] = (f >> 8) & 1
        for i in range(7):
            b = (f >> i) & 1
            cand[8][size - 1 - i] = b
            cand[i][8] = b

        score = 0
        for row in cand:
            run = 1
            for k in range(1, size):
                if row[k] == row[k - 1]:
                    run += 1
                else:
                    if run >= 5:
                        score += 3 + (run - 5)
                    run = 1
            if run >= 5:
                score += 3 + (run - 5)
        for col in range(size):
            run = 1
            for r in range(1, size):
                if cand[r][col] == cand[r - 1][col]:
                    run += 1
                else:
                    if run >= 5:
                        score += 3 + (run - 5)
                    run = 1
            if run >= 5:
                score += 3 + (run - 5)
        for r in range(size - 1):
            for col in range(size - 1):
                v = cand[r][col]
                if v == cand[r + 1][col] == cand[r][col + 1] == cand[r + 1][col + 1]:
                    score += 3
        if score < best_score:
            best_score = score
            best_mat = cand

    return best_mat or mat


def make_qr_data_url(text: str, *, quiet: int = 4) -> str | None:
    """Encode text into an inline base64 SVG QR code data URL, or None if invalid/oversize."""
    raw = (text or "").strip()
    if not raw:
        return None
    payload = raw.encode("utf-8")
    ver_row = _pick_version(payload)
    if ver_row is None:
        return None
    bits = _encode_bits(payload, ver_row)
    mat = _build_matrix(ver_row[0], ver_row[8], bits)
    size = len(mat)
    total = size + quiet * 2
    paths = []
    for r, row in enumerate(mat):
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                paths.append(f"M{start + quiet},{r + quiet}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="200" height="200" role="img" aria-label="{html.escape("腾讯会议授权二维码")}">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{"".join(paths)}" fill="#111827"/>'
        "</svg>"
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")
