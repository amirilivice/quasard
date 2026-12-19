"""topic_reply: bare transport/answer words are not search topics."""
import unittest

from alice_server.webtools import topic_reply


class TopicReplyTests(unittest.TestCase):
    def test_bare_transport_words_are_not_topics(self):
        for text in ("ещё", "еще", "дальше", "назад", "пауза", "продолжи", "да", "нет",
                         "ещё, пожалуйста", "дальше!"):
            self.assertFalse(topic_reply(text), text)

    def test_real_topics_still_pass(self):
        self.assertTrue(topic_reply("про войну"))
        self.assertTrue(topic_reply("ещё про войну"))



    def test_bare_with_trailing_punctuation_and_please(self):
        self.assertFalse(topic_reply("дальше!!! пожалуйста."))
        self.assertFalse(topic_reply("ещё пожалуйста!"))

if __name__ == "__main__":
    unittest.main()
