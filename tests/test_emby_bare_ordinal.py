"""Раунд 34: номер серии без существительного («девятую из одиннадцатого сезона»).

Фикстура каталога: сезоны 1–8 (по одной серии), сезон 10 (одна) — девять записей
других сезонов; сезон 11 с сериями 1–8 и, когда сценарий это предполагает, S11E09.
Девять записей других сезонов не должны скрывать одиннадцатый, а запрос девятой
серии не должен играть первую. Мок-адаптеры, временные данные, живые Emby/ТВ
не вызываются; проверяются и текст, и число обращений к адаптеру.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alice_server.emby import Emby
from alice_server.emby_commands import match


def episodes_fixture(with_e09: bool):
    episodes = [{"Id": f"s{s}e1", "ParentIndexNumber": s, "IndexNumber": 1}
                for s in range(1, 9)]
    episodes.append({"Id": "s10e1", "ParentIndexNumber": 10, "IndexNumber": 1})
    for e in range(1, 9):
        episodes.append({"Id": f"s11e{e}", "ParentIndexNumber": 11, "IndexNumber": e})
    if with_e09:
        episodes.append({"Id": "s11e9", "ParentIndexNumber": 11, "IndexNumber": 9})
    return episodes


class BareOrdinalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.emby = Emby()
        self.emby.account = Path(self.temp.name) / "account.json"
        self.emby.account.write_text(json.dumps(
            {"user_id": "tv", "device_internal_id": 51, "tv_ip": "192.0.2.1"}))
        self.emby.tv.ensure_emby = AsyncMock(return_value=False)
        self.emby.tv.restart_emby = AsyncMock()
        self.emby.find = AsyncMock(
            return_value={"Id": "series", "Name": "Клиника", "Type": "Series"})
        self.posts = []
        self.play_on_post = False
        self.confirm_after_post = False
        self.foreign_playing = False

    def install_request(self, episodes):
        async def request(method, path, **kwargs):
            if method == "POST":
                self.posts.append((path, kwargs.get("body")))
                if path.endswith("/Playing"):
                    self.play_on_post = True
                return {}
            if path == "/Shows/NextUp":
                return {"Items": []}
            if path == "/Shows/series/Episodes":
                return {"Items": episodes}
            if path == "/Sessions":
                home = {"Id": "home", "InternalDeviceId": 51,
                        "RemoteEndPoint": "192.0.2.1", "UserId": "tv",
                        "SupportsRemoteControl": True,
                        "LastActivityDate": datetime.now(timezone.utc).isoformat()}
                if self.play_on_post and self.confirm_after_post:
                    home["NowPlayingItem"] = {"Id": "s11e9"}
                    home["PlayState"] = {"IsPaused": False, "PositionTicks": 0,
                                         "PlaybackRate": 1}
                sessions = [home]
                if self.foreign_playing:
                    # Другой клиент того же Emby играет нужную серию — это не
                    # доказательство для нашего телевизора.
                    sessions.append({"Id": "foreign", "InternalDeviceId": 77,
                                     "RemoteEndPoint": "192.0.2.9", "UserId": "tv",
                                     "SupportsRemoteControl": True,
                                     "LastActivityDate": datetime.now(timezone.utc).isoformat(),
                                     "NowPlayingItem": {"Id": "s11e9"},
                                     "PlayState": {"IsPaused": False, "PositionTicks": 0,
                                                  "PlaybackRate": 1}})
                return sessions
            raise AssertionError((method, path))
        self.emby._request = AsyncMock(side_effect=request)

    def test_bare_episode_ordinal_before_season(self):
        cases = [("поставь девятую из одиннадцатого сезона Клиники", 9),
                 ("поставь 9 из 11 сезона Клиники", 9),
                 ("поставь первую из одиннадцатого сезона Клиники", 1),
                 ("поставь девятую серию из одиннадцатого сезона Клиники", 9)]
        for text, episode in cases:
            with self.subTest(text=text):
                cmd = match(text)
                self.assertEqual((cmd.action, cmd.season, cmd.episode),
                                 ("episode", 11, episode))
                self.assertNotIn("из", cmd.title)
                self.assertNotIn(str(episode), cmd.title)

    async def test_requested_episode_is_played_not_the_first_of_season(self):
        self.install_request(episodes_fixture(with_e09=True))
        self.confirm_after_post = True
        with patch("alice_server.emby.asyncio.sleep", new_callable=AsyncMock):
            result = await self.emby.play(match("поставь девятую из одиннадцатого сезона Клиники"))
        self.assertIn("сезон 11, серия 9", result)
        self.assertIn("Включаю", result)
        self.assertNotIn("не подтвердил", result)
        plays = [p for p in self.posts if p[0].endswith("/Playing")]
        self.assertEqual(len(plays), 1)
        self.assertEqual(plays[0][1]["ItemIds"], ["s11e9"])

    async def test_absent_episode_reported_without_sending_play(self):
        self.install_request(episodes_fixture(with_e09=False))
        result = await self.emby.play(match("поставь девятую из одиннадцатого сезона Клиники"))
        self.assertIn("Этой серии нет в библиотеке", result)
        self.assertEqual(self.posts, [])

    async def test_unconfirmed_play_is_not_counted_and_not_resent(self):
        self.install_request(episodes_fixture(with_e09=True))
        self.foreign_playing = True
        with patch("alice_server.emby.asyncio.sleep", new_callable=AsyncMock):
            result = await self.emby.play(match("поставь девятую из одиннадцатого сезона Клиники"))
        self.assertIn("Команда отправлена", result)
        self.assertIn("не подтвердил", result)
        plays = [p for p in self.posts if p[0].endswith("/Playing")]
        self.assertEqual(len(plays), 1)


if __name__ == "__main__":
    unittest.main()