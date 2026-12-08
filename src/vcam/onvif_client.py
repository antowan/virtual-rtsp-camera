"""The ONVIF lookup (capability ``onvif-discovery``, docs/input-catalog.md).

A device's identity and stream URLs, read with a few fixed SOAP calls rather
than a WSDL-based client: GetSystemDateAndTime, GetDeviceInformation,
GetServices (or GetCapabilities), then GetProfiles and GetStreamUri on the
Media2 service when the device has one, the Media service otherwise.

Answers come from the network: the XML parser refuses DTDs and entities, an
answer is read up to 1 MiB, each request has 5 s and the whole lookup 20 s,
redirects and proxies are not followed, and only ``http://`` and
``https://`` URLs are called. Credentials are used for the calls only: they
are neither stored, logged nor put in an error message, and returned URLs
carry no user info.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import ssl
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn
from urllib.parse import urlsplit, urlunsplit

REQUEST_TIMEOUT = 5.0
LOOKUP_TIMEOUT = 20.0
MAX_ANSWER = 1 << 20
MAX_PROFILES = 32
MAX_RENDITIONS = 16

NS = {
    "s": "http://www.w3.org/2003/05/soap-envelope",
    "tds": "http://www.onvif.org/ver10/device/wsdl",
    "trt": "http://www.onvif.org/ver10/media/wsdl",
    "tr2": "http://www.onvif.org/ver20/media/wsdl",
    "tt": "http://www.onvif.org/ver10/schema",
}
_WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
_WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
_DIGEST = (
    "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0"
    "#PasswordDigest"
)
_BASE64 = (
    "http://docs.oasis-open.org/wss/2004/01/oasis-200401-soap-message-security-1.0#Base64Binary"
)
# Fault subcodes that mean the credentials were missing or refused.
_AUTH_FAULTS = ("NotAuthorized", "FailedAuthentication", "InvalidSecurity", "SecurityToken")
_NAME_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")
_CODECS = {"h264": "h264", "h265": "h265", "hevc": "h265", "jpeg": "jpeg", "mpeg4": "mpeg4"}


class OnvifError(Exception):
    """A failed lookup: ``onvif_unreachable``, ``onvif_unauthorized`` or ``onvif_unsupported``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _RefuseDoctype(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str, system: str) -> None:
        raise ValueError("a DTD is refused")


def parse_xml(data: bytes) -> ET.Element:
    """Parse an answer from the network; DTDs, and so entities, are refused."""
    parser = ET.XMLParser(target=_RefuseDoctype())
    try:
        parser.feed(data)
        return parser.close()
    except ET.ParseError as exc:
        raise ValueError(f"malformed XML: {exc}") from None


def _x(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def without_userinfo(url: str) -> str:
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def _callable(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname) and len(url) <= 2048


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _tls() -> ssl.SSLContext:
    # Cameras serve self-signed certificates; the relay does not check them either.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class _Session:
    def __init__(self, username: str | None, password: str | None, timeout: float) -> None:
        self.username = username
        self.password = password or ""
        self.deadline = time.monotonic() + timeout
        self.offset = timedelta(0)
        self.digest: urllib.request.HTTPPasswordMgrWithDefaultRealm | None = None

    # -- transport ------------------------------------------------------------------

    def _envelope(self, body: str, auth: bool) -> bytes:
        header = ""
        if auth and self.username is not None:
            nonce = os.urandom(16)
            created = (datetime.now(UTC) + self.offset).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            digest = hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()
            header = (
                f'<s:Header><wsse:Security s:mustUnderstand="1" xmlns:wsse="{_WSSE}" '
                f'xmlns:wsu="{_WSU}"><wsse:UsernameToken>'
                f"<wsse:Username>{_x(self.username)}</wsse:Username>"
                f'<wsse:Password Type="{_DIGEST}">{base64.b64encode(digest).decode()}'
                "</wsse:Password>"
                f'<wsse:Nonce EncodingType="{_BASE64}">{base64.b64encode(nonce).decode()}'
                f"</wsse:Nonce><wsu:Created>{created}</wsu:Created>"
                "</wsse:UsernameToken></wsse:Security></s:Header>"
            )
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<s:Envelope xmlns:s="{NS["s"]}" xmlns:tds="{NS["tds"]}" '
            f'xmlns:trt="{NS["trt"]}" xmlns:tr2="{NS["tr2"]}" xmlns:tt="{NS["tt"]}">'
            f"{header}<s:Body>{body}</s:Body></s:Envelope>"
        ).encode()

    def _opener(self) -> urllib.request.OpenerDirector:
        handlers: list[urllib.request.BaseHandler] = [
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
            urllib.request.HTTPSHandler(context=_tls()),
        ]
        if self.digest is not None:
            handlers.append(urllib.request.HTTPDigestAuthHandler(self.digest))
        return urllib.request.build_opener(*handlers)

    def _post(self, url: str, data: bytes) -> tuple[int, bytes, str]:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise OnvifError("onvif_unreachable", "the device did not answer in time")
        request = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={"Content-Type": "application/soap+xml; charset=utf-8"},
        )
        try:
            with self._opener().open(request, timeout=min(REQUEST_TIMEOUT, left)) as answer:
                return answer.status, _read(answer), ""
        except urllib.error.HTTPError as exc:
            with exc:
                challenge = exc.headers.get("WWW-Authenticate", "") if exc.headers else ""
                return exc.code, _read(exc), challenge
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            raise OnvifError(
                "onvif_unreachable", f"cannot reach {without_userinfo(url)}: {reason}"
            ) from None

    def call(self, url: str, body: str, *, auth: bool = True) -> ET.Element:
        """One SOAP call; its Body, or :class:`OnvifError`. A SOAP fault is raised as ``_Fault``."""
        if not _callable(url):
            raise OnvifError("onvif_unsupported", "the device gave a URL that is not http(s)")
        if self.digest is not None and self.username is not None:
            self.digest.add_password(None, url, self.username, self.password)
        status, payload, challenge = self._post(url, self._envelope(body, auth))
        if (
            status == 401
            and auth
            and self.username is not None
            and self.digest is None
            and challenge.lower().startswith("digest")
        ):
            # The device asks for HTTP digest on top of, or instead of, WS-Security.
            self.digest = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            self.digest.add_password(None, url, self.username, self.password)
            status, payload, challenge = self._post(url, self._envelope(body, auth))
        if status in (401, 403):
            _unauthorized(self.username)
        try:
            root = parse_xml(payload)
        except ValueError:
            raise OnvifError(
                "onvif_unsupported",
                f"{without_userinfo(url)} answered HTTP {status} without a SOAP envelope",
            ) from None
        body_el = root.find("s:Body", NS)
        if root.tag != f"{{{NS['s']}}}Envelope" or body_el is None:
            raise OnvifError("onvif_unsupported", f"{without_userinfo(url)} is not a SOAP service")
        fault = body_el.find("s:Fault", NS)
        if fault is not None:
            codes = [e.text.strip() for e in fault.iter() if _local(e.tag) == "Value" and e.text]
            if any(marker in code for code in codes for marker in _AUTH_FAULTS):
                _unauthorized(self.username)
            raise _Fault(codes, fault.findtext(".//s:Text", default="", namespaces=NS)[:200])
        return body_el


class _Fault(Exception):
    def __init__(self, codes: list[str], reason: str) -> None:
        super().__init__(reason or ", ".join(codes))
        self.codes = codes


def _read(answer: Any) -> bytes:
    data = answer.read(MAX_ANSWER + 1)
    if len(data) > MAX_ANSWER:
        raise OnvifError("onvif_unsupported", "the device answered with more than 1 MiB")
    return bytes(data)


def _local(tag: str) -> str:
    return tag.rpartition("}")[2]


def _unauthorized(username: str | None) -> NoReturn:
    if username is None:
        raise OnvifError("onvif_unauthorized", "the device asks for a username and password")
    raise OnvifError("onvif_unauthorized", "the device refused the username or password")


def _text(element: ET.Element | None, path: str) -> str | None:
    if element is None:
        return None
    value = element.findtext(path, namespaces=NS)
    return value.strip() if value and value.strip() else None


def _int(value: str | None) -> int | None:
    try:
        return int(float(value)) if value is not None else None
    except ValueError:
        return None


# -- calls ----------------------------------------------------------------------------


def _clock(session: _Session, service: str) -> None:
    """Align WS-Security timestamps on the device's clock; its absence is not an error."""
    try:
        body = session.call(service, "<tds:GetSystemDateAndTime/>", auth=False)
    except _Fault:
        return
    except OnvifError as exc:
        # Some devices want credentials even for their clock, which the standard opens.
        if exc.code == "onvif_unauthorized":
            return
        raise
    utc = body.find(".//tt:UTCDateTime", NS)
    parts = [
        _int(_text(utc, f"tt:{path}"))
        for path in (
            "Date/tt:Year",
            "Date/tt:Month",
            "Date/tt:Day",
            "Time/tt:Hour",
            "Time/tt:Minute",
            "Time/tt:Second",
        )
    ]
    if None in parts:
        return
    try:
        device = datetime(*parts, tzinfo=UTC)  # type: ignore[arg-type,misc]
    except ValueError:
        return
    session.offset = device - datetime.now(UTC)


def _device(session: _Session, service: str) -> dict[str, str | None]:
    try:
        body = session.call(service, "<tds:GetDeviceInformation/>")
    except _Fault:
        return {"manufacturer": None, "model": None, "serial": None, "firmware": None}
    info = body.find("tds:GetDeviceInformationResponse", NS)
    return {
        "manufacturer": _text(info, "tds:Manufacturer"),
        "model": _text(info, "tds:Model"),
        "serial": _text(info, "tds:SerialNumber"),
        "firmware": _text(info, "tds:FirmwareVersion"),
    }


def _media_services(session: _Session, service: str) -> tuple[str | None, str | None]:
    """The Media and Media2 service URLs."""
    try:
        body = session.call(
            service,
            "<tds:GetServices><tds:IncludeCapability>false</tds:IncludeCapability>"
            "</tds:GetServices>",
        )
    except _Fault:
        body = None
    if body is not None:
        found = {
            _text(item, "tds:Namespace"): _text(item, "tds:XAddr")
            for item in body.iter(f"{{{NS['tds']}}}Service")
        }
        if found.get(NS["trt"]) or found.get(NS["tr2"]):
            return found.get(NS["trt"]), found.get(NS["tr2"])
    try:
        body = session.call(
            service,
            "<tds:GetCapabilities><tds:Category>Media</tds:Category></tds:GetCapabilities>",
        )
    except _Fault:
        return None, None
    return _text(body, ".//tt:Media/tt:XAddr"), None


def _profile(token: str | None, name: str | None, encoder: ET.Element | None) -> dict[str, Any]:
    codec = None
    if encoder is not None:
        codec = encoder.get("Encoding") or _text(encoder, "tt:Encoding")
    width = _int(_text(encoder, "tt:Resolution/tt:Width"))
    height = _int(_text(encoder, "tt:Resolution/tt:Height"))
    return {
        "token": token,
        "name": name,
        "codec": _CODECS.get((codec or "").lower(), (codec or "").lower() or None),
        "resolution": f"{width}x{height}" if width and height else None,
        "fps": _int(_text(encoder, "tt:RateControl/tt:FrameRateLimit")),
        "url": None,
    }


def _media2_profiles(session: _Session, media2: str) -> list[dict[str, Any]]:
    body = session.call(media2, "<tr2:GetProfiles><tr2:Type>All</tr2:Type></tr2:GetProfiles>")
    profiles = []
    for item in list(body.iter(f"{{{NS['tr2']}}}Profiles"))[:MAX_PROFILES]:
        encoder = item.find("tr2:Configurations/tr2:VideoEncoder", NS)
        if encoder is None:
            continue
        token = item.get("token")
        profile = _profile(token, _text(item, "tr2:Name"), encoder)
        try:
            uri = session.call(
                media2,
                "<tr2:GetStreamUri><tr2:Protocol>RTSP</tr2:Protocol>"
                f"<tr2:ProfileToken>{_x(token or '')}</tr2:ProfileToken></tr2:GetStreamUri>",
            )
        except _Fault:
            continue
        profile["url"] = _text(uri, ".//tr2:Uri")
        profiles.append(profile)
    return profiles


def _media1_profiles(session: _Session, media: str) -> list[dict[str, Any]]:
    body = session.call(media, "<trt:GetProfiles/>")
    profiles = []
    for item in list(body.iter(f"{{{NS['trt']}}}Profiles"))[:MAX_PROFILES]:
        encoder = item.find("tt:VideoEncoderConfiguration", NS)
        if encoder is None:
            continue
        token = item.get("token")
        profile = _profile(token, _text(item, "tt:Name"), encoder)
        try:
            uri = session.call(
                media,
                "<trt:GetStreamUri><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream>"
                "<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>"
                f"<trt:ProfileToken>{_x(token or '')}</trt:ProfileToken></trt:GetStreamUri>",
            )
        except _Fault:
            continue
        profile["url"] = _text(uri, ".//tt:Uri")
        profiles.append(profile)
    return profiles


def _pixels(profile: dict[str, Any]) -> int:
    width, _, height = (profile.get("resolution") or "0x0").partition("x")
    return int(width) * int(height)


def _rendition_name(profile: dict[str, Any], taken: set[str]) -> str:
    base = ""
    for candidate in (profile.get("name"), profile.get("token")):
        base = _NAME_CHARS.sub("-", candidate or "").strip("-._")[:64]
        if base:
            break
    base = base or "stream"
    name, number = base, 2
    while name in taken:
        name, number = f"{base}-{number}", number + 1
    taken.add(name)
    return name


def draft_input(
    service: str,
    uuid: str | None,
    device: dict[str, str | None],
    profiles: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """A saved input for ``POST /inputs`` without its ``id`` and ``auth``.

    The largest picture is the input's URL and the others are its renditions,
    named after their profiles. ``None`` when no profile has an RTSP URL.
    """
    usable = [p for p in profiles if (p.get("url") or "").startswith("rtsp://")]
    if not usable:
        return None
    main = max(usable, key=_pixels)
    taken: set[str] = set()
    renditions: list[dict[str, str]] = []
    urls = {main["url"]}
    for profile in usable:
        if profile["url"] in urls or len(renditions) >= MAX_RENDITIONS:
            continue
        urls.add(profile["url"])
        renditions.append({"name": _rendition_name(profile, taken), "url": profile["url"]})
    name = " ".join(v for v in (device.get("manufacturer"), device.get("model")) if v) or None
    return {
        "name": name[:128] if name else None,
        "url": main["url"],
        "renditions": renditions,
        "onvif": {"service": service, "uuid": uuid},
    }


def describe(
    service: str,
    username: str | None = None,
    password: str | None = None,
    *,
    uuid: str | None = None,
    timeout: float = LOOKUP_TIMEOUT,
) -> dict[str, Any]:
    """A device's identity, its video profiles with their stream URLs, and a draft input."""
    if not _callable(service) or without_userinfo(service) != service:
        raise OnvifError(
            "onvif_unsupported", "the service must be an http(s) URL without user info"
        )
    session = _Session(username, password, timeout)
    _clock(session, service)
    device = _device(session, service)
    media, media2 = _media_services(session, service)
    if media is None and media2 is None:
        raise OnvifError("onvif_unsupported", "the device has no media service")
    profiles: list[dict[str, Any]] | None = None
    if media2 is not None:
        try:
            profiles = _media2_profiles(session, media2)
        except _Fault:
            profiles = None
    if not profiles and media is not None:
        try:
            profiles = _media1_profiles(session, media)
        except _Fault as fault:
            raise OnvifError("onvif_unsupported", f"GetProfiles failed: {fault}") from None
    profiles = profiles or []
    for profile in profiles:
        if profile["url"] is not None:
            profile["url"] = without_userinfo(profile["url"])
    return {
        "device": device,
        "profiles": profiles,
        "input": draft_input(service, uuid, device, profiles),
    }


def reachable_service(host: str, *, timeout: float = REQUEST_TIMEOUT, port: int = 80) -> str | None:
    """The usual device service URL of ``host``, if a SOAP service answers there."""
    netloc = f"[{host}]" if ":" in host else host
    if port != 80:
        netloc = f"{netloc}:{port}"
    service = f"http://{netloc}/onvif/device_service"
    session = _Session(None, None, min(timeout, REQUEST_TIMEOUT))
    try:
        session.call(service, "<tds:GetSystemDateAndTime/>", auth=False)
    except _Fault:
        return service  # A fault is still an ONVIF answer.
    except OnvifError as exc:
        return service if exc.code == "onvif_unauthorized" else None
    return service
