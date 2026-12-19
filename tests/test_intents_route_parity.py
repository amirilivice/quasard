"""Паритет каналов: единый диспетчер intents.route() распознаёт read-only фразы
очереди (R49) и прочие встроенные маршруты так же, как голосовой match_music().
Проверяется ОДИН источник правды, а не два независимых матчерa по каналам."""
import pytest

from alice_server import intents

QUEUE_PHRASES = [
    "что дальше в очереди ЗГПД?",
    "какие три песни дальше?",
    "а после этой что?",
]
NEGATIVE = ["дальше", "что играет", "привет как дела", "включи музыку"]


@pytest.mark.parametrize("phrase", QUEUE_PHRASES)
def test_route_and_voice_agree_on_queue(phrase):
    routed = intents.route(phrase)
    voice = intents.match_music(phrase)
    assert routed is not None, f"route() не знает очередь: {phrase}"
    assert routed.kind == "queue", f"route().kind != queue: {phrase}"
    assert voice is not None and voice[0] == "queue", f"голос не знает очередь: {phrase}"


@pytest.mark.parametrize("phrase", NEGATIVE)
def test_route_negative_not_misrouted(phrase):
    assert intents.route(phrase) is None or intents.route(phrase).kind != "queue"


def test_route_answers_core_intents_like_voice():
    assert intents.route("сколько время?") is not None
    assert intents.route("заткнись") is not None
    assert intents.route("включи блютуз") is not None
    assert intents.route("привет как дела") is None


def test_intent_result_kind_defaults():
    r = intents.IntentResult("ок")
    assert r.kind == ""
    assert r.end_dialog is False

def test_pomodoro_is_not_music_search():
    assert intents.match_music("запусти помодоро") is None
    assert intents.match_music("включи помодоро") is None
    assert intents.route("запусти помодоро") is None

def test_pomodoro_as_song_query_still_searches():
    assert intents.match_music("включи песню помодоро") == ("search", "помодоро")

def test_domain_objects_are_not_music_searches():
    for phrase in (
        "запусти пылесос", "включи пылесос в коридоре", "запусти сценарий кино",
        "поставь напоминание на завтра", "запусти уборку", "включи лоток",
    ):
        assert intents.match_music(phrase) is None, phrase
        assert intents.route(phrase) is None, phrase

def test_domain_words_as_song_queries_still_search():
    assert intents.match_music("включи песню пылесос") == ("search", "пылесос")
    assert intents.match_music("поставь песню сценарий") == ("search", "сценарий")

def test_domain_objects_are_not_music_searches_round2():
    for phrase in (
        "запусти робота", "включи робота", "поставь робота на уборку",
        "включи погромче", "включи фильм Дюна", "включи сериал Клиника",
        "включи субтитры",
    ):
        assert intents.match_music(phrase) is None, phrase
        assert intents.route(phrase) is None, phrase

def test_domain_words_as_song_queries_still_search_round2():
    assert intents.match_music("включи песню робот") == ("search", "робот")
    assert intents.match_music("включи песню фильм") == ("search", "фильм")

def test_film_rating_is_not_music_like():
    assert intents.match_music("мне нравится фильм Дюна") is None

def test_what_playing_variants():
    for phrase in ("что за песня играет", "какой трек играет", "какая песня играет"):
        assert intents.match_music(phrase) == ("what", ""), phrase

def test_stop_music_pause_variants():
    assert intents.match_music("стоп музыку") == ("pause", "")
    assert intents.match_music("хватит играть") == ("pause", "")
    assert intents.match_music("стоп") == ("pause", "")

def test_explicit_song_noun_bypasses_unconditional_exclusions():
    assert intents.match_music("включи песню свет") == ("search", "свет")
    assert intents.match_music("включи песню таймер") == ("search", "таймер")
    assert intents.match_music("поставь трек будильник") == ("search", "будильник")
    assert intents.match_music("включи свет") is None

def test_loudly_quietly_with_artist_searches_rest():
    assert intents.match_music("включи погромче Земфира") == ("search", "земфира")
    assert intents.match_music("включи потише Земфира") == ("search", "земфира")
    assert intents.match_music("включи погромче") is None

def test_film_rating_with_music_noun_is_like():
    assert intents.match_music("мне нравится песня про фильм Дюна") == ("like", "")
    assert intents.match_music("мне не нравится фильм Дюна") is None

def test_modifier_prefixed_domain_objects_fall_through():
    for phrase in (
        "включи новый пылесос в коридоре", "запусти мой сценарий кино",
        "поставь мне напоминание на завтра",
    ):
        assert intents.match_music(phrase) is None, phrase

def test_what_and_pause_object_forms():
    assert intents.match_music("что играет сейчас") == ("what", "")
    assert intents.match_music("поставь на паузу музыку") == ("pause", "")
    assert intents.match_music("что играет дальше") != ("what", "")

def test_modifier_prefixed_second_guard_and_pause_timer():
    assert intents.match_music("включи новый таймер") is None
    assert intents.match_music("включи мой свет") is None
    assert intents.match_music("включи самый новый пылесос") is None
    assert intents.match_music("поставь на паузу таймер") is None
    assert intents.match_music("мне нравятся песни из фильма Дюна") == ("like", "")

def test_help_volume_and_skip_forms():
    assert intents.match("приглуши музыку").directives[0]["name"] == "sound_quiter"
    assert intents.match("музыку потише, пожалуйста").directives[0]["name"] == "sound_quiter"
    assert intents.match("убавь звук на колонке").directives[0]["name"] == "sound_quiter"
    assert intents.match_music("пропусти песню") == ("next", "")
    assert intents.match_music("пропусти эту песню") == ("next", "")
    assert intents.match_music("добавь в очередь песню Земфиры") == ("enqueue", "песню земфиры")
