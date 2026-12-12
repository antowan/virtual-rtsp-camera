"""A fake ONVIF camera on loopback: a device service and a WS-Discovery responder.

It checks WS-Security password digests and, when asked, HTTP digest, and
records what it was asked, so tests see what the engine sent.
"""

from __future__ import annotations

import base64
import hashlib
import re
import socket
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from vcam.onvif_client import parse_xml

SOAP = "http://www.w3.org/2003/05/soap-envelope"
WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
REALM = "fake-camera"
NONCE = "a1b2c3d4"


@dataclass
class Profile:
    token: str
    name: str
    codec: str
    width: int
    height: int
    fps: int
    path: str
    media2_only: bool = False


AXIS_LIKE = [
    Profile("profile_1_h264", "main", "H264", 1920, 1080, 30, "/axis-media/media.amp?camera=1"),
    Profile("profile_2_h264", "sub", "H264", 640, 360, 15, "/axis-media/media.amp?res=640x360"),
    Profile("profile_3_h265", "main h265", "H265", 2560, 1440, 25, "/h265", media2_only=True),
]
HIK_LIKE = [
    Profile("Profile_1", "mainStream", "H264", 2688, 1520, 25, "/Streaming/Channels/101"),
    Profile("Profile_2", "subStream", "H264", 640, 480, 25, "/Streaming/Channels/102"),
    # Two profiles on one stream: the draft keeps it once.
    Profile("Profile_3", "mainStream", "H264", 640, 480, 25, "/Streaming/Channels/102"),
]


def _envelope(body: str, extra_ns: str = "") -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<s:Envelope xmlns:s="{SOAP}" xmlns:tt="http://www.onvif.org/ver10/schema" '
        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
        'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
        'xmlns:tr2="http://www.onvif.org/ver20/media/wsdl" '
        f'xmlns:ter="http://www.onvif.org/ver10/error"{extra_ns}>'
        f"<s:Body>{body}</s:Body></s:Envelope>"
    ).encode()


def fault(subcode: str, reason: str) -> bytes:
    return _envelope(
        "<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode>"
        f"<s:Value>{subcode}</s:Value></s:Subcode></s:Code>"
        f'<s:Reason><s:Text xml:lang="en">{reason}</s:Text></s:Reason></s:Fault>'
    )


@dataclass
class FakeCamera:
    username: str | None = "admin"
    password: str = "s3cret&<pw>"
    http_digest: bool = False
    media2: bool = True
    services: bool = True
    manufacturer: str = "AXIS"
    model: str = "P1375"
    profiles: list[Profile] = field(default_factory=lambda: list(AXIS_LIKE))
    rtsp_userinfo: bool = False
    raw: bytes | None = None
    calls: list[tuple[str, str]] = field(default_factory=list)
    bodies: list[bytes] = field(default_factory=list)

    def start(self) -> FakeCamera:
        camera = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                camera.bodies.append(body + self.headers.get("Authorization", "").encode())
                status, answer, headers = camera.answer(self.path, body, self.headers)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Type", "application/soap+xml")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def service(self) -> str:
        return f"{self.base}/onvif/device_service"

    def rtsp(self, path: str) -> str:
        userinfo = "admin:pw@" if self.rtsp_userinfo else ""
        return f"rtsp://{userinfo}127.0.0.1:8554{path}"

    # -- authentication ---------------------------------------------------------------

    def _wsse_ok(self, root: ET.Element) -> bool | None:
        token = root.find(f".//{{{WSSE}}}UsernameToken")
        if token is None:
            return None
        nonce = base64.b64decode(token.findtext(f"{{{WSSE}}}Nonce") or "")
        created = token.findtext(f"{{{WSU}}}Created") or ""
        expected = base64.b64encode(
            hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()
        ).decode()
        return (
            token.findtext(f"{{{WSSE}}}Username") == self.username
            and token.findtext(f"{{{WSSE}}}Password") == expected
        )

    def _http_digest_ok(self, header: str, path: str) -> bool:
        fields = dict(re.findall(r'(\w+)="?([^",]*)"?', header.removeprefix("Digest ")))
        ha1 = hashlib.md5(f"{self.username}:{REALM}:{self.password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"POST:{fields.get('uri', '')}".encode()).hexdigest()
        parts = [ha1, fields.get("nonce", ""), fields.get("nc", ""), fields.get("cnonce", "")]
        expected = hashlib.md5(":".join([*parts, fields.get("qop", ""), ha2]).encode()).hexdigest()
        return fields.get("username") == self.username and fields.get("response") == expected

    # -- answers ----------------------------------------------------------------------

    def answer(self, path: str, body: bytes, headers: Any) -> tuple[int, bytes, dict[str, str]]:
        if self.raw is not None:
            return 200, self.raw, {}
        # The fake reads requests as the client reads answers: no DTDs, so no entities.
        root = parse_xml(body)
        request = root.find(f"{{{SOAP}}}Body")
        assert request is not None and len(request)
        action = request[0].tag.rpartition("}")[2]
        wsse = self._wsse_ok(root)
        self.calls.append((action, "wsse" if wsse else "none"))
        if action == "GetSystemDateAndTime":
            return 200, self._clock(), {}
        if self.username is not None:
            if self.http_digest:
                header = headers.get("Authorization", "")
                if not header.startswith("Digest ") or not self._http_digest_ok(header, path):
                    challenge = f'Digest realm="{REALM}", nonce="{NONCE}", qop="auth"'
                    return 401, b"", {"WWW-Authenticate": challenge}
            elif not wsse:
                return 400, fault("ter:NotAuthorized", "Sender not authorized"), {}
        handler = getattr(self, f"_{action}", None)
        if handler is None:
            return 400, fault("ter:ActionNotSupported", f"{action} not supported"), {}
        return 200, handler(request[0]), {}

    def _clock(self) -> bytes:
        return _envelope(
            "<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime><tt:UTCDateTime>"
            "<tt:Time><tt:Hour>12</tt:Hour><tt:Minute>0</tt:Minute><tt:Second>0</tt:Second>"
            "</tt:Time><tt:Date><tt:Year>2026</tt:Year><tt:Month>12</tt:Month>"
            "<tt:Day>9</tt:Day></tt:Date></tt:UTCDateTime></tds:SystemDateAndTime>"
            "</tds:GetSystemDateAndTimeResponse>"
        )

    def _GetDeviceInformation(self, _request: ET.Element) -> bytes:
        return _envelope(
            "<tds:GetDeviceInformationResponse>"
            f"<tds:Manufacturer>{self.manufacturer}</tds:Manufacturer>"
            f"<tds:Model>{self.model}</tds:Model><tds:FirmwareVersion>10.12</tds:FirmwareVersion>"
            "<tds:SerialNumber>00408CDD5AB1</tds:SerialNumber><tds:HardwareId>7A1</tds:HardwareId>"
            "</tds:GetDeviceInformationResponse>"
        )

    def _GetServices(self, _request: ET.Element) -> bytes:
        if not self.services:
            return fault("ter:ActionNotSupported", "GetServices not supported")
        items = [("http://www.onvif.org/ver10/device/wsdl", "/onvif/device_service")]
        items.append(("http://www.onvif.org/ver10/media/wsdl", "/onvif/media_service"))
        if self.media2:
            items.append(("http://www.onvif.org/ver20/media/wsdl", "/onvif/media2_service"))
        services = "".join(
            f"<tds:Service><tds:Namespace>{ns}</tds:Namespace>"
            f"<tds:XAddr>{self.base}{path}</tds:XAddr><tds:Version><tt:Major>2</tt:Major>"
            "<tt:Minor>60</tt:Minor></tds:Version></tds:Service>"
            for ns, path in items
        )
        return _envelope(f"<tds:GetServicesResponse>{services}</tds:GetServicesResponse>")

    def _GetCapabilities(self, _request: ET.Element) -> bytes:
        return _envelope(
            "<tds:GetCapabilitiesResponse><tds:Capabilities><tt:Media>"
            f"<tt:XAddr>{self.base}/onvif/media_service</tt:XAddr>"
            "</tt:Media></tds:Capabilities></tds:GetCapabilitiesResponse>"
        )

    def _encoder(self, profile: Profile, tag: str) -> str:
        return (
            f'<{tag} token="enc_{profile.token}"><tt:Name>enc</tt:Name>'
            f"<tt:Encoding>{profile.codec}</tt:Encoding><tt:Resolution>"
            f"<tt:Width>{profile.width}</tt:Width><tt:Height>{profile.height}</tt:Height>"
            "</tt:Resolution><tt:RateControl>"
            f"<tt:FrameRateLimit>{profile.fps}</tt:FrameRateLimit>"
            f"<tt:BitrateLimit>4096</tt:BitrateLimit></tt:RateControl></{tag}>"
        )

    def _GetProfiles(self, request: ET.Element) -> bytes:
        if request.tag.startswith("{http://www.onvif.org/ver20/"):
            items = "".join(
                f'<tr2:Profiles token="{p.token}" fixed="true"><tr2:Name>{p.name}</tr2:Name>'
                f"<tr2:Configurations>{self._encoder(p, 'tr2:VideoEncoder')}</tr2:Configurations>"
                "</tr2:Profiles>"
                for p in self.profiles
            )
            # An audio-only profile has no video encoder and is skipped.
            items += '<tr2:Profiles token="audio"><tr2:Name>audio</tr2:Name></tr2:Profiles>'
            return _envelope(f"<tr2:GetProfilesResponse>{items}</tr2:GetProfilesResponse>")
        items = "".join(
            f'<trt:Profiles token="{p.token}" fixed="true"><tt:Name>{p.name}</tt:Name>'
            f"{self._encoder(p, 'tt:VideoEncoderConfiguration')}</trt:Profiles>"
            for p in self.profiles
            if not p.media2_only
        )
        return _envelope(f"<trt:GetProfilesResponse>{items}</trt:GetProfilesResponse>")

    def _GetStreamUri(self, request: ET.Element) -> bytes:
        token = next((el.text for el in request.iter() if el.tag.endswith("ProfileToken")), "")
        profile = next((p for p in self.profiles if p.token == token), None)
        if profile is None:
            return fault("ter:InvalidArgVal", "no such profile")
        url = self.rtsp(profile.path).replace("&", "&amp;")
        if request.tag.startswith("{http://www.onvif.org/ver20/"):
            return _envelope(
                f"<tr2:GetStreamUriResponse><tr2:Uri>{url}</tr2:Uri></tr2:GetStreamUriResponse>"
            )
        return _envelope(
            "<trt:GetStreamUriResponse><trt:MediaUri>"
            f"<tt:Uri>{url}</tt:Uri></trt:MediaUri></trt:GetStreamUriResponse>"
        )


PROBE_MATCH = """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" \
xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing" \
xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" \
xmlns:dn="http://www.onvif.org/ver10/network/wsdl" xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
<s:Header><a:RelatesTo>{relates}</a:RelatesTo></s:Header>
<s:Body><d:ProbeMatches><d:ProbeMatch>
<a:EndpointReference><a:Address>{endpoint}</a:Address></a:EndpointReference>
<d:Types>{types}</d:Types>
<d:Scopes>{scopes}</d:Scopes>
<d:XAddrs>{xaddrs}</d:XAddrs>
<d:MetadataVersion>1</d:MetadataVersion>
</d:ProbeMatch></d:ProbeMatches></s:Body></s:Envelope>"""


def probe_match(
    relates: str,
    *,
    endpoint: str = "urn:uuid:5f5a69c2-e0ae-504f-829b-00408cdd5ab1",
    types: str = "dn:NetworkVideoTransmitter tds:Device",
    scopes: str = (
        "onvif://www.onvif.org/type/video_encoder onvif://www.onvif.org/Profile/Streaming "
        "onvif://www.onvif.org/name/AXIS%20P1375 onvif://www.onvif.org/hardware/P1375 "
        "onvif://www.onvif.org/location/country/sweden"
    ),
    xaddrs: str = "http://[fe80::1]/onvif/device_service http://127.0.0.1/onvif/device_service",
) -> bytes:
    return PROBE_MATCH.format(
        relates=relates, endpoint=endpoint, types=types, scopes=scopes, xaddrs=xaddrs
    ).encode()


WINDOWS = {
    "endpoint": "urn:uuid:c125cb6a-364e-4769-a649-9ba0901f98ae",
    "types": "wsdp:Device pub:Computer",
    "scopes": "",
    "xaddrs": "http://boulaga:5357/c125cb6a-364e-4769-a649-9ba0901f98ae",
}


class Responder:
    """Answers each WS-Discovery probe on loopback with the given matches, in order.

    The first ``ignore`` probes get no answer, like a datagram lost on the way.
    """

    def __init__(self, *answers: dict[str, str], ignore: int = 0) -> None:
        self.answers = answers or ({},)
        self.ignore = ignore  # Probes to receive without answering, as if they were lost.
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.probes: list[bytes] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                data, source = self.sock.recvfrom(65535)
            except OSError:
                return
            self.probes.append(data)
            if len(self.probes) <= self.ignore:
                continue
            found = re.search(rb"<a:MessageID>([^<]+)</a:MessageID>", data)
            relates = found.group(1).decode() if found else ""
            for answer in self.answers:
                self.sock.sendto(probe_match(relates, **answer), source)

    def close(self) -> None:
        self.sock.close()
