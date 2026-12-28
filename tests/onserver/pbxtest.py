#!/usr/bin/env python3
"""SIP test tooling for the KNTU PBX (stdlib only, Python 3.9+).

As a library:
  Phone          virtual SIP phone: registers, places and answers calls, sends DTMF
  fs()           runs an fs_cli command in the kntu_pbx_core container
  wait_until()   polling helper

As a script (scanner emulator):
  python3 pbxtest.py scan --mode register --count 10   # bad-password REGISTERs
  python3 pbxtest.py scan --mode invite   --count 10   # bad-password INVITEs
  python3 pbxtest.py scan --mode flood    --count 500 --pps 200   # raw packet flood

Environment:
  PBX_SERVER        FreeSWITCH address                 (default 192.168.21.52)
  PBX_LOCAL_IP      address the virtual phones bind to (default: PBX_SERVER)
  PBX_SIP_PASSWORD  SIP password of the test users     (default 1234)
  PBX_SSH_HOST      [user@]host: run fs_cli over ssh instead of the local podman, so the phones
                    can run on a control machine (PBX_LOCAL_IP = its address) while fs() still
                    talks to the PBX container
"""
import argparse
import hashlib
import math
import os
import random
import re
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time
import wave

SERVER = os.environ.get("PBX_SERVER", "192.168.21.52")
LOCAL_IP = os.environ.get("PBX_LOCAL_IP", SERVER)
SSH_HOST = os.environ.get("PBX_SSH_HOST")
PASSWORD = os.environ.get("PBX_SIP_PASSWORD", "1234")
SIP_PORT = 5060
CONTAINER = "kntu_pbx_core"
AUDIO_PT, DTMF_PT = 0, 101          # PCMU, RFC 2833 telephone-event
DTMF_DIGITS = "0123456789*#"
TICK = 0.02                          # 20 ms ptime
DTMF_PACKETS = 12                    # 12 x 20 ms = 240 ms per digit
REGISTER_INTERVAL = 120              # seconds between refreshes (Expires is 300)
CONTACT_URI = re.compile(r"<(sip:[^>]+)>|(sip:[^;\s]+)")


def _ulaw(sample):
    """Encode one 16-bit linear PCM sample into a mu-law byte (G.711)."""
    sign = 0x80 if sample < 0 else 0x00
    if sign:
        sample = -sample
    sample += 0x84                                   # BIAS
    if sample > 0x7FFF:
        sample = 0x7FFF
    exponent = 7
    for bit in (0x4000, 0x2000, 0x1000, 0x800, 0x400, 0x200, 0x100, 0x80):
        if sample & bit:
            break
        exponent -= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


# One 20 ms packet of 440 Hz at about -14 dBFS. Real audio, not silence: mod_voicemail
# and other recorders run silence detection (record-silence-hits) and discard
# messages that contain only comfort silence.
def tone(frequency):
    """One 20 ms PCMU packet of a sine wave (multiples of 50 Hz continue seamlessly)."""
    return bytes(_ulaw(int(6000 * math.sin(2 * math.pi * frequency * i / 8000))) for i in range(160))


def _linear(byte):
    """Decode one mu-law byte into a 16-bit linear PCM sample."""
    byte = ~byte & 0xFF
    sample = (((byte & 0x0F) << 3) + 0x84) << ((byte >> 4) & 0x07)
    return 0x84 - sample if byte & 0x80 else sample - 0x84


LINEAR = [_linear(value) for value in range(256)]


def tone_share(audio, frequency):
    """Share (0..1) of the energy of PCMU audio that is a sine wave of this frequency (Goertzel)."""
    samples = [LINEAR[value] for value in audio]
    energy = sum(sample * sample for sample in samples)
    if not samples or energy < 100 * len(samples):              # silence
        return 0.0
    factor, s1, s2 = 2 * math.cos(2 * math.pi * frequency / 8000), 0.0, 0.0
    for sample in samples:
        s1, s2 = sample + factor * s1 - s2, s1
    return 2 * (s1 * s1 + s2 * s2 - factor * s1 * s2) / (len(samples) * energy)


def ulaw_file(path):
    """A 16 bit mono 8 kHz WAV file as PCMU: what a phone receives when the PBX plays it."""
    with wave.open(str(path)) as source:
        assert (source.getframerate(), source.getnchannels(), source.getsampwidth()) == (8000, 1, 2), path
        frames = source.readframes(source.getnframes())
    return bytes(_ulaw(sample) for (sample,) in struct.iter_unpack("<h", frames))


def loudness(audio):
    """RMS level of PCMU audio (0 = digital silence, the test tones are about 4200)."""
    return math.sqrt(sum(LINEAR[value] ** 2 for value in audio) / len(audio)) if audio else 0.0


def fs(cmd):
    """Run an fs_cli command inside the PBX container and return its output.

    With PBX_SSH_HOST the command runs through ssh (batch mode, key authentication).  It is
    quoted for the remote shell, so characters like '|' are safe either way.
    """
    if SSH_HOST:
        remote = "podman exec %s fs_cli -x %s" % (CONTAINER, shlex.quote(cmd))
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", SSH_HOST, remote]
    else:
        argv = ["podman", "exec", CONTAINER, "fs_cli", "-x", cmd]
    try:
        # over ssh the program's stderr is dropped: ssh itself may print warnings there, and the
        # callers parse fs_cli's answer (e.g. the member count)
        out = subprocess.run(argv, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL if SSH_HOST else subprocess.STDOUT,
                             universal_newlines=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip()


def host(command):
    """Run a shell command on the PBX host and return (exit code, output)."""
    out = subprocess.run(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True)
    return out.returncode, out.stdout.strip()


def wait_until(fn, timeout=15, interval=0.2):
    """Poll fn until it returns a truthy value; return it, or None on timeout."""
    deadline = time.time() + timeout
    while True:
        value = fn()
        if value:
            return value
        if time.time() >= deadline:
            return None
        time.sleep(interval)


def _short(name):
    aliases = {"i": "call-id", "f": "from", "t": "to", "m": "contact", "c": "content-type",
               "v": "via", "l": "content-length"}
    return aliases.get(name, name)


def parse_msg(data):
    """Split a SIP message into (first line, {header: [values]}, body)."""
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("utf-8", "replace").split("\r\n")
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers.setdefault(_short(name.strip().lower()), []).append(value.strip())
    return lines[0], headers, body.decode("utf-8", "replace")


def message(first_line, headers, body=""):
    text = first_line + "\r\n" + "".join(f"{name}: {value}\r\n" for name, value in headers) + "\r\n" + body
    return text.encode()


def branch():
    return "z9hG4bK" + str(random.getrandbits(48))


def _tag(text):
    found = re.search(r"tag=([^;>\s]+)", text)
    return found.group(1) if found else ""


def _cseq_number(headers):
    return int(headers["cseq"][0].split()[0])


def _uri(text):
    found = CONTACT_URI.search(text)
    return (found.group(1) or found.group(2)) if found else None


def challenge(headers):
    value = (headers.get("www-authenticate") or headers.get("proxy-authenticate") or [""])[0]
    if not value.lower().startswith("digest"):
        return None
    return dict(re.findall(r'(\w+)\s*=\s*"?([^",]+)"?', value))


def authorization(parts, user, password, method, uri):
    """Build a Digest credential; `parts` is the parsed challenge."""
    algorithm = parts.get("algorithm", "MD5")
    digest = lambda text: hashlib.new(algorithm.lower(), text.encode()).hexdigest()
    ha1 = digest(f"{user}:{parts['realm']}:{password}")
    ha2 = digest(f"{method}:{uri}")
    qop = parts.get("qop")
    if qop:
        cnonce = "kntupbx"
        response = digest(f"{ha1}:{parts['nonce']}:00000001:{cnonce}:{qop}:{ha2}")
        tail = f', qop={qop}, nc=00000001, cnonce="{cnonce}"'
    else:
        response = digest(f"{ha1}:{parts['nonce']}:{ha2}")
        tail = ""
    return (f"Digest username=\"{user}\", realm=\"{parts['realm']}\", nonce=\"{parts['nonce']}\", "
            f"uri=\"{uri}\", response=\"{response}\", algorithm={algorithm}{tail}")


class Call:
    """One SIP dialog plus its RTP stream."""

    def __init__(self, phone, number):
        self.phone = phone
        self.number = number                  # remote party
        self.id = f"{random.getrandbits(64)}@pbxtest"
        self.local_tag = f"pbx{random.getrandbits(31)}"
        self.remote_tag = ""
        self.remote_target = None             # Request-URI for in-dialog requests
        self.direction = "out"
        self.state = "new"                    # new -> ringing -> up -> ended
        self.code = 0                         # final response code of an outgoing call
        self.digits = ""                      # DTMF received from the PBX
        self.rtp_tx = self.rtp_rx = 0
        self.audio = bytearray()              # the last 60 s of received PCMU audio
        self.held = False                     # this phone put the call on hold
        self.events = []                      # (time, text) timeline
        self.dtmf = []                        # digits queued for sending
        self.peer = None                      # (ip, port) media destination
        self.ssrc = random.getrandbits(32)
        self.seq = random.randrange(65536)
        self.ts = random.randrange(1 << 31)
        self._dtmf_i = self._dtmf_ts = 0
        self._invite_cseq = 0
        self._invite_branch = ""
        self._invite_headers = None           # the inbound INVITE we are answering
        self._pending = {}                    # method -> (sdp, extra) awaiting digest auth
        self.rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rtp.bind((LOCAL_IP, 0))
        self.rtp.setblocking(False)
        self.rtp_port = self.rtp.getsockname()[1]

    def note(self, text):
        self.events.append((round(time.time(), 3), text))

    def listen(self, seconds=1.0):
        """Record what this phone hears from now on; returns PCMU audio (b"" when no RTP arrives)."""
        with self.phone.lock:
            self.audio.clear()
        time.sleep(seconds)
        with self.phone.lock:
            return bytes(self.audio)

    def sdp(self):
        return (f"v=0\r\no=pbxtest {self.ssrc} 1 IN IP4 {LOCAL_IP}\r\ns=pbxtest\r\n"
                f"c=IN IP4 {LOCAL_IP}\r\nt=0 0\r\nm=audio {self.rtp_port} RTP/AVP {AUDIO_PT} {DTMF_PT}\r\n"
                f"a=rtpmap:{AUDIO_PT} PCMU/8000\r\na=rtpmap:{DTMF_PT} telephone-event/8000\r\n"
                f"a=fmtp:{DTMF_PT} 0-16\r\na=sendrecv\r\na=ptime:20\r\n")

    def set_peer(self, sdp):
        conn = re.search(r"^c=IN IP4 (\S+)", sdp, re.M)
        media = re.search(r"^m=audio (\d+)", sdp, re.M)
        if conn and media and media.group(1) != "0":
            self.peer = (conn.group(1), int(media.group(1)))

    def send(self, method, extra=(), body="", auth=None, cseq=None, success=False):
        """Send a request; cseq must repeat the INVITE number for ACK and CANCEL.  CANCEL and the ACK of
        an error response belong to the INVITE transaction: they repeat its Via branch as well."""
        if cseq is None:
            cseq = self.phone.next_cseq()
        via = branch()
        if method == "INVITE":
            self._invite_cseq, self._invite_branch = cseq, via
        elif method == "CANCEL" or (method == "ACK" and not success):
            via = self._invite_branch
        headers = [
            ("Via", f"SIP/2.0/UDP {LOCAL_IP}:{self.phone.port};branch={via};rport"),
            ("Max-Forwards", "70"),
            ("From", f"<sip:{self.phone.identity}@{SERVER}>;tag={self.local_tag}"),
            ("To", f"<sip:{self.number}@{SERVER}>" + (f";tag={self.remote_tag}" if self.remote_tag else "")),
            ("Call-ID", self.id),
            ("CSeq", f"{cseq} {method}"),
            ("Contact", self.phone.contact),
        ]
        if body:
            headers.append(("Content-Type", "application/sdp"))
        headers += list(extra)
        if auth:
            headers.append(auth)
        headers.append(("Content-Length", str(len(body))))
        ruri = self.remote_target or f"sip:{self.number}@{SERVER}"
        self.phone.sock.sendto(message(f"{method} {ruri} SIP/2.0", headers, body), (SERVER, SIP_PORT))

    def respond(self, request_headers, code, reason, body=""):
        to = request_headers["to"][0]
        if not _tag(to):
            to += f";tag={self.local_tag}"
        headers = [("Via", request_headers["via"][0]), ("From", request_headers["from"][0]), ("To", to),
                   ("Call-ID", self.id), ("CSeq", request_headers["cseq"][0]), ("Contact", self.phone.contact)]
        if body:
            headers.append(("Content-Type", "application/sdp"))
        headers.append(("Content-Length", str(len(body))))
        self.phone.sock.sendto(message(f"SIP/2.0 {code} {reason}", headers, body), (SERVER, SIP_PORT))

    def request(self, method, body="", extra=()):
        self._pending[method] = (body, extra)
        self.send(method, extra, body)

    def answer(self):
        with self.phone.lock:
            if self.state == "ringing" and self._invite_headers:
                self.respond(self._invite_headers, 200, "OK", self.sdp())
                self.state = "up"
                self.note("answered")

    def hangup(self):
        with self.phone.lock:
            if self.state == "ended":
                return
            if self.state == "up" and self.remote_tag:
                self.send("BYE")
                self.note("bye sent")
            elif self.state == "ringing" and self._invite_headers:
                self.respond(self._invite_headers, 603, "Decline")
                self.note("declined")
            elif self._invite_cseq:
                self.send("CANCEL", cseq=self._invite_cseq)
                self.note("cancelled")
            self.state = "ended"

    def send_dtmf(self, digits):
        self.dtmf.extend(digits)

    def hold(self, on=True, mode="sendonly"):
        """Put the call on hold (re-INVITE with a=sendonly, as phones do before a second call; some
        phones use a=inactive), or resume it (a=sendrecv).  FreeSWITCH sets media_audio_mode=recvonly
        on a held leg."""
        with self.phone.lock:
            if self.state != "up":
                return
            sdp = self.sdp().replace("a=sendrecv", "a=" + mode if on else "a=sendrecv")
            self.held = on
            self.send("INVITE", (), sdp)
            self.note("hold" if on else "resume")

    def on_response(self, code, headers, body):
        method = headers["cseq"][0].split()[-1]
        with self.phone.lock:
            if code < 200:
                if code in (180, 183) and self.state == "new":
                    self.state = "ringing"
                    self.note("ringing")
                return
            if code in (401, 407) and method in self._pending:
                parts = challenge(headers)
                sdp, extra = self._pending.pop(method)
                self.send("ACK", cseq=_cseq_number(headers))      # stop retransmissions of the challenge
                uri = self.remote_target or f"sip:{self.number}@{SERVER}"
                name = "Proxy-Authorization" if code == 407 else "Authorization"
                if parts:
                    self.send(method, extra, sdp, (name, authorization(parts, self.phone.user,
                                                                      self.phone.password, method, uri)))
                return
            if method == "INVITE":
                number = _cseq_number(headers)
                if code == 200:                                    # the ACK already needs both
                    self.remote_tag = _tag(headers["to"][0])
                    self.remote_target = _uri((headers.get("contact") or [""])[0]) or self.remote_target
                self.send("ACK", cseq=number, success=code == 200)   # every final response needs an ACK
                if number != self._invite_cseq or self.state == "ended":
                    return                                         # retransmitted final response
                if code == 200:
                    self.set_peer(body)
                    self.state = "up"
                    self.note("answered")
                else:
                    self.state = "ended"
                    self.note(f"failed {code}")
            elif method == "BYE":
                self.note("bye ok")
            self.code = code

    def on_request(self, method, headers, body):
        fresh = False
        with self.phone.lock:
            if method == "ACK":
                self.note("ack")
            elif method == "BYE":
                self.respond(headers, 200, "OK")
                self.state = "ended"
                self.note("bye received")
            elif method == "CANCEL":
                self.respond(headers, 200, "OK")
                self.respond(self._invite_headers, 487, "Request Terminated")
                self.state = "ended"
                self.note("cancelled")
            elif method == "INVITE":
                self.set_peer(body)
                if self.state == "up":                              # re-INVITE (hold / resume)
                    self.respond(headers, 200, "OK", self.sdp())
                    self.note("re-invite")
                else:
                    self._invite_headers = headers
                    self.direction = "in"
                    self.remote_tag = _tag(headers["from"][0])
                    caller = re.search(r"sip:(\d+)@", headers["from"][0])
                    self.number = caller.group(1) if caller else "unknown"
                    self.remote_target = _uri((headers.get("contact") or [""])[0])
                    self.respond(headers, 100, "Trying")
                    self.respond(headers, 180, "Ringing")
                    self.state = "ringing"
                    self.note("incoming")
                    fresh = True
            elif method in ("OPTIONS", "NOTIFY", "INFO", "UPDATE"):
                self.respond(headers, 200, "OK")
        if fresh:
            delay = self.phone.auto_answer_delay
            if delay is not None:
                threading.Timer(delay, self.answer).start()
            self.phone.on_invite(self)

    def tick(self):
        """Every 20 ms: drain inbound RTP, then send comfort silence or one DTMF packet."""
        for _ in range(50):
            try:
                packet, _ = self.rtp.recvfrom(2048)
            except (BlockingIOError, OSError):
                break
            self.rtp_rx += 1
            if len(packet) >= 16 and packet[1] & 0x7F == DTMF_PT:
                digit, flags, _ = struct.unpack("!BBH", packet[12:16])
                text = DTMF_DIGITS[digit] if digit < len(DTMF_DIGITS) else "?"
                if flags & 0x80 and text != self.digits[-1:]:
                    self.digits += text
            elif len(packet) > 12 and packet[1] & 0x7F == AUDIO_PT:
                with self.phone.lock:
                    self.audio += packet[12:]
                    del self.audio[:-60 * 8000]
        if self.state != "up" or not self.peer or self.held:       # a held call sends nothing
            return
        if self.dtmf:
            index = self._dtmf_i
            duration = (index + 1) * 160                           # timestamp units per 20 ms
            if index == 0:
                self._dtmf_ts = self.ts
            event = DTMF_DIGITS.index(self.dtmf[0])
            self._emit(DTMF_PT, struct.pack("!BBH", event, 0x80 if index >= DTMF_PACKETS - 1 else 0, duration),
                       self._dtmf_ts, index == 0)
            self._dtmf_i += 1
            if index >= DTMF_PACKETS - 1:
                self.ts = self._dtmf_ts + duration
                self.dtmf.pop(0)
                self._dtmf_i = 0
        else:
            self._emit(AUDIO_PT, self.phone.tone, self.ts, False)
            self.ts += 160

    def _emit(self, payload_type, payload, ts, marker):
        header = struct.pack("!BBHII", 0x80, payload_type | (0x80 if marker else 0), self.seq,
                             ts & 0xFFFFFFFF, self.ssrc)
        self.rtp.sendto(header + payload, self.peer)
        self.seq = (self.seq + 1) & 0xFFFF
        self.rtp_tx += 1


class Phone:
    """A virtual SIP endpoint: registers, then answers or places calls."""

    def __init__(self, user, port, password=PASSWORD, auto_answer_delay=1.0, frequency=440):
        self.user, self.port, self.password = user, port, password
        self.frequency, self.tone = frequency, tone(frequency)      # a tone of its own tells who is heard
        self.identity = user                              # From of its calls (tests forge it)
        self.auto_answer_delay = auto_answer_delay        # seconds; None = answer by hand
        self.lock = threading.RLock()
        self.calls = {}                                   # call-id -> Call
        self.registered = threading.Event()
        self.running = True
        self.last_offer = None                            # most recent inbound call
        self.contact = f"<sip:{user}@{LOCAL_IP}:{port}>"
        self._cseq = random.randrange(1000)
        self._reg_dialog = f"reg{random.getrandbits(48)}@pbxtest"
        self._reg_tag = f"reg{random.getrandbits(24)}"
        self._reg_reply = threading.Event()
        self._reg_status = (0, None)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((LOCAL_IP, port))
        _phones.append(self)
        _start_ticker()
        threading.Thread(target=self._receive, daemon=True).start()
        threading.Thread(target=self._register_loop, daemon=True).start()

    def next_cseq(self):
        self._cseq += 1
        return self._cseq

    def on_invite(self, call):
        """Hook for scenarios: a new inbound call is ringing."""
        self.last_offer = call

    def invite(self, number):
        """Place a call and return its Call object."""
        call = Call(self, number)
        self.calls[call.id] = call
        call.note("dial")
        call.request("INVITE", call.sdp())
        return call

    def wait_registration(self, timeout=15):
        self.registered.wait(timeout)
        return self.registered.is_set()

    def hangup_all(self):
        for call in list(self.calls.values()):
            call.hangup()

    def stop(self):
        """Unregister, hang every call up and release the socket, so the port can be reused."""
        if not self.running:
            return
        self.hangup_all()
        self._register(0)
        self.running = False              # only now: the receive thread must still read the replies
        self.registered.clear()
        if self in _phones:
            _phones.remove(self)
        self.sock.close()

    def _register_loop(self):
        while self.running:
            self._register(300)
            time.sleep(REGISTER_INTERVAL)

    def _register(self, expires):
        code, headers = self._send_register(expires)
        if code == 401:
            parts = challenge(headers)
            if parts:
                code, _ = self._send_register(expires, ("Authorization", authorization(
                    parts, self.user, self.password, "REGISTER", f"sip:{SERVER}")))
        if code == 200:
            self.registered.set()
        else:
            self.registered.clear()
        return code

    def _send_register(self, expires, auth=None):
        self._reg_reply.clear()
        headers = [
            ("Via", f"SIP/2.0/UDP {LOCAL_IP}:{self.port};branch={branch()};rport"),
            ("Max-Forwards", "70"),
            ("From", f"<sip:{self.user}@{SERVER}>;tag={self._reg_tag}"),
            ("To", f"<sip:{self.user}@{SERVER}>"),
            ("Call-ID", self._reg_dialog),
            ("CSeq", f"{self.next_cseq()} REGISTER"),
            ("Contact", self.contact),
            ("Expires", str(expires)),
        ]
        if auth:
            headers.append(auth)
        headers.append(("Content-Length", "0"))
        self.sock.sendto(message(f"REGISTER sip:{self.user}@{SERVER} SIP/2.0", headers), (SERVER, SIP_PORT))
        if not self._reg_reply.wait(5):
            return 0, None
        return self._reg_status

    def _receive(self):
        while self.running:
            try:
                data, _ = self.sock.recvfrom(65535)
            except OSError:
                break                                       # socket closed by stop()
            try:
                self._handle(data)
            except Exception as error:                    # keep the phone alive on malformed input
                sys.stderr.write(f"[{self.user}] {error!r}\n")

    def _handle(self, data):
        first, headers, body = parse_msg(data)
        call_id = (headers.get("call-id") or [""])[0]
        call = self.calls.get(call_id)
        if first.startswith("SIP/2.0"):
            code = int(first.split()[1])
            if headers["cseq"][0].endswith("REGISTER") and call_id == self._reg_dialog:
                self._reg_status = (code, headers)
                self._reg_reply.set()
            elif call:
                call.on_response(code, headers, body)
            return
        method = first.split()[0]
        if call is None and method == "INVITE":
            call = Call(self, "unknown")
            call.id = call_id
            self.calls[call_id] = call
        if call:
            call.on_request(method, headers, body)
        elif method in ("NOTIFY", "OPTIONS", "INFO", "UPDATE"):   # e.g. the voicemail MWI NOTIFY
            self.sock.sendto(message("SIP/2.0 200 OK", [
                ("Via", headers["via"][0]), ("From", headers["from"][0]), ("To", headers["to"][0]),
                ("Call-ID", call_id), ("CSeq", headers["cseq"][0]), ("Contact", self.contact),
                ("Content-Length", "0")]), (SERVER, SIP_PORT))
        else:
            self.sock.sendto(message("SIP/2.0 481 Call/Transaction Does Not Exist", [
                ("Via", headers["via"][0]), ("From", headers["from"][0]), ("To", headers["to"][0]),
                ("Call-ID", call_id), ("CSeq", headers["cseq"][0]), ("Content-Length", "0")]), (SERVER, SIP_PORT))


_phones, _ticker = [], None


def _start_ticker():
    global _ticker
    if _ticker is None:
        _ticker = threading.Thread(target=_tick, daemon=True)
        _ticker.start()


def _tick():
    while True:
        start = time.time()
        for phone in list(_phones):
            for call in list(phone.calls.values()):
                if call.state != "ended":
                    call.tick()
        time.sleep(max(0.0, TICK - (time.time() - start)))


def scan(argv):
    """Emulate a SIP scanner and print how the PBX answered."""
    parser = argparse.ArgumentParser(prog="pbxtest.py scan")
    parser.add_argument("--mode", choices=("register", "invite", "flood"), required=True,
                        help="register: bad-password REGISTERs, invite: bad-password INVITEs, "
                             "flood: unauthenticated REGISTER packets")
    parser.add_argument("--count", type=int, default=10, help="attempts (flood: packets)")
    parser.add_argument("--pps", type=float, default=5, help="attempts (flood: packets) per second")
    parser.add_argument("--target", default=SERVER, help="FreeSWITCH address")
    # bind the real local address: a REGISTER that succeeds stores the Contact of this socket, and
    # 0.0.0.0 would be registered as a (useless) contact of the extension
    parser.add_argument("--source", default=LOCAL_IP, help="local address to send from")
    parser.add_argument("--user", default="1001")
    parser.add_argument("--password", default="not-the-password")
    args = parser.parse_args(argv)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.source, 0))
    sock.settimeout(2)
    local = f"{args.source}:{sock.getsockname()[1]}"
    codes = {}

    def exchange(method, call_id, extra=(), body=""):
        headers = [
            ("Via", f"SIP/2.0/UDP {local};branch={branch()}"),
            ("Max-Forwards", "70"),
            ("From", f"<sip:{args.user}@{args.target}>;tag=s{random.getrandbits(24)}"),
            ("To", f"<sip:{args.user}@{args.target}>"),
            ("Call-ID", call_id),
            ("CSeq", f"{random.randrange(1 << 20)} {method}"),
            ("Contact", f"<sip:{args.user}@{local}>"),
            ("User-Agent", "kntu-pbx-test scanner"),
        ]
        if body:
            headers.append(("Content-Type", "application/sdp"))
        headers += list(extra) + [("Content-Length", str(len(body)))]
        sock.sendto(message(f"{method} sip:{args.user}@{args.target} SIP/2.0", headers, body),
                    (args.target, SIP_PORT))
        try:
            first, reply, _ = parse_msg(sock.recv(65535))
        except socket.timeout:
            return 0, {}
        return int(first.split()[1]), reply

    def attempt(number):
        call_id = f"scan{number}-{random.getrandbits(32)}@kntu-pbx-test"
        method = "REGISTER" if args.mode == "register" else "INVITE"
        code, reply = exchange(method, call_id, body="" if method == "REGISTER" else "v=0\r\n")
        if code in (401, 407) and challenge(reply):
            parts = challenge(reply)
            name = "Proxy-Authorization" if code == 407 else "Authorization"
            code, _ = exchange(method, call_id, [(name, authorization(parts, args.user, args.password, method,
                                                                      f"sip:{args.user}@{args.target}"))],
                               body="" if method == "REGISTER" else "v=0\r\n")
        codes[code] = codes.get(code, 0) + 1

    if args.mode == "flood":
        started, gap = time.time(), 1.0 / args.pps
        for number in range(args.count):
            if time.time() < started + number * gap:
                time.sleep(started + number * gap - time.time())
            sock.sendto(message("REGISTER", [
                ("Via", f"SIP/2.0/UDP {local};branch={branch()}"),
                ("Max-Forwards", "70"),
                ("From", f"<sip:{args.user}@{args.target}>;tag=s{random.getrandbits(24)}"),
                ("To", f"<sip:{args.user}@{args.target}>"),
                ("Call-ID", f"flood{number}@kntu-pbx-test"),
                ("CSeq", "1 REGISTER"),
                ("Contact", f"<sip:{args.user}@{local}>"),
                ("User-Agent", "kntu-pbx-test scanner"),
                ("Content-Length", "0")]), (args.target, SIP_PORT))
        elapsed = time.time() - started
        print(f"flood: sent {args.count} packets in {elapsed:.1f}s ({args.count / elapsed:.0f} pps) "
              f"from {local} to {args.target}:{SIP_PORT}")
        return

    started, gap = time.time(), 1.0 / args.pps
    for number in range(args.count):
        if time.time() < started + number * gap:
            time.sleep(started + number * gap - time.time())
        attempt(number)
    print(f"{args.mode}: {args.count} attempts for user {args.user} from {local} -> "
          + ", ".join(f"{count}x SIP {code or 'timeout'}" for code, count in sorted(codes.items())))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("scan",))
    sys.exit(scan(sys.argv[2:]))
