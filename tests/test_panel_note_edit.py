"""Офлайн-приёмка безопасного редактирования заметок через панель."""
import asyncio
import hashlib
import tempfile
import time
import unittest
from types import SimpleNamespace
import httpx
from fastapi import FastAPI
from alice_server.assistant import Assistant
from alice_server.assistant_panel import router
from alice_server.config import Config

class NoteEditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg=Config()
        cfg.server.data_dir=tmp.name
        cfg.memory.enabled=False
        self.a=Assistant(SimpleNamespace(cfg=cfg,connections={}))
        self.addCleanup(self.a.store.db.close)
        self.app=FastAPI()
        self.app.include_router(router(self.a))
        self.owner=await self.signin("first")
        self.other=await self.signin("second")
        self.note_id=self.a.store.add_item("acc:first","note","Заметка","Длинное тело <b>текст</b>")
        self.todo_id=self.a.store.add_item("acc:first","todo","покупки")
        self.payload={"id":self.note_id,"revision":(await self.read())["revision"],"title":"Новая тема","value":"Новый текст\nЕще строка"}

    async def signin(self, user):
        salt="ab"*16
        digest=hashlib.pbkdf2_hmac("sha256",b"fake-pass-123",bytes.fromhex(salt),200_000).hex()
        with self.a.store.db:
            self.a.store.db.execute("INSERT INTO accounts(username,pass_hash,role,email,created) VALUES(?,?,?,?,?)",
                                    (user,salt+"$"+digest,"user","",time.time()))
        c=self.client()
        self.assertEqual((await c.post("/assistant/login",json={"username":user,"password":"fake-pass-123"})).status_code,200)
        return c

    def client(self):
        c=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url="http://panel.local")
        self.addAsyncCleanup(c.aclose)
        return c

    async def read(self):
        r=await self.owner.get("/assistant/data")
        self.assertEqual(r.status_code,200,r.text)
        self.assertNotIn("revision",next((x for x in r.json()["items"] if x["kind"]=="todo"),{}))
        return next(x for x in r.json()["items"] if x["id"]==self.note_id)

    async def save(self, body=None, client=None, **kw):
        return await (client or self.owner).post("/assistant/note/edit",json=self.payload if body is None else body,**kw)

    async def test_updates_both_fields_and_preserves_identity(self):
        before=await self.read()
        out=await self.save()
        self.assertEqual(out.status_code,200,out.text)
        after=await self.read()
        for key in ("id","kind","created","done"):
            self.assertEqual(after[key],before[key])
        self.assertEqual(after["title"],self.payload["title"])
        self.assertEqual(after["value"],self.payload["value"])
        self.assertNotEqual(before["revision"],after["revision"])
        self.assertEqual(out.json()["revision"],after["revision"])

    async def test_legacy_title_only_stays_title_only(self):
        self.note_id=self.a.store.add_item("acc:first","note","Голосовая запись")
        before=await self.read()
        r=await self.save({"id":self.note_id,"revision":before["revision"],"title":"Правка старой записи","value":""})
        self.assertEqual(r.status_code,200)
        after=await self.read()
        self.assertEqual((after["title"],after["value"]),("Правка старой записи",""))

    async def test_rejects_stale_snapshot_after_voice_change(self):
        with self.a.store.db:
            self.a.store.db.execute("UPDATE items SET title='Дополнено голосом' WHERE id=?",(self.note_id,))
        r=await self.save()
        self.assertEqual(r.status_code,409)
        self.assertEqual((await self.read())["title"],"Дополнено голосом")
        self.assertNotIn("Длинное тело",r.text)

    async def test_two_saves_on_same_snapshot_one_succeeds(self):
        r1,r2=await asyncio.gather(self.save(),self.save({**self.payload,"title":"Правка другого клиента"}))
        self.assertEqual(sorted([r1.status_code,r2.status_code]),[200,409])

    async def test_existing_auth_and_type_boundaries(self):
        before=await self.read()
        self.assertEqual((await self.save(client=self.client())).status_code,401)
        self.assertEqual((await self.save(client=self.other)).status_code,404)
        self.assertEqual((await self.save({**self.payload,"id":self.todo_id})).status_code,404)
        self.assertEqual((await self.save(headers={"Origin":"http://elsewhere.test"})).status_code,403)
        self.assertEqual(await self.read(),before)

    async def test_rejects_malformed_without_write(self):
        before=await self.read()
        for key,value in (("id",True),("id",0),("id",2**63),("revision","0"),("title","  "),("title","x"*1001),
                          ("value",123),("value","x"*4001)):
            self.assertEqual((await self.save({**self.payload,key:value})).status_code,422,(key,value))
        self.assertEqual((await self.save(["not an object"])).status_code,422)
        self.assertEqual(await self.read(),before)
