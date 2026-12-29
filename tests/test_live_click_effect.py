from __future__ import annotations

from renforge.tools import live


def test_a_waiting_click_without_an_id_ignores_another_clicks_event(tmp_path, monkeypatch):
    """wait_for_effect gives the click its own id: another click's event, or an uncorrelated one, does not count."""
    sent = {}

    class FakeClient:
        def __init__(self):
            self.events = []

        def poll_events(self, since=0):
            return {"events": [e for e in self.events if e["seq"] > since], "cursor": len(self.events)}

        def click_element(self, **kwargs):
            sent.update(kwargs)
            # Another click on the same game finishes first, under its own id,
            # and the game emits an uncorrelated one of its own.
            self.events.append({"seq": 1, "type": "quick_save.completed", "correlation_id": "click_element-7"})
            self.events.append({"seq": 2, "type": "quick_save.completed"})
            self.events.append({"seq": 3, "type": "quick_save.completed",
                                "correlation_id": kwargs["interaction_id"]})
            return {"ok": True, "id": "quick_menu/QuickSave", "action": "QuickSave"}

    client = FakeClient()
    monkeypatch.setattr(live, "_client", lambda _path: client)

    result = live.click_element(str(tmp_path), id="quick_menu/QuickSave", wait_for_effect=True,
                                effect_timeout=0.5)

    own = sent["interaction_id"]
    assert own.startswith("click_element-") and own != "click_element-7"
    assert result["interaction_id"] == own
    assert result["effect"]["seq"] == 3


def test_a_click_that_does_not_wait_sends_no_id_of_its_own(tmp_path, monkeypatch):
    sent = {}

    class FakeClient:
        def click_element(self, **kwargs):
            sent.update(kwargs)
            return {"ok": True}

    monkeypatch.setattr(live, "_client", lambda _path: FakeClient())

    live.click_element(str(tmp_path), id="x")

    assert "interaction_id" not in sent
