"""意味づけの反映 API（routers/meanings.py）。サービスはシナリオの LLM・埋め込みに差し替える。"""
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.meanings as api
from graph.kg import scenario as sc
from graph.kg.meaning_service import MeaningService

from .base import KgTestCase

B = sc.BOOKS
H = {"X-Participant-Id": sc.USER}


class MeaningsApiTest(KgTestCase):
    def setUp(self):
        super().setUp()
        svc = MeaningService(self.repo, sc.ScenarioLLM(), sc.scenario_embedder(), settings=sc.scenario_settings())
        self.sid = sc.build(self.repo, svc)
        self._orig = api._service
        api._service = svc
        app = FastAPI()
        app.include_router(api.router)
        self.c = TestClient(app)

    def tearDown(self):
        api._service = self._orig
        super().tearDown()

    def post(self, path, body=None, headers=H, status=200):
        r = self.c.post(path, json=body or {}, headers=headers)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def get(self, path, headers=H, status=200):
        r = self.c.get(path, headers=headers)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def test_flow(self):
        ms = {m["kind"]: m for m in self.post("/meanings/extract", {"session_id": self.sid, "elapsed_ms": 10})["meanings"]}
        g = ms["group"]["meaning_id"]
        self.assertEqual(self.get(f"/meanings/{g}/confirmation")["text"], ms["group"]["text"])
        r = self.post(f"/meanings/{g}/confirm", {"checks": {b["isbn"]: True for b in ms["group"]["books"]},
                                                  "elapsed_ms": 1500})
        self.assertEqual((r["meaning"]["status"], r["unresolved"]), ("confirmed", []))
        ext = self.get(f"/meanings/{g}/extension")["extension"]
        self.assertEqual(ext["books"][0]["isbn"], B["旅をする木"])
        r = self.post(f"/meanings/{g}/extension", {"accepted": [B["旅をする木"]], "elapsed_ms": 900})
        self.assertEqual(r["results"][B["旅をする木"]], "accepted")

        e = ms["evocation"]["meaning_id"]
        r = self.post(f"/meanings/{e}/confirm", {"checks": {B["深夜特急"]: False}})
        self.assertEqual([b["isbn"] for b in r["unresolved"]], [B["深夜特急"]])
        opts = self.post(f"/meanings/{e}/books/{B['深夜特急']}/rephrase-options")["options"]
        r = self.post(f"/meanings/{e}/books/{B['深夜特急']}/resolve", {"option": "a", "text": opts[0]})
        self.assertEqual(r["new_meaning"]["status"], "confirmed")

        v = ms["value"]["meaning_id"]
        self.assertEqual(self.post(f"/meanings/{v}/confirm", {"applies": False})["meaning"]["status"], "rejected")
        nm = self.post("/meanings/no-meaning", {"session_id": self.sid, "isbns": [B["広辞苑"], B["夜と霧"]]})
        self.assertEqual(nm["kind"], "no_meaning")
        listed = self.get(f"/meanings?session_id={self.sid}")["meanings"]
        self.assertEqual(len(listed), 5)          # M1・M2・M3・言い直し・no_meaning

    def test_errors(self):
        ms = self.post("/meanings/extract", {"session_id": self.sid})["meanings"]
        mid = ms[0]["meaning_id"]
        other = {"X-Participant-Id": "P99"}
        self.get(f"/meanings/{mid}/confirmation", headers=other, status=404)            # ほかの本棚の意味づけ
        self.post("/meanings/extract", {"session_id": self.sid}, headers=other, status=404)
        self.post(f"/meanings/{mid}/books/{B['広辞苑']}/resolve", {"option": "z"}, status=400)
        self.post(f"/meanings/{mid}/confirm", {"checks": {"9780000000000": True}}, status=400)
        self.get("/meanings/no-such-id/confirmation", status=404)
        self.assertIsNone(self.get("/meanings/deferred")["extension"])
