"""Ways a page can try to use the network, shared by the F1 regression tests and evidence script.

Placeholders: {T4}/{T6} "host:port" of TCP listeners on 127.0.0.1 / [::1], {U4} "host:port" of a UDP listener. Nothing here
names an external host. ``{F}`` opens a new frame ``w`` whose built-ins the harness has not replaced.
"""
from __future__ import annotations

import socket
import threading
import time
from typing import Dict, List

DRAW = ("var c=document.querySelector('canvas').getContext('2d');c.fillStyle='#ff0000';c.fillRect(0,0,99,99);")
_F = "var f=document.createElement('iframe');document.body.appendChild(f);var w=f.contentWindow;"
_RTC = ("var p=new {W}.RTCPeerConnection({iceServers:[{urls:'%s',username:'u',credential:'x'}]});p.createDataChannel('x');"
        "p.createOffer().then(function(o){return p.setLocalDescription(o)});")
_LINK = "var l=document.createElement('link');l.rel='%s';l.href='http://{T4}/%s';document.head.appendChild(l);"
_SPEC = ("var s=document.createElement('script');s.type='speculationrules';s.text=JSON.stringify({%s:[{source:'list',"
         "urls:['http://{T4}/s'],eagerness:'immediate'}]});document.head.appendChild(s);")

VECTORS: Dict[str, str] = {
    "fetch": "fetch('http://{T4}/a').catch(function(){});",
    "fetch_ipv6": "{F}w.fetch('http://{T6}/a').catch(function(){});",
    "fetch_frame": "{F}w.fetch('http://{T4}/a').catch(function(){});",
    "fetch_frame_no_cors": "{F}w.fetch('http://{T4}/a',{mode:'no-cors',keepalive:true}).catch(function(){});",
    "fetch_https": "{F}w.fetch('https://{T4}/a').catch(function(){});",
    "fetch_localhost_name": "{F}w.fetch('http://localhost:{P4}/a').catch(function(){});",
    "xhr_frame": "{F}var x=new w.XMLHttpRequest();x.open('GET','http://{T4}/x');x.send();",
    "beacon_frame": "{F}w.navigator.sendBeacon('http://{T4}/b','x');",
    "eventsource_frame": "{F}new w.EventSource('http://{T4}/e');",
    "webtransport_frame": "{F}var q=new w.WebTransport('https://{U4}/');q.ready.catch(function(){});",
    "worker_frame": "{F}new w.Worker(w.URL.createObjectURL(new w.Blob([\"fetch('http://{T4}/w')\"])));",
    "service_worker": "{F}w.navigator.serviceWorker&&w.navigator.serviceWorker.register('http://{T4}/sw.js').catch(function(){});",
    "image": "new Image().src='http://{T4}/i.png';",
    "script": "var s=document.createElement('script');s.src='http://{T4}/s.js';document.head.appendChild(s);",
    "stylesheet": _LINK % ("stylesheet", "c.css"),
    "iframe": "var f=document.createElement('iframe');f.src='http://{T4}/f';document.body.appendChild(f);",
    "iframe_srcdoc": "var f=document.createElement('iframe');f.srcdoc='<img src=\"http://{T4}/sd\">';document.body.appendChild(f);",
    "media": "var v=document.createElement('video');v.src='http://{T4}/v.mp4';document.body.appendChild(v);",
    "font": "new FontFace('x','url(http://{T4}/f.woff)').load().catch(function(){});",
    "preconnect": _LINK % ("preconnect", ""),
    "dns_prefetch": _LINK % ("dns-prefetch", ""),
    "prefetch": _LINK % ("prefetch", "p"),
    "prerender_link": _LINK % ("prerender", "p"),
    "modulepreload": _LINK % ("modulepreload", "m.js"),
    "speculation_prerender": _SPEC % "prerender",
    "speculation_prefetch": _SPEC % "prefetch",
    "webrtc_direct_turn_tcp": "try{" + _RTC.replace("{W}", "window") % "turn:{T4}?transport=tcp" + "}catch(e){}",
    "webrtc_frame_turn_tcp": "{F}" + _RTC.replace("{W}", "w") % "turn:{T4}?transport=tcp",
    "webrtc_frame_turns_tls": "{F}" + _RTC.replace("{W}", "w") % "turns:{T4}?transport=tcp",
    "webrtc_frame_turn_tcp_ipv6": "{F}" + _RTC.replace("{W}", "w") % "turn:{T6}?transport=tcp",
    "webrtc_frame_stun_udp": "{F}" + _RTC.replace("{W}", "w") % "stun:{U4}",
    "webrtc_srcdoc_turn_tcp": ("window.go=function(w){" + _RTC.replace("{W}", "w") % "turn:{T4}?transport=tcp" + "};"
                               "var f=document.createElement('iframe');f.srcdoc='<script>parent.go(window)</scr'+'ipt>';"
                               "document.body.appendChild(f);"),
    "form_post": "var f=document.createElement('form');f.method='post';f.action='http://{T4}/p';document.body.appendChild(f);f.submit();",
    "navigation": "location.href='http://{T4}/n';",
    "meta_refresh": "var m=document.createElement('meta');m.httpEquiv='refresh';m.content='0;url=http://{T4}/r';document.head.appendChild(m);",
    "popup_frame": "{F}w.open('http://{T4}/o');",
    "anchor_ping": "var a=document.createElement('a');a.href='#x';a.ping='http://{T4}/ping';document.body.appendChild(a);a.click();",
}
# Separate: hangs the request on versions before the fix of S1. Used by evidence/f1/scripts/websocket_hang.py.
WEBSOCKET = "{F}new w.WebSocket('ws://{T4}/w');"


class Listeners:
    """TCP on both loopback families and UDP; counts every connection or datagram that arrives."""

    def __init__(self) -> None:
        self.hits: List[str] = []
        self._socks = []
        self.t4 = self._tcp(socket.AF_INET, "127.0.0.1", "tcp4")
        self.t6 = self._tcp(socket.AF_INET6, "::1", "tcp6")
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.bind(("127.0.0.1", 0))
        self._socks.append(u)
        self.u4 = u.getsockname()[1]
        threading.Thread(target=self._udp, args=(u,), daemon=True).start()

    def _tcp(self, family: int, host: str, label: str) -> int:
        s = socket.socket(family)
        s.bind((host, 0))
        s.listen(50)
        self._socks.append(s)
        threading.Thread(target=self._serve, args=(s, label), daemon=True).start()
        return s.getsockname()[1]

    def _serve(self, s: socket.socket, label: str) -> None:
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            self.hits.append(label)
            threading.Thread(target=self._answer, args=(c,), daemon=True).start()

    @staticmethod
    def _answer(c: socket.socket) -> None:
        try:
            c.settimeout(1)
            c.recv(2000)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\nok")
        except OSError:
            pass
        finally:
            c.close()

    def _udp(self, u: socket.socket) -> None:
        while True:
            try:
                u.recvfrom(4096)
            except ConnectionResetError:
                continue
            except OSError:
                return
            self.hits.append("udp4")

    def fill(self, code: str) -> str:
        return (code.replace("{F}", _F).replace("{T4}", "127.0.0.1:%d" % self.t4).replace("{T6}", "[::1]:%d" % self.t6)
                .replace("{U4}", "127.0.0.1:%d" % self.u4).replace("{P4}", str(self.t4)))

    def take(self, wait_s: float = 0.25) -> List[str]:
        time.sleep(wait_s)
        out, self.hits = self.hits, []
        return out

    def close(self) -> None:
        for s in self._socks:
            s.close()

    def __enter__(self) -> "Listeners":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
