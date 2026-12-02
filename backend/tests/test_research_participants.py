"""利用者の切り替え（研究者用。routers/research.py の /research/participants）。

本棚を持つ持ち主の一覧と、利用者を新しく加えること。合言葉がなければ使えないこと。
"""
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import routers.research as research_api
from database import Base, get_db
from models import Bookshelf, ShelfLayout
from shelf_period import PRESENT


class ResearchParticipantsTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)

        def db_dep():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app = FastAPI()
        app.include_router(research_api.router)
        app.dependency_overrides[get_db] = db_dep
        key = mock.patch.dict("os.environ", {"RESEARCH_KEY": "k"})
        key.start()
        self.addCleanup(key.stop)
        self.client = TestClient(app, headers={"X-Research-Key": "k"})
        self.anon = TestClient(app)

        with self.Session() as db:
            db.add_all([
                Bookshelf(participant_id="P00", scope_id="P00", name="本棚1", sort_order=0),
                Bookshelf(participant_id="P00", scope_id="P00-S2", name="試し", sort_order=1, is_trial=True),
            ])
            for i, scope in enumerate(["P00", "P00", "P00-S2", "P07", "P09-S3"]):
                db.add(ShelfLayout(participant_id=scope, period=PRESENT, isbn=f"978{i:010d}",
                                   shelf_index=0, x_pos=i))
            # 仮置き（答えを待つ推薦）は冊数に入れない
            db.add(ShelfLayout(participant_id="P00", period=PRESENT, isbn="9789999999999",
                               shelf_index=0, x_pos=9, provisional=True))
            db.commit()

    def test_lists_owners_with_shelves_and_books(self):
        res = self.client.get("/research/participants")
        self.assertEqual(res.status_code, 200)
        people = {p["participant_id"]: p for p in res.json()["participants"]}
        # P07 は本棚の表がない頃からの並びだけの人。P09-S3 は本棚の表にない2つ目の本棚なので数えない
        self.assertEqual(sorted(people), ["P00", "P07"])
        self.assertEqual(people["P00"]["book_count"], 3)
        self.assertEqual([(s["scope_id"], s["book_count"], s["is_trial"]) for s in people["P00"]["shelves"]],
                         [("P00", 2, False), ("P00-S2", 1, True)])
        self.assertEqual((people["P07"]["book_count"], people["P07"]["shelves"]), (1, []))

    def test_add_participant_creates_first_shelf(self):
        res = self.client.post("/research/participants", json={"participant_id": " p05 "})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["participant_id"], "P05")   # 大文字にそろえる
        with self.Session() as db:
            shelf = db.query(Bookshelf).filter(Bookshelf.participant_id == "P05").one()
        self.assertEqual(shelf.scope_id, "P05")
        ids = [p["participant_id"] for p in self.client.get("/research/participants").json()["participants"]]
        self.assertIn("P05", ids)

    def test_add_rejects_existing_and_bad_ids(self):
        self.assertEqual(self.client.post("/research/participants", json={"participant_id": "P00"}).status_code, 409)
        self.assertEqual(self.client.post("/research/participants", json={"participant_id": "p07"}).status_code, 409)
        self.assertEqual(self.client.post("/research/participants", json={"participant_id": "P01-S2"}).status_code, 400)
        self.assertEqual(self.client.post("/research/participants", json={"participant_id": "P 01"}).status_code, 400)
        self.assertEqual(self.client.post("/research/participants", json={"participant_id": ""}).status_code, 400)

    def test_requires_research_key(self):
        self.assertEqual(self.anon.get("/research/participants").status_code, 403)
        self.assertEqual(self.anon.post("/research/participants", json={"participant_id": "P05"}).status_code, 403)
        bad = self.anon.get("/research/participants", headers={"X-Research-Key": "x"})
        self.assertEqual(bad.status_code, 403)


if __name__ == "__main__":
    unittest.main()
