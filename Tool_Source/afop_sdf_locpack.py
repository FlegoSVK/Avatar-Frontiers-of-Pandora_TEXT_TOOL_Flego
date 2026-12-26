"""
Avatar: Frontiers of Pandora — Snowdrop WEST v41 SDF TOC / Data & LocPackBin codec.

Podporuje:
  - Viac-archívové vyhľadávanie `.sdftoc` súborov (základná hra + budúce DLC).
  - Dekryptovanie `WEST` v41 (XTEA + DES-PCBC cez Windows bcrypt.dll + numpy)
    s voliteľným prepisom kľúčov (`--keyfile` alebo `hunter-keys.json`).
  - Iteratívne prechádzanie trie indexu s voliteľným filtrovaním predpôn/prípon.
  - Extrakciu a Oodle dekompresiu chunkov (`sdf-A/B/C/D-*.sdfdata`, vrátane `sdf-C-xxxx-tag.sdfdata`).
  - Byte-exact čítanie a serializáciu `.locpackbin` súborov typov 6 (menus) a 7 (subtitles).
  - Pomocné funkcie pre bezpečný atomický zápis, SHA-256 a escapovanie riadkov.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import hashlib
import json
import os
import re
import struct
import sys
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np


# =============================================================================
# Exceptions & Resource Helpers
# =============================================================================

class AfopFormatError(Exception):
    """Chyba formátu Snowdrop SDF alebo .locpackbin."""


def get_resource_path(filename: str) -> str:
    """Nájde pribalený zdroj (DLL/INI) v PyInstaller bundle aj pri behu zo zdrojákov."""
    candidates: List[str] = []
    if hasattr(sys, "_MEIPASS"):
        meipass = getattr(sys, "_MEIPASS")
        candidates.append(os.path.join(meipass, "resources", filename))
        candidates.append(os.path.join(meipass, filename))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "resources", filename))
    candidates.append(os.path.join(here, filename))
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "resources", filename))
        candidates.append(os.path.join(exe_dir, filename))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0]


# =============================================================================
# File / Hash / Line-Escaping Helpers
# =============================================================================

def atomic_write_bytes(path: str | os.PathLike[str], data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike[str], chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def escape_txt(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )


def unescape_txt(text: str) -> str:
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "r":
                out.append("\r")
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def read_lines_exact(path: str | os.PathLike[str]) -> List[str]:
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    text = raw.decode("utf-8")
    if text == "":
        return []
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text.endswith("\n"):
        text = text[:-1]
    return text.split("\n")


def write_lines_exact(path: str | os.PathLike[str], lines: Sequence[str]) -> None:
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    atomic_write_bytes(path, payload)


# =============================================================================
# Snowdrop WEST v41/v42 Decryption (XTEA + DES-PCBC via Windows bcrypt.dll)
# =============================================================================

# Verified key pairs from Avatar: Frontiers of Pandora (v41) and Hunter W2 (v42 fallback)
KNOWN_SNOWDROP_KEYS: Dict[int, Tuple[bytes, bytes]] = {
    41: (bytes.fromhex("19b5cef240265d0b"), bytes.fromhex("3bd3ba29864a4ace")),
    42: (bytes.fromhex("8386ce43bc269737"), bytes.fromhex("9eb33483ad577c6b")),
}
_XTEA_KEY = (11, 17, 23, 31)
_XTEA_DELTA = 0x9E3779B9


def _xtea_decrypt_block(block8: bytes, key: Tuple[int, int, int, int] = _XTEA_KEY) -> bytes:
    v0, v1 = struct.unpack("<II", block8)
    s = (_XTEA_DELTA * 32) & 0xFFFFFFFF
    for _ in range(32):
        v1 = (v1 - ((((v0 << 4) ^ (v0 >> 5)) + v0) ^ (s + key[(s >> 11) & 3]))) & 0xFFFFFFFF
        s = (s - _XTEA_DELTA) & 0xFFFFFFFF
        v0 = (v0 - ((((v1 << 4) ^ (v1 >> 5)) + v1) ^ (s + key[s & 3]))) & 0xFFFFFFFF
    return struct.pack("<II", v0, v1)


def _load_keyfile_candidates(keyfile: Optional[str]) -> List[Tuple[str, bytes, bytes]]:
    """Načíta voliteľné DES key/iv páry z JSON súboru (--keyfile alebo hunter-keys.json)."""
    candidates: List[Tuple[str, bytes, bytes]] = []
    paths: List[str] = []
    if keyfile:
        paths.append(keyfile)
    else:
        for base in (
            os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__)),
            os.getcwd(),
        ):
            cand = os.path.join(base, "hunter-keys.json")
            if os.path.isfile(cand):
                paths.append(cand)
    for p in paths:
        if not os.path.isfile(p):
            raise FileNotFoundError(f"Keyfile neexistuje: {p}")
        with open(p, "r", encoding="utf-8") as f:
            obj = json.load(f)
        entries = obj if isinstance(obj, list) else obj.get("keys", [obj])
        for idx, item in enumerate(entries):
            if not isinstance(item, dict):
                continue
            k_hex = item.get("key") or item.get("key8") or item.get("des_key")
            iv_hex = item.get("iv") or item.get("iv8") or item.get("des_iv")
            if k_hex and iv_hex:
                k_b = bytes.fromhex(str(k_hex).replace(" ", "").replace("0x", ""))
                iv_b = bytes.fromhex(str(iv_hex).replace(" ", "").replace("0x", ""))
                if len(k_b) == 8 and len(iv_b) == 8:
                    lbl = str(item.get("name") or f"keyfile[{idx}]")
                    candidates.append((lbl, k_b, iv_b))
    return candidates


def _des_ecb_decrypt_cng(ciphertext: bytes, key8: bytes) -> bytes:
    """Rýchla DES-ECB dešifrácia cez vstavané Windows bcrypt.dll (CNG)."""
    bcrypt = ctypes.WinDLL("bcrypt")
    BCRYPT_ALG_HANDLE = ctypes.c_void_p
    BCRYPT_KEY_HANDLE = ctypes.c_void_p

    h_alg = BCRYPT_ALG_HANDLE()
    status = bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(h_alg), ctypes.c_wchar_p("DES"), None, 0)
    if status != 0:
        raise AfopFormatError(f"BCryptOpenAlgorithmProvider('DES') zlyhal: 0x{status & 0xFFFFFFFF:08X}")
    h_key = BCRYPT_KEY_HANDLE()
    try:
        mode = "ChainingModeECB\x00".encode("utf-16le")
        status = bcrypt.BCryptSetProperty(
            h_alg,
            ctypes.c_wchar_p("ChainingMode"),
            mode,
            len(mode),
            0,
        )
        if status != 0:
            raise AfopFormatError(f"BCryptSetProperty(ECB) zlyhal: 0x{status & 0xFFFFFFFF:08X}")

        key_buf = (ctypes.c_ubyte * 8).from_buffer_copy(key8)
        status = bcrypt.BCryptGenerateSymmetricKey(
            h_alg,
            ctypes.byref(h_key),
            None,
            0,
            key_buf,
            8,
            0,
        )
        if status != 0:
            raise AfopFormatError(f"BCryptGenerateSymmetricKey zlyhal: 0x{status & 0xFFFFFFFF:08X}")

        n = len(ciphertext)
        out = bytearray(n)
        src_buf = (ctypes.c_ubyte * n).from_buffer_copy(ciphertext)
        dst_buf = (ctypes.c_ubyte * n).from_buffer(out)
        res_len = wintypes.ULONG(0)
        status = bcrypt.BCryptDecrypt(
            h_key,
            src_buf,
            n,
            None,
            None,
            0,
            dst_buf,
            n,
            ctypes.byref(res_len),
            0,
        )
        if status != 0:
            raise AfopFormatError(f"BCryptDecrypt zlyhal: 0x{status & 0xFFFFFFFF:08X}")
        return bytes(out)
    finally:
        if h_key:
            bcrypt.BCryptDestroyKey(h_key)
        if h_alg:
            bcrypt.BCryptCloseAlgorithmProvider(h_alg, 0)


def _des_pcbc_decrypt_fast(ciphertext_aligned: bytes, key8: bytes, iv8: bytes) -> bytes:
    """
    DES-PCBC dešifrácia:
      P_i = D(C_i) ^ P_{i-1} ^ C_{i-1}, P_{-1} ^ C_{-1} = IV
    Vektorizovaná cez numpy bitwise_xor.accumulate (60 MB ~50 ms).
    """
    dec_ecb = _des_ecb_decrypt_cng(ciphertext_aligned, key8)
    c_arr = np.frombuffer(ciphertext_aligned, dtype="<u8")
    d_arr = np.frombuffer(dec_ecb, dtype="<u8")
    iv_val = np.uint64(struct.unpack("<Q", iv8)[0])

    # P_i = (D_0 ^ ... ^ D_i) ^ (IV ^ C_0 ^ ... ^ C_{i-1})
    prefix_d = np.bitwise_xor.accumulate(d_arr)
    shifted_c = np.empty_like(c_arr)
    shifted_c[0] = iv_val
    shifted_c[1:] = c_arr[:-1]
    prefix_c = np.bitwise_xor.accumulate(shifted_c)
    p_arr = np.bitwise_xor(prefix_d, prefix_c)
    return p_arr.tobytes()


def _looks_like_zlib(head: bytes) -> bool:
    return len(head) >= 2 and head[0] == 0x78 and head[1] in (0x01, 0x5E, 0x9C, 0xDA)


def decrypt_snowdrop_toc_payload(
    payload: bytes,
    version: int,
    uncomp_size: int,
    keyfile: Optional[str] = None,
) -> bytes:
    """
    Dešifruje a dekomprimuje obsah `WEST` v41/v42 `.sdftoc`.
    Podporuje poradie: XTEA(block0) -> DES-PCBC (predvolené v Snowdrop v41)
    aj fallback pri testovaní budúcich kľúčov z `--keyfile`.
    """
    if _looks_like_zlib(payload):
        data = zlib.decompress(payload)
        if len(data) != uncomp_size:
            raise AfopFormatError(f"Nezhoda veľkosti nešifrovaného TOC: {len(data)} != {uncomp_size}")
        return data

    n_aligned = len(payload) & ~7
    if n_aligned < 16:
        raise AfopFormatError("Zašifrovaný TOC payload je príliš krátky.")
    aligned_raw = payload[:n_aligned]
    tail = payload[n_aligned:]

    # Build ordered candidate list
    candidates: List[Tuple[str, bytes, bytes]] = []
    candidates.extend(_load_keyfile_candidates(keyfile))
    if version in KNOWN_SNOWDROP_KEYS:
        k, iv = KNOWN_SNOWDROP_KEYS[version]
        candidates.append((f"v{version}", k, iv))
    for ver, (k, iv) in KNOWN_SNOWDROP_KEYS.items():
        if ver != version:
            candidates.append((f"v{ver}", k, iv))

    # Prepare XTEA-first buffer once
    xtea_first_block0 = _xtea_decrypt_block(aligned_raw[:8])

    chosen: Optional[Tuple[str, bytes, bytes, bool]] = None
    for lbl, k8, iv8 in candidates:
        # Order A: XTEA decrypt block 0 BEFORE DES-PCBC
        b0_ecb = _des_ecb_decrypt_cng(xtea_first_block0, k8)
        p0 = bytes(a ^ b for a, b in zip(b0_ecb, iv8))
        if _looks_like_zlib(p0):
            chosen = (lbl, k8, iv8, True)
            break
        # Order B: DES-PCBC first, then XTEA decrypt block 0
        b0_ecb_raw = _des_ecb_decrypt_cng(aligned_raw[:8], k8)
        p0_raw = _xtea_decrypt_block(bytes(a ^ b for a, b in zip(b0_ecb_raw, iv8)))
        if _looks_like_zlib(p0_raw):
            chosen = (lbl, k8, iv8, False)
            break

    if chosen is None:
        raise AfopFormatError(
            f"Nepodarilo sa dešifrovať sdf.sdftoc (verzia WEST v{version}). "
            "Hra mohla dostať nový update so zmenenými kľúčmi — poskytnite --keyfile / hunter-keys.json."
        )

    lbl, k8, iv8, xtea_before = chosen
    if xtea_before:
        buf = bytearray(aligned_raw)
        buf[:8] = xtea_first_block0
        plain = bytearray(_des_pcbc_decrypt_fast(bytes(buf), k8, iv8))
    else:
        plain = bytearray(_des_pcbc_decrypt_fast(aligned_raw, k8, iv8))
        plain[:8] = _xtea_decrypt_block(bytes(plain[:8]))

    if tail:
        plain.extend(tail)

    try:
        dec = zlib.decompress(plain)
    except zlib.error as exc:
        raise AfopFormatError(f"Dešifrovaný TOC (kľúč {lbl}) zlyhal pri zlib dekompresii: {exc}") from exc

    if uncomp_size and len(dec) != uncomp_size:
        raise AfopFormatError(f"Nezhoda veľkosti TOC po dekompresii: {len(dec)} != {uncomp_size}")
    return dec


# =============================================================================
# Oodle Decompressor (oo2core_9_win64.dll)
# =============================================================================

class OodleDecoder:
    def __init__(self, dll_path: Optional[str] = None) -> None:
        if dll_path is None:
            dll_path = get_resource_path("oo2core_9_win64.dll")
        if not os.path.isfile(dll_path):
            raise FileNotFoundError(
                f"Chýba knižnica oo2core_9_win64.dll: {dll_path}"
            )
        self._dll = ctypes.CDLL(dll_path)
        self._decompress = self._dll.OodleLZ_Decompress
        self._decompress.restype = ctypes.c_int64
        self._decompress.argtypes = [
            ctypes.c_char_p,   # compBuf
            ctypes.c_size_t,   # compBufSize
            ctypes.c_char_p,   # rawBuf
            ctypes.c_size_t,   # rawLen
            ctypes.c_int,      # fuzzSafe (1)
            ctypes.c_int,      # checkCRC (0)
            ctypes.c_int,      # verbosity (0)
            ctypes.c_void_p,   # decBufBase
            ctypes.c_size_t,   # decBufSize
            ctypes.c_void_p,   # fpCallback
            ctypes.c_void_p,   # callbackUserData
            ctypes.c_void_p,   # decoderMemory
            ctypes.c_size_t,   # decoderMemorySize
            ctypes.c_int,      # threadPhase (3)
        ]

    def decompress(self, comp: bytes, raw_size: int) -> bytes:
        out = ctypes.create_string_buffer(raw_size)
        res = self._decompress(
            comp, len(comp),
            out, raw_size,
            1, 0, 0,
            None, 0,
            None, None,
            None, 0,
            3,
        )
        if res != raw_size:
            raise AfopFormatError(
                f"OodleLZ_Decompress zlyhal: vrátené {res} bajtov, očakávané {raw_size} (comp={len(comp)} B)."
            )
        return out.raw


# =============================================================================
# Snowdrop SDF TOC Parser & Extractor
# =============================================================================

@dataclass(frozen=True)
class SdfChunkRef:
    pkg_id: int
    offset: int
    comp_size: int
    uncomp_size: int
    is_compressed: bool
    is_encrypted: bool
    page_sizes: Tuple[int, ...] = ()


@dataclass(frozen=True)
class SdfEntry:
    path: str
    toc_path: str
    data_dir: str
    chunks: Tuple[SdfChunkRef, ...]


def discover_sdftoc_files(game_root: str) -> List[str]:
    """Rekurzívne nájde všetky `.sdftoc` súbory (základná hra + budúce DLC)."""
    found: List[str] = []
    root = Path(game_root)
    if not root.is_dir():
        return found
    for p in root.rglob("*.sdftoc"):
        if "_FLEGO_AFOP_BACKUP" in p.parts:
            continue
        if p.is_file():
            found.append(str(p))
    found.sort(key=lambda s: (0 if "rogue" in s.lower() else 1, s.lower()))
    return found


def _read_u_le(buf: bytes, pos: int, n: int) -> int:
    if n <= 0:
        return 0
    return int.from_bytes(buf[pos:pos + n], "little")


def _parse_chunk_v41(toc: bytes, pos: int, chunk_idx: int) -> Tuple[SdfChunkRef, int]:
    if chunk_idx == 0:
        pos += 4
        hf = toc[pos]
        pos += 1 + (hf & 3)
    cf = toc[pos]
    pos += 1

    ul = (cf & 3) + 1
    usize = _read_u_le(toc, pos, ul)
    pos += ul

    is_comp = bool(cf & 0x20)
    if is_comp:
        pos += 1
        cl = toc[pos]
        pos += 1
        csize = _read_u_le(toc, pos, cl)
        pos += cl
    else:
        csize = usize

    ol = (cf >> 2) & 7
    if ol == 0:
        offset = 8
    else:
        offset = _read_u_le(toc, pos, ol)
        pos += ol

    pkg_id = struct.unpack_from("<H", toc, pos)[0]
    pos += 2

    page_sizes: Tuple[int, ...] = ()
    if is_comp and usize >= 0x10001 and (cf & 0x40) == 0:
        npages = (usize + 0xFFFF) >> 16
        page_sizes = struct.unpack_from(f"<{npages}H", toc, pos)
        pos += 2 * npages

    # Trailing 4-byte chunk hash
    pos += 4
    is_enc = bool((cf >> 7) & 1)
    return (
        SdfChunkRef(
            pkg_id=pkg_id,
            offset=offset,
            comp_size=csize,
            uncomp_size=usize,
            is_compressed=is_comp,
            is_encrypted=is_enc,
            page_sizes=page_sizes,
        ),
        pos,
    )


class SdfTocReader:
    """Čítač jedného Snowdrop `WEST` v41+ `.sdftoc` archívu."""

    def __init__(
        self,
        toc_path: str,
        *,
        keyfile: Optional[str] = None,
        oodle: Optional[OodleDecoder] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.toc_path = os.path.abspath(toc_path)
        self.data_dir = os.path.dirname(self.toc_path)
        self._oodle = oodle or OodleDecoder()
        self.version = 0
        self.locale_tags: List[str] = []
        self._toc_data = b""
        self._pkg_file_cache: Dict[int, Optional[str]] = {}
        self._index_pkg_files()
        self._load(keyfile=keyfile, progress_cb=progress_cb)

    def _index_pkg_files(self) -> None:
        """Namapuje `pkg_id -> cesta k .sdfdata` vrátane variantov `sdf-C-xxxx-tag.sdfdata`."""
        pat = re.compile(r"^sdf-[A-Za-z]-(\d{4})(?:-[^.]+)?\.sdfdata$", re.IGNORECASE)
        try:
            for name in os.listdir(self.data_dir):
                m = pat.match(name)
                if m:
                    pid = int(m.group(1))
                    full = os.path.join(self.data_dir, name)
                    if os.path.isfile(full):
                        self._pkg_file_cache[pid] = full
        except OSError:
            pass

    def _resolve_pkg_path(self, pkg_id: int) -> str:
        if pkg_id in self._pkg_file_cache and self._pkg_file_cache[pkg_id]:
            return self._pkg_file_cache[pkg_id]  # type: ignore[return-value]
        layer = pkg_id // 1000
        letter = chr(0x41 + layer)
        cand = os.path.join(self.data_dir, f"sdf-{letter}-{pkg_id:04d}.sdfdata")
        if os.path.isfile(cand):
            self._pkg_file_cache[pkg_id] = cand
            return cand
        raise FileNotFoundError(
            f"Nenájdený SDF dátový balík pre pkg_id={pkg_id} ({cand}) v {self.data_dir}"
        )

    def _load(
        self,
        *,
        keyfile: Optional[str],
        progress_cb: Optional[Callable[[str], None]],
    ) -> None:
        with open(self.toc_path, "rb") as f:
            raw = f.read()
        if len(raw) < 0x62:
            raise AfopFormatError(f"Súbor TOC je príliš malý: {self.toc_path}")

        magic, version, uncomp_size, comp_size, _unk10, dds_cnt, pkg_cnt, unk1c = struct.unpack_from(
            "<4sIIIIIII", raw, 0
        )
        if magic != b"WEST":
            raise AfopFormatError(f"Neznámy SDF TOC magic: {magic!r} (očakávaný b'WEST').")
        if version < 40:
            raise AfopFormatError(f"Nepodporovaná verzia Snowdrop SDF TOC: v{version}")
        self.version = version

        pos = 0x60
        flag1 = raw[pos]
        flag2 = raw[pos + 1]
        pos += 2
        if flag1 != 0:
            pos += 0x140
        pos += unk1c * 8
        if flag2 != 0:
            tag_blob = raw[pos:pos + 0x3C]
            pos += 0x3C
            self.locale_tags = [
                t.decode("ascii", errors="ignore")
                for t in tag_blob.split(b"\x00")
                if re.fullmatch(rb"[a-z]{2}-[A-Z]{2}", t)
            ]
        pos += dds_cnt * 60
        # Embedded DDS/STF headers: pkg_cnt * 0x98 ({u32 len, u8 data[148]})
        pos += pkg_cnt * 0x98

        payload_end = pos + comp_size
        if payload_end > len(raw):
            raise AfopFormatError(
                f"Poškodený SDF TOC payload rozsah: {pos} + {comp_size} > {len(raw)}"
            )
        if progress_cb:
            progress_cb(f"    Dešifrujem {os.path.basename(self.toc_path)} (WEST v{version}, {comp_size / (1024*1024):.1f} MB)...")
        payload = raw[pos:payload_end]
        self._toc_data = decrypt_snowdrop_toc_payload(
            payload, version=version, uncomp_size=uncomp_size, keyfile=keyfile
        )

    def walk_entries(
        self,
        *,
        extensions: Optional[Tuple[str, ...]] = None,
        contains: Optional[Tuple[str, ...]] = None,
        exclude_contains: Optional[Tuple[str, ...]] = None,
    ) -> List[SdfEntry]:
        """Iteratívny prechod trie stromom celého `.sdftoc` s filtráciou na listoch."""
        toc = self._toc_data
        n = len(toc)
        exts_l = tuple(e.lower() for e in extensions) if extensions else None
        cont_l = tuple(c.lower() for c in contains) if contains else None
        excl_l = tuple(x.lower() for x in exclude_contains) if exclude_contains else None

        entries: List[SdfEntry] = []
        # Stack items: (offset, prefix_bytes)
        stack: List[Tuple[int, bytes]] = [(0, b"")]
        while stack:
            off, prefix = stack.pop()
            if off < 0 or off >= n:
                continue
            tag = toc[off]
            if 0x01 <= tag <= 0x1F:
                end = off + 1 + tag
                if end > n:
                    continue
                new_prefix = prefix + toc[off + 1:end]
                stack.append((end, new_prefix))
            elif 0x41 <= tag <= 0x5A:
                path_str = prefix.decode("latin-1")
                path_low = path_str.lower()
                if exts_l and not path_low.endswith(exts_l):
                    continue
                if cont_l and not any(tok in path_low for tok in cont_l):
                    continue
                if excl_l and any(tok in path_low for tok in excl_l):
                    continue
                num_chunks = 0 if (tag & 0xF) == 1 else max(1, (tag - 1) & 0xF)
                chunks: List[SdfChunkRef] = []
                cur = off + 1
                try:
                    for ci in range(num_chunks):
                        ch, cur = _parse_chunk_v41(toc, cur, ci)
                        chunks.append(ch)
                except (IndexError, struct.error):
                    continue
                entries.append(
                    SdfEntry(
                        path=path_str,
                        toc_path=self.toc_path,
                        data_dir=self.data_dir,
                        chunks=tuple(chunks),
                    )
                )
            else:
                if off + 5 > n:
                    continue
                right_off = struct.unpack_from("<I", toc, off + 1)[0]
                if right_off < n:
                    stack.append((right_off, prefix))
                stack.append((off + 5, prefix))
        return entries

    def extract_entry(self, entry: SdfEntry) -> bytes:
        """Extrahuje a dekomprimuje kompletný obsah súboru zo SDF balíkov."""
        if not entry.chunks:
            return b""
        out = bytearray()
        open_handles: Dict[int, object] = {}
        try:
            for ch in entry.chunks:
                if ch.is_encrypted:
                    raise AfopFormatError(
                        f"Chunk v súbore {entry.path} (pkg {ch.pkg_id}) je zašifrovaný."
                    )
                fh = open_handles.get(ch.pkg_id)
                if fh is None:
                    pkg_path = self._resolve_pkg_path(ch.pkg_id)
                    fh = open(pkg_path, "rb")
                    open_handles[ch.pkg_id] = fh
                fh.seek(ch.offset)  # type: ignore[attr-defined]
                raw = fh.read(ch.comp_size)  # type: ignore[attr-defined]
                if len(raw) != ch.comp_size:
                    raise AfopFormatError(
                        f"Krátke čítanie z pkg {ch.pkg_id} pre {entry.path}: {len(raw)} != {ch.comp_size}"
                    )
                if not ch.is_compressed:
                    out.extend(raw)
                elif ch.page_sizes:
                    p_off = 0
                    rem = ch.uncomp_size
                    for ps in ch.page_sizes:
                        pu = min(0x10000, rem)
                        if ps == 0 or ps == pu:
                            out.extend(raw[p_off:p_off + pu])
                            p_off += pu
                        else:
                            out.extend(self._oodle.decompress(raw[p_off:p_off + ps], pu))
                            p_off += ps
                        rem -= pu
                else:
                    if ch.comp_size == ch.uncomp_size:
                        out.extend(raw)
                    else:
                        out.extend(self._oodle.decompress(raw, ch.uncomp_size))
        finally:
            for fh in open_handles.values():
                try:
                    fh.close()  # type: ignore[attr-defined]
                except Exception:
                    pass
        return bytes(out)


def discover_locpackbin_entries(
    readers: Sequence[SdfTocReader],
    *,
    lang: str = "english",
) -> List[SdfEntry]:
    """
    Nájde všetky `.locpackbin` súbory pre daný jazyk naprieč všetkými načítanými `.sdftoc`.
    Automaticky preskočí `debugworstcase/` a duplicitné cesty (priorita poslednému/DLC TOC ak by existoval patch).
    """
    lang_norm = lang.strip().lower()
    marker = f"/localization/packages/{lang_norm}/"
    by_path: Dict[str, SdfEntry] = {}
    for reader in readers:
        found = reader.walk_entries(
            extensions=(".locpackbin",),
            exclude_contains=("debugworstcase",),
        )
        for ent in found:
            pl = ent.path.replace("\\", "/").lower()
            if marker not in pl and f"/{lang_norm}/" not in pl:
                continue
            by_path[pl] = ent
    return [by_path[k] for k in sorted(by_path.keys())]


# =============================================================================
# LocPackBin Parser & Byte-Exact Serializer (types 6 & 7)
# =============================================================================

LOCPACK_TYPE_MENUS = 6
LOCPACK_TYPE_SUBTITLES = 7
SUPPORTED_LOCPACK_TYPES = (LOCPACK_TYPE_MENUS, LOCPACK_TYPE_SUBTITLES)


@dataclass
class LocPackRecord:
    guid: bytes       # 16 bytes
    meta: bytes       # 8 bytes (type 6) or 16 bytes (type 7)
    text: str

    @property
    def guid_hex(self) -> str:
        return self.guid.hex().upper()


@dataclass
class LocPackBinFile:
    file_type: int
    records: List[LocPackRecord] = field(default_factory=list)

    @property
    def meta_size(self) -> int:
        if self.file_type == LOCPACK_TYPE_MENUS:
            return 8
        if self.file_type == LOCPACK_TYPE_SUBTITLES:
            return 16
        raise AfopFormatError(f"Nepodporovaný typ .locpackbin: {self.file_type}")

    @classmethod
    def peek_type(cls, data: bytes) -> int:
        if len(data) < 8:
            return -1
        return struct.unpack_from("<I", data, 0)[0]

    @classmethod
    def parse(cls, data: bytes, *, source_name: str = "") -> "LocPackBinFile":
        if len(data) < 8:
            raise AfopFormatError(f"Príliš krátky .locpackbin ({source_name}): {len(data)} B")
        file_type, count = struct.unpack_from("<II", data, 0)
        if file_type not in SUPPORTED_LOCPACK_TYPES:
            raise AfopFormatError(
                f"Nepodporovaný typ .locpackbin ({source_name}): type={file_type} (podporované: 6, 7)"
            )
        meta_len = 8 if file_type == LOCPACK_TYPE_MENUS else 16
        records: List[LocPackRecord] = []
        pos = 8
        total = len(data)
        for idx in range(count):
            if pos + 16 + meta_len + 2 > total:
                raise AfopFormatError(
                    f"Predčasný koniec .locpackbin ({source_name}) pri zázname {idx}/{count}"
                )
            guid = data[pos:pos + 16]
            pos += 16
            meta = data[pos:pos + meta_len]
            pos += meta_len
            utf8_len = struct.unpack_from("<H", data, pos)[0]
            pos += 2
            if pos + utf8_len > total:
                raise AfopFormatError(
                    f"Text presahuje koniec súboru ({source_name}) pri zázname {idx}: len={utf8_len}"
                )
            raw_txt = data[pos:pos + utf8_len]
            pos += utf8_len
            text = raw_txt.decode("utf-8")
            records.append(LocPackRecord(guid=guid, meta=meta, text=text))
        if pos != total:
            raise AfopFormatError(
                f"Neočakávané bajty na konci .locpackbin ({source_name}): pos={pos} != len={total}"
            )
        return cls(file_type=file_type, records=records)

    def serialize(self, *, verify_roundtrip: bool = True, source_name: str = "") -> bytes:
        meta_len = self.meta_size
        out = bytearray()
        out.extend(struct.pack("<II", self.file_type, len(self.records)))
        for idx, rec in enumerate(self.records):
            if len(rec.guid) != 16:
                raise AfopFormatError(f"Neplatná dĺžka GUID ({len(rec.guid)}) v {source_name} #{idx}")
            if len(rec.meta) != meta_len:
                raise AfopFormatError(f"Neplatná dĺžka meta ({len(rec.meta)}) v {source_name} #{idx}")
            enc = rec.text.encode("utf-8")
            if len(enc) > 65535:
                raise AfopFormatError(
                    f"Text v {source_name} #{idx} (GUID={rec.guid_hex}) presahuje limit 65535 B UTF-8 ({len(enc)} B)."
                )
            out.extend(rec.guid)
            out.extend(rec.meta)
            out.extend(struct.pack("<H", len(enc)))
            out.extend(enc)
        blob = bytes(out)
        if verify_roundtrip:
            reparsed = LocPackBinFile.parse(blob, source_name=source_name)
            if reparsed.file_type != self.file_type or len(reparsed.records) != len(self.records):
                raise AfopFormatError(f"Round-trip kontrola zlyhala pre {source_name} (hlavička).")
            for i, (a, b) in enumerate(zip(self.records, reparsed.records)):
                if a.guid != b.guid or a.meta != b.meta or a.text != b.text:
                    raise AfopFormatError(f"Round-trip kontrola zlyhala pre {source_name} pri zázname #{i}.")
        return blob
