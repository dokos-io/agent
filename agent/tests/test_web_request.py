from __future__ import annotations

import unittest

from flask import Flask, jsonify, request

from agent.web import AgentRequest, application


class TestAgentRequest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.request_class = AgentRequest

        @app.route("/echo", methods=["POST"])
        def echo():
            return jsonify({"json": request.json})

        self.client = app.test_client()

    def test_application_uses_the_agent_request_class(self):
        self.assertIs(application.request_class, AgentRequest)

    def test_post_without_a_body_reads_as_none(self):
        response = self.client.post("/echo")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.get_json()["json"])

    def test_json_body_is_parsed(self):
        self.assertEqual(self.client.post("/echo", json={"a": 1}).get_json()["json"], {"a": 1})

    def test_invalid_json_is_still_refused(self):
        response = self.client.post("/echo", data="{", content_type="application/json")
        self.assertEqual(response.status_code, 400)
