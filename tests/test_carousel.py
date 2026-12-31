import unittest
from datetime import UTC, datetime

from pydantic import ValidationError

from dooers.agents.server.handlers.send import AgentSend
from dooers.agents.server.protocol.models import ThreadEvent


class CarouselTests(unittest.TestCase):
    def test_replay(self):
        send = AgentSend()
        variants = ["product", "image", "article", "profile", "place", "generic"]
        cards = [send.card(v, variant=v, image_url="https://example.org/a?x=1&y=2") for v in variants]
        event = send.carousel(items=cards, message="Results")
        thread = ThreadEvent(
            id="e", thread_id="t", actor="assistant", type=event.send_type,
            data=event.data, created_at=datetime.now(UTC),
        )
        replay = ThreadEvent.model_validate_json(thread.model_dump_json())
        self.assertEqual(replay.type, "carousel")
        self.assertEqual(replay.data, {"version": 1, "message": "Results", "items": cards})
        self.assertEqual(send.card("Free", price=0)["variant"], "product")

    def test_invalid_payloads(self):
        for cards in [
            [], [{"title": "a"}] * 21, [{"title": " "}], [{"title": "a", "variant": "html"}],
            [{"title": "a", "image_url": "data:text/html,x"}], [{"title": "a", "rating": 6}],
            [{"title": "a", "price": -1}], [{"title": "a", "price": float("nan")}],
            [{"title": "a", "actions": [{"label": "go", "url": "javascript:alert(1)"}]}],
        ]:
            with self.subTest(cards=cards), self.assertRaises(ValidationError):
                AgentSend().carousel(items=cards)
