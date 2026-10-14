#!/usr/bin/env python3
"""Passive logger for the AT-778UV / RT95 mic bus (RJ45 pin 8).

Listens only - never writes to the port. Frames are split on a silence gap.
Type a note and press Enter at any time; it lands inline in the log so you can
correlate bytes with what you were doing to the radio.

  python3 tools/miclog.py /dev/cu.usbserial-0001
  python3 tools/miclog.py /dev/cu.usbserial-0001 --baud 9600 --gap 20

Ctrl-C to stop. A timestamped .jsonl is written alongside for later analysis.
"""
import argparse, json, os, select, sys, termios, time

BAUDS = {300: termios.B300, 1200: termios.B1200, 2400: termios.B2400,
         4800: termios.B4800, 9600: termios.B9600, 19200: termios.B19200,
         38400: termios.B38400, 57600: termios.B57600, 115200: termios.B115200,
         230400: termios.B230400}


def open_port(dev, baud):
    if baud not in BAUDS:
        sys.exit("unsupported baud %d (have: %s)" % (baud, sorted(BAUDS)))
    fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    a = termios.tcgetattr(fd)
    a[0] = 0                                              # iflag: raw
    a[1] = 0                                              # oflag: raw
    a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL   # 8N1, ignore modem lines
    a[3] = 0                                              # lflag: non-canonical
    a[4] = a[5] = BAUDS[baud]
    a[6] = list(a[6])
    a[6][termios.VMIN] = 0
    a[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, a)
    termios.tcflush(fd, termios.TCIFLUSH)
    return fd


def ascii_of(b):
    return ''.join(chr(c) if 32 <= c < 127 else '.' for c in b)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('port')
    p.add_argument('--baud', type=int, default=9600)
    p.add_argument('--gap', type=float, default=20.0,
                   help='ms of silence that ends a frame (default 20)')
    p.add_argument('--log', default=None, help='jsonl output (default captures/mic-<stamp>.jsonl)')
    args = p.parse_args()

    logpath = args.log or os.path.join(
        'captures', 'mic-%s.jsonl' % time.strftime('%Y%m%d-%H%M%S'))
    os.makedirs(os.path.dirname(logpath) or '.', exist_ok=True)
    log = open(logpath, 'w', buffering=1)

    fd = open_port(args.port, args.baud)
    t0 = time.monotonic()
    gap = args.gap / 1000.0
    buf = bytearray()
    last_rx = None      # time of most recent byte
    last_frame = None   # start time of previous frame, for inter-frame delta
    frame_start = None
    tally = {}
    nframes = nbytes = 0

    stdin_ok = True   # tty for live notes, or a pipe for scripted runs
    print('listening on %s at %d baud, frame gap %g ms' % (args.port, args.baud, args.gap))
    print('log: %s' % logpath)
    print('type a note + Enter to annotate; Ctrl-C to stop\n' if stdin_ok else '')

    def emit():
        nonlocal buf, last_frame, nframes, nbytes
        if not buf:
            return
        b = bytes(buf)
        buf = bytearray()
        delta = '' if last_frame is None else '+%7.3f' % (frame_start - last_frame)
        last_frame = frame_start
        nframes += 1
        nbytes += len(b)
        tally[b] = tally.get(b, 0) + 1
        print('%9.3f %8s [%3d] %s  |%s|'
              % (frame_start - t0, delta, len(b), b.hex(' '), ascii_of(b)))
        log.write(json.dumps({'t': round(frame_start - t0, 6),
                              'type': 'frame', 'hex': b.hex()}) + '\n')

    try:
        while True:
            watch = [fd] + ([sys.stdin] if stdin_ok else [])
            timeout = gap if buf else 0.25
            r, _, _ = select.select(watch, [], [], timeout)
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
                note = sys.stdin.readline()
                if note == '':
                    stdin_ok = False
                else:
                    note = note.strip()
                    emit()
                    print('%9.3f %8s  --- %s' % (now - t0, '', note))
                    log.write(json.dumps({'t': round(now - t0, 6),
                                          'type': 'note', 'text': note}) + '\n')

            if buf and last_rx is not None and now - last_rx >= gap:
                emit()

    except KeyboardInterrupt:
        emit()
        print('\n%d frames, %d bytes, %.1f s' % (nframes, nbytes, time.monotonic() - t0))
        if tally:
            print('\ndistinct frames (count, bytes):')
            for b, n in sorted(tally.items(), key=lambda kv: -kv[1]):
                print('  %5d x [%3d] %s  |%s|' % (n, len(b), b.hex(' '), ascii_of(b)))
        print('\nsaved %s' % logpath)
    finally:
        log.close()
        os.close(fd)


if __name__ == '__main__':
    main()
