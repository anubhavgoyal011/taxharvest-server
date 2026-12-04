import json
import os
import unittest

from tests.helpers import PAN_HASH, lot, pan, payload, stock

os.environ["TH_ENV"] = "dev"
os.environ["TH_DEV_ENTITLEMENT_TOKEN"] = "dev-secret-123"

from fastapi.testclient import TestClient  # noqa: E402

from taxharvest_server.api.app import create_app  # noqa: E402
from taxharvest_server.api.schemas import PlanRequest  # noqa: E402
from taxharvest_server.api.settings import Settings  # noqa: E402

ORIGIN = "https://anubhavgoyal011.github.io"


def sample(pan_hash=None):
    return payload(pan(st=200_000, positions=[stock("p1", 800, lot("2026-09-01", 100, 1000))], pan_hash=pan_hash))


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(create_app(Settings()))

    def post(self, path, body, **headers):
        return self.client.post(path, content=json.dumps(body), headers={"Content-Type": "application/json", **headers})

    def test_healthz(self):
        r = self.client.get("/v1/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["rules_version"], "fy2026-27.r1")
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_teaser_is_masked(self):
        r = self.post("/v1/plans/teaser", sample())
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertNotIn("actions", body["pans"][0])
        self.assertNotIn("lot_states", body["pans"][0])
        self.assertEqual(body["household"]["combined_benefit_paise"] % 10000, 0)
        self.assertEqual(body["action_count"], 1)
        self.assertNotIn("lots", body["sample_action"])
        self.assertTrue(body["paywall"])

    def test_unknown_field_rejected_without_echo(self):
        body = sample()
        body["pans"][0]["positions"][0]["name"] = "HDFC Bank SECRET"
        r = self.post("/v1/plans/teaser", body)
        self.assertEqual(r.status_code, 422)
        self.assertNotIn("SECRET", r.text)

    def test_free_text_id_rejected(self):
        body = sample()
        body["pans"][0]["positions"][0]["id"] = "HDFCBANK"
        self.assertEqual(self.post("/v1/plans/teaser", body).status_code, 422)

    def test_lots_must_be_fifo(self):
        body = sample()
        body["pans"][0]["positions"][0]["lots"] = [lot("2026-09-01", 1, 1), lot("2026-01-01", 1, 1)]
        self.assertEqual(self.post("/v1/plans/teaser", body).status_code, 422)

    def test_full_requires_entitlement(self):
        r = self.post("/v1/plans/full", sample(PAN_HASH))
        self.assertEqual(r.status_code, 402)
        self.assertEqual(r.json()["code"], "ENTITLEMENT_REQUIRED")

    def test_full_with_dev_entitlement(self):
        r = self.post("/v1/plans/full", sample(PAN_HASH), **{"X-Dev-Entitlement": "dev-secret-123"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(r.json()["pans"][0]["actions"]), 1)

    def test_unlock_code_works_in_prod_but_short_codes_never_do(self):
        prod = TestClient(create_app(Settings(env="prod", dev_entitlement_token="dev-secret-123")))
        hdr = {"Content-Type": "application/json", "X-Dev-Entitlement": "dev-secret-123"}
        self.assertEqual(prod.post("/v1/plans/full", content=json.dumps(sample(PAN_HASH)), headers=hdr).status_code, 200)
        weak = TestClient(create_app(Settings(env="prod", dev_entitlement_token="short")))
        hdr["X-Dev-Entitlement"] = "short"
        self.assertEqual(weak.post("/v1/plans/full", content=json.dumps(sample(PAN_HASH)), headers=hdr).status_code, 402)
        self.assertEqual(prod.get("/docs").status_code, 404)

    def test_full_requires_pan_hash(self):
        r = self.post("/v1/plans/full", sample(), **{"X-Dev-Entitlement": "dev-secret-123"})
        self.assertEqual(r.json()["code"], "PAN_HASH_REQUIRED")

    def test_body_limit(self):
        app = create_app(Settings(max_body_bytes=200))
        r = TestClient(app).post("/v1/plans/teaser", content=json.dumps(sample()), headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)

    def test_rules_mismatch_is_409(self):
        body = sample()
        body["rules_version"] = "fy2026-27.r9"
        r = self.post("/v1/plans/teaser", body)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "RULES_VERSION_MISMATCH")

    def test_rate_limit(self):
        client = TestClient(create_app(Settings(teaser_per_hour_per_ip=2)))
        codes = [
            client.post("/v1/plans/teaser", content=json.dumps(sample()), headers={"Content-Type": "application/json"}).status_code
            for _ in range(3)
        ]
        self.assertEqual(codes, [200, 200, 429])

    def test_cors_allow_list(self):
        ok = self.client.options(
            "/v1/plans/teaser", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"}
        )
        self.assertEqual(ok.headers.get("access-control-allow-origin"), ORIGIN)
        bad = self.client.options(
            "/v1/plans/teaser", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}
        )
        self.assertIsNone(bad.headers.get("access-control-allow-origin"))


class PrivacyBySchemaTest(unittest.TestCase):
    """Every string field in the request must be an enum, a date, or a strict pattern."""

    def test_no_free_text_fields(self):
        schema = PlanRequest.model_json_schema()
        defs = schema.get("$defs", {})
        offenders = []

        def walk(node, path):
            if isinstance(node, dict):
                if "$ref" in node:
                    walk(defs[node["$ref"].split("/")[-1]], path)
                    return
                if node.get("type") == "string":
                    if not ("pattern" in node or "enum" in node or "const" in node or node.get("format") == "date"):
                        offenders.append(path)
                for k, v in node.items():
                    if k in ("properties",):
                        for name, sub in v.items():
                            walk(sub, f"{path}.{name}")
                    elif k in ("items", "anyOf", "allOf", "oneOf"):
                        walk(v, path)
            elif isinstance(node, list):
                for x in node:
                    walk(x, path)

        walk(schema, "$")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
