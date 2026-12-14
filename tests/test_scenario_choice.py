"""Раунд 30: разговорное уточнение неоднозначного сценария — без угадывания.

Кейсы идут через штатный пост-ASR вход Assistant.handle на временной SQLite,
поддельных часах и мок-адаптерах: «запусти вечерний сценарий» при «Вечер дома»
и «Вечер кино» называет варианты и ждёт; «второй» или «который для кино»
исполняет только первоначальное действие выбранного сценария. Отмена, истечение,
удалённый или сменившийся вариант, неоднозначный ответ и новая независимая
команда не запускают ничего; «покажи»/«измени» не превращаются в «запусти».
"""
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server import assistant as assistant_mod
from alice_server.assistant import Assistant
from alice_server.config import Config

HOME = {"label": "Вечер дома", "actions": ["tv_on"]}
CINEMA = {"label": "Вечер кино", "actions": ["lotok_clean"]}


class ScenarioChoiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = tmp.name
        cfg.memory.enabled = False
        self.calls = []

        async def emby_execute(command, device):
            self.calls.append(("emby", command.action))
            return "ТВ: " + command.action

        async def vacuum_execute(command):
            self.calls.append(("vacuum", command.action))
            return "Пылесос"

        async def lotok_clean():
            self.calls.append(("lotok", "clean"))
            return "Лоток очищен."

        self.svc = SimpleNamespace(
            cfg=cfg, connections={},
            dialog=SimpleNamespace(reset=lambda d: None, stream=None),
            emby=SimpleNamespace(execute=emby_execute, session=AsyncMock(return_value={}),
                                 tv=SimpleNamespace(ensure_emby=AsyncMock(), restart_emby=AsyncMock())),
            music=SimpleNamespace(enabled=True, sessions={}, player_states={},
                                  start_wave=AsyncMock(), step=AsyncMock(),
                                  play_directives=AsyncMock(), pause_directives=AsyncMock()),
            vacuum=SimpleNamespace(base_url="http://127.0.0.1:9", execute=vacuum_execute),
            lotok=SimpleNamespace(clean=lotok_clean, _request=AsyncMock(return_value={"state": "ready"})),
        )
        self.a = Assistant(self.svc)
        self.svc.assistant = self.a
        self.addAsyncCleanup(self.a.close)

        self.now = time.time()
        real_time = assistant_mod.time
        assistant_mod.time = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now)
        self.addCleanup(setattr, assistant_mod, "time", real_time)

    async def say(self, text, dialog="s1", device="d"):
        return await self.a.handle(device, text, dialog=dialog)

    def seed(self, scenarios, device="d"):
        self.a.store.set_setting(device, "custom_scenarios", scenarios)

    def saved(self, device="d"):
        return self.a.store.setting(device, "custom_scenarios", [])

    def ctx(self, device="d"):
        return self.a.store.context(device)

    def advance(self, seconds):
        self.now += seconds

    async def enumerate_both(self, dialog="s1"):
        self.seed([dict(HOME), dict(CINEMA)])
        reply = await self.say("запусти вечерний сценарий", dialog=dialog)
        self.assertIsNotNone(reply, "неоднозначный запрос должен получить ответ с вариантами")
        return reply

    async def test_ambiguous_request_lists_options_and_waits(self):
        reply = await self.enumerate_both()
        self.assertIn("Вечер дома", reply.text)
        self.assertIn("Вечер кино", reply.text)
        self.assertTrue(reply.listen)
        self.assertEqual(self.calls, [], "перечисление вариантов не исполняет ничего")
        ctx = self.ctx()
        self.assertEqual(ctx.get("pending"), "scenario_choice")
        self.assertEqual(ctx.get("dialog"), "s1")
        self.assertEqual(len(ctx.get("candidates") or []), 2)
        self.assertEqual(self.saved(), [HOME, CINEMA], "варианты не меняют сохранённые сценарии")
        self.assertEqual(self.a.store.jobs("d"), [], "уточнение не создаёт заданий")

    async def test_ordinal_resolves_only_chosen_scenario(self):
        await self.enumerate_both()
        self.assertEqual(self.calls, [])
        await self.say("второй")
        self.assertEqual(self.calls, [("lotok", "clean")], "исполняется только выбранный сценарий")
        self.assertIsNone(self.ctx().get("pending"), "выбор снят после исполнения")

    async def test_name_reference_resolves_uniquely(self):
        await self.enumerate_both()
        await self.say("который для кино")
        self.assertEqual(self.calls, [("lotok", "clean")])
        await self.say("запусти вечерний сценарий")
        await self.say("который для дома")
        self.assertEqual(self.calls, [("lotok", "clean"), ("emby", "on")])

    async def test_exact_name_runs_without_question(self):
        self.seed([dict(HOME), dict(CINEMA)])
        reply = await self.say("включи сценарий вечер кино")
        self.assertEqual(self.calls, [("lotok", "clean")])
        self.assertNotIn("?", reply.text)
        self.assertIsNone(self.ctx().get("pending"))

    async def test_single_fuzzy_match_runs_directly(self):
        self.seed([dict(HOME)])
        reply = await self.say("включи вечерний сценарий")
        self.assertEqual(self.calls, [("emby", "on")])
        self.assertIsNone(self.ctx().get("pending"), "однозначное совпадение не требует вопроса")

    async def test_show_and_change_do_not_launch_or_write(self):
        self.seed([dict(HOME), dict(CINEMA)])
        reply = await self.say("покажи сценарии")
        self.assertIn("Вечер дома", reply.text)
        self.assertIn("Вечер кино", reply.text)
        reply = await self.say("покажи сценарий вечер кино")
        self.assertIn("лоток", reply.text.lower())
        reply = await self.say("измени сценарий вечер кино")
        self.assertIn("панел", reply.text.lower())
        self.assertEqual(self.calls, [], "чтение и объяснение не запускают адаптеры")
        self.assertEqual(self.ctx(), {}, "чтение не записывает контекст")
        self.assertEqual(self.saved(), [HOME, CINEMA], "данные не изменены")
        self.assertEqual(self.a.store.jobs("d"), [])

    async def test_cancel_clears_without_running(self):
        await self.enumerate_both()
        reply = await self.say("отмена")
        self.assertEqual(reply.text, "Отменила.")
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.ctx().get("pending"))

    async def test_expiry_launches_nothing(self):
        await self.enumerate_both()
        self.advance(61)
        reply = await self.say("второй")
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.ctx().get("pending"))
        self.assertIn("повтори", reply.text.lower())

    async def test_fresh_choice_within_ttl_still_runs(self):
        await self.enumerate_both()
        self.advance(59)
        await self.say("второй")
        self.assertEqual(self.calls, [("lotok", "clean")])

    async def test_deleted_option_launches_nothing(self):
        await self.enumerate_both()
        self.seed([dict(HOME)])
        reply = await self.say("второй")
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.ctx().get("pending"))
        self.assertIn("уже нет", reply.text)

    async def test_changed_option_launches_nothing(self):
        await self.enumerate_both()
        self.seed([dict(HOME), {"label": "Вечер кино", "actions": ["tv_on"]}])
        reply = await self.say("второй")
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.ctx().get("pending"))
        self.assertIn("изменился", reply.text)

    async def test_ambiguous_answer_launches_nothing_then_number_works(self):
        await self.enumerate_both()
        reply = await self.say("вечерний")
        self.assertEqual(self.calls, [], "неоднозначный ответ не запускает ничего")
        self.assertIn("Вечер дома", reply.text)
        self.assertEqual(self.ctx().get("pending"), "scenario_choice", "уточнение живо для повтора")
        reply = await self.say("пятый")
        self.assertEqual(self.calls, [])
        self.assertIn("от 1 до 2", reply.text)
        await self.say("первый")
        self.assertEqual(self.calls, [("emby", "on")])

    async def test_yes_with_several_options_reasks(self):
        await self.enumerate_both()
        reply = await self.say("да")
        self.assertEqual(self.calls, [])
        self.assertIsNotNone(reply)
        self.assertEqual(self.ctx().get("pending"), "scenario_choice")

    async def test_two_sessions_are_isolated(self):
        await self.enumerate_both(dialog="s1")
        await self.say("второй", dialog="s2")
        self.assertEqual(self.calls, [], "чужой сеанс не разрешает выбор s1")
        self.assertEqual(self.ctx().get("dialog"), "s1", "выбор s1 не тронут чужим сеансом")
        await self.say("второй", dialog="s1")
        self.assertEqual(self.calls, [("lotok", "clean")], "ровно одно выполнение явного выбора")

    async def test_repeat_and_competing_repeat_run_once(self):
        await self.enumerate_both()
        await self.say("второй")
        self.assertEqual(self.calls, [("lotok", "clean")])
        await self.say("второй")
        await self.say("первый")
        self.assertEqual(self.calls, [("lotok", "clean")], "повтор и конкурирующий повтор не исполняют заново")

    async def test_new_independent_command_clears_choice(self):
        await self.enumerate_both()
        await self.say("таймер на пять минут")
        self.assertIsNone(self.ctx().get("pending"), "новая независимая команда сбрасывает уточнение")
        self.assertEqual(len(self.a.store.jobs("d", kinds=("timer",))), 1)
        await self.say("второй")
        self.assertEqual(self.calls, [], "после новой команды «второй» не запускает сценарий")


class EmbyOrdinalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = tmp.name
        cfg.memory.enabled = False
        self.calls = []

        async def emby_execute(command, device):
            self.calls.append(("emby", command.action))
            return "ТВ"

        self.svc = SimpleNamespace(
            cfg=cfg, connections={},
            dialog=SimpleNamespace(reset=lambda d: None, stream=None),
            emby=SimpleNamespace(execute=emby_execute, session=AsyncMock(return_value={}),
                                 tv=SimpleNamespace(ensure_emby=AsyncMock(), restart_emby=AsyncMock())),
            music=SimpleNamespace(enabled=True, sessions={}, player_states={},
                                  start_wave=AsyncMock(), step=AsyncMock(),
                                  play_directives=AsyncMock(), pause_directives=AsyncMock()),
            vacuum=SimpleNamespace(base_url="http://127.0.0.1:9", execute=AsyncMock(return_value="П")),
            lotok=SimpleNamespace(clean=AsyncMock(return_value="Л"), _request=AsyncMock(return_value={"state": "ready"})),
        )
        self.a = Assistant(self.svc)
        self.svc.assistant = self.a
        self.addAsyncCleanup(self.a.close)

    async def test_emby_ordinal_is_not_hijacked(self):
        self.a.store.set_setting("d", "custom_scenarios", [dict(HOME), dict(CINEMA)])
        self.a.store.set_context("d", pending="media_choice", dialog="s1",
                                 choices=[{"Name": "Фильм 1", "Type": "Movie", "Id": "1"},
                                          {"Name": "Фильм 2", "Type": "Movie", "Id": "2"}])
        await self.a.handle("d", "второй", dialog="s1")
        self.assertEqual(self.calls, [("emby", "play")], "«второй» остаётся у списка Emby")
        self.assertEqual(self.a.store.setting("d", "custom_scenarios", []), [HOME, CINEMA])


if __name__ == "__main__":
    unittest.main()