#!/usr/bin/env python3
"""Active probe for the AT-778UV / RT95 mic bus (RJ45 pin 8).

Frame formats below are the *documented AT-779UV protocol* (KZ4TG, from
OK1GOD's work) - a sibling Qixiang radio, NOT this one. On the 779 the bus is
115200 8N1 on separate Tx/Rx pins; on the 778UV it is a single shared wire on
pin 8 that also carries the 9600 baud programming protocol. Which rate the
778UV's mic protocol uses is exactly what we are testing, so always be explicit:

  python3 tools/micprobe.py /dev/cu.usbserial-0001 --baud 9600
  python3 tools/micprobe.py /dev/cu.usbserial-0001 --baud 115200

Frames (779):
  press    41 00 01 00 <key> 00 00 06
  hold     41 00 01 01 <key> 00 00 06     (only Up/Down repeat while held)
  release  41 00 00 00 <key> 00 00 06     <- carries the key, unlike PTT off
  PTT on   41 01 00 00 00 00 00 06
  PTT off  41 00 00 00 00 00 00 06
  keepalive 06, ~1/s; without it the 779 drops TX after ~3 s

Keys: 0-9 = 0x01-0x0a, A-D = 0x1a-0x1d, Up = 0x10, Down = 0x11.

Commands:
  06                    raw hex
  5x 06                 repeat 5 times, 1 s apart
  k down                press + release a key (name, or 0xNN)
  k down 800            hold it 800 ms first
  h a                   long press: press, hold frame, release
  f 145500              type digits using the 779 map (DISPROVED, kept for ref)
  ka 1                  press one ASCII key, no release (release double-enters)
  fa 145600             type a frequency as ASCII keypresses
  ptt on / ptt off      PTT with automatic keepalive while on
  r 1900                live block read: 52 <addr16> <len>, checksum-verified
  r 3280 10             ...with explicit length
  w 1900 14 56 30 ...   block write, checksum computed (needs --allow-write)
  program / end         enter / leave PC mode (needs --allow-program)
  faltory               undocumented 2nd PC mode from firmware; acks QX 06,
                        sets mode 8 not 2. end leaves. (needs --allow-program)
  d 6 00                generic D sub-command: 44 <sub> <4 bytes> 06, padded.
                        d 6 <lvl> squelch, d 9 <v> VOX, d 8 <p> power,
                        d 2 <w> width, d 3/4 <mode> <tone> RX/TX tone
  dfreq 145.500         set frequency in NORMAL mode: 'D' 00 + bbcd[4] + 06.
                        Ungated - writes the working VFO and pushes it to the
                        RF CPU. Optional 2nd arg picks sub-command 0-9.
  cvfo 145.500          FALTORY-only: 'C' + live 32-byte VFO record with the
                        frequency patched, + 0x06. Acks 06 in ~70 ms and is
                        pushed to the RF CPU as opcode 0x89/0x8A.
                        'noterm' omits the 0x06 (it will not ack).
  t 11                  single byte + 0x00 release (byte-stream hypothesis)
  wfreq 1900 145.500    read block, patch the BCD frequency, write it back
  wbyte 3200 4 05       read block, patch one byte, write it back
  watch 3260            poll a block, print only what changes (Enter stops)
  watch 3260 4 0.4      ...n blocks, interval seconds
  scan 0000 4000        read every block in a range, report what responds
  snap 3200 2           read N blocks and remember them
  diff                  re-read them and show what changed
  cmdsweep 00 ff        hunt for undocumented LIVE commands (watches for replies)
  adata a               +ADATA: frame - the D578's structured command layer
  adata 01 "AT778UV COM MODE"    ...with a leading byte and a string
  words                 try ASCII word commands (PROGRAM/END are words too)
  words SAVE APPLY      ...or your own list
  sweep 01 20           walk single bytes, each followed by 0x00
  ksweep 00 1f          walk the KEY field of the 41 press/release frame
  kstep 00 1f           same, but waits for you to describe each result
  q                     status query - returns an ST frame reflecting live state
  kmap 40 5f            AUTOMATED: query, press key, query, diff. Finds any key
                        that changes mic-visible state (A/B, monitor, ...)
  b 5 11                vary one byte against a known press
  # note                annotate
Ctrl-C stops and always sends PTT off first.

Guards: refuses `PROGRAM` and anything starting with 0x57 ('W') unless
--allow-program / --allow-write. Without PROGRAM the radio is not in PC mode,
so nothing we send can reach flash.
"""
import argparse, json, os, select, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from miclog import open_port, ascii_of

# A block read answers in ~83 ms; leave margin before transmitting again or the
# reply gets clobbered on the shared wire.
READ_SPACING = 0.15

KEYS = {str(d): 0x01 + d for d in range(10)}
KEYS.update({'a': 0x1a, 'b': 0x1b, 'c': 0x1c, 'd': 0x1d, 'up': 0x10, 'down': 0x11})

# Status query. Discovered by accident during a key sweep: this draws an ST
# frame back within ~2 ms, reflecting LIVE state - verified by querying with a
# real carrier open and getting COS=1 twelve times out of twelve. COS is
# therefore pollable, which the event-only model had assumed impossible.
STATUS_QUERY = bytes([0x41, 0x00, 0x01, 0x00, 0x52, 0x00, 0x00, 0x06])

PTT_ON = bytes([0x41, 0x01, 0, 0, 0, 0, 0, 0x06])
PTT_OFF = bytes([0x41, 0, 0, 0, 0, 0, 0, 0x06])
KEEPALIVE = bytes([0x06])


def press(key):   return bytes([0x41, 0, 1, 0, key, 0, 0, 0x06])
def hold(key):    return bytes([0x41, 0, 1, 1, key, 0, 0, 0x06])
def release(key): return bytes([0x41, 0, 0, 0, key, 0, 0, 0x06])


def parse_freq(text):
    """Accept 440.000 (MHz), 440000000 (Hz) or 440000 (kHz) -> Hz.

    Returns (hz, None) or (None, reason). Magnitude decides the unit, because
    typing the wrong one is the easy mistake and the radio's whole range is
    136-490 MHz, so the three are never ambiguous.
    """
    try:
        v = float(text)
    except ValueError:
        return None, '%r is not a number' % text
    if v <= 0:
        return None, 'frequency must be positive'
    if v < 1000:
        hz = v * 1e6            # MHz
    elif v < 1000000:
        hz = v * 1e3            # kHz
    else:
        hz = v                  # Hz
    hz = int(round(hz))
    if hz % 10:
        return None, '%.6f MHz is not a whole number of 10 Hz steps' % (hz / 1e6)
    if not 0 < hz <= 999999990:
        return None, ('%.3f MHz is outside what the 4-byte BCD field can hold '
                      '(max 999.99999 MHz)' % (hz / 1e6))
    return hz, None


def freq_bcd(text):
    """Frequency text -> bbcd[4] at x10 Hz. Returns (bytes, hz, reason)."""
    hz, err = parse_freq(text)
    if err:
        return None, None, err
    d = '%08d' % (hz // 10)
    return bytes(int(d[i:i + 2], 16) for i in range(0, 8, 2)), hz, None


def bcd_freq(b):
    """bbcd[4] x10 Hz -> MHz string, or None if not valid BCD."""
    digits = ''
    for x in b:
        hi, lo = x >> 4, x & 0xf
        if hi > 9 or lo > 9:
            return None
        digits += '%d%d' % (hi, lo)
    return '%.5f MHz' % (int(digits) * 10 / 1e6)


FREQ_RANGES = ((0x0000, 0x18ff), (0x1900, 0x193f), (0x3280, 0x329f))


def looks_like_channel(addr):
    return any(lo <= addr <= hi for lo, hi in FREQ_RANGES)


def decode_read(b):
    """Pretty-print a 57 'W' block-read response: 57 addr16 len data sum 06."""
    if len(b) < 6 or b[0] != 0x57:
        return None
    addr = int.from_bytes(b[1:3], 'big')
    ln = b[3]
    if len(b) < 4 + ln + 2:
        return 'W %04x len %d - truncated (%d bytes)' % (addr, ln, len(b))
    data = b[4:4 + ln]
    got, want = b[4 + ln], sum(b[1:4 + ln]) & 0xff
    ok = 'ok' if got == want else 'BAD (got %02x want %02x)' % (got, want)
    line = 'W %04x len %2d sum %s | %s' % (addr, ln, ok, data.hex(' '))
    f = bcd_freq(data[:4]) if ln >= 4 and looks_like_channel(addr) else None
    if f:
        line += '  -> freq %s' % f
    return line


def keyval(tok):
    """Key name, or hex. Returns None if unparseable."""
    t = tok.lower()
    if t in KEYS:
        return KEYS[t]
    if t.startswith('0x'):
        t = t[2:]
    try:
        v = int(t, 16)
    except ValueError:
        return None
    return v if 0 <= v <= 0xff else None


def parse_hex(line):
    """-> (data, repeat) or (None, reason)."""
    rep = 1
    head = line.split(' ')[0]
    if head.endswith('x') and head[:-1].isdigit():
        rep = int(head[:-1])
        line = line.partition(' ')[2]
    tok = line.replace(' ', '')
    if not tok:
        return None, 'empty'
    if len(tok) % 2:
        return None, 'odd number of hex digits'
    try:
        return bytes.fromhex(tok), rep
    except ValueError:
        return None, 'not hex'


def main():
    p = argparse.ArgumentParser()
    p.add_argument('port')
    p.add_argument('--baud', type=int, default=9600)
    p.add_argument('--gap', type=float, default=20.0)
    p.add_argument('--log', default=None)
    p.add_argument('--allow-program', action='store_true')
    p.add_argument('--allow-align', action='store_true',
                   help='permit 0x42/0x4A, which push alignment values to the RF CPU')
    p.add_argument('--allow-write', action='store_true')
    p.add_argument('--hold', type=float, default=120.0, help='key hold in ms')
    p.add_argument('--keygap', type=float, default=150.0, help='ms between keys in "f"')
    p.add_argument('--keepalive', type=float, default=1.0, help='PTT keepalive interval s')
    args = p.parse_args()

    logpath = args.log or os.path.join(
        'captures', 'probe-%s.jsonl' % time.strftime('%Y%m%d-%H%M%S'))
    os.makedirs(os.path.dirname(logpath) or '.', exist_ok=True)
    log = open(logpath, 'w', buffering=1)

    fd = open_port(args.port, args.baud)
    t0 = time.monotonic()
    gap = args.gap / 1000.0
    buf = bytearray()
    pending_echo = bytearray()
    last_rx = None
    frame_start = None
    queue = []          # [(due, bytes-to-send | callable)]
    mem = {}            # addr -> last block read
    baseline = {}
    ptt_active = [False]

    def out(t, tag, text):
        print('%9.3f %-6s %s' % (t - t0, tag, text))

    def logrec(t, **kw):
        kw['t'] = round(t - t0, 6)
        log.write(json.dumps(kw) + '\n')

    def scan_status(raw):
        """Find ST frames anywhere in raw bytes, ignoring echo bookkeeping."""
        for i in range(len(raw) - 13):
            if raw[i] == 0x53 and raw[i + 1] == 0x54 and raw[i + 13] == 0x06:
                st['last'] = raw[i:i + 14]
                st['n'] += 1

    def emit():
        nonlocal buf
        if not buf:
            return
        b, buf = bytes(buf), bytearray()
        scan_status(b)
        n = 0
        while n < len(b) and pending_echo and b[n] == pending_echo[0]:
            pending_echo.pop(0)
            n += 1
        if n:
            out(frame_start, 'echo', b[:n].hex(' '))
            logrec(frame_start, type='echo', hex=b[:n].hex())
        rest = b[n:]
        if rest:
            out(frame_start, '<<', '[%3d] %s  |%s|'
                % (len(rest), rest.hex(' '), ascii_of(rest)))
            logrec(frame_start, type='rx', hex=rest.hex())
            dec = decode_read(rest)
            if dec:
                out(frame_start, '  ->', dec)
                if rest[0] == 0x57 and len(rest) >= 4 + rest[3]:
                    mem[int.from_bytes(rest[1:3], 'big')] = rest[4:4 + rest[3]]

    def find_write(data):
        """Locate a 0x57 block write anywhere in data, not just at the start.

        Checking only data[:1] was bypassable by prefixing any byte - a leading
        0x06 keepalive is enough to slip a full write past the guard.
        """
        for i, c in enumerate(data):
            if c != 0x57 or i + 4 > len(data):
                continue
            addr = (data[i + 1] << 8) | data[i + 2]
            n = data[i + 3]
            if i + 4 + n <= len(data):
                return addr, n
        return None

    def send(data):
        if data[:1] in (b'\x42', b'\x4a') and not args.allow_align:
            # In FALTORY mode these copy 12 bytes to the RF CPU as opcodes
            # 0xA7-0xAB, which the firmware layout says are alignment
            # parameters. A wrong value here de-tunes the radio, and the only
            # backup of its calibration is captures/calibration-3290-7fff.bin.
            out(time.monotonic(), 'BLOCK',
                'refusing leading 0x%02x - alignment push (--allow-align to override)'
                % data[0])
            return
        for word in (b'PROGRAM', b'FALTORY'):
            if word in data and not args.allow_program:
                out(time.monotonic(), 'BLOCK',
                    'refusing %s (--allow-program to override)' % word.decode())
                return
        w = find_write(data)
        if w:
            addr, n = w
            # Per-radio calibration. Absent from any CHIRP backup, and
            # captures/calibration-3290-7fff.bin is the only copy in existence.
            # Refused unconditionally - --allow-write does NOT override this,
            # because there is no legitimate reason to write here.
            lo, hi = addr & 0x7fff, (addr + max(n, 1) - 1) & 0x7fff
            if not (hi < 0x3cc0 or lo > 0x3fff):
                out(time.monotonic(), 'BLOCK',
                    'REFUSING write to %04x: per-radio calibration (0x3CC0-0x3FFF). '
                    'This cannot be overridden.' % addr)
                return
            if not args.allow_write:
                out(time.monotonic(), 'BLOCK',
                    "refusing 0x57 'W' write at %04x (--allow-write to override)" % addr)
                return
        now = time.monotonic()
        emit()
        pending_echo.extend(data)
        os.write(fd, data)
        out(now, '>>', '[%3d] %s  |%s|' % (len(data), data.hex(' '), ascii_of(data)))
        logrec(now, type='tx', hex=data.hex())

    def cmd(line, now):
        # Strip a trailing comment. Pasting an annotated command like
        #   d 7 0f        15 - slightly quieter
        # otherwise fails with a confusing parse error at the bench. A bare
        # "# note" line is handled before this and still logs as an annotation.
        for mark in ('  #', '\t#'):
            i = line.find(mark)
            if i > 0:
                line = line[:i]
        parts = line.split()
        # Also drop anything after the first token that is neither hex, decimal,
        # a frequency, nor a known keyword - that is prose, not an argument.
        # Exempt the commands whose arguments are literal text: 'ka' takes one
        # arbitrary printable character (so '/', '@', '#' are all valid keys),
        # 'fa' takes a digit string, and 'words' takes a word list. Stripping
        # those silently discarded 'ka /' at the bench.
        LITERAL_ARG_CMDS = ('ka', 'fa', 'words')
        if len(parts) > 1 and parts[0].lower() not in LITERAL_ARG_CMDS:
            kept = [parts[0]]
            for tok in parts[1:]:
                t = tok.lower()
                ok = (t in ('on', 'off', 'term', 'noterm', 'raw', 'yes')
                      or all(ch in '0123456789abcdef.+-' for ch in t))
                if not ok:
                    break
                kept.append(tok)
            if len(kept) != len(parts):
                out(now, 'NOTE', 'ignoring trailing text: %s'
                    % ' '.join(parts[len(kept):])[:48])
            parts = kept
        c = parts[0].lower()

        if c == 'ptt':
            if len(parts) < 2 or parts[1].lower() not in ('on', 'off'):
                out(now, 'ERR', 'usage: ptt on | ptt off')
            elif parts[1].lower() == 'on':
                ptt_active[0] = True
                send(PTT_ON)
            else:
                ptt_active[0] = False
                queue[:] = [q for q in queue if q[1] != KEEPALIVE]
                send(PTT_OFF)

        elif c in ('k', 'h'):
            if len(parts) < 2 or keyval(parts[1]) is None:
                out(now, 'ERR', 'usage: %s <key>  (0-9 a-d up down, or 0xNN)' % c)
                return
            key = keyval(parts[1])
            ms = float(parts[2]) if len(parts) > 2 else args.hold
            send(press(key))
            if c == 'h':
                queue.append((now + ms / 1000.0, hold(key)))
                queue.append((now + 2 * ms / 1000.0, release(key)))
            else:
                queue.append((now + ms / 1000.0, release(key)))

        elif c == 'ka':
            # ASCII key codes: 0x31 gave '1', 0x34 gave '4'. Press only - the
            # release frame carries the same key and registers as a 2nd press.
            if len(parts) < 2 or len(parts[1]) != 1:
                out(now, 'ERR', 'usage: ka <single character>')
                return
            send(press(ord(parts[1])))

        elif c == 'fa':
            text = ''.join(parts[1:])
            if not text or any(not (32 <= ord(ch) < 127) for ch in text):
                out(now, 'ERR', 'usage: fa <printable ascii>')
                return
            t = now
            for ch in text:
                queue.append((t, press(ord(ch))))
                t += (args.hold + args.keygap) / 1000.0

        elif c == 'f':
            digits = ''.join(parts[1:])
            if not digits or any(d not in KEYS for d in digits.lower()):
                out(now, 'ERR', 'usage: f <digits>  (0-9 a-d)')
                return
            t = now
            for d in digits.lower():
                queue.append((t, press(KEYS[d])))
                queue.append((t + args.hold / 1000.0, release(KEYS[d])))
                t += (args.hold + args.keygap) / 1000.0

        elif c == 'r':
            # Live block read. Harmless: 0x52 only reads. 0x57 stays guarded.
            try:
                addr = int(parts[1], 16)
                ln = int(parts[2], 16) if len(parts) > 2 else 0x10
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: r <addrhex> [lenhex]')
                return
            if not 0 <= addr <= 0xffff or not 1 <= ln <= 0xff:
                out(now, 'ERR', 'addr 0000-ffff, len 01-ff')
                return
            if ln != 0x10:
                # Lengths above 0x10 return a well-formed, correctly-checksummed
                # frame in which only the first 16 bytes are real - the rest is
                # padded from the shared receive buffer. Measured 2026-09-22.
                out(now, 'WARN',
                    'len %02x: only the first 16 bytes will be real, and the '
                    'checksum will still validate the padding' % ln)
            send(bytes([0x52, addr >> 8, addr & 0xff, ln]))

        elif c == 'd':
            # Generic 'D' (0x44) sub-command: 44 <sub> <4 data bytes> 06.
            # The frame looks fixed-length at 7 bytes - the confirmed dfreq
            # frame is 44 00 <bbcd[4]> 06, and a short 4-byte version of
            # sub-command 6 drew no ack at all. So pad the data field to 4.
            #   d 6 00        squelch level 0      (settings[4] -> 0x3204)
            #   d 9 05        VOX on at level 4    (settings[28/29])
            #   d 8 02        TX power             (rec[9] bits 3-2)
            #   d 2 01        channel width        (rec[10] bits 3-2)
            if len(parts) < 3:
                out(now, 'ERR', 'usage: d <sub 0-9> <hexbyte> [hexbyte ...]')
                return
            try:
                sub = int(parts[1])
                data = bytes(int(x, 16) for x in parts[2:])
            except ValueError:
                out(now, 'ERR', 'sub is decimal 0-9, data is hex bytes')
                return
            if not 0 <= sub <= 9:
                out(now, 'ERR', 'sub must be 0-9')
                return
            if len(data) > 4:
                out(now, 'ERR', 'at most 4 data bytes')
                return
            data = data + b'\x00' * (4 - len(data))
            out(now, 'D', 'sub %d data %s (padded to 4)' % (sub, data.hex(' ')))
            send(b'\x44' + bytes([sub]) + data + b'\x06')

        elif c == 'dfreq':
            # Command 'D' (0x44) sub-command 0: set the VFO frequency.
            # UNGATED - no FALTORY needed. Handler at 0x08015114 reads
            # rxbuf[1] as a sub-command, and sub-command 0 copies rxbuf[2..5]
            # (bbcd[4] at x10 Hz) into the working VFO record, sets its flag
            # byte, then falls through to the same VFO push that 'C' uses and
            # replies 0x06. See docs/rf-cpu-firmware.md.
            if len(parts) < 2:
                out(now, 'ERR', 'usage: dfreq <freq>   e.g. dfreq 145.500')
                return
            patch, hz, err = freq_bcd(parts[1])
            if err:
                out(now, 'ERR', err)
                return
            sub = 0
            if len(parts) > 2:
                try:
                    sub = int(parts[2])
                except ValueError:
                    out(now, 'ERR', 'sub-command must be 0-9')
                    return
                if not 0 <= sub <= 9:
                    out(now, 'ERR', 'sub-command must be 0-9')
                    return
            out(now, 'DFREQ', 'set %.5f MHz via D/%d (no FALTORY needed)'
                % (hz / 1e6, sub))
            send(b'\x44' + bytes([sub]) + patch + b'\x06')

        elif c == 'cvfo':
            # 'C' (0x43) + a 32-byte channel record. In FALTORY mode the LCD
            # copies those 32 bytes straight through to the RF CPU as VFO A/B
            # (inter-CPU opcode 0x89/0x8A), setting the frequency with no
            # keypresses, no EEPROM write and no reinit. See
            # docs/rf-cpu-firmware.md. The record is read live from 0x1900 so
            # every other field - offset, tone, power, bandwidth - is preserved.
            if len(parts) < 2:
                out(now, 'ERR', 'usage: cvfo <freq> [term]   e.g. cvfo 145.500')
                return
            patch, hz, err = freq_bcd(parts[1])
            if err:
                out(now, 'ERR', err)
                return
            # The trailing 0x06 is REQUIRED - confirmed on the bench
            # 2026-09-21: without it the radio never acks, with it the
            # reply is 0x06 in ~70 ms. Same terminator the 57 write needs.
            term = not (len(parts) > 2 and parts[2].lower() in ('noterm', 'raw'))
            send(bytes([0x52, 0x19, 0x00, 0x10]))
            queue.append((now + 0.25, lambda: send(bytes([0x52, 0x19, 0x10, 0x10]))))

            def build_and_send(patch=patch, hz=hz, term=term):
                t = time.monotonic()
                lo, hi = mem.get(0x1900), mem.get(0x1910)
                if lo is None or hi is None or len(lo) != 16 or len(hi) != 16:
                    out(t, 'ERR', 'did not get both halves of the VFO record')
                    return
                rec = bytearray(lo) + bytearray(hi)
                was = bcd_freq(bytes(rec[:4]))
                rec[0:4] = patch
                out(t, 'CVFO', 'record was %s -> sending %.5f MHz (%s)%s'
                    % (was or '??', hz / 1e6, patch.hex(' '),
                       ' +06' if term else ''))
                frame = b'\x43' + bytes(rec) + (b'\x06' if term else b'')
                send(frame)
            queue.append((now + 0.6, build_and_send))

        elif c in ('program', 'end', 'faltory'):
            # FALTORY is the undocumented second PC mode found in the LCD CPU
            # firmware's command table, beside PROGRAM/QX/END. Its handler at
            # 0x08014f58 acks with the same "QX\x06" literal as PROGRAM but
            # sets the global mode byte 0x20000190 to 8 instead of 2.
            # No OEM tool sends it. END should leave.
            send({'program': b'PROGRAM', 'end': b'END', 'faltory': b'FALTORY'}[c])

        elif c == 'w':
            # Block write. send() refuses 0x57 without --allow-write.
            try:
                addr = int(parts[1], 16)
                data = bytes.fromhex(''.join(parts[2:]))
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: w <addrhex> <data hex bytes>')
                return
            if not 0 <= addr <= 0xffff or not 1 <= len(data) <= 0xff:
                out(now, 'ERR', 'addr 0000-ffff, 1-255 data bytes')
                return
            # Frame is 57 addr16 len data sum8 06 - the trailing 06 terminator
            # is required; without it the radio waits and never acks.
            body = bytes([addr >> 8, addr & 0xff, len(data)]) + data
            send(b'\x57' + body + bytes([sum(body) & 0xff, 0x06]))

        elif c == 't':
            # Byte-stream hypothesis: one nonzero byte = key down, 0x00 = release.
            v = keyval(parts[1]) if len(parts) > 1 else None
            if v is None:
                out(now, 'ERR', 'usage: t <hex>')
                return
            send(bytes([v]))
            queue.append((now + args.hold / 1000.0, b'\x00'))

        elif c in ('wfreq', 'wbyte'):
            # Read-modify-write. The radio acks the write but does not act on it
            # until it reinitialises - toggle VFO/MEM (ka A twice on a radio with
            # PA bound to it) or send `end` to make it take effect.
            try:
                addr = int(parts[1], 16)
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: %s <addrhex> ...' % c)
                return
            if c == 'wfreq':
                if len(parts) < 3:
                    out(now, 'ERR', 'usage: wfreq <addrhex> <freq>   e.g. wfreq 1900 440.000')
                    return
                patch, hz, err = freq_bcd(parts[2])
                if err:
                    out(now, 'ERR', err)
                    return
                off = 0
                out(now, 'FREQ', 'read as %.5f MHz -> % s' % (hz / 1e6, patch.hex(' ')))
            else:
                try:
                    off, patch = int(parts[2]), bytes([int(parts[3], 16)])
                except (IndexError, ValueError):
                    out(now, 'ERR', 'usage: wbyte <addrhex> <offset> <hex>')
                    return
            if not 0 <= off < 16 or off + len(patch) > 16:
                out(now, 'ERR', 'offset out of range for a 16-byte block')
                return

            send(bytes([0x52, addr >> 8, addr & 0xff, 0x10]))

            def patch_and_write(addr=addr, off=off, patch=patch):
                blk = mem.get(addr)
                if blk is None or len(blk) != 16:
                    out(time.monotonic(), 'ERR', 'no read response for %04x' % addr)
                    return
                new = bytearray(blk)
                new[off:off + len(patch)] = patch
                if bytes(new) == bytes(blk):
                    out(time.monotonic(), 'SKIP', '%04x already has that value' % addr)
                    return
                body = bytes([addr >> 8, addr & 0xff, 16]) + bytes(new)
                send(b'\x57' + body + bytes([sum(body) & 0xff, 0x06]))
            queue.append((now + 0.4, patch_and_write))

        elif c == 'watch':
            try:
                addr = int(parts[1], 16)
                n = int(parts[2]) if len(parts) > 2 else 1
                iv = float(parts[3]) if len(parts) > 3 else 0.3
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: watch <addrhex> [nblocks] [interval_s]')
                return
            if not 0 <= addr <= 0xffff or not 1 <= n <= 16:
                out(now, 'ERR', 'addr 0000-ffff, 1-16 blocks')
                return
            watching.update(on=True, addr=addr, n=n, iv=iv, prev={}, ticks=0)
            out(now, 'WATCH', 'polling %04x-%04x every %.2gs - Enter to stop'
                % (addr, addr + n * 16 - 1, iv))
            watch_tick()

        elif c == 'scan':
            # CHIRP only ever touches 0x0000-0x3290, yet 0x3b10 responds. Nobody
            # has mapped the rest. Reads are harmless, so sweep and see what is
            # there - in particular anything that might be the *working* copy of
            # the VFO rather than the stored one at 0x1900.
            try:
                lo, hi = int(parts[1], 16), int(parts[2], 16)
                iv = float(parts[3]) if len(parts) > 3 else 0.14
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: scan <fromhex> <tohex> [interval_s]')
                return
            lo, hi = lo & ~0xf, hi & ~0xf
            if not 0 <= lo <= hi <= 0xffff:
                out(now, 'ERR', 'range must be ascending, within 0000-ffff')
                return
            nblk = (hi - lo) // 16 + 1
            out(now, 'SCAN', '%d blocks, ~%.0f s' % (nblk, nblk * iv))
            t = now
            for a in range(lo, hi + 1, 16):
                queue.append((t, bytes([0x52, a >> 8, a & 0xff, 0x10])))
                t += iv

            def report(lo=lo, hi=hi):
                got = [a for a in range(lo, hi + 1, 16) if a in mem]
                miss = (hi - lo) // 16 + 1 - len(got)
                nz = [a for a in got if any(mem[a])]
                out(time.monotonic(), 'SCAN',
                    '%d responded, %d silent, %d non-zero' % (len(got), miss, len(nz)))
                run = None
                for a in sorted(nz):
                    if run and a == run[1] + 16:
                        run[1] = a
                    else:
                        if run:
                            out(time.monotonic(), '  ->', 'data %04x-%04x' % (run[0], run[1] + 15))
                        run = [a, a]
                if run:
                    out(time.monotonic(), '  ->', 'data %04x-%04x' % (run[0], run[1] + 15))
                # Codeplug data is sparse and repetitive; compiled code is dense
                # and uses most byte values. A block with many distinct bytes and
                # few zeros is worth a second look as firmware or calibration.
                dense = [a for a in nz
                         if len(set(mem[a])) >= 12 and mem[a].count(0) <= 2]
                if dense:
                    out(time.monotonic(), '  ->',
                        'high-entropy blocks (code-like?): %s'
                        % ' '.join('%04x' % a for a in dense[:16])
                        + (' ...(%d more)' % (len(dense) - 16) if len(dense) > 16 else ''))
                else:
                    out(time.monotonic(), '  ->',
                        'no high-entropy blocks - all sparse/repetitive, i.e. data not code')
            queue.append((t + 0.4, report))

        elif c in ('snap', 'diff'):
            # Read/change-on-the-radio/read-again is the only reliable way to
            # locate a setting: the codeplug layout differs between firmware
            # versions, so CHIRP's struct is a hint, not an authority.
            if c == 'snap':
                try:
                    addr = int(parts[1], 16)
                    n = int(parts[2]) if len(parts) > 2 else 1
                except (IndexError, ValueError):
                    out(now, 'ERR', 'usage: snap <addrhex> [nblocks]')
                    return
                snap_state['addr'], snap_state['n'] = addr, n
            elif not snap_state['n']:
                out(now, 'ERR', 'snap first')
                return

            addr, n = snap_state['addr'], snap_state['n']
            t = now
            for i in range(n):
                queue.append((t, bytes([0x52, (addr + i * 16) >> 8,
                                        (addr + i * 16) & 0xff, 0x10])))
                t += 0.25

            if c == 'snap':
                def take(t0=t):
                    baseline.clear()
                    baseline.update(mem)
                    out(time.monotonic(), 'SNAP',
                        'baseline of %d block(s) from %04x' % (len(baseline), addr))
                queue.append((t + 0.3, take))
            else:
                def compare():
                    n_ch = 0
                    for a in sorted(baseline):
                        old, new = baseline[a], mem.get(a)
                        if new is None or old == new:
                            continue
                        for i, (o, v) in enumerate(zip(old, new)):
                            if o != v:
                                out(time.monotonic(), 'DIFF',
                                    '%04x  %02x -> %02x' % (a + i, o, v))
                                n_ch += 1
                    if not n_ch:
                        out(time.monotonic(), 'DIFF', 'no change')
                queue.append((t + 0.3, compare))

        elif c == 'adata':
            # The AT-D578UV carries a second protocol on the same bus, framed as
            # +ADATA:00,<len>\r\n <payload> \r\n, with real commands - select
            # VFO, set frequency - rather than keypresses or flash pokes. Hamlib
            # calls it the BT-01 COM MODE handshake, BT-01 being that radio's
            # Bluetooth mic, so this radio may well not have it. Cheap to ask.
            rest = line.split(None, 1)[1] if len(line.split(None, 1)) > 1 else ''
            payload = bytearray()
            for tok in rest.split():
                if tok.startswith('"') or tok.startswith("'"):
                    break
                try:
                    payload.append(int(tok, 16))
                except ValueError:
                    break
            q1, q2 = rest.find('"'), rest.rfind('"')
            if q1 >= 0 and q2 > q1:
                payload.extend(rest[q1 + 1:q2].encode('ascii', 'ignore'))
            elif not payload:
                payload.extend(rest.strip().encode('ascii', 'ignore'))
            if not payload or len(payload) > 255:
                out(now, 'ERR', 'usage: adata <hex bytes and/or "string">')
                return
            frame = b'+ADATA:00,%03d\r\n' % len(payload) + bytes(payload) + b'\r\n'
            out(now, 'ADATA', 'payload %d bytes: %s' % (len(payload), bytes(payload)))
            send(frame)

        elif c == 'words':
            # PROGRAM and END prove this protocol uses ASCII *words* for control
            # operations. A byte sweep cannot see those, so try a dictionary.
            # PROGRAM is excluded (we know it, and it takes over the display).
            default = ('END SAVE APPLY COMMIT RELOAD REFRESH UPDATE SYNC INIT '
                       'RESET REBOOT RESTART BOOT LOAD SET GET MODE STATUS '
                       'STATE READ WRITE VER VERSION INFO ID TEST EXIT QUIT '
                       'STOP START RUN GO OK ACK NORMAL RADIO CONFIG SETTING '
                       'SETTINGS PARAM DONE FINISH CLOSE OPEN').split()
            wl = [w.upper() for w in parts[1:]] or default
            bad = [w for w in wl if not w.isalnum() or len(w) > 16]
            if bad:
                out(now, 'ERR', 'words must be alphanumeric, <=16 chars: %s' % bad)
                return
            out(now, 'WORDS', '%d candidates, ~%.0f s' % (len(wl), len(wl) * 1.2))
            t = now
            for w in wl:
                queue.append((t, w.encode()))
                t += 1.2
            queue.append((t + 0.4, lambda n=len(wl):
                          out(time.monotonic(), '---', 'words done (%d tried)' % n)))

        elif c == 'cmdsweep':
            # Only 02 (identify) and 52 (read) are known to work outside PC mode.
            # Send each candidate in the 4-byte "R" shape and watch for a reply.
            # 57 is skipped: an incomplete write would leave the parser waiting
            # on 17 more bytes and swallow whatever we send next.
            try:
                lo, hi = int(parts[1], 16), int(parts[2], 16)
                step = float(parts[3]) if len(parts) > 3 else 0.4
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: cmdsweep <fromhex> <tohex> [seconds]')
                return
            if not 0 <= lo <= hi <= 0xff:
                out(now, 'ERR', 'range must be ascending, within 00-ff')
                return
            t = now
            for v in range(lo, hi + 1):
                if v == 0x57:
                    continue
                queue.append((t, bytes([v, 0x19, 0x00, 0x10])))
                t += step
            queue.append((t + 0.3, lambda a=lo, b=hi:
                          out(time.monotonic(), '---',
                              'cmdsweep %02x-%02x done' % (a, b))))

        elif c == 'q':
            send(STATUS_QUERY)

        elif c == 'kmap':
            # For each code: take TWO baseline queries and require them to
            # agree, press (press-only - a release counts as a second press and
            # cancels a toggle), then query again and diff.
            #
            # Bytes 2 and 12 are COS and the audio gate. They follow the signal,
            # not the keypad, so a fading carrier otherwise shows up as a key
            # that "changed state". Ignored unless 'all' is given.
            try:
                lo, hi = int(parts[1], 16), int(parts[2], 16)
                rest = parts[3:]
                watch_all = 'all' in rest
                gap = float([r for r in rest if r != 'all'][0]) if [r for r in rest if r != 'all'] else 0.3
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: kmap <fromhex> <tohex> [gap_s] [all]')
                return
            if not 0 <= lo <= hi <= 0xff:
                out(now, 'ERR', 'range must be ascending, within 00-ff')
                return
            ignore = set() if watch_all else {2, 12}
            out(now, 'KMAP', '%d codes, ~%.0f s, ignoring %s'
                % (hi - lo + 1, (hi - lo + 1) * gap * 5,
                   'nothing' if watch_all else 'bytes 2 and 12 (signal-driven)'))

            def differs(a, b):
                if a is None or b is None:
                    return None
                return ' '.join('byte%d %02x->%02x' % (i, x, y)
                                for i, (x, y) in enumerate(zip(a, b))
                                if x != y and i not in ignore)

            t = now
            for v in range(lo, hi + 1):
                queue.append((t, STATUS_QUERY))
                queue.append((t + gap, lambda: st.update(b1=st['last'])))
                queue.append((t + gap + 0.02, STATUS_QUERY))
                queue.append((t + 2 * gap, lambda: st.update(b2=st['last'])))
                queue.append((t + 2 * gap + 0.02, press(v)))
                queue.append((t + 3 * gap, STATUS_QUERY))

                def check(v=v):
                    b1, b2, after = st.get('b1'), st.get('b2'), st['last']
                    if b1 is None or b2 is None or after is None:
                        out(time.monotonic(), 'KMAP', '%02x  no status - radio quiet?' % v)
                        return
                    if differs(b1, b2):
                        out(time.monotonic(), 'KMAP',
                            '%02x  UNSTABLE baseline, skipped (%s)' % (v, differs(b1, b2)))
                        return
                    d = differs(b2, after)
                    if d:
                        out(time.monotonic(), 'KMAP', '%02x  CHANGED  %s' % (v, d))
                        kmap_rows.append((v, d))
                        logrec(time.monotonic(), type='kmap', key='%02x' % v, diff=d)
                queue.append((t + 4 * gap, check))
                t += 5 * gap
            queue.append((t + 0.3, lambda: out(time.monotonic(), '---',
                          'kmap %02x-%02x done, %d keys changed state'
                          % (lo, hi, len(kmap_rows)))))

        elif c == 'kstep':
            try:
                lo, hi = int(parts[1], 16), int(parts[2], 16)
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: kstep <fromhex> <tohex>')
                return
            if not 0 <= lo <= hi <= 0xff:
                out(now, 'ERR', 'range must be ascending, within 00-ff')
                return
            stepping['codes'] = list(range(lo, hi + 1))
            stepping['i'] = 0
            send_next_step(now)
            out(now, 'NOTE', 'press-only: a release counts as a 2nd press, which '
                             'hides toggles')

        elif c == 'ksweep':
            # Enumerate the key field of the 41 frame. We only ever tried six
            # values there (01 02 05 06 10 11), all of which stepped up.
            try:
                lo, hi = int(parts[1], 16), int(parts[2], 16)
                step = float(parts[3]) if len(parts) > 3 else 1.5
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: ksweep <fromhex> <tohex> [seconds]')
                return
            if not 0 <= lo <= hi <= 0xff:
                out(now, 'ERR', 'range must be ascending, within 00-ff')
                return
            t = now
            for v in range(lo, hi + 1):
                queue.append((t, press(v)))
                queue.append((t + args.hold / 1000.0, release(v)))
                t += step
            queue.append((t + 0.3, lambda a=lo, b=hi:
                          out(time.monotonic(), '---',
                              'ksweep %02x-%02x done' % (a, b))))

        elif c == 'sweep':
            try:
                lo, hi = int(parts[1], 16), int(parts[2], 16)
                step = float(parts[3]) if len(parts) > 3 else 1.5
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: sweep <fromhex> <tohex> [seconds]')
                return
            if not 0 <= lo <= hi <= 0xff:
                out(now, 'ERR', 'range must be ascending, within 00-ff')
                return
            t = now
            for v in range(lo, hi + 1):
                queue.append((t, bytes([v])))
                queue.append((t + args.hold / 1000.0, b'\x00'))
                t += step
            queue.append((t + 0.3, lambda a=lo, b=hi:
                          out(time.monotonic(), '---',
                              'sweep %02x-%02x done' % (a, b))))

        elif c == 'b':
            # vary one byte against a known-good press, then release
            try:
                idx, val = int(parts[1]), int(parts[2], 16)
            except (IndexError, ValueError):
                out(now, 'ERR', 'usage: b <index 1-6> <valuehex>')
                return
            if not 1 <= idx <= 6 or not 0 <= val <= 0xff:
                out(now, 'ERR', 'index must be 1-6, value one byte')
                return
            frame = bytearray(press(0))
            frame[idx] = val
            send(bytes(frame))
            queue.append((now + args.hold / 1000.0, PTT_OFF))

    stepping = {'codes': [], 'i': 0, 'results': []}
    st = {'last': None, 'n': 0}
    kmap_rows = []
    snap_state = {'addr': 0, 'n': 0}
    watching = {'on': False, 'addr': 0, 'n': 1, 'iv': 0.3, 'prev': {}, 'ticks': 0}

    def watch_tick():
        """Poll the watched blocks, print only bytes that changed."""
        if not watching['on']:
            return
        a0, n = watching['addr'], watching['n']
        # Space the reads out. Sending them back-to-back on a half-duplex wire
        # means our next transmission lands on top of the radio's reply to the
        # previous one, and only the first block ever answers cleanly.
        t0 = time.monotonic()
        for i in range(n):
            a = a0 + i * 16
            queue.append((t0 + i * READ_SPACING,
                          bytes([0x52, a >> 8, a & 0xff, 0x10])))
        def compare():
            if not watching['on']:
                return
            watching['ticks'] += 1
            for i in range(n):
                a = a0 + i * 16
                new, old = mem.get(a), watching['prev'].get(a)
                if new is None:
                    continue
                if old is not None and old != new:
                    for j, (o, v) in enumerate(zip(old, new)):
                        if o != v:
                            out(time.monotonic(), 'CHANGE',
                                '%04x  %02x -> %02x' % (a + j, o, v))
                watching['prev'][a] = new
            queue.append((time.monotonic() + watching['iv'], watch_tick))
        queue.append((t0 + n * READ_SPACING + 0.15, compare))

    def send_next_step(now):
        if stepping['i'] >= len(stepping['codes']):
            out(now, '---', 'kstep done')
            stepping['codes'] = []
            return
        v = stepping['codes'][stepping['i']]
        # Press only. The radio treats a release frame as a second press, so
        # sending both silently cancels every toggle-type key.
        send(press(v))
        out(now, 'STEP', 'key %02x sent - Enter what happened (blank = nothing, q = stop)' % v)

    stdin_ok = True
    print('probing %s at %d baud   log: %s' % (args.port, args.baud, logpath))
    print('!! dummy load on before any PTT test !!')
    print('k/h/f/ptt/b, raw hex, "# note". Ctrl-C to stop.\n')

    try:
        while True:
            now = time.monotonic()
            if ptt_active[0] and not any(q[1] == KEEPALIVE for q in queue):
                queue.append((now + args.keepalive, KEEPALIVE))
            while queue and queue[0][0] <= now:
                item = queue.pop(0)[1]
                if callable(item):
                    item()
                else:
                    send(item)
            timeout = gap if buf else 0.25
            if queue:
                timeout = min(timeout, max(0.0, queue[0][0] - now))
            r, _, _ = select.select([fd] + ([sys.stdin] if stdin_ok else []), [], [], timeout)
            now = time.monotonic()

            if fd in r:
                try:
                    d = os.read(fd, 4096)
                except BlockingIOError:
                    d = b''
                if d:
                    if not buf:
                        frame_start = now
                    buf += d
                    last_rx = now

            if stdin_ok and sys.stdin in r:
                line = sys.stdin.readline()
                if line == '':
                    stdin_ok = False
                elif watching['on'] and not line.strip():
                    watching['on'] = False
                    queue[:] = [q for q in queue if not callable(q[1])]
                    out(now, 'WATCH', 'stopped after %d polls' % watching['ticks'])
                elif stepping['codes']:
                    txt = line.strip()
                    v = stepping['codes'][stepping['i']]
                    if txt.lower() in ('q', 'quit', 'stop'):
                        out(now, '---', 'kstep aborted at %02x' % v)
                        stepping['codes'] = []
                    else:
                        res = txt or 'nothing'
                        stepping['results'].append((v, res))
                        logrec(now, type='kstep', key='%02x' % v, result=res)
                        out(now, 'RESULT', 'key %02x -> %s' % (v, res))
                        stepping['i'] += 1
                        send_next_step(now)
                elif line.strip().startswith('#'):
                    note = line.strip().lstrip('#').strip()
                    emit()
                    out(now, '---', note)
                    logrec(now, type='note', text=note)
                elif line.strip():
                    s = line.strip()
                    if s.split()[0].lower() in ('k', 'h', 'f', 'ptt', 'b', 't', 'r', 'w', 'sweep', 'ksweep',
                                        'kstep', 'program', 'end', 'faltory', 'cvfo', 'dfreq', 'd', 'ka', 'fa', 'cmdsweep', 'snap', 'diff', 'wfreq', 'wbyte', 'scan', 'words', 'watch', 'q', 'kmap', 'adata'):
                        cmd(s, now)
                    else:
                        data, rep = parse_hex(s)
                        if data is None:
                            if rep != 'empty':
                                out(now, 'ERR', rep)
                        else:
                            send(data)
                            for i in range(1, rep):
                                queue.append((now + i, data))

            if buf and last_rx is not None and now - last_rx >= gap:
                emit()

    except KeyboardInterrupt:
        if ptt_active[0]:
            out(time.monotonic(), '>>', 'PTT OFF (exit)')
            os.write(fd, PTT_OFF)
        emit()
        if kmap_rows:
            print('\nkeys that changed mic-visible state:')
            for v, d in kmap_rows:
                print('  %02x  %s' % (v, d))
        if stepping['results']:
            print('\nkstep results:')
            for v, res in stepping['results']:
                print('  %02x  %s' % (v, res))
        print('\nsaved %s' % logpath)
    finally:
        log.close()
        os.close(fd)


if __name__ == '__main__':
    main()
