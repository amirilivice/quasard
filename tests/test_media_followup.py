import time
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock

import tests.test_emby_suggest as existing
from alice_server.media_followup import MediaDialogue, MediaReference, selectors


class MediaFollowupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = existing.SuggestE2ETests()
        await self.f.asyncSetUp()
        self.addCleanup(self.f.tmp.cleanup)
        self.addAsyncCleanup(self.f.a.close)
        self.f.emby.execute = AsyncMock(wraps=self.f.real_execute)
        self.f.emby.session = AsyncMock(side_effect=RuntimeError("TV unavailable"))
        self.llm_calls = []
        def stream(*args, **kwargs):
            self.llm_calls.append(args)
            async def tokens():
                yield "LLM SHOULD NOT ANSWER"
            return tokens()
        self.f.s.svc.dialog.stream = stream
        self.f.s.cfg = self.f.s.svc.cfg
        self.f.s._last_female = False
        self.series = [{"Id":"scrubs", "Name":"Клиника", "Type":"Series", "OriginalTitle":"Scrubs"}]
        async def catalogue(method,path,**kwargs):
            self.assertEqual(method,"GET")
            if path == "/Users/u1/Items": return {"Items":self.series}
            if path == "/Users/u1/Items/scrubs": return self.series[0]
            if path == "/Shows/NextUp": return {"Items":[]}
            if path == "/Shows/scrubs/Episodes":
                return {"Items":[{"Id":"s11e09","Name":"Серия девятая","Type":"Episode","ParentIndexNumber":11,"IndexNumber":9}]}
            raise AssertionError(path)
        self.f.emby._request = AsyncMock(side_effect=catalogue)

    async def answer(self,text):
        self.f.s.spoken.clear()
        await self.f.answer(text)
        self.assertEqual(self.llm_calls,[])
        return self.f.said()

    def no_tv(self):
        self.f.emby.session.assert_not_awaited()
        self.f.emby.tv.ensure_emby.assert_not_awaited()
        self.f.emby.tv.restart_emby.assert_not_awaited()

    def reference(self,**changes):
        ref=MediaReference("scrubs","Клиника","u1","sess","find",False,time.time())
        self.f.a.media_dialogue.references["speaker"]=replace(ref,**changes)

    async def test_exact_asr_without_context_asks_then_oblique_title_reads_catalogue(self):
        self.f.a.store.remember_turn("speaker","Сколько сезонов у Клиники?","У Клиники нет 11 сезона")
        self.assertEqual(await self.answer("Одиннадцатый сезон девятую серию"),"Какого сериала?")
        self.f.emby._request.assert_not_awaited()
        self.f.emby.execute.assert_not_awaited()
        text=await self.answer("Клиники")
        self.assertIn("11 сезон",text)
        self.assertIn("9 серия",text)
        self.no_tv()
        command=self.f.emby.execute.await_args.args[0]
        self.assertEqual((command.action,command.season,command.episode),("find",11,9))

    async def test_real_previous_series_search_makes_trusted_read_context(self):
        await self.answer("найди сериал Клиника")
        ref=self.f.a.media_dialogue.references["speaker"]
        self.assertEqual((ref.series_id,ref.profile_id,ref.intent),("scrubs","u1","find"))
        text=await self.answer("Одиннадцатый сезон девятую серию")
        self.assertIn("11 сезон",text)
        self.no_tv()

    async def test_fresh_typed_play_intent_resolves_exact_id(self):
        self.reference(intent="play")
        text=await self.answer("Одиннадцатый сезон девятую серию")
        command=self.f.emby.execute.await_args.args[0]
        self.assertEqual((command.action,command.item_id,command.season,command.episode),("episode","scrubs",11,9))
        self.assertIn("сезон 11, серия 9",text)
        self.assertIn("не готов",text)

    async def test_actual_previous_play_request_is_preserved(self):
        await self.answer("включи сериал Клиника")
        self.assertEqual(self.f.a.media_dialogue.references["speaker"].intent,"play")
        await self.answer("11 сезон 9 серию")
        self.assertEqual(self.f.emby.execute.await_args.args[0].action,"episode")

    async def test_deny_play_survives_short_reply(self):
        self.reference(intent="play",deny_play=True)
        await self.answer("11 сезон 9 серию")
        self.assertEqual(self.f.emby.execute.await_args.args[0].action,"find")
        self.assertTrue(self.f.a.store.context("speaker")["require_explicit_play"])
        self.no_tv()

    async def test_explicit_search_overrides_previous_play(self):
        self.reference(intent="play")
        await self.answer("найди 11 сезон 9 серию")
        self.assertEqual(self.f.emby.execute.await_args.args[0].action,"find")
        self.no_tv()

    async def test_foreign_stale_wrong_profile_and_restart_context_are_rejected(self):
        for changes in ({"dialog":"foreign"},{"updated":time.time()-700},{"profile_id":"someone-else"}):
            with self.subTest(changes=changes):
                self.reference(**changes)
                self.assertEqual(await self.answer("11 сезон 9 серию"),"Какого сериала?")
        self.reference()
        self.f.a.media_dialogue=MediaDialogue()
        self.assertEqual(await self.answer("11 сезон 9 серию"),"Какого сериала?")
        self.f.emby.execute.assert_not_awaited()
        self.f.emby._request.assert_not_awaited()
        self.no_tv()

    async def test_other_device_context_is_not_reused(self):
        self.reference()
        self.f.a.media_dialogue.references["other"]=self.f.a.media_dialogue.references.pop("speaker")
        self.assertEqual(await self.answer("11 сезон 9 серию"),"Какого сериала?")
        self.f.emby._request.assert_not_awaited()

    async def test_ambiguous_series_does_not_create_reference(self):
        self.series.append({"Id":"other","Name":"Клиника","Type":"Series","ProductionYear":2020})
        await self.answer("найди сериал Клиника")
        self.assertNotIn("speaker",self.f.a.media_dialogue.references)
        self.f.emby._request.reset_mock()
        self.assertEqual(await self.answer("11 сезон 9 серию"),"Какого сериала?")
        self.f.emby._request.assert_not_awaited()
        self.no_tv()

    async def test_foreign_dialog_cannot_answer_pending_title(self):
        await self.answer("11 сезон 9 серию")
        self.assertIsNone(await self.f.a.media_dialogue.handle(self.f.a,"speaker","Клиники","other"))
        self.f.emby._request.assert_not_awaited()

    async def test_short_variants_and_false_positives(self):
        for text in ("11 сезон 9 серию","а одиннадцатый сезон девятую серию","сезон 11 серия 9","одиннадцатого сезона девятую серию"):
            with self.subTest(text=text): self.assertIsNotNone(selectors(text))
        for text in ("запиши заметку 11 сезон 9 серия","таймер на 11 минут","девятая симфония","какой сезон сейчас","сериал длился 11 сезонов"):
            with self.subTest(text=text): self.assertIsNone(selectors(text))

    async def test_pending_title_does_not_steal_note_command(self):
        await self.answer("11 сезон 9 серию")
        await self.answer("запиши заметку проверить чайник")
        self.f.emby._request.assert_not_awaited()
        self.assertTrue(self.f.a.store.items("speaker","note"))

    async def test_untyped_and_missing_dialog_references_are_rejected(self):
        self.f.a.media_dialogue.references["speaker"]={"title":"Клиника","intent":"play"}
        self.assertEqual(await self.answer("11 сезон 9 серию"),"Какого сериала?")
        self.f.emby._request.assert_not_awaited()
        self.reference()
        reply=await self.f.a.media_dialogue.handle(self.f.a,"speaker","11 сезон 9 серию",None)
        self.assertEqual(reply.text,"Какого сериала?")
        self.f.emby._request.assert_not_awaited()

    async def test_expired_pending_title_is_not_consumed(self):
        await self.answer("11 сезон 9 серию")
        pending=self.f.a.media_dialogue.pending["speaker"]
        self.f.a.media_dialogue.pending["speaker"]=replace(pending,updated=time.time()-700)
        self.assertIsNone(await self.f.a.media_dialogue.handle(self.f.a,"speaker","Клиники","sess"))
        self.f.emby._request.assert_not_awaited()

    async def test_short_negative_overrides_play_context(self):
        self.reference(intent="play")
        await self.answer("11 сезон 9 серию, но пока не включай")
        cmd=self.f.emby.execute.await_args.args[0]
        self.assertEqual((cmd.action,cmd.item_id),("find","scrubs"))
        self.no_tv()

    async def test_actual_denied_find_retains_constraint_in_short_followup(self):
        await self.answer("найди в эмби 11 сезон 9 серию клиники не включай")
        self.assertTrue(self.f.a.media_dialogue.references["speaker"].deny_play)
        await self.answer("одиннадцатый сезон девятую серию")
        self.assertEqual(self.f.emby.execute.await_args.args[0].action,"find")
        self.no_tv()

    async def test_repeated_short_play_keeps_confirmed_series(self):
        self.reference(intent="play")
        await self.answer("11 сезон 9 серию")
        await self.answer("одиннадцатый сезон девятую серию")
        self.assertEqual(self.f.emby.execute.await_count,2)
        self.assertEqual(self.f.emby.execute.await_args.args[0].item_id,"scrubs")

    async def test_reset_dialog_clears_reference(self):
        self.reference(intent="play")
        await self.answer("новый разговор")
        self.assertEqual(await self.answer("11 сезон 9 серию"),"Какого сериала?")
        self.f.emby._request.assert_not_awaited()

    async def test_bare_answer_is_not_series_title(self):
        for word in ("да", "нет", "дальше", "ещё"):
            self.assertEqual(await self.answer("11 сезон 9 серию"), "Какого сериала?")
            self.assertEqual(await self.answer(word), "Отменила.")

    async def test_explicit_series_selection_establishes_play_intent(self):
        await self.answer("найди сериал Клиника")
        await self.answer("включи первый")
        self.assertEqual(self.f.a.media_dialogue.references["speaker"].intent,"play")
        await self.answer("11 сезон 9 серию")
        self.assertEqual(self.f.emby.execute.await_args.args[0].action,"episode")
