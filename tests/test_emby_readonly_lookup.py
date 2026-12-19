"""Conversational episode lookup, mocked catalog and no playback."""
import unittest
from unittest.mock import AsyncMock
from alice_server.emby_commands import episode_read_only_request, match
from tests import test_emby_want_play as previous


FORMS=(
 "Найди девятую серию одиннадцатого сезона Клиники, только не включай",
 "Найди мне пожалуйста в Эмби девятую серию одиннадцатого сезона Клиники",
 "Найди в Эмби девятую серию одиннадцатого сезона Клиники, но на телевизоре не включай",
 "Не включай, просто найди 9 серию 11 сезона Клиники в Emby",
 "Покажи мне девятую серию одиннадцатого сезона Клиники в Emby без запуска",
 "Найди 9 серию 11 сезона Клиники, без запуска телевизора",
 "Только проверь, есть ли 9 серия 11 сезона Клиники в Emby, не включай",
 "Найди на Эмби девятую серию одиннадцатого сезона сериала Клиника",
 "Алиса, не запускай, просто найди в Emby девятую серию одиннадцатого сезона Клиники",
)


class ParseTests(unittest.TestCase):
 def test_find_and_no_play_in_different_word_order(self):
  for phrase in FORMS:
   with self.subTest(phrase=phrase):
    c=episode_read_only_request(phrase)
    self.assertIsNotNone(c)
    self.assertEqual((c.action,c.season,c.episode),("find_readonly",11,9))
    self.assertIn(c.title,{"клиники","клинику","клиника"})

 def test_words_that_form_title_are_not_stripped(self):
  c=episode_read_only_request("Найди мне в Emby Только ты 11 сезон 9 серию")
  self.assertEqual((c.title,c.season,c.episode),("только ты",11,9))

 def test_no_hijacking_plain_play_lookup_notes_and_incomplete(self):
  for phrase in ("Включи Клинику 11 сезон 9 серию",
     "Включи Клинику 11 сезон 9 серию, а пока не включай",
     "Найди Клинику 11 сезон 9 серию",
     "Найди девятую серию из одиннадцатого сезона Клиники, но не включай",
     "Запиши заметку найди 9 серию 11 сезона Клиники и не включай",
     "Найди мне в Emby Клинику, но не включай",
     "Найди мне 9 серию 11 сезона Клиники",
     "Найди мне в Emby 9 серию 11 сезона Клиники и включи её",
     "Пока не включай телевизор"):
   with self.subTest(phrase=phrase):self.assertIsNone(episode_read_only_request(phrase))
  self.assertEqual(match("Включи Клинику 11 сезон 9 серию").action,"episode")
  self.assertEqual(match("Найди Клинику 11 сезон 9 серию").action,"find")


class ReadOnlyTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  old=previous.WantPlayE2ETests()
  await old.asyncSetUp()
  self.addCleanup(old.temp.cleanup)
  self.addCleanup(old.fixture.tmp.cleanup)
  self.addAsyncCleanup(old.fixture.a.close)
  self.fx=old.fixture;self.emby=old.emby
  self.series=[{"Id":"series","Type":"Series","Name":"Клиника"}]
  self.episodes=[{"Id":"correct","Type":"Episode","ParentIndexNumber":11,"IndexNumber":9}]
  self.total=1
  async def request(method,path,**kwargs):
   self.assertEqual(method,"GET")
   if path=="/Users/tv/Items":return {"Items":self.series}
   self.assertEqual(path,"/Shows/series/Episodes")
   self.assertEqual(kwargs["params"]["Season"],11)
   return {"Items":self.episodes,"TotalRecordCount":self.total}
  self.emby._request=AsyncMock(side_effect=request)
  self.emby.last_series={"Id":"other-series"};self.emby.last_choices=[]
  self.fx.a.store.set_setting("speaker","last_domain","music")

 async def say(self,phrase=FORMS[0]):
  self.fx.s.spoken.clear()
  await self.fx.answer(phrase)
  self.emby.tv.ensure_emby.assert_not_called()
  self.emby.tv.restart_emby.assert_not_called()
  self.assertEqual(self.fx.a.store.setting("speaker","last_domain"),"music")
  self.assertEqual(self.emby.last_series,{"Id":"other-series"})
  self.assertEqual(self.emby.last_choices,[])
  return self.fx.said()

 async def test_real_route_denial_and_lookup(self):
  for phrase in FORMS:
   with self.subTest(phrase=phrase):
    self.fx.a.store.set_context("speaker",pending="emby_episode",title="другой",dialog="sess")
    self.fx.a.media_dialogue.remember("speaker","sess",{"Id":"other","Name":"Другая","UserId":"tv","Type":"Series"},
                                     match("Включи Клинику 11 сезон 9 серию"))
    self.assertIn("9 серия 11 сезона",await self.say(phrase))
    self.assertFalse(self.fx.a.store.context("speaker").get("pending"))
    self.assertNotIn("speaker",self.fx.a.media_dialogue.references)

 async def test_contradictory_play_does_nothing(self):
  self.assertIn("ничего не меняю",await self.say("Включи Клинику 11 сезон 9 серию, а пока не включай"))
  self.emby._request.assert_not_called()

 async def test_refuses_partial_or_similar_catalogue(self):
  self.series=[{"Id":"wrong","Type":"Series","Name":"Другая клиника"}]
  self.assertIn("не нашлось сериала",await self.say())
  self.series=[{"Id":"series","Type":"Series","Name":"Клиника"}]
  self.total=3
  self.assertIn("не удалось проверить", (await self.say()).lower())

 async def test_variants_and_missing_placeholders(self):
  self.episodes.append(dict(self.episodes[0], Id="other-copy"))
  self.total=2
  self.assertIn("в нескольких вариантах",await self.say())
  self.episodes=[dict(x,IsPlaceHolder=True) for x in self.episodes]
  self.assertNotIn("В каталоге Emby есть",await self.say())
