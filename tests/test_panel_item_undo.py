"""Short-lived completion receipts with a synthetic database and isolated sessions."""
import unittest
from unittest.mock import patch
import httpx
from tests import test_assistant_panel as panel


class ChecklistUndoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.p = panel.PanelTests()
        await self.p.asyncSetUp()
        self.addCleanup(self.p.tmp.cleanup)
        self.addAsyncCleanup(self.p.client.aclose)
        await self.p.pair()
        self.c = self.p.client
        self.store = self.p.a.store

    def add(self, kind="todo", title="Тестовая запись", device="acc:tester"):
        return self.store.add_item(device,kind,title)

    async def done(self, item, client=None, opt_in=True):
        return await (client or self.c).post("/assistant/item", json={
            "id":item,"action":"done",**({"want_undo":True} if opt_in else {})})

    def payload(self, response):
        self.assertEqual(response.status_code,200)
        value=response.json()["undo"]
        self.assertEqual(value["seconds"],90)
        return {k:value[k] for k in ("id","token")}

    async def undo(self,payload,client=None,**kwargs):
        return await (client or self.c).post("/assistant/item/undo",json=payload,**kwargs)

    async def new_session(self, user, password):
        c=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.p.app),base_url="http://assistant.local")
        self.addAsyncCleanup(c.aclose)
        self.assertEqual((await c.post("/assistant/login",json={"username":user,"password":password})).status_code,200)
        return c

    async def ids(self):
        r=await self.c.get("/assistant/data")
        self.assertEqual(r.status_code,200)
        return [i["id"] for i in r.json()["items"]]

    async def test_roundtrip_exact_item_and_generation(self):
        for kind in ("shopping","todo"):
            item=self.add(kind)
            receipt=self.payload(await self.done(item))
            self.assertNotIn(item,await self.ids())
            self.assertEqual((await self.undo(receipt)).json(),{"ok":True})
            self.assertIn(item,await self.ids())
            next_token=self.payload(await self.done(item))
            self.assertNotEqual(next_token["token"],receipt["token"])
            self.assertEqual((await self.undo(receipt)).status_code,409)
            self.assertNotIn(item,await self.ids())
            self.assertEqual((await self.undo(next_token)).status_code,200)

    async def test_legacy_and_note_response_unchanged(self):
        item=self.add()
        self.assertEqual((await self.done(item,opt_in=False)).json(),{"ok":True})
        self.assertEqual((await self.done(item)).json(),{"ok":True})
        note=self.add("note")
        self.assertEqual((await self.done(note)).json(),{"ok":True})

    async def test_other_account_same_account_other_session_and_origin(self):
        item=self.add()
        receipt=self.payload(await self.done(item))
        self.assertEqual((await self.c.post("/assistant/users",json={"username":"second","password":"testingpass"})).status_code,200)
        different=await self.new_session("second","testingpass")
        same=await self.new_session("tester","secret123")
        self.assertEqual((await self.undo(receipt,different)).status_code,409)
        self.assertEqual((await self.undo(receipt,same)).status_code,409)
        self.assertEqual((await self.undo(receipt,headers={"Origin":"https://other.example"})).status_code,403)
        self.assertNotIn(item,await self.ids())
        self.assertEqual((await self.undo(receipt)).status_code,200)

    async def test_expired_receipt_does_not_change_item(self):
        item=self.add()
        receipt=self.payload(await self.done(item))
        with patch.object(panel.assistant_panel,"_ITEM_UNDO_TTL",-1):
            second=self.add()
            value=(await self.done(second)).json()["undo"]
        self.assertEqual((await self.undo({"id":second,"token":value["token"]})).status_code,409)
        self.assertNotIn(second,await self.ids())
        self.assertEqual((await self.undo(receipt)).status_code,200)

    async def test_deleted_id_not_restored_even_when_reused(self):
        item=self.add()
        receipt=self.payload(await self.done(item))
        # Simulate deletion by the existing voice/store path. SQLite reuses the largest id.
        self.store.change_item(self.p.device(),item,delete=True)
        other=self.add(title="Независимый объект")
        self.assertEqual(item,other)
        self.assertEqual((await self.done(other,opt_in=False)).json(),{"ok":True})
        self.assertEqual((await self.undo(receipt)).status_code,409)
        self.assertNotIn(other,await self.ids())

    async def test_wrong_id_token_and_unauthed(self):
        item=self.add()
        receipt=self.payload(await self.done(item))
        self.assertEqual((await self.undo(dict(receipt,id=True))).status_code,422)
        self.assertEqual((await self.undo(dict(receipt,token="forged"))).status_code,422)
        self.assertEqual((await self.undo(dict(receipt,id=item+1))).status_code,409)
        self.assertEqual((await self.undo(dict(receipt,token="a"*32))).status_code,409)
        anon=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.p.app),base_url="http://assistant.local")
        self.addAsyncCleanup(anon.aclose)
        self.assertEqual((await self.undo(receipt,anon)).status_code,401)
        self.assertNotIn(item,await self.ids())
