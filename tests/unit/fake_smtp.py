"""A small SMTP server for the unit tests: real TCP, keeps the messages, can refuse them."""
import base64
import email
import email.policy
import socket
import ssl
import threading


class FakeSmtp:
    def __init__(self, certificate=None, users=None, port=0):
        self.messages, self.recipients, self.logins = [], [], []
        self.refuse, self.users = None, users
        self.context = None
        if certificate:
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.load_cert_chain(certificate)
        self.sock = socket.create_server(("127.0.0.1", port))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            self._dialogue(conn)
        except OSError:
            pass

    def _dialogue(self, conn):
        say = lambda text: conn.sendall(text.encode() + b"\r\n")
        lines, to = conn.makefile("rb"), []
        say("220 fake")
        while True:
            line = lines.readline().decode().strip()
            verb = line[:4].upper()
            if not line or verb == "QUIT":
                say("221 bye")
                return
            if verb == "EHLO":
                say("250-fake")
                if self.context and not isinstance(conn, ssl.SSLSocket):
                    say("250-STARTTLS")
                say("250 AUTH PLAIN")
            elif verb == "STAR":
                say("220 go")
                conn = self.context.wrap_socket(conn, server_side=True)
                lines = conn.makefile("rb")
            elif verb == "AUTH":
                user, password = base64.b64decode(line.split()[2]).decode().split("\0")[1:]
                self.logins.append((user, isinstance(conn, ssl.SSLSocket)))
                say("235 ok" if (self.users or {}).get(user) == password else "535 bad credentials")
            elif verb == "RCPT":
                to.append(line.split("<")[1].split(">")[0])
                say("250 ok")
            elif verb == "DATA" and self.refuse:
                say(self.refuse)
            elif verb == "DATA":
                say("354 go")
                data = b""
                while not data.endswith(b"\r\n.\r\n"):
                    data += lines.readline()
                self.messages.append(email.message_from_bytes(data[:-3], policy=email.policy.default))
                self.recipients.append(to)
                to = []
                say("250 queued")
            else:
                say("250 ok")

    def close(self):
        self.sock.close()
