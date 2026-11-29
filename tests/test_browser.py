import unittest

from power_socket.browser import BrowserAgent, BrowserEngine, BrowserError, BrowserPage, BrowserLink, BrowserSession, _MarkdownParser


class BrowserTests(unittest.TestCase):
    def test_title_is_separate_from_body_and_empty_link_label_is_safe(self):
        parser = _MarkdownParser("https://example.com/")
        parser.feed(
            "<html><head><title>Page title</title>"
            "<meta name='description' content='Useful description'></head>"
            "<body><a href='/go'></a><p>Body text</p></body></html>"
        )
        parser.close()
        self.assertEqual(" ".join(parser.title_parts), "Page title")
        self.assertNotIn("Page title", parser.markdown())
        self.assertIn("Body text", parser.markdown())
        self.assertEqual(parser.links[0].text, "Untitled link")
        self.assertEqual(parser.metadata["description"], "Useful description")

    def test_html_is_converted_to_markdown_and_links_are_indexed(self):
        parser = _MarkdownParser("https://example.com/base/")
        parser.feed("<html lang='en'><head><title>Example page</title><link rel='canonical' href='/canonical'></head><body><h1>Hello</h1><p>Read <a href='/docs'>the docs</a>.</p><img src='/img.png' alt='A diagram'><table><tr><th>Name</th><th>Value</th></tr><tr><td>CPU</td><td>Fast</td></tr></table><script>secret()</script></body></html>")
        parser.close()
        self.assertEqual(" ".join(parser.title_parts), "Example page")
        self.assertEqual(parser.metadata["language"], "en")
        self.assertEqual(parser.metadata["canonical_url"], "https://example.com/canonical")
        self.assertIn("# Hello", parser.markdown())
        self.assertIn("the docs [0]", parser.markdown())
        self.assertEqual(parser.links[0].url, "https://example.com/docs")
        self.assertIn("![A diagram](https://example.com/img.png)", parser.markdown())
        self.assertIn("Name", parser.markdown())
        self.assertIn("Fast", parser.markdown())
        self.assertNotIn("secret", parser.markdown())

    def test_private_destination_is_blocked(self):
        engine = BrowserEngine(resolver=lambda *args, **kwargs: [(None, None, None, None, ("127.0.0.1", 0))])
        with self.assertRaises(BrowserError):
            engine._resolve_public("internal.example")

    def test_embedded_credentials_and_nonstandard_ports_are_blocked(self):
        with self.assertRaises(BrowserError):
            BrowserEngine._parse_url("https://user:pass@example.com/")
        with self.assertRaises(BrowserError):
            BrowserEngine._parse_url("https://example.com:8443/")

    def test_only_http_schemes_are_supported(self):
        with self.assertRaises(BrowserError):
            BrowserEngine._parse_url("file:///etc/passwd")

    def test_agent_permission_blocks_model_fetch(self):
        agent = BrowserAgent(allow_model_to_internet=False)
        with self.assertRaises(BrowserError):
            agent.fetch("https://example.com")

    def test_browser_url_privacy_inspection_blocks_email_query(self):
        agent = BrowserAgent(allow_model_to_internet=True)
        with self.assertRaises(BrowserError):
            agent.fetch("https://example.com/search?email=person@example.com")

    def test_redirect_to_private_destination_is_blocked(self):
        engine = BrowserEngine(resolver=lambda *args, **kwargs: [(None, None, None, None, ("93.184.216.34", 0))])
        original = engine._request_once
        calls = {"count": 0}
        def redirect_once(url):
            calls["count"] += 1
            if calls["count"] == 1:
                return 302, "http://127.0.0.1/admin", "text/html", b""
            return original(url)
        engine._request_once = redirect_once
        with self.assertRaises(BrowserError):
            engine.fetch("https://example.com")

    def test_display_url_redacts_sensitive_query_parameters(self):
        url = "https://example.com/search?access_token=abcdef123456&lang=en&email=user@example.com"
        safe = BrowserEngine._sanitize_url_for_display(url)
        self.assertNotIn("abcdef123456", safe)
        self.assertNotIn("user@example.com", safe)
        self.assertIn("lang=en", safe)
        self.assertIn("%5BREDACTED%5D", safe)

    def test_model_page_header_redacts_final_url_query(self):
        page = BrowserPage(
            "https://example.com/", "https://example.com/final?access_token=secret987654",
            200, "Example", "Safe body", (), "text/html", 0.1,
        )
        output = BrowserAgent._give(page)
        self.assertNotIn("secret987654", output)
        self.assertIn("%5BREDACTED%5D", output)

    def test_private_link_target_is_kept_for_inspection_but_hidden_from_model(self):
        from unittest.mock import patch
        html = "<a href='/next?access_token=secret123456'>Continue</a>"
        engine = BrowserEngine()
        with patch.object(engine, "_request_once", return_value=(
            200, None, "text/html", html.encode("utf-8")
        )):
            page = engine.fetch("https://example.com/")
        self.assertIn("secret123456", page.links[0].url)
        model_text = BrowserAgent._give(page)
        self.assertNotIn("secret123456", model_text)
        self.assertIn("%5BREDACTED%5D", model_text)

    def test_advance_source_redacts_secret_link_query(self):
        page = BrowserPage(
            "https://example.com/", "https://example.com/",
            200, "Example", "Text", (), "text/html", 0.1,
            source='<a href="/next?token=secret123456">Next</a><select><option value="private-choice" selected>Secret label</option></select><button value=button-secret>Go</button>',
        )
        agent = BrowserAgent(True)
        agent.session.page = page
        source = agent.execute("/advance source")
        self.assertNotIn("secret123456", source)
        self.assertIn("%5BREDACTED%5D", source)
        self.assertNotIn("private-choice", source)
        self.assertNotIn("button-secret", source)
        self.assertNotIn("Secret label", source)

    def test_browser_agent_off_blocks_navigation_even_with_existing_page(self):
        page = BrowserPage(
            "https://example.com", "https://example.com", 200, "Example",
            "Hello", (BrowserLink(0, "Next", "https://example.com/next"),),
            "text/html", 0.1,
        )
        agent = BrowserAgent(False)
        agent.session.page = page
        with self.assertRaises(BrowserError):
            agent.execute("/click 0")
        self.assertEqual(agent.session.page.final_url, "https://example.com")

    def test_browser_limits_exposed_link_registry_and_metadata(self):
        from unittest.mock import patch
        html = "<html><head>" + "".join(
            f"<meta name='m{i}' content='v{i}'>" for i in range(100)
        ) + "</head><body>" + "".join(
            f"<a href='/p{i}'>Link {i}</a>" for i in range(240)
        ) + "</body></html>"
        engine = BrowserEngine(resolver=lambda *args, **kwargs: [
            (None, None, None, None, ("93.184.216.34", 0))
        ])
        with patch.object(engine, "_request_once", return_value=(
            200, None, "text/html; charset=utf-8", html.encode("utf-8")
        )):
            page = engine.fetch("https://example.com/")
        self.assertEqual(len(page.links), BrowserEngine.MAX_LINKS)
        self.assertLessEqual(len(page.metadata), BrowserEngine.MAX_METADATA_ITEMS + 1)
        self.assertEqual(page.metadata.get("links_truncated"), "true")

    def test_advanced_commands_are_inspection_only(self):
        page = BrowserPage("https://example.com", "https://example.com", 200,
                           "Example", "# Hello", (BrowserLink(0, "Docs", "https://example.com/docs"),),
                           "text/html", 0.1, source="<h1>Hello</h1>",
                           metadata={"description": "sample"}, dom_summary={"h1": 1})
        agent = BrowserAgent(True)
        agent.session.page = page
        self.assertIn("h1: 1", agent.execute("/advance dom"))
        self.assertIn("description: sample", agent.execute("/advance metadata"))
        self.assertIn("disabled", agent.execute("/advance console alert(1)"))
        agent.session.page = BrowserPage(
            "https://example.com", "https://example.com/view?token=secret123456",
            200, "Example", "# Hello", (), "text/html", 0.1,
            metadata={"description": "sample"},
        )
        self.assertNotIn("secret123456", agent.execute("/advance network"))
        self.assertNotIn("secret123456", agent.execute("/advance metadata"))
        agent.session.page = BrowserPage("https://example.com", "https://example.com", 200,
                                         "Example", "# Hello", (), "text/html", 0.1,
                                         source="<script>alert(1)</script><input value=\\\"secret\\\"><h1>safe</h1>")
        source = agent.execute("/advance source")
        self.assertNotIn("alert(1)", source)
        self.assertNotIn("secret", source)
        agent.session.page = page
        agent.session.engine.fetch = lambda url: page
        self.assertIn("Docs", agent.execute("/click 0"))


    def test_browser_session_expires_after_idle_timeout_and_cancels_engine(self):
        engine = BrowserEngine()
        session = BrowserSession(engine=engine, idle_timeout=10, max_lifetime=100)
        session.last_activity -= 11
        with self.assertRaisesRegex(BrowserError, "idle"):
            session.ensure_active()
        self.assertTrue(session.closed)
        self.assertTrue(engine._cancelled.is_set())
        self.assertIsNone(session.page)

    def test_browser_session_expires_at_maximum_lifetime(self):
        engine = BrowserEngine()
        session = BrowserSession(engine=engine, idle_timeout=100, max_lifetime=10)
        session.started_at -= 11
        with self.assertRaisesRegex(BrowserError, "maximum lifetime"):
            session.ensure_active()
        self.assertTrue(session.closed)
        self.assertTrue(engine._cancelled.is_set())

    def test_exit_is_idempotent_and_blocks_future_fetches(self):
        engine = BrowserEngine()
        agent = BrowserAgent(True, engine=engine)
        self.assertEqual(agent.execute("/Exit"), "Browser session ended.")
        self.assertEqual(agent.execute("/Exit"), "Browser session ended.")
        with self.assertRaisesRegex(BrowserError, "closed"):
            agent.execute("FETCH https://example.com")

    def test_engine_cancel_closes_active_connection_and_blocks_new_fetch(self):
        class FakeSocket:
            def __init__(self):
                self.shutdown_calls = []
            def shutdown(self, how):
                self.shutdown_calls.append(how)

        class FakeConnection:
            def __init__(self):
                self.sock = FakeSocket()
                self.closed = False
            def close(self):
                self.closed = True

        engine = BrowserEngine()
        connection = FakeConnection()
        engine._connections.add(connection)
        engine.cancel()
        self.assertTrue(connection.closed)
        self.assertEqual(connection.sock.shutdown_calls, [__import__("socket").SHUT_RDWR])
        with self.assertRaisesRegex(BrowserError, "cancelled"):
            engine.fetch("https://example.com")


    def test_dom_outline_is_bounded_and_redacts_form_values(self):
        parser = _MarkdownParser("https://example.com/")
        parser.feed(
            "<html><body><main id='content'><h1>Heading</h1>"
            "<form><input id='email' value='person@example.com'>"
            "<textarea>hidden form secret</textarea></form>"
            "<p>Visible text</p></main></body></html>"
        )
        parser.close()
        outline = "\n".join(parser.dom_outline)
        markdown = parser.markdown()
        self.assertIn('<main id="content">', outline)
        self.assertIn('"Heading"', outline)
        self.assertIn('"Visible text"', outline)
        self.assertNotIn("person@example.com", outline)
        self.assertNotIn("person@example.com", markdown)
        self.assertNotIn("hidden form secret", outline)
        self.assertNotIn("hidden form secret", markdown)

    def test_network_inspection_reports_request_metrics_and_redirects(self):
        from unittest.mock import patch
        engine = BrowserEngine()
        body = b"<html><title>Redirected</title><body>OK</body></html>"
        with patch.object(engine, "_request_once", side_effect=[
            (302, "/final", "text/html", b""),
            (200, None, "text/html; charset=utf-8", body),
        ]):
            page = engine.fetch("https://example.com/start")
        self.assertEqual(page.redirect_count, 1)
        self.assertEqual(page.response_bytes, len(body))
        agent = BrowserAgent(True, engine=engine)
        agent.session.page = page
        network = agent.execute("/advance network")
        self.assertIn("GET https://example.com/start", network)
        self.assertIn("Final URL: https://example.com/final", network)
        self.assertIn(f"Response bytes: {len(body)}", network)
        self.assertIn("Redirects: 1", network)


    def test_content_range_can_retrieve_text_after_initial_give(self):
        from unittest.mock import patch
        engine = BrowserEngine(max_markdown_chars=200_000)
        body = ("<html><body><p>" + ("x" * 100_000) + "</p></body></html>").encode()
        with patch.object(engine, "_request_once", return_value=(
            200, None, "text/html", body
        )):
            page = engine.fetch("https://example.com/")
        self.assertTrue(page.truncated)
        self.assertEqual(len(page.markdown), BrowserEngine.INITIAL_GIVE_CHARS)
        self.assertEqual(len(page.full_markdown), 100_000)
        agent = BrowserAgent(True, engine=engine)
        agent.session.page = page
        result = agent.execute("/advance content 80000 10000")
        self.assertIn("Content range 80000-90000 of 100000 characters:", result)
        self.assertIn("x" * 10000, result)

    def test_content_range_rejects_invalid_and_unbounded_requests(self):
        page = BrowserPage(
            "https://example.com", "https://example.com", 200, "Example",
            "abc", (), "text/html", 0.1, full_markdown="abc",
        )
        agent = BrowserAgent(True)
        agent.session.page = page
        with self.assertRaises(BrowserError):
            agent.execute("/advance content -1")
        with self.assertRaises(BrowserError):
            agent.execute("/advance content 10")
        result = agent.execute("/advance content 0 999999")
        self.assertIn("Content range 0-3 of 3 characters:", result)

if __name__ == "__main__":
    unittest.main()
