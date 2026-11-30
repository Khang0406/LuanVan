"""Regression tests for Grafana redirect and session-cookie proxying."""

import unittest
from unittest.mock import Mock, patch

from flask import Flask

from app.ui.routes import _proxy_to_grafana


class GrafanaProxyTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, SECRET_KEY="grafana-proxy-test")

    def test_redirect_is_returned_to_browser_with_session_cookie(self):
        upstream = Mock(
            status_code=302,
            content=b"",
            headers={
                "Location": "http://localhost:3000/grafana/d/cluster-overview",
                "Set-Cookie": "grafana_session=session-value; Path=/grafana; HttpOnly",
                "Content-Type": "text/html",
            },
        )

        with self.app.test_request_context("/grafana/login", method="POST"), patch(
            "app.modules.monitoring.grafana.resolve_grafana_url",
            return_value="http://grafana:3000",
        ), patch("requests.request", return_value=upstream):
            response = _proxy_to_grafana("/grafana/login")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/grafana/d/cluster-overview")
        self.assertIn("grafana_session=session-value", response.headers["Set-Cookie"])

    def test_root_relative_redirect_is_rewritten_to_grafana_subpath(self):
        upstream = Mock(
            status_code=302,
            content=b"",
            headers={"Location": "/login", "Content-Type": "text/html"},
        )

        with self.app.test_request_context("/grafana/"), patch(
            "app.modules.monitoring.grafana.resolve_grafana_url",
            return_value="http://grafana:3000",
        ), patch("requests.request", return_value=upstream):
            response = _proxy_to_grafana("/grafana/")

        self.assertEqual(response.headers["Location"], "/grafana/login")

    def test_browser_origin_is_not_forwarded_to_grafana(self):
        upstream = Mock(
            status_code=200,
            content=b'{"results": {}}',
            headers={"Content-Type": "application/json"},
        )

        with self.app.test_request_context(
            "/grafana/api/ds/query",
            method="POST",
            headers={
                "Origin": "http://127.0.0.1:8000",
                "Referer": "http://127.0.0.1:8000/grafana/",
                "Content-Type": "application/json",
                "Cookie": "grafana_session=session-value",
            },
            data=b'{"queries": []}',
        ), patch(
            "app.modules.monitoring.grafana.resolve_grafana_url",
            return_value="http://grafana:3000",
        ), patch("requests.request", return_value=upstream) as request_mock:
            response = _proxy_to_grafana("/grafana/api/ds/query")

        forwarded = request_mock.call_args.kwargs["headers"]
        self.assertNotIn("Origin", forwarded)
        self.assertNotIn("Referer", forwarded)
        self.assertEqual(forwarded["Content-Type"], "application/json")
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
