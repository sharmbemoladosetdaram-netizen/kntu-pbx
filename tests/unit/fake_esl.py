"""A minimal FreeSWITCH event socket for the unit tests: real TCP, scripted `api` answers."""
import json
import socket
import threading


class FakeEsl:
    def __init__(self, password="secret", api=None):
        self.password, self.api = password, api or (lambda cmd: "+OK\n")
        self.commands, self.clients = [], []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.clients.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            conn.sendall(b"Content-Type: auth/request\n\n")
            buffer = b""
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buffer += chunk
                while b"\n\n" in buffer:
                    line, _, buffer = buffer.partition(b"\n\n")
                    self._answer(conn, line.decode())
        except OSError:
            pass

    def _answer(self, conn, line):
        if line.startswith("auth "):
            text = "+OK accepted" if line[5:] == self.password else "-ERR invalid"
            conn.sendall(f"Content-Type: command/reply\nReply-Text: {text}\n\n".encode())
        elif line.startswith("api "):
            self.commands.append(line[4:])
            body = self.api(line[4:]).encode()
            conn.sendall(b"Content-Type: api/response\nContent-Length: %d\n\n%s" % (len(body), body))
        else:
            conn.sendall(b"Content-Type: command/reply\nReply-Text: +OK\n\n")

    def event(self, event):
        body = json.dumps(event).encode()
        for conn in self.clients[:1]:                   # the first connection is the event stream
            conn.sendall(b"Content-Length: %d\nContent-Type: text/event-json\n\n%s" % (len(body), body))

    def drop(self):
        for conn in self.clients:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass                                  # the client had closed it already
            conn.close()
        self.clients = []

    def close(self):
        self.sock.close()
        self.drop()
