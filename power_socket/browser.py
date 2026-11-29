"""Text-first browser engine with DNS-pinned public destinations."""
from __future__ import annotations
import http.client
import ipaddress
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit


class BrowserError(RuntimeError):
    pass


@dataclass(frozen=True)
class BrowserLink:
    link_id: int
    text: str
    url: str


@dataclass(frozen=True)
class BrowserPage:
    requested_url: str
    final_url: str
    status: int
    title: str
    markdown: str
    links: tuple[BrowserLink, ...]
    content_type: str
    duration_seconds: float
    truncated: bool = False
    source: str = ""
    metadata: dict[str, str] = field(default_factory=dict)
    dom_summary: dict[str, int] = field(default_factory=dict)
    dom_outline: tuple[str, ...] = ()
    full_markdown: str = ""
    content_truncated: bool = False
    response_bytes: int = 0
    redirect_count: int = 0


class _MarkdownParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "textarea", "select", "option"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    MAX_DOM_NODES = 1000
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.parts: list[str] = []
        self.links: list[BrowserLink] = []
        self.skip_depth = 0
        self.title_active = False
        self.title_parts: list[str] = []
        self.anchor: tuple[int, list[str]] | None = None
        self.list_depth = 0
        self.pre = False
        self.metadata: dict[str, str] = {}
        self.dom_summary: dict[str, int] = {}
        self.dom_outline: list[str] = []
        self.dom_stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.dom_summary[tag] = self.dom_summary.get(tag, 0) + 1
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if len(self.dom_outline) < self.MAX_DOM_NODES:
            safe_attrs = []
            for key in ("id", "class", "role", "aria-label", "href", "src"):
                value = attrs.get(key)
                if not value:
                    continue
                if key in {"href", "src"}:
                    value = urljoin(self.base_url, value.strip())
                    if urlsplit(value).scheme not in {"http", "https"}:
                        continue
                    value = BrowserEngine._sanitize_url_for_display(value)
                safe_attrs.append(f'{key}="{str(value)[:120]}"')
            indent = "  " * min(len(self.dom_stack), 12)
            suffix = (" " + " ".join(safe_attrs)) if safe_attrs else ""
            self.dom_outline.append(f"{indent}<{tag}{suffix}>")
        if tag == "meta":
            key = attrs.get("name") or attrs.get("property")
            value = attrs.get("content")
            if key and value and len(self.metadata) < BrowserEngine.MAX_METADATA_ITEMS:
                normalized_key = key.strip().casefold()[:100]
                self.metadata[normalized_key] = value[:BrowserEngine.MAX_METADATA_VALUE]
        if tag == "html" and attrs.get("lang"):
            self.metadata["language"] = attrs["lang"][:80]
        if tag == "link" and attrs.get("rel", "").lower() == "canonical" and attrs.get("href"):
            self.metadata["canonical_url"] = urljoin(self.base_url, attrs["href"])
        if tag not in self.VOID:
            self.dom_stack.append(tag)
        if tag == "title":
            self.title_active = True
        if tag in {f"h{i}" for i in range(1, 7)}:
            self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in {"p", "div", "section", "article", "blockquote", "br", "hr"}:
            self.parts.append("\n\n")
        elif tag in {"ul", "ol"}:
            self.list_depth += 1
            self.parts.append("\n")
        elif tag == "li":
            self.parts.append("\n" + "  " * max(0, self.list_depth - 1) + "- ")
        elif tag == "tr":
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append(" | ")
        elif tag == "img" and attrs.get("alt"):
            image_url = urljoin(self.base_url, attrs.get("src", ""))
            if urlsplit(image_url).scheme in {"http", "https"}:
                safe_image_url = BrowserEngine._sanitize_url_for_display(image_url)
                self.parts.append(f"![{attrs['alt']}]({safe_image_url})")
        elif tag == "pre":
            self.pre = True
            self.parts.append("\n\n" + chr(96) * 3 + "\n")
        elif tag == "code" and not self.pre:
            self.parts.append(chr(96))
        elif tag in {"strong", "b"}:
            self.parts.append("**")
        elif tag in {"em", "i"}:
            self.parts.append("*")
        elif tag == "a" and attrs.get("href"):
            href = urljoin(self.base_url, attrs["href"].strip())
            parsed = urlsplit(href)
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                index = len(self.links)
                self.links.append(BrowserLink(index, "", href))
                self.anchor = (index, [])

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip_depth:
            self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag in self.dom_stack:
            index = len(self.dom_stack) - 1 - self.dom_stack[::-1].index(tag)
            del self.dom_stack[index:]
        if tag == "title":
            self.title_active = False
        if tag.startswith("h") and len(tag) == 2 and tag[1].isdigit() or tag in {"p", "div", "section", "article", "li", "tr"}:
            self.parts.append("\n")
        elif tag in {"ul", "ol"}:
            self.list_depth = max(0, self.list_depth - 1)
        elif tag == "pre":
            self.pre = False
            self.parts.append("\n" + chr(96) * 3 + "\n")
        elif tag == "code" and not self.pre:
            self.parts.append(chr(96))
        elif tag in {"strong", "b"}:
            self.parts.append("**")
        elif tag in {"em", "i"}:
            self.parts.append("*")
        elif tag == "a" and self.anchor:
            index, chunks = self.anchor
            old = self.links[index]
            label = " ".join("".join(chunks).split()) or "Untitled link"
            self.links[index] = BrowserLink(index, label, old.url)
            self.parts.append(f" [{index}]")
            self.anchor = None

    def handle_data(self, data):
        if self.skip_depth:
            return
        if self.title_active:
            self.title_parts.append(data)
            return
        if self.anchor:
            self.anchor[1].append(data)
        if data.strip() and len(self.dom_outline) < self.MAX_DOM_NODES:
            snippet = " ".join(data.split())[:200]
            self.dom_outline.append("  " * min(len(self.dom_stack), 12) + f'"{snippet}"')
        self.parts.append(data)

    def markdown(self):
        lines = [line.strip() for line in "".join(self.parts).replace("\r", "").splitlines()]
        output, blank = [], False
        for line in lines:
            if not line:
                if not blank:
                    output.append("")
                blank = True
            else:
                output.append(line)
                blank = False
        return "\n".join(output).strip()


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self.ip = ip
    def connect(self):
        self.sock = socket.create_connection((self.ip, self.port), self.timeout, self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, ip, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self.ip = ip
    def connect(self):
        raw = socket.create_connection((self.ip, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


class BrowserEngine:
    """HTTP(S) fetcher with DNS pinning, redirect checks, TLS verification and hard limits."""
    MAX_LINKS = 200
    MAX_METADATA_ITEMS = 80
    MAX_METADATA_VALUE = 1000
    MAX_SOURCE_CHARS = 40_000
    INITIAL_GIVE_CHARS = 80_000
    MAX_CONTENT_RANGE_CHARS = 20_000

    def __init__(self, timeout=8.0, max_bytes=1_000_000, max_redirects=5,
                 max_markdown_chars=200_000, resolver=socket.getaddrinfo):
        self.timeout = max(0.5, min(float(timeout), 20.0))
        self.max_bytes = max(1024, min(int(max_bytes), 5_000_000))
        self.max_redirects = max(0, min(int(max_redirects), 8))
        self.max_markdown_chars = max(1000, min(int(max_markdown_chars), 200_000))
        self.resolver = resolver
        self.tls = ssl.create_default_context()
        self._cancelled = threading.Event()
        self._connections: set[http.client.HTTPConnection] = set()
        self._connections_lock = threading.Lock()

    def _check_cancelled(self):
        if self._cancelled.is_set():
            raise BrowserError("Browser operation was cancelled.")

    def _register_connection(self, connection):
        with self._connections_lock:
            self._check_cancelled()
            self._connections.add(connection)

    def _unregister_connection(self, connection):
        with self._connections_lock:
            self._connections.discard(connection)

    def cancel(self):
        """Cancel in-flight requests and prevent this engine from starting new ones."""
        self._cancelled.set()
        with self._connections_lock:
            connections = tuple(self._connections)
        for connection in connections:
            try:
                if connection.sock is not None:
                    connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            finally:
                connection.close()

    @staticmethod
    def _sanitize_url_for_display(url):
        from urllib.parse import parse_qsl, urlencode
        try:
            parts = urlsplit(url)
            if parts.username or parts.password:
                return "[URL REDACTED: embedded credentials]"
            safe_query = []
            for key, value in parse_qsl(parts.query, keep_blank_values=True):
                if any(term in key.casefold() for term in (
                    "token", "secret", "password", "passwd", "api_key",
                    "apikey", "auth", "session", "email", "phone",
                )):
                    value = "[REDACTED]"
                safe_query.append((key[:100], value[:200]))
            return urlunsplit((
                parts.scheme, parts.netloc, parts.path[:2000],
                urlencode(safe_query)[:4000], "",
            ))[:6000]
        except (TypeError, ValueError):
            return "[URL REDACTED]"

    def _resolve_public(self, host):
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            try:
                records = self.resolver(host, None, type=socket.SOCK_STREAM)
                addresses = [ipaddress.ip_address(record[4][0]) for record in records]
            except (OSError, ValueError, IndexError) as exc:
                raise BrowserError(f"DNS lookup failed: {exc}") from exc
        if not addresses or any(not address.is_global for address in addresses):
            raise BrowserError("Blocked destination: host resolves to a non-public IP address.")
        return str(addresses[0])

    @staticmethod
    def _parse_url(url):
        parsed = urlsplit(url.strip())
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or not parsed.hostname:
            raise BrowserError("Only absolute HTTP and HTTPS URLs are supported.")
        if parsed.username or parsed.password:
            raise BrowserError("URLs containing embedded credentials are blocked.")
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise BrowserError("Invalid URL port.") from exc
        if port != (443 if scheme == "https" else 80):
            raise BrowserError("Only standard HTTP (80) and HTTPS (443) ports are allowed.")
        host = parsed.hostname.rstrip(".").lower()
        target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        normalized = urlunsplit((scheme, host, parsed.path or "/", parsed.query, ""))
        return normalized, scheme, host, port, target

    def _request_once(self, url):
        self._check_cancelled()
        normalized, scheme, host, port, target = self._parse_url(url)
        ip = self._resolve_public(host)
        self._check_cancelled()
        conn = (_PinnedHTTPSConnection(host, port, ip, self.timeout, self.tls)
                if scheme == "https" else _PinnedHTTPConnection(host, port, ip, self.timeout))
        self._register_connection(conn)
        host_header = f"[{host}]" if ":" in host else host
        try:
            self._check_cancelled()
            conn.request("GET", target, headers={
                "Host": host_header, "User-Agent": "PowerSocketBrowser/1.0",
                "Accept": "text/html,application/xhtml+xml;q=0.9,text/plain;q=0.5",
                "Accept-Encoding": "identity", "Connection": "close",
            })
            response = conn.getresponse()
            location = response.getheader("Location")
            content_type = response.getheader("Content-Type", "")
            content_encoding = response.getheader("Content-Encoding", "identity").lower()
            if content_encoding not in {"", "identity"}:
                raise BrowserError("Compressed responses are not supported by this bounded fetcher.")
            body = response.read(self.max_bytes + 1)
            self._check_cancelled()
            if len(body) > self.max_bytes:
                raise BrowserError("Response exceeded the configured byte limit.")
            return response.status, location, content_type, body
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise BrowserError(f"Fetch failed: {exc}") from exc
        finally:
            self._unregister_connection(conn)
            conn.close()

    def fetch(self, url):
        started = time.monotonic()
        current = url
        redirect_count = 0
        for redirect in range(self.max_redirects + 1):
            self._check_cancelled()
            status, location, content_type, body = self._request_once(current)
            if status in {301, 302, 303, 307, 308} and location:
                if redirect >= self.max_redirects:
                    raise BrowserError("Too many redirects.")
                current = urljoin(current, location)
                redirect_count += 1
                continue
            if status >= 400:
                raise BrowserError(f"Website returned HTTP {status}.")
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type not in {"text/html", "application/xhtml+xml"}:
                raise BrowserError(f"Unsupported content type: {media_type or 'unknown'}.")
            source = body.decode("utf-8", errors="replace")
            parser = _MarkdownParser(current)
            parser.feed(source)
            parser.close()
            markdown = parser.markdown()
            content_truncated = len(markdown) > self.max_markdown_chars
            full_markdown = markdown[:self.max_markdown_chars]
            initial_markdown = full_markdown[:self.INITIAL_GIVE_CHARS]
            truncated = len(full_markdown) > len(initial_markdown)
            # Keep the validated destination privately for authorized navigation.
            # Display formatting applies URL redaction separately in BrowserAgent._give.
            links = tuple(
                BrowserLink(item.link_id, item.text[:300], item.url)
                for item in parser.links[:self.MAX_LINKS]
            )
            metadata = {
                str(key)[:100]: str(value)[:self.MAX_METADATA_VALUE]
                for key, value in list(parser.metadata.items())[:self.MAX_METADATA_ITEMS]
            }
            if len(parser.links) > self.MAX_LINKS:
                metadata["links_truncated"] = "true"
            return BrowserPage(
                requested_url=url,
                final_url=current, status=status,
                title=" ".join("".join(parser.title_parts).split())[:500],
                markdown=initial_markdown,
                links=links, content_type=media_type,
                duration_seconds=time.monotonic() - started, truncated=truncated,
                source=source[:self.MAX_SOURCE_CHARS], metadata=metadata,
                dom_summary=dict(list(parser.dom_summary.items())[:200]),
                dom_outline=tuple(parser.dom_outline), full_markdown=full_markdown,
                content_truncated=content_truncated, response_bytes=len(body),
                redirect_count=redirect_count,
            )
        raise BrowserError("Redirect processing failed.")


@dataclass
class BrowserSession:
    engine: BrowserEngine = field(default_factory=BrowserEngine)
    page: BrowserPage | None = None
    closed: bool = False
    idle_timeout: float = 300.0
    max_lifetime: float = 1800.0
    started_at: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)

    def ensure_active(self):
        if self.closed:
            raise BrowserError("Browser session is closed.")
        now = time.monotonic()
        if now - self.started_at >= self.max_lifetime:
            self.exit()
            raise BrowserError("Browser session reached its maximum lifetime and was closed.")
        if now - self.last_activity >= self.idle_timeout:
            self.exit()
            raise BrowserError("Browser session expired after being idle and was closed.")
        self.last_activity = now

    def open(self, url):
        self.ensure_active()
        page = self.engine.fetch(url)
        self.ensure_active()
        self.page = page
        return self.page

    def click(self, link_id):
        self.ensure_active()
        if self.page is None:
            raise BrowserError("No active page.")
        if not isinstance(link_id, int) or link_id < 0 or link_id >= len(self.page.links):
            raise BrowserError("Invalid link ID for the current page.")
        return self.open(self.page.links[link_id].url)

    def exit(self):
        if self.closed:
            return
        self.closed = True
        self.page = None
        self.engine.cancel()


class BrowserAgent:
    """Agent-only command facade. It never executes shell commands or page JavaScript."""
    def __init__(self, allow_model_to_internet: bool, engine: BrowserEngine | None = None):
        self.allow_model_to_internet = bool(allow_model_to_internet)
        self.session = BrowserSession(engine or BrowserEngine())

    def fetch(self, url: str) -> str:
        if not self.allow_model_to_internet:
            raise BrowserError("Allow Model to Internet is OFF for this profile.")
        from .security.privacy_inspector import inspect_payload
        if inspect_payload({"browser_url": url}).blocked:
            raise BrowserError("Privacy Inspection blocked sensitive data in the browser URL.")
        page = self.session.open(url)
        return self._give(page)

    @staticmethod
    def _give(page: BrowserPage) -> str:
        links = "\n".join(
            f"[{item.link_id}] {item.text} — {BrowserEngine._sanitize_url_for_display(item.url)}"
            for item in page.links
        )
        return (
            f"URL: {BrowserEngine._sanitize_url_for_display(page.final_url)}\n"
            f"Title: {page.title}\nHTTP: {page.status}\n"
            f"Content-Type: {page.content_type}\n\n{page.markdown}\n\nLinks:\n{links}"
            + ("\n[More content available: use /advance content <offset> [length]]" if page.truncated else "")
            + ("\n[Page text also reached the configured storage limit]" if page.content_truncated else "")
        )

    def execute(self, command: str) -> str:
        if not isinstance(command, str) or not command.strip():
            raise BrowserError("Empty browser command.")
        parts = command.strip().split()
        verb = parts[0].lower()
        if verb == "/exit" and len(parts) == 1:
            self.session.exit()
            return "Browser session ended."
        self.session.ensure_active()
        if verb == "fetch" and len(parts) == 2:
            return self.fetch(parts[1])
        if verb == "input" and len(parts) == 1:
            return "INPUT: ready for the next browser command."
        if verb == "/click" and len(parts) == 2:
            if not self.allow_model_to_internet:
                raise BrowserError("Allow Model to Internet is OFF for this profile.")
            try:
                link_id = int(parts[1])
            except ValueError as exc:
                raise BrowserError("Link ID must be an integer.") from exc
            return self._give(self.session.click(link_id))
        if verb == "/advance":
            return self._advance(parts[1:])
        raise BrowserError("Unknown command. Supported: /click <link_id>, /advance <mode>, /Exit.")

    def _advance(self, args: list[str]) -> str:
        if not args or self.session.page is None:
            raise BrowserError("Open a page before using advanced inspection.")
        page = self.session.page
        mode = args[0].lower()
        if mode == "content" and len(args) in {2, 3}:
            try:
                start = int(args[1])
                length = int(args[2]) if len(args) == 3 else self.session.engine.MAX_CONTENT_RANGE_CHARS
            except ValueError as exc:
                raise BrowserError("Content range must use integer offsets: /advance content <offset> [length].") from exc
            if start < 0 or length < 1:
                raise BrowserError("Content offset must be non-negative and length must be positive.")
            length = min(length, self.session.engine.MAX_CONTENT_RANGE_CHARS)
            content = page.full_markdown or page.markdown
            if start >= len(content):
                raise BrowserError(f"Content offset is past the available text ({len(content)} characters).")
            end = min(start + length, len(content))
            suffix = "\\n[More content remains]" if end < len(content) else ""
            if page.content_truncated and end == len(content):
                suffix += "\\n[Original page text exceeded the configured storage limit]"
            return f"Content range {start}-{end} of {len(content)} characters:\\n" + content[start:end] + suffix
        if mode == "dom" and len(args) == 1:
            if page.dom_outline:
                output = "DOM outline (form values and unsafe attributes omitted):\n" + "\n".join(page.dom_outline)
                return output[:24_000] + ("\n[DOM outline truncated]" if len(output) > 24_000 else "")
            return "DOM tag counts:\n" + "\n".join(
                f"{tag}: {count}" for tag, count in sorted(page.dom_summary.items())
            )
        if mode == "network" and len(args) == 1:
            return (
                "Current browser request only (not an OS-wide network trace):\n"
                f"GET {BrowserEngine._sanitize_url_for_display(page.requested_url)}\n"
                f"Final URL: {BrowserEngine._sanitize_url_for_display(page.final_url)}\n"
                f"HTTP {page.status}\nContent-Type: {page.content_type}\n"
                f"Response bytes: {page.response_bytes}\nRedirects: {page.redirect_count}\n"
                f"Duration: {page.duration_seconds:.3f}s"
            )
        if mode == "source" and len(args) == 1:
            import re
            safe_source = re.sub(r"(?is)<script\b[^>]*>.*?</script\s*>", "<script>[content omitted]</script>", page.source)
            safe_source = re.sub(r"(?is)<style\b[^>]*>.*?</style\s*>", "<style>[content omitted]</style>", safe_source)
            safe_source = re.sub(r"(?is)<input\b[^>]*>", "<input [attributes redacted]>", safe_source)
            safe_source = re.sub(r"(?is)<textarea\b[^>]*>.*?</textarea\s*>", "<textarea>[content redacted]</textarea>", safe_source)
            safe_source = re.sub(r"(?is)<select\b[^>]*>.*?</select\s*>", "<select>[content redacted]</select>", safe_source)
            safe_source = re.sub(
                r'''(?is)\bvalue\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)''',
                'value="[redacted]"',
                safe_source,
            )
            safe_source = re.sub(r"(?is)\s+(selected|checked)(?=[\s>/])", " [state redacted]", safe_source)
            safe_source = re.sub(
                r'''(?is)\b(href|src|action)\s*=\s*(["'])(.*?)\2''',
                lambda match: f'{match.group(1)}="{BrowserEngine._sanitize_url_for_display(urljoin(page.final_url, match.group(3)))}"',
                safe_source,
            )
            safe_source = re.sub(
                r'''https?://[^\s"'<>]+''',
                lambda match: BrowserEngine._sanitize_url_for_display(match.group(0)),
                safe_source,
            )
            return safe_source[:12_000] + ("\n[Sanitized source truncated]" if len(safe_source) > 12_000 else "")
        if mode == "metadata" and len(args) == 1:
            lines = [
                f"Title: {page.title[:500]}",
                f"URL: {BrowserEngine._sanitize_url_for_display(page.final_url)}",
            ]
            for key, value in sorted(page.metadata.items())[:BrowserEngine.MAX_METADATA_ITEMS]:
                safe_value = str(value)[:BrowserEngine.MAX_METADATA_VALUE]
                if key.casefold() == "canonical_url":
                    safe_value = BrowserEngine._sanitize_url_for_display(safe_value)
                lines.append(f"{key[:100]}: {safe_value}")
            return "\n".join(lines)[:20_000]
        if mode == "console" and len(args) in {1, 2}:
            return "JavaScript execution is disabled. Power Socket does not execute website scripts."
        raise BrowserError("Usage: /advance dom|network|console|source|metadata [JavaScript command]")
