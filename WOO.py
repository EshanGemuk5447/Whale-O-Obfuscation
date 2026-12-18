#!/usr/bin/env python3
"""
Whale 'O Obfuscation (WOO) v4.0.0 - Universal File Encryption Engine
2026 (C) EshanCreative Group. All rights reserved.
YOU MAY USE THIS TOOL ON YOURSELF BUT YOU SHALL NOT USE IT ILLEGALLY.
Encrypts ANY file (video, ELF, image, text, etc.) into garbage .txt output.
Decryption requires the ORIGINAL prove file and/or the password - if the prove
file changes, the encrypted data becomes permanently unrecoverable.

v4 design (rebuilt from v3):
  * ONE vetted cipher: AES-256-GCM, chunked (STREAM construction), so large
    files stream with flat memory and truncation/reordering is detected.
  * Keys: scrypt (128 MiB, memory-hard) -> HKDF-SHA512. Password and prove
    file are BOTH fed into scrypt. Nothing derived from them is stored.
  * The header is authenticated (used as AAD on every chunk).
  * File name, size, timestamp and comment are ENCRYPTED, in a fixed-size block.
  * Output is written atomically: a failed/aborted run never leaves a
    half-written or unverified plaintext file behind.
  * The "garbage" look, ASCII-art mode, whale, and CLI are still here. They are
    cosmetic: the security comes only from AES-GCM + the key.

NOTE: this tool has not been independently audited. Do not rely on it for
life-or-death secrets until it has been reviewed. Add a LICENSE file before
publishing the source.
"""
import sys, os, time, json, struct, hashlib, secrets, threading, getpass
import unicodedata, tempfile, contextlib
from collections import deque

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
except ImportError:
    print("[!] Missing dependency. Install it with:  pip install cryptography")
    sys.exit(1)

VERSION_STR = "4.0.0"

WHALE_LOGO = r"""

     .-------------'```'----....,,__                        _,
    |                               `'`'`'`'-.,.__        .'(
    |                                             `'--._.'   )
    |                                                   `'-.<
    \               .-'`'-.                            -.    `\
     \               -.o_.     _                     _,-'`\    |
      ``````''--.._.-=-._    .'  \            _,,--'`      `-._(
        (^^^^^^^^`___    '-. |    \  __,,..--'                 `
         `````````   `'--..___\    |`
                               `-.,'
"""

WOO_BANNER = WHALE_LOGO + """
╔══════════════════════════════════════════════════════════════╗
║          Whale 'O Obfuscation (WOO) v4.0.0                   ║
║          Universal File Encryption Engine                    ║
║          2026 (C) EshanCreative Group. All rights reserved   ║
║  YOU MAY USE THIS TOOL ON YOURSELF BUT YOU SHALL NOT USE IT  ║
║                          ILLEGALLY                           ║
╚══════════════════════════════════════════════════════════════╝
"""

# ============================================================================
# Format constants
# ============================================================================
MAGIC = b'WOOv4'
FORMAT_VERSION = 4
FLAG_PASSWORD, FLAG_PROVE, FLAG_IMG, FLAG_T = 1, 2, 4, 8

# magic | version | flags | scrypt log2(N) | r | p | salt | nonce prefix | chunk log2
HDR = struct.Struct(">5sBBBBB32s7sB")

DEF_N_LOG2, DEF_R, DEF_P = 17, 8, 1        # scrypt: 128 MiB, ~0.3-1 s
DEF_CHUNK_LOG2 = 20                         # 1 MiB chunks
META_SIZE = 4096                            # fixed-size encrypted metadata block
MAX_COUNTER = 2 ** 32 - 1
TAGS = {'img', 't', 'wee2', 'force', 'f'}


def human(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


# ============================================================================
# PROGRESS BAR - chunky bar, live stage text, swimming whale
# ============================================================================
class WooProgressBar:
    FULL, PART, EMPTY, CELLS = "█", "▏▎▍▌▋▊▉", "░", 32

    def __init__(self, total_bytes, desc="Processing"):
        self.total = max(1, int(total_bytes))
        self.current = 0
        self.stage, self.substage = desc, ""
        self.start = time.monotonic()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._frame = 0
        self._tty = sys.stdout.isatty()
        self._thread = None
        if self._tty:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def set_stage(self, stage, substage=""):
        with self._lock:
            self.stage, self.substage = stage, substage
        if not self._tty:
            print(f"[*] {stage}" + (f" » {substage}" if substage else ""))

    def update(self, n=1):
        with self._lock:
            self.current = min(self.total, self.current + n)

    def _loop(self):
        while not self._stop.wait(0.1):
            self._frame += 1
            self._render()

    def _render(self):
        with self._lock:
            cur, total, stage, sub = self.current, self.total, self.stage, self.substage
        frac = cur / total
        cells = frac * self.CELLS
        full = int(cells)
        rem = cells - full
        if full >= self.CELLS:
            bar = self.FULL * self.CELLS
        else:
            part = self.PART[min(6, int(rem * 7))] if rem > 0.02 else ""
            bar = self.FULL * full + part + self.EMPTY * (self.CELLS - full - len(part))
        elapsed = time.monotonic() - self.start
        eta = ""
        if elapsed > 1.0 and 0 < cur < total:
            eta = f" ETA {int((total - cur) / (cur / elapsed)):>4}s"
        whale = "🐋" if self._frame % 8 < 4 else "🐳"
        text = (stage + (" » " + sub if sub else ""))[:30]
        sys.stdout.write(f"\r  {text:<30} [{bar}] {int(frac * 100):3d}%{eta} {whale}   ")
        sys.stdout.flush()

    def close(self, ok=True):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        if self._tty:
            if ok:
                sys.stdout.write(f"\r  {self.stage:<30} [{self.FULL * self.CELLS}] 100% 🐋          \n")
            else:
                sys.stdout.write("\n")
            sys.stdout.flush()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *a):
        self.close(ok=exc_type is None)
        return False


# ============================================================================
# Garbage encoder / decoder (pure encoding, NOT security)
# ============================================================================
GARBAGE_ALPHABET = (
    '0123456789ABCDEFabcdef!@#$%^&*()_+-=[]{}|;:,.<>?/~`'
    '░▒▓█▄▀■□◆◇○●'
)
_ENC = [GARBAGE_ALPHABET[b >> 4] + GARBAGE_ALPHABET[(b & 0x0F) + 16] for b in range(256)]
_DEC = {pair: b for b, pair in enumerate(_ENC)}


class GarbageWriter:
    """Streams bytes out as garbage text. width=16 chars/line, or 80 staggered
    (ASCII-art) lines when art=True. Decoding ignores all whitespace, so the
    layout carries no information."""

    def __init__(self, fh, art=False):
        self.fh, self.art = fh, art
        self.width = 80 if art else 16
        self.pending = ""
        self.row = 0

    def _emit(self, s):
        w, lines = self.width, []
        for i in range(0, len(s), w):
            indent = (' ', '  ')[self.row % 3 - 1] if (self.art and self.row % 3) else ''
            lines.append(indent + s[i:i + w])
            self.row += 1
        if lines:
            self.fh.write('\n'.join(lines) + '\n')

    def write(self, data: bytes):
        s = self.pending + ''.join(_ENC[b] for b in data)
        full = len(s) // self.width * self.width
        self._emit(s[:full])
        self.pending = s[full:]

    def finish(self):
        if self.pending:
            self._emit(self.pending)
            self.pending = ""


def garbage_iter(path):
    """Yield decoded byte pieces from a WOO text file. Skips '//' comment lines."""
    carry = ''
    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith('//'):
                continue
            s = carry + ''.join(s.split())
            if len(s) % 2:
                carry, s = s[-1], s[:-1]
            else:
                carry = ''
            try:
                yield bytes(_DEC[s[i:i + 2]] for i in range(0, len(s), 2))
            except KeyError:
                raise ValueError("Corrupt garbage payload (unknown characters)")
    if carry:
        raise ValueError("Garbage payload has odd length - corrupted file")


class ByteReader:
    def __init__(self, it):
        self.it, self.buf, self.eof = iter(it), bytearray(), False

    def _fill(self, n):
        while len(self.buf) < n and not self.eof:
            try:
                self.buf += next(self.it)
            except StopIteration:
                self.eof = True

    def read(self, n):
        self._fill(n)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def at_eof(self):
        self._fill(1)
        return not self.buf


# ============================================================================
# Crypto core
# ============================================================================
def sha512_file(path):
    h = hashlib.sha512()
    with open(path, 'rb') as f:
        for blk in iter(lambda: f.read(1 << 20), b''):
            h.update(blk)
    return h.digest()


def derive_key(password, prove_digest, header, salt, n_log2, r, p):
    """password + prove file -> scrypt -> HKDF (bound to the header)."""
    pw = unicodedata.normalize('NFKC', password).encode('utf-8') if password else b''
    secret = struct.pack('>I', len(pw)) + pw + (prove_digest or b'')
    master = Scrypt(salt=salt, length=64, n=1 << n_log2, r=r, p=p).derive(secret)
    return HKDF(algorithm=hashes.SHA512(), length=32, salt=None,
                info=b'WOOv4 aes-256-gcm key|' + header).derive(master)


def _nonce(prefix, counter, final):
    return prefix + struct.pack('>IB', counter, 1 if final else 0)


def _pack_meta(name, size, ts, comment):
    j = json.dumps({'name': name, 'size': size, 'ts': ts, 'comment': comment},
                   ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(j) > META_SIZE - 2:
        raise ValueError("Name + comment too long for the metadata block")
    return struct.pack('>H', len(j)) + j + b'\0' * (META_SIZE - 2 - len(j))


def _unpack_meta(blob):
    n = struct.unpack('>H', blob[:2])[0]
    if n > META_SIZE - 2:
        raise ValueError("Corrupt metadata block")
    return json.loads(blob[2:2 + n].decode('utf-8'))


def _safe_name(name):
    name = os.path.basename(str(name).replace('\\', '/'))
    name = ''.join(c for c in name if c.isprintable())
    return None if name in ('', '.', '..') else name


@contextlib.contextmanager
def atomic_open(path, mode, force, **kw):
    """Write to a temp file in the same dir; rename only on full success."""
    if os.path.exists(path) and not force:
        raise FileExistsError(f"Output exists: {path}  (add the 'force' tag to overwrite)")
    fd, tmp = tempfile.mkstemp(prefix='.woo-', suffix='.tmp',
                               dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, mode, **kw) as fh:
            yield fh
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _parse_header(reader):
    raw = reader.read(HDR.size)
    if raw[:5] == b'WOOv3':
        raise ValueError("This is a WOO v3 file. v4 cannot read it (v3 used a different, unsafe format).")
    if len(raw) != HDR.size or raw[:5] != MAGIC:
        raise ValueError("Invalid WOO encrypted file format")
    magic, ver, flags, nlog, r, p, salt, prefix, clog = HDR.unpack(raw)
    if ver != FORMAT_VERSION:
        raise ValueError(f"Unsupported version: {ver}")
    # Bounds stop a hostile file from demanding absurd memory/CPU.
    if not (14 <= nlog <= 20 and 1 <= r <= 16 and 1 <= p <= 4 and 12 <= clog <= 24
            and flags & (FLAG_PASSWORD | FLAG_PROVE)):
        raise ValueError("Header has invalid or unsafe parameters")
    return dict(raw=raw, flags=flags, nlog=nlog, r=r, p=p, salt=salt,
                prefix=prefix, chunk=1 << clog)


# ============================================================================
# Credentials
# ============================================================================
def get_credentials(prove, password, encrypting):
    if prove and not os.path.isfile(prove):
        raise FileNotFoundError(f"Prove file not found: {prove}")
    if password == '-':
        password = None
        prompt = True
    else:
        prompt = False
    if password is None and (prompt or not prove):
        password = os.environ.get('WOO_PASSWORD')
        if not password:
            password = getpass.getpass("Password: ")
            if encrypting and getpass.getpass("Repeat password: ") != password:
                raise ValueError("Passwords do not match")
    if password is not None and password == '':
        raise ValueError("Empty password")
    return prove, password


def key_for(creds, hdr_flags_needed=None):
    prove, password = creds
    return (sha512_file(prove) if prove else None), password


# ============================================================================
# File processor
# ============================================================================
class WooFileProcessor:
    def __init__(self, prove=None, password=None, encrypting=False):
        self.creds = get_credentials(prove, password, encrypting)
        self.prove, self.password = self.creds
        self.prove_digest = sha512_file(prove) if prove else None

    def _derive(self, bar, hdr):
        bar.set_stage("Deriving key", f"scrypt {human((128 << hdr['nlog']) * hdr['r'] // 8 * 8)}")
        return derive_key(self.password, self.prove_digest, hdr['raw'], hdr['salt'],
                          hdr['nlog'], hdr['r'], hdr['p'])

    # ---------------------------------------------------------------- encrypt
    def encrypt_file(self, inp, out, use_img=False, use_t=False, comment="", force=False):
        if os.path.exists(out) and os.path.samefile(inp, out):
            raise ValueError("Output would overwrite the input file")
        size = os.path.getsize(inp)
        print(f"[*] Reading input: {inp} ({human(size)})")
        if not self.prove and self.password and len(self.password) < 12:
            print("[!] Warning: short password. Use 12+ chars or a passphrase (try: WOO g).")
        if self.prove and not self.password:
            print("[!] Note: prove-only mode. Security = the secrecy and unpredictability of that file.")

        flags = ((FLAG_PASSWORD if self.password else 0) | (FLAG_PROVE if self.prove else 0)
                 | (FLAG_IMG if use_img else 0) | (FLAG_T if use_t else 0))
        salt, prefix = os.urandom(32), os.urandom(7)
        header = HDR.pack(MAGIC, FORMAT_VERSION, flags, DEF_N_LOG2, DEF_R, DEF_P,
                          salt, prefix, DEF_CHUNK_LOG2)
        hdr = dict(raw=header, nlog=DEF_N_LOG2, r=DEF_R, p=DEF_P, salt=salt)
        chunk = 1 << DEF_CHUNK_LOG2
        meta = _pack_meta(_safe_name(inp) or "file", size, int(time.time()),
                          comment if use_t else "")

        with WooProgressBar(size, "Encrypting") as bar:
            aead = AESGCM(self._derive(bar, hdr))
            bar.set_stage("Encrypting", "AES-256-GCM")
            with atomic_open(out, 'w', force, encoding='utf-8', newline='\n') as fh:
                fh.write('// WOOv4 ENCRYPTED PAYLOAD - DO NOT MODIFY\n')
                for _ in range(2):
                    fh.write('// ' + ''.join(secrets.choice(GARBAGE_ALPHABET) for _ in range(64)) + '\n')
                w = GarbageWriter(fh, art=use_img)
                w.write(header)
                w.write(aead.encrypt(_nonce(prefix, 0, False), meta, header))
                counter = 1
                with open(inp, 'rb') as fin:
                    cur = fin.read(chunk)
                    while True:
                        nxt = fin.read(chunk) if len(cur) == chunk else b''
                        final = not nxt
                        if counter > MAX_COUNTER:
                            raise ValueError("File too large")
                        w.write(aead.encrypt(_nonce(prefix, counter, final), cur, header))
                        bar.update(len(cur))
                        if final:
                            break
                        cur, counter = nxt, counter + 1
                w.finish()
                fh.write('// END\n')

        print(f"[+] Encrypted: {inp} -> {out}")
        print(f"[+] Original size: {size} bytes ({human(size)})")
        print(f"[+] Encoded size: {human(os.path.getsize(out))}")
        print("[+] Engine: AES-256-GCM (chunked) + scrypt/HKDF")
        print(f"[+] Key method: {self._method(flags)}")
        if use_img:
            print("[+] Output formatted as ASCII art")
        if use_t and comment:
            print("[+] Comment attached (encrypted)")
        print("[+] Output is garbage .txt - unrecoverable without WOO + the prove file / password")

    # ---------------------------------------------------------------- decrypt
    def decrypt_file(self, inp, out=None, force=False, check_only=False):
        print(f"[*] Reading encrypted: {inp}")
        reader = ByteReader(garbage_iter(inp))
        hdr = _parse_header(reader)
        flags = hdr['flags']
        if bool(flags & FLAG_PROVE) != bool(self.prove) or bool(flags & FLAG_PASSWORD) != bool(self.password):
            raise ValueError(f"This file needs: {self._method(flags)}")
        total = max(1, os.path.getsize(inp) // 2)
        with WooProgressBar(total, "Decrypting") as bar:
            aead = AESGCM(self._derive(bar, hdr))
            bar.set_stage("Decrypting", "AES-256-GCM")
            prefix, header, chunk = hdr['prefix'], hdr['raw'], hdr['chunk']
            try:
                meta = _unpack_meta(aead.decrypt(_nonce(prefix, 0, False),
                                                 reader.read(META_SIZE + 16), header))
            except (InvalidTag, ValueError):
                raise ValueError("Wrong password / prove file, or the file was modified or corrupted")
            if not check_only:
                out = out or self._default_out(inp, meta)
                if os.path.exists(out) and os.path.samefile(inp, out):
                    raise ValueError("Output would overwrite the input file")
            ctx = (contextlib.nullcontext(None) if check_only
                   else atomic_open(out, 'wb', force))
            written, counter = 0, 1
            with ctx as fo:
                while True:
                    ct = reader.read(chunk + 16)
                    if len(ct) < 16:
                        raise ValueError("File is truncated")
                    final = reader.at_eof()
                    try:
                        pt = aead.decrypt(_nonce(prefix, counter, final), ct, header)
                    except InvalidTag:
                        raise ValueError("Data authentication failed - file is corrupted, tampered with, or truncated")
                    if fo:
                        fo.write(pt)
                    written += len(pt)
                    bar.update(len(ct))
                    if final:
                        break
                    counter += 1
                if written != meta.get('size'):
                    raise ValueError("Size mismatch - file is corrupted")

        if check_only:
            print("[+] Integrity check PASSED (nothing was written to disk)")
        else:
            print(f"[+] Decrypted: {inp} -> {out}")
        print(f"[+] Size: {written} bytes")
        print(f"[+] Original name: {meta.get('name')}")
        print(f"[+] Timestamp: {time.ctime(meta.get('ts', 0))}")
        if meta.get('comment'):
            print(f"[+] Comment: {meta['comment']}")

    @staticmethod
    def _default_out(inp, meta):
        name = _safe_name(meta.get('name', ''))
        d = os.path.dirname(inp)
        if name:
            return os.path.join(d, name)
        return inp[:-8] if inp.endswith('.woo.txt') else inp + '.decrypted'

    @staticmethod
    def _method(flags):
        parts = []
        if flags & FLAG_PROVE: parts.append("prove file")
        if flags & FLAG_PASSWORD: parts.append("password")
        return " + ".join(parts) or "unknown"

    # ------------------------------------------------------------------- info
    @staticmethod
    def list_info(inp, creds=None):
        print(f"[*] Analyzing: {inp}")
        hdr = _parse_header(ByteReader(garbage_iter(inp)))
        f = hdr['flags']
        mem = 128 * (1 << hdr['nlog']) * hdr['r']
        print(f"    Format version: {FORMAT_VERSION}  (WOOv4)")
        print(f"    Cipher: AES-256-GCM, {human(hdr['chunk'])} chunks")
        print(f"    KDF: scrypt N=2^{hdr['nlog']} r={hdr['r']} p={hdr['p']} ({human(mem)} RAM) + HKDF-SHA512")
        print(f"    Key method: {WooFileProcessor._method(f)}")
        print(f"    ASCII art (img): {'Yes' if f & FLAG_IMG else 'No'}")
        print(f"    Comment (t): {'Yes' if f & FLAG_T else 'No'}")
        print(f"    Encoded file size: {human(os.path.getsize(inp))}")
        if creds is None:
            print("    Name / size / timestamp / comment: encrypted (add p <file> or k <password> to view)")
        else:
            proc = WooFileProcessor(*creds)
            with WooProgressBar(1, "Reading metadata") as bar:
                aead = AESGCM(proc._derive(bar, hdr))
            reader = ByteReader(garbage_iter(inp)); reader.read(HDR.size)
            try:
                meta = _unpack_meta(aead.decrypt(_nonce(hdr['prefix'], 0, False),
                                                 reader.read(META_SIZE + 16), hdr['raw']))
            except (InvalidTag, ValueError):
                raise ValueError("Wrong password / prove file, or the file is corrupted")
            print(f"    Original name: {meta.get('name')}")
            print(f"    Original size: {meta.get('size')} bytes")
            print(f"    Timestamp: {time.ctime(meta.get('ts', 0))}")
            if meta.get('comment'):
                print(f"    Comment: {meta['comment']}")
        print("")
        print("[!] Decryption requires: " + WooFileProcessor._method(f))


# ============================================================================
# CLI
# ============================================================================
def parse_opts(argv):
    o = dict(out=None, prove=None, password=None, tags=set())
    keys = {'o': 'out', 'p': 'prove', 'k': 'password'}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in keys:
            if i + 1 >= len(argv):
                raise ValueError(f"'{a}' needs a value")
            o[keys[a]] = argv[i + 1]
            i += 2
            continue
        for t in a.split(','):
            t = t.strip().lower()
            if t not in TAGS:
                raise ValueError(f"Unknown option/tag: '{a}'  (run: WOO h)")
            o['tags'].add(t)
        i += 1
    return o


def print_help():
    print(WOO_BANNER)
    print(f"WOO v{VERSION_STR} - one vetted engine (AES-256-GCM + scrypt). WE.E1/WE.E2 are retired.")
    print("Usage: WOO <command> [options]")
    print("")
    print("Commands:")
    print("  e <input> [p prove] [k key|-] [o output] [tags]   Encrypt a file to garbage .txt")
    print("  d <input> [p prove] [k key|-] [o output] [force]   Decrypt .txt back to the original")
    print("  c <input> [p prove] [k key|-]                      Check integrity (writes nothing)")
    print("  i <input> [p prove] [k key|-]                      Show info (add key to see metadata)")
    print("  g [length] [o file]                                Make a strong passphrase, or a random prove file")
    print("  h                                                  Show this help")
    print("  v                                                  Show version")
    print("")
    print("Options:")
    print("  p <file>       Prove file (physical key)")
    print("  k <password>   Password; use  k -  to be prompted, or set WOO_PASSWORD.")
    print("                 With neither p nor k you are prompted (safest: not in shell history).")
    print("  o <file>       Output file path")
    print("")
    print("Tags (combine with commas, e.g. img,t):")
    print("  img            Convert output to ASCII art")
    print("  t              Attach an (encrypted) timestamp comment")
    print("  force          Overwrite an existing output file")
    print("  wee2           Accepted for old scripts; ignored (single engine now)")
    print("")
    print("2026 (C) EshanCreative Group. All rights reserved")


def cmd_gen(argv):
    length, out = 24, None
    i = 0
    while i < len(argv):
        if argv[i] == 'o' and i + 1 < len(argv):
            out = argv[i + 1]; i += 2
        elif argv[i].isdigit():
            length = max(16, int(argv[i])); i += 1
        else:
            raise ValueError(f"Unknown option: '{argv[i]}'")
    if out:
        if os.path.exists(out):
            raise FileExistsError(f"Refusing to overwrite {out}")
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(os.urandom(4096))
        print(f"[+] Random 4096-byte prove file written: {out}")
        print("[!] Back it up. If you lose or change it, files encrypted with it are gone forever.")
    else:
        alpha = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
        print("".join(secrets.choice(alpha) for _ in range(length)))
        print(f"[+] ~{int(length * 5.8)} bits of entropy. Store it in a password manager.")


def main():
    argv = sys.argv[1:]
    if not argv:
        print_help(); return 0
    cmd = argv[0]
    try:
        if cmd == 'h':
            print_help(); return 0
        if cmd == 'v':
            print(f"WOO v{VERSION_STR}"); return 0
        if cmd == 'g':
            cmd_gen(argv[1:]); return 0
        if cmd not in ('e', 'd', 'c', 'i'):
            print(f"[!] Unknown command: {cmd}  (run: WOO h)"); return 1
        if len(argv) < 2:
            print("[!] Error: Please specify an input file"); return 1
        inp = argv[1]
        if not os.path.isfile(inp):
            print(f"[!] File not found: {inp}"); return 1
        o = parse_opts(argv[2:])
        tags = o['tags']
        force = bool(tags & {'force', 'f'})
        if 'wee2' in tags:
            print("[*] Note: 'wee2' is retired - v4 uses one engine for everything.")

        if cmd == 'i':
            print(WOO_BANNER)
            creds = None
            if o['prove'] or o['password']:
                creds = get_credentials(o['prove'], o['password'], False)
            WooFileProcessor.list_info(inp, creds)
            return 0

        if cmd == 'e':
            comment = ""
            if 't' in tags:
                print("\n[*] Enter your comment/message for this encryption:")
                print(">~##8> ", end="")
                try: comment = input()
                except EOFError: comment = ""
            print(WOO_BANNER)
            print("[*] Whale 'O Obfuscation (WOO) v4.0.0 - Encryption Mode")
            proc = WooFileProcessor(o['prove'], o['password'], encrypting=True)
            proc.encrypt_file(inp, o['out'] or inp + '.woo.txt', use_img='img' in tags,
                              use_t='t' in tags, comment=comment, force=force)
            return 0

        print(WOO_BANNER)
        print("[*] Whale 'O Obfuscation (WOO) v4.0.0 - " + ("Check Mode" if cmd == 'c' else "Decryption Mode"))
        proc = WooFileProcessor(o['prove'], o['password'], encrypting=False)
        proc.decrypt_file(inp, o['out'], force=force, check_only=(cmd == 'c'))
        return 0
    except KeyboardInterrupt:
        print("\n[!] Aborted. No partial output was kept."); return 130
    except Exception as e:
        verb = {'e': 'Encryption', 'd': 'Decryption', 'c': 'Check', 'i': 'Info', 'g': 'Generate'}.get(cmd, 'Error')
        print(f"[!] {verb} failed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
