#!/usr/bin/env python3
"""ps4pkg - native extractor for PlayStation 4 FAKE (FPKG / backport) packages.

Python port of the logic in the shadPS4 PKG extractor (GPL-2.0-or-later): PKG header + entry table,
key chain (DK3 -> image key -> EKPFS -> PFS data/tweak keys), AES-XTS (0x1000 sectors) decryption of
the PFS image, PFSC (zlib, 0x10000 blocks) inner image, inode/dirent tree, parallel file writing.

Needs:  pip install cryptography
NOT supported: retail / PSN packages (their RSA keys are not public), split packages, PS5.
"""
import hashlib
import hmac
import os
import re
import struct
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import ps4data

PKG_MAGIC = 0x7F434E54
PFSC_MAGIC = b"PFSC"
SECTOR = 0x1000
INODE_SIZE = 0xA8
CHUNK_BLOCKS = 64            # 64 * 0x10000 = 4 MB of inner image per task
FLAGS = (("FIRST_PATCH", 0x100000), ("PATCHGO", 0x200000), ("REMASTER", 0x400000), ("PS_CLOUD", 0x800000),
         ("GD_AC", 0x2000000), ("NON_GAME", 0x4000000), ("UNKNOWN_0x8000000", 0x8000000),
         ("SUBSEQUENT_PATCH", 0x40000000), ("DELTA_PATCH", 0x41000000), ("CUMULATIVE_PATCH", 0x60000000))


# Content ID = "UP0001-CUSA00001_00-LABEL": the first two letters are the store/region code.
REGIONS = {"UP": "USA", "EP": "Europe", "JP": "Japan", "HP": "Asia (Hong Kong)", "KP": "Korea", "IP": "Internal / debug"}


class PkgError(Exception):
    pass


class Cancelled(Exception):
    pass


def fmt_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024


def lp(path):
    p = os.path.abspath(str(path))
    if os.name == "nt" and not p.startswith("\\\\?\\"):
        p = "\\\\?\\" + p
    return p


def safe_name(n):
    n = n.replace("\\", "_").replace("/", "_")
    if os.name == "nt":
        n = re.sub(r'[<>:"|?*\x00-\x1f]', "_", n).rstrip(" .")
    if n in ("", ".", ".."):
        n = "_" + n
    return n


# ----------------------------------------------------------------------------- crypto
def rsa_decrypt_pkcs1(n, d, ct, what):
    """RSAES-PKCS1-v1_5 decrypt of a 256-byte block with the (public, community) key (n, d)."""
    m = pow(int.from_bytes(ct, "big"), d, n).to_bytes(256, "big")
    if m[0] != 0 or m[1] != 2:
        raise PkgError(f"{what}: RSA padding is invalid - the package is not encrypted with the public fake keys.")
    z = m.find(b"\0", 2)
    if z < 10:
        raise PkgError(f"{what}: RSA padding is invalid.")
    return m[z + 1:]


def aes_cbc_decrypt(key, iv, data):
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return d.update(data) + d.finalize()


def pfs_gen_keys(ekpfs, seed):
    """-> (data_key, tweak_key) = HMAC-SHA256(ekpfs, le32(1) || seed) split in two."""
    dig = hmac.new(ekpfs, struct.pack("<I", 1) + seed, hashlib.sha256).digest()
    return dig[16:32], dig[0:16]


def xts_decrypt(data_key, tweak_key, data, first_sector):
    """AES-XTS, 0x1000-byte sectors, tweak = little-endian sector number (sector counted from PFS image start)."""
    out = bytearray(len(data))
    key = data_key + tweak_key
    for i in range(0, len(data), SECTOR):
        tweak = (first_sector + i // SECTOR).to_bytes(16, "little")
        d = Cipher(algorithms.AES(key), modes.XTS(tweak)).decryptor()
        out[i:i + SECTOR] = d.update(data[i:i + SECTOR]) + d.finalize()
    return bytes(out)


# ----------------------------------------------------------------------------- param.sfo
def parse_sfo(buf):
    if len(buf) < 0x14 or buf[:4] != b"\0PSF":
        return {}
    _ver, kt, dt, n = struct.unpack_from("<IIII", buf, 4)
    out = {}
    for i in range(n):
        ko, fmt, ln, _mx, do = struct.unpack_from("<HHIII", buf, 0x14 + i * 0x10)
        key = buf[kt + ko:buf.index(b"\0", kt + ko)].decode("ascii", "replace")
        raw = buf[dt + do:dt + do + ln]
        fmt = ((fmt & 0xFF) << 8) | (fmt >> 8)   # format field is big-endian
        if fmt == 0x0404 and len(raw) >= 4:
            out[key] = struct.unpack("<i", raw[:4])[0]
        elif fmt == 0x0204:
            out[key] = raw.split(b"\0")[0].decode("utf-8", "replace")
        else:
            out[key] = raw
    return out


# ----------------------------------------------------------------------------- package
class Pkg:
    def __init__(self, path):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        with open(self.path, "rb") as f:
            head = f.read(0x440)
            if len(head) < 0x440 or struct.unpack(">I", head[:4])[0] != PKG_MAGIC:
                raise PkgError("Not a PS4 PKG file (bad magic).")
            self.header = head
            (self.entry_count,) = struct.unpack_from(">I", head, 0x10)
            (self.table_off,) = struct.unpack_from(">I", head, 0x18)
            self.content_off, self.content_size = struct.unpack_from(">QQ", head, 0x30)
            self.content_id = head[0x40:0x64].split(b"\0")[0].decode("ascii", "replace")
            self.title_id = head[0x47:0x50].decode("ascii", "replace")
            (self.content_flags,) = struct.unpack_from(">I", head, 0x78)
            self.pfs_off, self.pfs_size = struct.unpack_from(">QQ", head, 0x410)
            self.pkg_size, = struct.unpack_from(">Q", head, 0x430)
            self.pfs_cache_size, = struct.unpack_from(">I", head, 0x43C)
            if not 0 < self.entry_count < 0x10000:
                raise PkgError("Corrupt PKG header (entry count).")
            f.seek(self.table_off)
            raw = f.read(32 * self.entry_count)
            if len(raw) < 32 * self.entry_count:
                raise PkgError("PKG is truncated (entry table).")
        self.entries = []
        for i in range(self.entry_count):
            eid, fname_off, f1, f2, off, sz = struct.unpack_from(">IIIIII", raw, i * 32)
            self.entries.append(dict(id=eid, fname=fname_off, flags1=f1, flags2=f2, offset=off, size=sz,
                                     raw=raw[i * 32:i * 32 + 24] + b"\0" * 8))
        self.flags_text = ", ".join(n for n, v in FLAGS if self.content_flags & v)
        self.sfo = {}
        for e in self.entries:
            if ps4data.ENTRY_NAMES.get(e["id"]) == "param.sfo" and e["size"] < 0x100000:
                self.sfo = parse_sfo(self._read(e["offset"], e["size"]))
        cat = self.sfo.get("CATEGORY", "")
        self.kind = "patch" if "PATCH" in self.flags_text else ("dlc" if cat == "ac" else "base")
        self.region_code = self.content_id[:2].upper()
        self.region = REGIONS.get(self.region_code, f"unknown ({self.region_code or '?'})")
        self.title = self.sfo.get("TITLE", "")
        self.app_ver = self.sfo.get("APP_VER", "")
        self._keys_ready = False
        self._tree = None

    # --- helpers
    def _read(self, off, n):
        with open(self.path, "rb") as f:
            f.seek(off)
            return f.read(n)

    def folder_name(self):
        """Folder the emulator uses (title id, '-patch' suffix for updates, entitlement label for DLC)."""
        if self.kind == "patch":
            return Path(self.title_id + "-patch")
        if self.kind == "dlc":
            parts = self.content_id.split("-")
            return Path(self.title_id) / parts[2] if len(parts) > 2 else Path(self.title_id)
        return Path(self.title_id)

    def check_sizes(self):
        if self.pkg_size > self.size:
            raise PkgError(f"PKG file is smaller than its header says ({fmt_size(self.size)} < "
                           f"{fmt_size(self.pkg_size)}) - incomplete download or split package.")
        if self.content_size + self.content_off > self.pkg_size:
            raise PkgError("Content size is bigger than the PKG size.")

    # --- keys
    def derive_keys(self):
        if self._keys_ready:
            return
        by_id = {e["id"]: e for e in self.entries}
        if 0x10 not in by_id or 0x20 not in by_id:
            raise PkgError("PKG has no ENTRY_KEYS / IMAGE_KEY entries.")
        ek = by_id[0x10]
        blob = self._read(ek["offset"], 32 + 7 * 32 + 7 * 256)
        if len(blob) < 32 + 7 * 32 + 7 * 256:
            raise PkgError("PKG is truncated (entry keys).")
        key3 = blob[32 + 7 * 32 + 3 * 256:32 + 7 * 32 + 4 * 256]
        dk3 = rsa_decrypt_pkcs1(ps4data.DK3_N, ps4data.DK3_D, key3, "Derived key 3")[:32]
        ik = by_id[0x20]
        imgdata = self._read(ik["offset"], 256)
        ivkey = hashlib.sha256(ik["raw"] + dk3).digest()
        imgkey = aes_cbc_decrypt(ivkey[16:32], ivkey[:16], imgdata)
        try:
            ekpfs = rsa_decrypt_pkcs1(ps4data.FAKE_N, ps4data.FAKE_D, imgkey, "Image key")[:32]
        except PkgError:
            raise PkgError("This looks like a RETAIL / PSN package: its image key is not encrypted with the public "
                           "fake keys, so it cannot be extracted by this tool (only fake PKG / FPKG backups).")
        seed = self._read(self.pfs_off + 0x370, 16)
        self.dk3 = dk3
        self.data_key, self.tweak_key = pfs_gen_keys(ekpfs, seed)
        self._keys_ready = True

    # --- PFS (outer) access
    def pfs_read(self, fh, off, n):
        s0 = off // SECTOR
        s1 = -(-(off + n) // SECTOR)
        fh.seek(self.pfs_off + s0 * SECTOR)
        raw = fh.read((s1 - s0) * SECTOR)
        raw += b"\0" * ((s1 - s0) * SECTOR - len(raw))
        dec = xts_decrypt(self.data_key, self.tweak_key, raw, s0)
        return dec[off - s0 * SECTOR:off - s0 * SECTOR + n]

    # --- inner (PFSC) image
    def load_pfsc(self):
        self.derive_keys()
        limit = min(self.pfs_size or self.size, max(self.pfs_cache_size * 2, 0x400000))
        with open(self.path, "rb") as fh:
            off = None
            for o in range(0x20000, limit, 0x10000):
                if self.pfs_read(fh, o, 4) == PFSC_MAGIC:
                    off = o
                    break
            if off is None:
                raise PkgError("PFSC image not found after decryption - wrong keys (retail package?) or corrupt PKG.")
            self.pfsc_off = off
            h = self.pfs_read(fh, off, 0x30)
            self.bs, self.map_off, _ds, self.data_len = struct.unpack_from("<qqQq", h, 0x10)
            if self.bs <= 0 or self.bs & (self.bs - 1) or self.bs > 0x100000 or self.data_len <= 0:
                raise PkgError("Corrupt PFSC header.")
            self.nblocks = -(-self.data_len // self.bs)
            tbl = self.pfs_read(fh, off + self.map_off, (self.nblocks + 1) * 8)
            self.bmap = struct.unpack(f"<{self.nblocks + 1}Q", tbl)
        if any(b > a for a, b in zip(self.bmap[1:], self.bmap)) or self.bmap[-1] > self.pfs_size + 0x10000000:
            raise PkgError("Corrupt PFSC block table.")

    def read_blocks(self, fh, j0, j1):
        """Decompressed inner blocks j0..j1-1 (list of bytes, each self.bs long)."""
        a, b = self.bmap[j0], self.bmap[j1]
        raw = self.pfs_read(fh, self.pfsc_off + a, b - a) if b > a else b""
        out = []
        for j in range(j0, j1):
            seg = raw[self.bmap[j] - a:self.bmap[j + 1] - a]
            if len(seg) == self.bs:
                out.append(seg)
            elif not seg:
                out.append(b"\0" * self.bs)
            elif len(seg) < self.bs:
                try:
                    d = zlib.decompressobj().decompress(seg)
                except zlib.error as e:
                    raise PkgError(f"Block {j}: zlib error ({e}) - corrupt data or wrong keys.")
                if len(d) != self.bs:
                    raise PkgError(f"Block {j}: decompressed to {len(d)} bytes, expected {self.bs}.")
                out.append(d)
            else:
                raise PkgError(f"Block {j}: stored size {len(seg)} is larger than the block size.")
        return out

    def load_tree(self):
        """-> (dirs [relpath], files [(relpath, loc, nblocks, size)]) of the inner PFS."""
        if self._tree:
            return self._tree
        self.load_pfsc()
        bs = self.bs
        per = bs // INODE_SIZE
        with open(self.path, "rb") as fh:
            blk0 = self.read_blocks(fh, 0, 1)[0]
            magic = struct.unpack_from("<q", blk0, 8)[0]
            ndinode, = struct.unpack_from("<q", blk0, 0x30)
            superroot, = struct.unpack_from("<q", blk0, 0x48)
            self.pfs_magic_ok = magic == 20130315
            if not 0 < ndinode < 10_000_000:
                raise PkgError("Corrupt inner PFS header (inode count).")
            nin = -(-ndinode // per)
            if 1 + nin > self.nblocks:
                raise PkgError("Corrupt inner PFS (inode table outside the image).")
            inodes = {}
            for bi, blk in enumerate(self.read_blocks(fh, 1, 1 + nin)):
                for s in range(per):
                    p = s * INODE_SIZE
                    mode, _nl, flags, size = struct.unpack_from("<HHIq", blk, p)
                    if mode == 0:
                        break
                    blocks, loc = struct.unpack_from("<II", blk, p + 0x60)
                    inodes[bi * per + s] = (mode, size, blocks, loc, flags)
            if superroot not in inodes:
                raise PkgError("Corrupt inner PFS (super-root inode missing).")

            def dirents(ino):
                mode, size, blocks, loc, _f = inodes[ino]
                if not mode & 0x4000 or loc + blocks > self.nblocks:
                    raise PkgError("Corrupt inner PFS (bad directory inode).")
                res = []
                for blk in self.read_blocks(fh, loc, loc + blocks):
                    p = 0
                    while p + 16 <= len(blk):
                        ino2, typ, nlen, esz = struct.unpack_from("<iiii", blk, p)
                        if ino2 == 0 or esz <= 0:
                            break
                        res.append((ino2, typ, blk[p + 16:p + 16 + nlen].decode("utf-8", "replace")))
                        p += esz
                return res

            uroot = next((i for i, t, n in dirents(superroot) if n == "uroot" and t == 3), None)
            if uroot is None:
                raise PkgError("Corrupt inner PFS ('uroot' directory not found).")
            dirs, files, seen = [], [], set()
            stack = [(uroot, "", 0)]
            while stack:
                ino, rel, depth = stack.pop()
                if ino in seen or depth > 64:
                    raise PkgError("Corrupt inner PFS (directory loop).")
                seen.add(ino)
                for cino, typ, name in dirents(ino):
                    if typ in (4, 5):
                        continue
                    if cino not in inodes:
                        raise PkgError(f"Corrupt inner PFS (inode {cino} missing).")
                    nm = safe_name(name)
                    r = f"{rel}/{nm}" if rel else nm
                    mode, size, blocks, loc, _f = inodes[cino]
                    if typ == 3:
                        dirs.append(r)
                        stack.append((cino, r, depth + 1))
                    elif typ == 2:
                        if loc + blocks > self.nblocks or size < 0 or size > blocks * bs:
                            raise PkgError(f"Corrupt inner PFS (file {r}: bad block range / size).")
                        files.append((r, loc, blocks, size))
        self._tree = (dirs, files)
        return self._tree


# ----------------------------------------------------------------------------- extractor
class Ps4Extractor:
    """Same interface as NativeExtractor: extract(src, out_dir, mode, update=None)."""

    def __init__(self, log=print, stage=None, progress=None, threads=1, verify=False):
        self.log = log
        self.stage = stage or (lambda s: None)
        self.progress = progress or (lambda f, d="": None)
        self.threads = max(1, int(threads))
        self.verify = verify
        self.cancelled = False
        self._done, self._total = 0, 1
        self._lock = threading.Lock()

    def cancel(self):
        self.cancelled = True

    def _chk(self):
        if self.cancelled:
            raise Cancelled()

    def _bump(self, n):
        with self._lock:
            self._done += n
            d, t = self._done, self._total
        self.progress(min(d / max(t, 1), 0.999), f"{fmt_size(d)} / {fmt_size(t)}")

    # --- metadata entries -> sce_sys
    def _write_entries(self, pkg, out_dir):
        sys_dir = Path(out_dir) / "sce_sys"
        n = 0
        self._events.append(("meta", {f"sce_sys/{ps4data.ENTRY_NAMES.get(e['id'], '') or e['id']}"
                                      for e in pkg.entries}))
        for e in pkg.entries:
            self._chk()
            name = ps4data.ENTRY_NAMES.get(e["id"], "") or str(e["id"])
            data = pkg._read(e["offset"], e["size"])
            if len(data) != e["size"]:
                raise PkgError(f"PKG is truncated (entry {name}).")
            if e["id"] in (0x400, 0x401, 0x402, 0x403):
                pkg.derive_keys()
                pad = -e["size"] % 16
                raw = pkg._read(e["offset"], e["size"] + pad)
                ivk = hashlib.sha256(e["raw"] + pkg.dk3).digest()
                if len(raw) % 16 == 0 and raw:
                    data = aes_cbc_decrypt(ivk[16:32], ivk[:16], raw)[:e["size"]]
            target = sys_dir / name
            try:
                os.makedirs(lp(target.parent), exist_ok=True)
                with open(lp(target), "wb") as f:
                    f.write(data)
                n += 1
            except OSError as ex:
                self.log(f"  warning: could not write sce_sys/{name}: {ex}")
        return n

    # --- PFS content
    def _write_files(self, pkg, dirs, files, out_dir):
        out_dir = Path(out_dir)
        os.makedirs(lp(out_dir), exist_ok=True)
        for d in dirs:
            os.makedirs(lp(out_dir / d), exist_ok=True)
        tasks = []
        for rel, loc, nblk, size in files:
            target = out_dir / rel
            os.makedirs(lp(target.parent), exist_ok=True)
            with open(lp(target), "wb") as f:
                f.truncate(size)
            for j in range(0, nblk, CHUNK_BLOCKS):
                tasks.append((target, loc + j, min(CHUNK_BLOCKS, nblk - j), j * pkg.bs, size))

        def run(t):
            self._chk()
            target, j0, cnt, foff, size = t
            with open(pkg.path, "rb") as fh:
                blocks = pkg.read_blocks(fh, j0, j0 + cnt)
            data = b"".join(blocks)[:max(0, size - foff)]
            with open(lp(target), "r+b") as fo:
                fo.seek(foff)
                fo.write(data)
            self._bump(len(data))

        with ThreadPoolExecutor(self.threads) as pool:
            list(pool.map(run, tasks))

    def _prepare(self, path, label, mode):
        pkg = Pkg(path)
        pkg.check_sizes()
        self.log(f"{label}: {pkg.content_id}  region: {pkg.region}  [{pkg.kind}{' | ' + pkg.flags_text if pkg.flags_text else ''}]"
                 f"  title: {pkg.title or '?'}  version: {pkg.app_ver or '?'}")
        tree = None
        if mode in ("both", "game"):
            self.stage(f"Reading file table ({label}) ...")
            tree = pkg.load_tree()
            if not pkg.pfs_magic_ok:
                self.log("  note: inner PFS magic differs from the usual value (continuing).")
        return pkg, tree

    def extract(self, src, out_dir, mode="both", update=None):
        """mode: 'both' = game files + sce_sys metadata, 'game' = game files only, 'meta' = sce_sys only."""
        out_dir = Path(out_dir)
        self.progress(0, "")
        self.stage("Reading PKG header ...")
        base, btree = self._prepare(src, "Base" if update else "Package", mode)
        upd = utree = None
        if update:
            upd, utree = self._prepare(update, "Update", mode)
            if upd.title_id != base.title_id:
                raise PkgError(f"The update is for {upd.title_id}, the base game is {base.title_id}.")
            if upd.region_code != base.region_code:
                raise PkgError(f"REGION MISMATCH: base is {base.region} ({base.content_id}), update is "
                               f"{upd.region} ({upd.content_id}). Use an update from the same region as the base game.")
            if upd.kind != "patch":
                raise PkgError("The 'update' package is not a patch (no PATCH flag in the package header).")
            if base.kind == "patch":
                raise PkgError("The main package is itself an update; select the base game as the main file.")
            if "DELTA_PATCH" in upd.flags_text and "CUMULATIVE_PATCH" not in upd.flags_text:
                self.log("  warning: this is a DELTA patch - it may not contain every changed file.")
        self._done = 0
        self._total = 1
        if btree:
            self._total = sum(f[3] for f in btree[1]) + (sum(f[3] for f in utree[1]) if utree else 0) or 1

        written = []
        self._events = []
        for label, pkg, tree in (("base", base, btree), ("update", upd, utree)):
            if pkg is None:
                continue
            self._chk()
            if mode in ("both", "meta"):
                self.stage(f"Writing sce_sys metadata ({label}) ...")
                n = self._write_entries(pkg, out_dir)
                self.log(f"  -> {out_dir / 'sce_sys'}  ({n} metadata entries, {label})")
            if tree:
                dirs, files = tree
                self.stage(f"Extracting {label} files ({len(files)} files) ...")
                self._write_files(pkg, dirs, files, out_dir)
                self._events.append(("files", {f[0]: f[3] for f in files}))
                self.log(f"  -> {out_dir}  ({len(files)} files, {fmt_size(sum(f[3] for f in files))}, {label})")
                written.append((pkg, tree))

        if self.verify:
            self.stage("Verifying output against the file table ...")
            expected = {}
            for kind, item in self._events:           # later writes (update, metadata) override earlier ones
                if kind == "files":
                    expected.update(item)
                else:
                    for rel in item:
                        expected.pop(rel, None)       # overwritten by a metadata entry: size not comparable
            bad = []
            for rel, size in expected.items():
                p = out_dir / rel
                try:
                    got = os.path.getsize(lp(p))
                except OSError:
                    bad.append(f"{rel}: missing")
                    continue
                if got != size:
                    bad.append(f"{rel}: size {got} on disk, table says {size}")
            if bad:
                raise PkgError(f"VERIFICATION FAILED: {len(bad)} problem(s), e.g. {bad[0]}")
            self.log(f"  verified: {len(expected)} files match the file table "
                     f"({fmt_size(sum(expected.values()))}); every compressed block passed its zlib checksum")
        self.progress(1.0, "")
        return [out_dir]


def estimate_size(path):
    """Uncompressed size of the PFS content (needs only a few sectors), or None."""
    try:
        p = Pkg(path)
        p.load_pfsc()
        return p.data_len
    except Exception:
        return None


def quick_info(path):
    """Cheap info for the GUI: dict(kind, title_id, title, ver, est, err)."""
    try:
        p = Pkg(path)
    except Exception as e:
        return dict(err=str(e))
    info = dict(kind=p.kind, region=p.region, region_code=p.region_code, content_id=p.content_id, title_id=p.title_id, title=p.title, ver=p.app_ver, est=None, err="",
                folder=str(p.folder_name()))
    try:
        p.load_pfsc()
        info["est"] = p.data_len
    except PkgError as e:
        info["err"] = str(e)
    except Exception as e:  # pragma: no cover
        info["err"] = str(e)
    return info
