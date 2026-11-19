"""Network-free integration tests for conversational Slack mention handling."""

import json
import threading

import pytest

from lunch_bot import db, polls, scheduler
from lunch_bot.commands import MentionCommand, parse_mention_command
from lunch_bot.config import load_config
from lunch_bot.discovery import NearbyRecommendation
from lunch_bot.models import Restaurant
from lunch_bot.slack_app import build_app


class _FakeBoltApp:
    def __init__(self, **_kwargs):
        self.events = {}
        self.actions = []

    def event(self, name):
        def register(func):
            self.events[name] = func
            return func

        return register

    def action(self, pattern):
        def register(func):
            self.actions.append((pattern, func))
            return func

        return register


class _FakeSlackClient:
    def __init__(self):
        self.posts = []
        self.updates = []
        self.ephemeral = []

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": "1700000000.000001"}

    def chat_update(self, **kwargs):
        self.updates.append(kwargs)
        return {"ok": True}

    def chat_postEphemeral(self, **kwargs):
        self.ephemeral.append(kwargs)
        return {"ok": True}


class _FailingUpdateClient(_FakeSlackClient):
    def chat_update(self, **kwargs):
        raise RuntimeError("Slack update failed")


class _FailingPostClient(_FakeSlackClient):
    def chat_postMessage(self, **kwargs):
        raise RuntimeError("Slack post failed")


class _BlockingVoteUpdateClient(_FakeSlackClient):
    def __init__(self):
        super().__init__()
        self.vote_update_started = threading.Event()
        self.release_vote_update = threading.Event()

    def chat_update(self, **kwargs):
        if kwargs.get("text") == "Lunch poll updated":
            self.vote_update_started.set()
            assert self.release_vote_update.wait(timeout=5)
        return super().chat_update(**kwargs)


class _RoutingLLM:
    def route_message(self, text, _context):
        command = parse_mention_command(text)
        if command.kind == "add_to_poll" and command.queries == ["pizza"]:
            return MentionCommand("add_to_poll", cuisines=["pizza"])
        return command

    def parse_suggestion(self, text):
        return {"name": text, "location_hint": None}

    def answer_question(self, _text, _context):
        return "I can help with lunch polls."


class _FakeLLM(_RoutingLLM):
    def answer_question(self, text, context):
        assert text == "why do you run lunch polls?"
        assert "Candidate restaurants" in context
        return "I help the reading group choose lunch."


class _FixedRouter(_RoutingLLM):
    def __init__(self, command):
        self.command = command

    def route_message(self, _text, _context):
        return self.command


class _BrokenRouter(_RoutingLLM):
    def route_message(self, _text, _context):
        raise ValueError("invalid model output")


def test_mentions_create_four_choice_poll_then_add_cuisine(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    for index in range(6):
        db.upsert_restaurant(
            conn, Restaurant(name=f"Candidate {index}", cuisine=f"cuisine-{index}")
        )

    app = build_app(config, conn, llm=_RoutingLLM())
    mention = app.events["app_mention"]
    client = _FakeSlackClient()
    replies = []

    mention(
        event={
            "channel": "C_TEST",
            "text": "<@U_BOT> can you create a polly for the next reading group with 4 choices?",
        },
        say=replies.append,
        client=client,
    )

    poll = db.get_open_poll(conn, "C_TEST")
    assert poll is not None
    assert len(db.get_poll_option_ids(conn, poll["id"])) == 4
    assert len(client.posts) == 1

    pizza_id = db.upsert_restaurant(conn, Restaurant(name="Pizza Place", cuisine="Pizza"))
    mention(
        event={
            "channel": "C_TEST",
            "text": "<@U_BOT> can we add a pizza restaurant in this week's polly?",
        },
        say=replies.append,
        client=client,
    )

    assert pizza_id in db.get_poll_option_ids(conn, poll["id"])
    assert len(client.updates) == 1
    assert any("Added to the current poll" in reply for reply in replies)


def test_conversation_is_read_only_and_does_not_use_suggestion_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    db.upsert_restaurant(conn, Restaurant(name="Pala 148", cuisine="Pizza"))
    app = build_app(config, conn, llm=_FakeLLM())
    mention = app.events["app_mention"]
    replies = []
    before = len(db.get_active_restaurants(conn))

    mention(
        event={"channel": "C_TEST", "text": "<@U_BOT> why do you run lunch polls?"},
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert replies == ["I help the reading group choose lunch."]
    assert len(db.get_active_restaurants(conn)) == before


def test_location_question_returns_stored_address_and_maps_link(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    db.upsert_restaurant(
        conn,
        Restaurant(
            name="Miznon",
            cuisine="Mediterranean",
            address="1235 Bay St., Toronto",
            place_id="MIZNON_PLACE",
            maps_url="https://maps.example/miznon",
        ),
    )
    app = build_app(config, conn, llm=_RoutingLLM())
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> where is Miznon? Can you provide its google map link?",
        },
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert "1235 Bay St., Toronto" in replies[0]
    assert "<https://maps.example/miznon|Open in Google Maps>" in replies[0]


def test_explore_restaurants_lists_only_without_persisting(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    monkeypatch.setattr(
        "lunch_bot.discovery.explore_nearby_restaurants",
        lambda _config, existing, limit: [
            NearbyRecommendation(
                restaurant=Restaurant(
                    name="New Place",
                    address="10 New St",
                    place_id="new-place",
                    maps_url="https://maps.example/new-place",
                    price_level=2,
                ),
                rating=4.6,
                rating_count=321,
                distance_m=1_250,
            )
        ],
    )
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    db.upsert_restaurant(conn, Restaurant(name="Existing Place"))
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("explore_restaurants", count=7)),
    )
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MEMBER", "text": "explore restaurants"},
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert "New Place" in replies[0]
    assert "4.6/5 from 321 ratings" in replies[0]
    assert "price level 2/4" in replies[0]
    assert "1.2 km away" in replies[0]
    assert "nothing was added" in replies[0].casefold()
    assert [restaurant.name for restaurant in db.get_active_restaurants(conn)] == [
        "Existing Place"
    ]


def test_new_restaurant_is_only_added_after_requester_confirms(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    monkeypatch.setattr(
        "lunch_bot.discovery.validate_suggestion",
        lambda _config, _name, _location=None: Restaurant(
            name="Pai Northern Thai",
            address="18 Duncan St, Toronto",
            place_id="pai-place",
            lat=43.6487,
            lng=-79.3888,
            price_level=2,
            source="suggestion",
        ),
    )
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    app = build_app(config, conn, llm=_RoutingLLM())
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> add Pai Northern Thai to the candidate list",
        },
        say=replies.append,
        client=client,
    )

    assert db.get_active_restaurants(conn) == []
    assert len(client.posts) == 1
    confirm_button = client.posts[0]["blocks"][2]["elements"][0]
    token = confirm_button["value"]
    pending = db.get_pending_restaurant_confirmation(conn, token)
    assert pending["status"] == "pending"
    assert pending["name"] == "Pai Northern Thai"

    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}
    acknowledgements = []
    actions["restaurant_confirm"](
        ack=lambda: acknowledgements.append(True),
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_REQUESTER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000001"},
        },
        client=client,
    )

    assert acknowledgements == [True]
    restaurants = db.get_active_restaurants(conn)
    assert [restaurant.name for restaurant in restaurants] == ["Pai Northern Thai"]
    assert db.get_pending_restaurant_confirmation(conn, token)["status"] == "confirmed"


def test_different_user_cannot_confirm_restaurant(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    monkeypatch.setattr(
        "lunch_bot.discovery.validate_suggestion",
        lambda _config, _name, _location=None: Restaurant(
            name="Raku", place_id="raku-place", lat=43.65, lng=-79.39
        ),
    )
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    app = build_app(config, conn, llm=_RoutingLLM())
    client = _FakeSlackClient()
    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> restaurant suggestion: Raku",
        },
        say=lambda _message: None,
        client=client,
    )
    token = client.posts[0]["blocks"][2]["elements"][0]["value"]
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}

    actions["restaurant_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_OTHER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000001"},
        },
        client=client,
    )

    assert db.get_active_restaurants(conn) == []
    assert db.get_pending_restaurant_confirmation(conn, token)["status"] == "pending"
    assert "Only the person" in client.ephemeral[0]["text"]


def test_new_poll_choice_waits_for_confirmation_before_database_and_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    monkeypatch.setattr(
        "lunch_bot.discovery.validate_suggestion",
        lambda _config, _name, _location=None: Restaurant(
            name="New Lunch Spot",
            address="100 College St, Toronto",
            place_id="new-lunch-place",
            lat=43.66,
            lng=-79.39,
            price_level=1,
        ),
    )
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    existing_ids = [
        db.upsert_restaurant(conn, Restaurant(name=f"Existing {index}", cuisine="Other"))
        for index in range(2)
    ]
    poll_id = db.create_poll(conn, "C_TEST", existing_ids)
    db.set_poll_ts(conn, poll_id, "1700000000.000010")
    app = build_app(config, conn, llm=_RoutingLLM())
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> add New Lunch Spot to this week's poll",
        },
        say=replies.append,
        client=client,
    )

    assert len(db.get_active_restaurants(conn)) == 2
    assert db.get_poll_option_ids(conn, poll_id) == existing_ids
    token = client.posts[0]["blocks"][2]["elements"][0]["value"]
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}
    actions["restaurant_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_REQUESTER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000020"},
        },
        client=client,
    )

    restaurants = db.get_active_restaurants(conn)
    added = next(restaurant for restaurant in restaurants if restaurant.name == "New Lunch Spot")
    assert added.id in db.get_poll_option_ids(conn, poll_id)
    assert db.get_pending_restaurant_confirmation(conn, token)["status"] == "confirmed"


def test_inactive_restaurant_cannot_be_confirmed_into_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    monkeypatch.setattr(
        "lunch_bot.discovery.validate_suggestion",
        lambda _config, _name, _location=None: Restaurant(
            name="Removed Lunch Spot", place_id="removed-lunch-place"
        ),
    )
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    removed_id = db.upsert_restaurant(
        conn, Restaurant(name="Removed Lunch Spot", place_id="removed-lunch-place")
    )
    db.set_restaurants_active(conn, [removed_id], active=False)
    existing_id = db.upsert_restaurant(conn, Restaurant(name="Existing"))
    poll_id = db.create_poll(conn, "C_TEST", [existing_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000010")
    app = build_app(config, conn, llm=_RoutingLLM())
    client = _FakeSlackClient()

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> add Removed Lunch Spot to this week's poll",
        },
        say=lambda _message: None,
        client=client,
    )
    token = client.posts[0]["blocks"][2]["elements"][0]["value"]
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}
    actions["restaurant_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_REQUESTER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000020"},
        },
        client=client,
    )

    assert db.get_restaurant(conn, removed_id).active is False
    assert removed_id not in db.get_poll_option_ids(conn, poll_id)
    assert db.get_pending_restaurant_confirmation(conn, token)["status"] == "failed"
    assert "Ask a manager to restore it" in client.ephemeral[0]["text"]


def test_confirmed_choice_rolls_back_if_poll_message_becomes_unavailable(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    monkeypatch.setattr(
        "lunch_bot.discovery.validate_suggestion",
        lambda _config, _name, _location=None: Restaurant(
            name="New Lunch Spot",
            place_id="new-lunch-place",
            lat=43.66,
            lng=-79.39,
            price_level=1,
        ),
    )
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    existing_id = db.upsert_restaurant(conn, Restaurant(name="Existing"))
    poll_id = db.create_poll(conn, "C_TEST", [existing_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000010")
    app = build_app(config, conn, llm=_RoutingLLM())
    client = _FakeSlackClient()
    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "add New Lunch Spot to this week's poll",
        },
        say=lambda _message: None,
        client=client,
    )
    token = client.posts[0]["blocks"][2]["elements"][0]["value"]

    # Simulate the poll losing its Slack message after the confirmation card was
    # posted but before the requester clicked Confirm.
    db.set_poll_ts(conn, poll_id, None)
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}
    actions["restaurant_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_REQUESTER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000020"},
        },
        client=client,
    )

    assert db.get_poll_option_ids(conn, poll_id) == [existing_id]
    assert db.get_pending_restaurant_confirmation(conn, token)["status"] == "confirmed"
    assert any(
        restaurant.name == "New Lunch Spot"
        for restaurant in db.get_active_restaurants(conn)
    )


def test_add_existing_choice_preserves_poll_options_votes_and_message(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    original_ids = [
        db.upsert_restaurant(
            conn, Restaurant(name=f"Original {index}", cuisine=f"Cuisine {index}")
        )
        for index in range(4)
    ]
    pizza_id = db.upsert_restaurant(
        conn, Restaurant(name="Pizza Rustica", cuisine="Pizza")
    )
    poll_id = db.create_poll(conn, "C_TEST", original_ids)
    original_ts = "1700000000.000100"
    db.set_poll_ts(conn, poll_id, original_ts)
    db.record_vote_if_open(conn, poll_id, original_ids[0], "U_VOTER")
    app = build_app(config, conn, llm=_RoutingLLM())
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> add Pizza Rustica to the open poll",
        },
        say=replies.append,
        client=client,
    )

    open_poll = db.get_open_poll(conn, "C_TEST")
    assert open_poll["id"] == poll_id
    assert open_poll["slack_ts"] == original_ts
    assert db.get_poll_option_ids(conn, poll_id) == original_ids + [pizza_id]
    assert db.tally_votes(conn, poll_id) == {original_ids[0]: 1}
    assert db.get_poll_voters(conn, poll_id) == {original_ids[0]: ["U_VOTER"]}
    assert client.posts == []
    assert len(client.updates) == 1
    assert client.updates[0]["ts"] == original_ts
    assert "Added to the current poll" in replies[0]


def test_adding_choice_already_in_poll_does_not_start_google_confirmation(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    monkeypatch.setattr(
        "lunch_bot.discovery.validate_suggestion",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("an existing poll choice must not reach Google lookup")
        ),
    )
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000110")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("add_to_poll", queries=["Miznon"])),
    )
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_REQUESTER", "text": "add Miznon"},
        say=replies.append,
        client=client,
    )

    assert db.get_poll_option_ids(conn, poll_id) == [restaurant_id]
    assert client.posts == []
    assert client.updates == []
    assert "already in the poll" in replies[0]


def test_manual_create_refuses_to_replace_open_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    option_ids = [
        db.upsert_restaurant(conn, Restaurant(name=f"Choice {index}"))
        for index in range(4)
    ]
    poll_id = db.create_poll(conn, "C_TEST", option_ids)
    db.set_poll_ts(conn, poll_id, "1700000000.000200")
    db.record_vote_if_open(conn, poll_id, option_ids[0], "U_VOTER")
    app = build_app(config, conn, llm=_RoutingLLM())
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> create a poll with 4 options",
        },
        say=replies.append,
        client=client,
    )

    assert db.get_open_poll(conn, "C_TEST")["id"] == poll_id
    assert db.get_poll_option_ids(conn, poll_id) == option_ids
    assert db.tally_votes(conn, poll_id) == {option_ids[0]: 1}
    assert client.posts == []
    assert "left it and its votes unchanged" in replies[0]


def test_semantic_router_understands_put_as_add_to_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    existing_id = db.upsert_restaurant(conn, Restaurant(name="Existing"))
    miznon_id = db.upsert_restaurant(conn, Restaurant(name="Miznon", cuisine="Mediterranean"))
    poll_id = db.create_poll(conn, "C_TEST", [existing_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000300")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("add_to_poll", queries=["Miznon"])),
    )
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> put Miznon on this week's poll",
        },
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert db.get_poll_option_ids(conn, poll_id) == [existing_id, miznon_id]
    assert "Added to the current poll" in replies[0]


def test_router_failure_is_non_mutating(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000301")
    app = build_app(config, conn, llm=_BrokenRouter())
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> add Pizza Rustica to the poll",
        },
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert db.get_poll_option_ids(conn, poll_id) == [restaurant_id]
    assert "did not change anything" in replies[0]


def test_missing_router_refuses_mutation(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    for index in range(4):
        db.upsert_restaurant(conn, Restaurant(name=f"Candidate {index}"))
    app = build_app(config, conn)
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_REQUESTER",
            "text": "<@U_BOT> create a poll with 4 choices",
        },
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert db.get_open_poll(conn, "C_TEST") is None
    assert "did not change anything" in replies[0]


def test_ambiguous_restaurant_name_requests_full_name(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    base_id = db.upsert_restaurant(conn, Restaurant(name="Existing"))
    db.upsert_restaurant(conn, Restaurant(name="7 West Cafe", cuisine="Cafe"))
    db.upsert_restaurant(conn, Restaurant(name="Light Cafe", cuisine="Cafe"))
    poll_id = db.create_poll(conn, "C_TEST", [base_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000302")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("add_to_poll", queries=["Cafe"])),
    )
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_REQUESTER", "text": "<@U_BOT> add Cafe"},
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert db.get_poll_option_ids(conn, poll_id) == [base_id]
    assert "matches multiple restaurants" in replies[0]


def test_non_manager_can_remove_poll_choice(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    miznon_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [miznon_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000400")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("remove_from_poll", queries=["Miznon"])),
    )
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MEMBER", "text": "remove Miznon"},
        say=replies.append,
        client=client,
    )

    assert db.get_poll_option_ids(conn, poll_id) == []
    assert len(client.updates) == 1
    assert db.get_restaurant(conn, miznon_id).active
    assert "Removed" in replies[0]


def test_manager_removes_poll_choice_but_keeps_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    keep_id = db.upsert_restaurant(conn, Restaurant(name="Keep"))
    miznon_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [keep_id, miznon_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000401")
    db.record_vote_if_open(conn, poll_id, miznon_id, "U_VOTER")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("remove_from_poll", queries=["Miznon"])),
    )
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "remove Miznon"},
        say=replies.append,
        client=client,
    )

    assert db.get_poll_option_ids(conn, poll_id) == [keep_id]
    assert db.tally_votes(conn, poll_id) == {}
    assert db.get_restaurant(conn, miznon_id).active is True
    assert len(client.updates) == 1
    assert "remain available in the candidate list" in replies[0]


def test_manager_removes_category_from_pool_and_open_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    other_ids = [
        db.upsert_restaurant(conn, Restaurant(name="Hotel One", cuisine="other")),
        db.upsert_restaurant(conn, Restaurant(name="Hotel Two", cuisine="Other")),
    ]
    keep_id = db.upsert_restaurant(conn, Restaurant(name="Miznon", cuisine="Mediterranean"))
    poll_id = db.create_poll(conn, "C_TEST", [other_ids[0], keep_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000402")
    db.record_vote_if_open(conn, poll_id, other_ids[0], "U_VOTER")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("remove_from_pool", cuisines=["other"])),
    )
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_MANAGER",
            "text": "remove all items in other from the candidate list",
        },
        say=replies.append,
        client=client,
    )

    assert [restaurant.id for restaurant in db.get_active_restaurants(conn)] == [
        *other_ids,
        keep_id,
    ]
    token = client.posts[0]["blocks"][1]["elements"][0]["value"]
    pending_payload = json.loads(db.get_pending_manager_action(conn, token)["payload"])
    assert pending_payload["target_ids"] == other_ids
    assert pending_payload["poll_id"] == poll_id

    # The confirmation must apply the exact IDs displayed on the card, not
    # re-run the category query against this changed live state.
    db.rename_restaurant(conn, other_ids[0], "Renamed Hotel")
    newly_matching_id = db.upsert_restaurant(
        conn, Restaurant(name="Hotel Added Later", cuisine="other")
    )
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}
    actions["manager_action_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_MANAGER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000410"},
        },
        client=client,
    )

    assert [restaurant.id for restaurant in db.get_active_restaurants(conn)] == [
        keep_id,
        newly_matching_id,
    ]
    assert db.get_poll_option_ids(conn, poll_id) == [keep_id]
    assert db.tally_votes(conn, poll_id) == {}
    assert len(client.updates) == 2
    assert "Nothing has changed yet" in replies[0]


def test_failed_bulk_confirmation_post_marks_action_failed(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    ids = [
        db.upsert_restaurant(conn, Restaurant(name=f"Hotel {index}", cuisine="other"))
        for index in range(2)
    ]
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("remove_from_pool", cuisines=["other"])),
    )
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "remove other"},
        say=replies.append,
        client=_FailingPostClient(),
    )

    pending = conn.execute("SELECT * FROM pending_manager_actions").fetchone()
    assert pending["status"] == "failed"
    assert [restaurant.id for restaurant in db.get_active_restaurants(conn)] == ids
    assert "couldn't post the confirmation card" in replies[0]


def test_candidate_removal_confirmation_does_not_touch_replacement_poll(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    remove_ids = [
        db.upsert_restaurant(conn, Restaurant(name=f"Hotel {index}", cuisine="other"))
        for index in range(2)
    ]
    keep_id = db.upsert_restaurant(
        conn, Restaurant(name="Miznon", cuisine="Mediterranean")
    )
    original_poll_id = db.create_poll(conn, "C_TEST", [remove_ids[0], keep_id])
    db.set_poll_ts(conn, original_poll_id, "1700000000.000801")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("remove_from_pool", cuisines=["other"])),
    )
    client = _FakeSlackClient()
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "remove other"},
        say=lambda _message: None,
        client=client,
    )
    token = client.posts[0]["blocks"][1]["elements"][0]["value"]

    db.cancel_poll_if_open(conn, original_poll_id)
    replacement_poll_id = db.create_poll(conn, "C_TEST", [remove_ids[0], keep_id])
    db.set_poll_ts(conn, replacement_poll_id, "1700000000.000802")
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}
    actions["manager_action_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_MANAGER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000803"},
        },
        client=client,
    )

    assert db.get_poll_option_ids(conn, replacement_poll_id) == [remove_ids[0], keep_id]
    assert {restaurant.id for restaurant in db.get_inactive_restaurants(conn)} == set(
        remove_ids
    )
    assert db.get_pending_manager_action(conn, token)["status"] == "confirmed"


def test_removal_notification_failure_keeps_action_confirmed(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    remove_ids = [
        db.upsert_restaurant(conn, Restaurant(name=f"Hotel {index}", cuisine="other"))
        for index in range(2)
    ]
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("remove_from_pool", cuisines=["other"])),
    )
    initial_client = _FakeSlackClient()
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "remove other"},
        say=lambda _message: None,
        client=initial_client,
    )
    token = initial_client.posts[0]["blocks"][1]["elements"][0]["value"]
    failing_client = _FailingUpdateClient()
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}

    actions["manager_action_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_MANAGER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000804"},
        },
        client=failing_client,
    )

    assert {restaurant.id for restaurant in db.get_inactive_restaurants(conn)} == set(
        remove_ids
    )
    assert db.get_pending_manager_action(conn, token)["status"] == "confirmed"
    assert "removal was completed" in failing_client.ephemeral[0]["text"]


def test_router_failure_uses_safe_read_only_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    db.upsert_restaurant(conn, Restaurant(name="Miznon", cuisine="Mediterranean"))
    app = build_app(config, conn, llm=_BrokenRouter())
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_MEMBER",
            "text": "show current restaurants in our candidate list",
        },
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert "Current restaurant candidates (1)" in replies[0]


def test_bare_yes_never_replays_or_infers_a_mutation(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000403")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("remove_from_pool", queries=["Miznon"])),
    )
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U0AA0UMN333", "text": "<@U_BOT> Yes"},
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert db.get_restaurant(conn, restaurant_id).active is True
    assert db.get_poll_option_ids(conn, poll_id) == [restaurant_id]
    assert "repeat the complete action" in replies[0]


def test_non_manager_can_close_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000500")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("close_poll")),
    )
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MEMBER", "text": "close poll"},
        say=replies.append,
        client=client,
    )

    assert db.get_poll(conn, poll_id)["status"] == "closed"
    assert len(client.posts) == 1
    assert len(client.updates) == 1
    assert "Closed the current poll" in replies[0]


def test_manager_closes_poll_disables_voting_and_announces_winner(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    winner_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    other_id = db.upsert_restaurant(conn, Restaurant(name="Raku"))
    poll_id = db.create_poll(conn, "C_TEST", [winner_id, other_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000501")
    db.record_vote_if_open(conn, poll_id, winner_id, "U_VOTER")
    app = build_app(config, conn, llm=_FixedRouter(MentionCommand("close_poll")))
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "close current poll"},
        say=replies.append,
        client=client,
    )

    closed = db.get_poll(conn, poll_id)
    assert closed["status"] == "closed"
    assert closed["winner_restaurant_id"] == winner_id
    assert db.get_open_poll(conn, "C_TEST") is None
    assert len(client.updates) == 1
    assert client.updates[0]["text"] == "Lunch poll closed"
    assert all(
        "accessory" not in block
        for block in client.updates[0]["blocks"]
        if block["type"] == "section"
    )
    assert any("winner" in post["text"].lower() for post in client.posts)
    assert "Voting is now disabled" in replies[0]


def test_in_flight_vote_cannot_overwrite_closed_poll_message(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000700")
    app = build_app(config, conn, llm=_RoutingLLM())
    vote_handler = next(
        handler
        for pattern, handler in app.actions
        if hasattr(pattern, "match") and pattern.match("vote::1::1")
    )
    client = _BlockingVoteUpdateClient()
    vote_thread = threading.Thread(
        target=vote_handler,
        kwargs={
            "ack": lambda: None,
            "body": {
                "actions": [
                    {"action_id": polls.vote_action_id(poll_id, restaurant_id)}
                ],
                "user": {"id": "U_VOTER"},
                "channel": {"id": "C_TEST"},
                "container": {"message_ts": "1700000000.000700"},
            },
            "client": client,
        },
    )
    close_finished = threading.Event()

    def close_poll():
        scheduler.close_poll_and_announce(config, conn, client)
        close_finished.set()

    vote_thread.start()
    assert client.vote_update_started.wait(timeout=5)
    close_thread = threading.Thread(target=close_poll)
    close_thread.start()
    assert not close_finished.wait(timeout=0.1)
    client.release_vote_update.set()
    vote_thread.join(timeout=5)
    close_thread.join(timeout=5)

    assert not vote_thread.is_alive()
    assert not close_thread.is_alive()
    assert client.updates[-1]["text"] == "Lunch poll closed"
    assert all(
        "accessory" not in block
        for block in client.updates[-1]["blocks"]
        if block["type"] == "section"
    )


def test_poll_option_insert_render_and_close_are_serialized(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    existing_id = db.upsert_restaurant(conn, Restaurant(name="Existing"))
    added_id = db.upsert_restaurant(
        conn, Restaurant(name="Pizza Place", cuisine="Pizza")
    )
    poll_id = db.create_poll(conn, "C_TEST", [existing_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000800")
    original_add = db.add_poll_option_if_open
    option_inserted = threading.Event()
    release_insert = threading.Event()

    def block_after_insert(*args, **kwargs):
        added = original_add(*args, **kwargs)
        if added:
            option_inserted.set()
            assert release_insert.wait(timeout=5)
        return added

    monkeypatch.setattr(db, "add_poll_option_if_open", block_after_insert)
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("add_to_poll", queries=["Pizza Place"])),
    )
    client = _FakeSlackClient()
    add_thread = threading.Thread(
        target=app.events["app_mention"],
        kwargs={
            "event": {
                "channel": "C_TEST",
                "user": "U_MEMBER",
                "text": "add Pizza Place to this week's poll",
            },
            "say": lambda _message: None,
            "client": client,
        },
    )
    add_thread.start()
    assert option_inserted.wait(timeout=5)

    close_started = threading.Event()
    close_finished = threading.Event()

    def close_poll():
        close_started.set()
        scheduler.close_poll_and_announce(config, conn, client)
        close_finished.set()

    close_thread = threading.Thread(target=close_poll)
    close_thread.start()
    assert close_started.wait(timeout=5)
    assert not close_finished.wait(timeout=0.1)
    release_insert.set()
    add_thread.join(timeout=5)
    close_thread.join(timeout=5)

    assert not add_thread.is_alive()
    assert not close_thread.is_alive()
    assert db.get_poll(conn, poll_id)["status"] == "closed"
    assert set(db.get_poll_option_ids(conn, poll_id)) == {existing_id, added_id}
    assert client.updates[-1]["text"] == "Lunch poll closed"
    assert any(
        "Pizza Place" in block.get("text", {}).get("text", "")
        for block in client.updates[-1]["blocks"]
    )
    assert all(
        "accessory" not in block
        for block in client.updates[-1]["blocks"]
        if block["type"] == "section"
    )


def test_manager_closes_then_creates_four_choice_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_ids = [
        db.upsert_restaurant(
            conn, Restaurant(name=f"Candidate {index}", cuisine=f"Cuisine {index}")
        )
        for index in range(6)
    ]
    old_poll_id = db.create_poll(conn, "C_TEST", restaurant_ids[:2])
    db.set_poll_ts(conn, old_poll_id, "1700000000.000502")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("close_and_create_poll", count=4)),
    )
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={
            "channel": "C_TEST",
            "user": "U_MANAGER",
            "text": "close the current poll and start a new poll with 4 choices",
        },
        say=replies.append,
        client=client,
    )

    assert db.get_poll(conn, old_poll_id)["status"] == "closed"
    new_poll = db.get_open_poll(conn, "C_TEST")
    assert new_poll is not None
    assert new_poll["id"] != old_poll_id
    assert len(db.get_poll_option_ids(conn, new_poll["id"])) == 4
    assert len(client.updates) == 1
    # One post announces that the old poll had no votes; the other is the new poll.
    assert len(client.posts) == 2


@pytest.mark.parametrize("kind", ["close_poll", "close_and_create_poll"])
def test_stale_close_request_preserves_replacement_poll(monkeypatch, tmp_path, kind):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    ids = [db.upsert_restaurant(conn, Restaurant(name=f"Candidate {i}")) for i in range(4)]
    original_id = db.create_poll(conn, "C_TEST", ids[:2])
    client = _FakeSlackClient()
    original_close = scheduler.close_poll_and_announce
    replacement_ids = []

    def replace_before_close(*args, **kwargs):
        # Another request completes between the handler's observation and close.
        assert original_close(config, conn, client, expected_poll_id=original_id)
        replacement_id = db.create_poll(conn, "C_TEST", ids)
        db.set_poll_ts(conn, replacement_id, "1700000000.000999")
        db.record_vote_if_open(conn, replacement_id, ids[0], "U_VOTER")
        replacement_ids.append(replacement_id)
        return original_close(*args, **kwargs)

    monkeypatch.setattr(scheduler, "close_poll_and_announce", replace_before_close)
    app = build_app(config, conn, llm=_FixedRouter(MentionCommand(kind, count=4)))
    replies = []
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "close poll"},
        say=replies.append,
        client=client,
    )

    replacement_id = replacement_ids[0]
    assert db.get_open_poll(conn, "C_TEST")["id"] == replacement_id
    assert db.tally_votes(conn, replacement_id) == {ids[0]: 1}
    assert conn.execute("SELECT COUNT(*) FROM polls").fetchone()[0] == 2
    assert client.updates == []
    assert len(client.posts) == 1  # Only the competing request's close announcement.
    assert "already handled" in replies[0]


def test_close_announcement_failure_checks_observed_poll_status(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    ids = [db.upsert_restaurant(conn, Restaurant(name=f"Candidate {i}")) for i in range(2)]
    original_id = db.create_poll(conn, "C_TEST", ids)
    replacement_ids = []

    def close_then_fail(*args, **kwargs):
        assert kwargs["expected_poll_id"] == original_id
        assert db.close_poll_and_tally(conn, original_id)[0]
        replacement_ids.append(db.create_poll(conn, "C_TEST", ids))
        raise RuntimeError("announcement failed")

    monkeypatch.setattr(scheduler, "close_poll_and_announce", close_then_fail)
    app = build_app(config, conn, llm=_FixedRouter(MentionCommand("close_poll")))
    replies = []
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "close poll"},
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert db.get_open_poll(conn, "C_TEST")["id"] == replacement_ids[0]
    assert "poll was closed" in replies[0]
    assert "announcement failed" in replies[0]


def test_manager_cancels_poll_without_winner_or_vote_totals(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000600")
    db.record_vote_if_open(conn, poll_id, restaurant_id, "U1")
    app = build_app(config, conn, llm=_FixedRouter(MentionCommand("cancel_poll")))
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "cancel poll"},
        say=replies.append,
        client=client,
    )

    assert db.get_poll(conn, poll_id)["status"] == "cancelled"
    assert db.get_restaurant(conn, restaurant_id).total_votes == 0
    assert client.updates[0]["text"] == "Lunch poll cancelled"
    assert "without selecting or recording a winner" in replies[0]


def test_poll_option_cap_blocks_additional_choice(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "MAX_POLL_OPTIONS": "2",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    ids = [
        db.upsert_restaurant(conn, Restaurant(name=name))
        for name in ("One", "Two", "Three")
    ]
    poll_id = db.create_poll(conn, "C_TEST", ids[:2])
    db.set_poll_ts(conn, poll_id, "1700000000.000601")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("add_to_poll", queries=["Three"])),
    )
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MEMBER", "text": "add Three"},
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert db.get_poll_option_ids(conn, poll_id) == ids[:2]
    assert "maximum of 2 choices" in replies[0]


def test_manager_restores_and_edits_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(
        conn, Restaurant(name="Old Name", cuisine="other", active=False)
    )
    client = _FakeSlackClient()

    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("restore_to_pool", queries=["Old Name"])),
    )
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "restore Old Name"},
        say=lambda _message: None,
        client=client,
    )
    assert db.get_restaurant(conn, restaurant_id).active is True

    app = build_app(
        config,
        conn,
        llm=_FixedRouter(
            MentionCommand("rename_restaurant", queries=["Old Name", "New Name"])
        ),
    )
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "rename"},
        say=lambda _message: None,
        client=client,
    )
    assert db.get_restaurant(conn, restaurant_id).name == "New Name"

    app = build_app(
        config,
        conn,
        llm=_FixedRouter(
            MentionCommand("change_cuisine", queries=["New Name"], cuisines=["Italian"])
        ),
    )
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "change cuisine"},
        say=lambda _message: None,
        client=client,
    )
    assert db.get_restaurant(conn, restaurant_id).cuisine == "Italian"


def test_metadata_change_reports_success_when_poll_refresh_fails(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Old Name"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000901")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(
            MentionCommand("rename_restaurant", queries=["Old Name", "New Name"])
        ),
    )
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "rename"},
        say=replies.append,
        client=_FailingUpdateClient(),
    )

    assert db.get_restaurant(conn, restaurant_id).name == "New Name"
    assert "Renamed" in replies[0]
    assert "database change was saved" in replies[0]


def test_merging_poll_choice_refreshes_open_poll_message(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    duplicate_id = db.upsert_restaurant(conn, Restaurant(name="Miznon Duplicate"))
    canonical_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [duplicate_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000905")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(
            MentionCommand(
                "merge_restaurants", queries=["Miznon Duplicate", "Miznon"]
            )
        ),
    )
    client = _FakeSlackClient()

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "merge"},
        say=lambda _message: None,
        client=client,
    )

    assert db.get_poll_option_ids(conn, poll_id) == [canonical_id]
    assert len(client.updates) == 1
    assert client.updates[0]["ts"] == "1700000000.000905"


def test_manager_refreshes_location_after_google_confirmation(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    lookup_calls = []

    def lookup(_config, _name, _location=None, *, enforce_budget=True):
        lookup_calls.append(enforce_budget)
        return Restaurant(
            name="Miznon Toronto",
            address="123 Bay St",
            place_id="new-place",
            maps_url="https://maps.example/new",
        )

    monkeypatch.setattr(
        "lunch_bot.discovery.lookup_restaurant",
        lookup,
    )
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    db.set_poll_ts(conn, poll_id, "1700000000.000601")
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("refresh_location", queries=["Miznon"])),
    )
    client = _FakeSlackClient()
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "refresh location"},
        say=lambda _message: None,
        client=client,
    )
    token = client.posts[0]["blocks"][2]["elements"][0]["value"]
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}
    actions["restaurant_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_MANAGER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000602"},
        },
        client=client,
    )

    updated = db.get_restaurant(conn, restaurant_id)
    assert updated.name == "Miznon"
    assert updated.address == "123 Bay St"
    assert updated.maps_url == "https://maps.example/new"
    assert len(conn.execute("SELECT * FROM restaurants").fetchall()) == 1
    assert lookup_calls == [False]
    assert len(client.updates) == 2
    assert client.updates[0]["ts"] == "1700000000.000601"


def test_any_member_can_send_manual_order_reminder(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    command = MentionCommand("send_order_reminder")
    app = build_app(config, conn, llm=_FixedRouter(command))
    client = _FakeSlackClient()
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MEMBER", "text": "send reminder"},
        say=replies.append,
        client=client,
    )
    assert len(client.posts) == 1
    assert replies[-1] == "Sent the order reminder."

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "send reminder"},
        say=replies.append,
        client=client,
    )
    assert len(client.posts) == 2
    assert client.posts[0]["text"].startswith("Reminder: place your lunch orders")
    assert replies[-1] == "Sent the order reminder."


def test_help_shows_only_audience_operations(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    app = build_app(config, conn, llm=_FixedRouter(MentionCommand("help")))
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "help"},
        say=replies.append,
        client=_FakeSlackClient(),
    )

    help_text = replies[0].casefold()
    assert "show current restaurants" in help_text
    assert "create a poll" in help_text
    assert "manager only" not in help_text
    assert "remove miznon" not in help_text
    assert "close the current poll" not in help_text
    assert "send the order reminder" not in help_text


def test_invalid_replacement_does_not_close_current_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("close_and_create_poll", count=999)),
    )
    replies = []
    client = _FakeSlackClient()

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "replace poll"},
        say=replies.append,
        client=client,
    )

    assert db.get_poll(conn, poll_id)["status"] == "open"
    assert client.posts == []
    assert client.updates == []
    assert "left the current poll open" in replies[0]


def test_empty_pool_replacement_does_not_close_current_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    poll_id = db.create_poll(conn, "C_TEST", [restaurant_id])
    db.set_restaurants_active(conn, [restaurant_id], active=False)
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("close_and_create_poll", count=4)),
    )
    replies = []

    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "replace poll"},
        say=replies.append,
        client=_FakeSlackClient(),
    )

    assert db.get_poll(conn, poll_id)["status"] == "open"
    assert "candidate list needs at least two" in replies[0]


def test_refresh_notification_failure_keeps_confirmation_confirmed(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    monkeypatch.setattr(
        "lunch_bot.discovery.lookup_restaurant",
        lambda _config, _name, _location=None, *, enforce_budget=True: Restaurant(
            name="Miznon Toronto",
            address="123 Bay St",
            place_id="new-place",
            maps_url="https://maps.example/new",
        ),
    )
    config = load_config(
        env={
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_CHANNEL_ID": "C_TEST",
            "SLACK_MANAGER_USER_IDS": "U_MANAGER",
        },
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    restaurant_id = db.upsert_restaurant(conn, Restaurant(name="Miznon"))
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(MentionCommand("refresh_location", queries=["Miznon"])),
    )
    client = _FailingUpdateClient()
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MANAGER", "text": "refresh location"},
        say=lambda _message: None,
        client=client,
    )
    token = client.posts[0]["blocks"][2]["elements"][0]["value"]
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}

    actions["restaurant_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_MANAGER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000603"},
        },
        client=client,
    )

    assert db.get_pending_restaurant_confirmation(conn, token)["status"] == "confirmed"
    assert db.get_restaurant(conn, restaurant_id).address == "123 Bay St"
    assert client.ephemeral


def test_add_confirmation_notification_failure_keeps_committed_state(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    monkeypatch.setattr(
        "lunch_bot.discovery.validate_suggestion",
        lambda _config, _name, _location=None: Restaurant(
            name="New Restaurant",
            place_id="new-restaurant",
            lat=43.65,
            lng=-79.39,
        ),
    )
    config = load_config(
        env={"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C_TEST"},
        load_dotenv=False,
        config_path="__none__.yaml",
    )
    conn = db.init_db(str(tmp_path / "lunch.db"))
    app = build_app(
        config,
        conn,
        llm=_FixedRouter(
            MentionCommand("add_to_pool", queries=["New Restaurant"])
        ),
    )
    client = _FailingUpdateClient()
    app.events["app_mention"](
        event={"channel": "C_TEST", "user": "U_MEMBER", "text": "add restaurant"},
        say=lambda _message: None,
        client=client,
    )
    token = client.posts[0]["blocks"][2]["elements"][0]["value"]
    actions = {pattern: handler for pattern, handler in app.actions if isinstance(pattern, str)}

    actions["restaurant_confirm"](
        ack=lambda: None,
        body={
            "actions": [{"value": token}],
            "user": {"id": "U_MEMBER"},
            "channel": {"id": "C_TEST"},
            "container": {"message_ts": "1700000000.000902"},
        },
        client=client,
    )

    assert [restaurant.name for restaurant in db.get_active_restaurants(conn)] == [
        "New Restaurant"
    ]
    assert db.get_pending_restaurant_confirmation(conn, token)["status"] == "confirmed"
    assert "Confirmed and added" in client.ephemeral[0]["text"]


@pytest.mark.parametrize('kind', ['create_poll', 'add_to_poll'])
def test_mentions_allow_last_week_winner(monkeypatch, tmp_path, kind):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr('slack_bolt.App', _FakeBoltApp)
    config = load_config(
        env={'SLACK_BOT_TOKEN': 'xoxb-test', 'SLACK_CHANNEL_ID': 'C_TEST'},
        load_dotenv=False, config_path='__none__.yaml',
    )
    conn = db.init_db(str(tmp_path / 'lunch.db'))
    winner = db.upsert_restaurant(conn, Restaurant(name='Last Winner'))
    other = db.upsert_restaurant(conn, Restaurant(name='Other Choice'))
    previous = db.create_poll(conn, 'C_TEST', [winner, other])
    db.close_poll(conn, previous, winner)
    conn.execute('UPDATE polls SET created_at = ? WHERE id = ?',
                 ((datetime.now(timezone.utc) - timedelta(days=7)).isoformat(), previous))
    conn.commit()
    if kind == 'add_to_poll':
        current = db.create_poll(conn, 'C_TEST', [other])
        db.set_poll_ts(conn, current, '123.456')
    app = build_app(config, conn, llm=_FixedRouter(
        MentionCommand(kind, queries=['Last Winner'], count=2 if kind == 'create_poll' else None)
    ))
    client = _FakeSlackClient()
    replies = []
    app.events['app_mention'](
        event={'channel': 'C_TEST', 'text': '<@U_BOT> include Last Winner'},
        say=replies.append, client=client,
    )
    current = db.get_open_poll(conn, 'C_TEST')
    assert winner in db.get_poll_option_ids(conn, current['id'])
    if kind == 'add_to_poll':
        assert client.updates
    else:
        assert client.posts


def test_router_insufficient_credit_explains_blocker(monkeypatch, tmp_path):
    monkeypatch.setattr('slack_bolt.App', _FakeBoltApp)
    config = load_config(env={'SLACK_BOT_TOKEN': 'xoxb-test', 'SLACK_CHANNEL_ID': 'C_TEST'},
                         load_dotenv=False, config_path='__none__.yaml')
    conn = db.init_db(str(tmp_path / 'lunch.db'))

    class CreditError(Exception):
        status_code = 400
        body = {'error': {'message': 'Your credit balance is too low to access the Anthropic API.'}}

    class CreditRouter:
        def route_message(self, text, context):
            raise CreditError()

    app = build_app(config, conn, llm=CreditRouter())
    replies = []
    app.events['app_mention'](
        event={'channel': 'C_TEST', 'user': 'U_REQUESTER',
               'text': '<@U_BOT> create a poll for this week'},
        say=replies.append, client=_FakeSlackClient(),
    )
    assert 'insufficient API credit' in replies[0]
    assert db.get_open_poll(conn, 'C_TEST') is None


@pytest.mark.parametrize("operation", ["remove_from_poll", "close_poll", "cancel_poll", "close_and_create_poll"])
def test_poll_management_is_scoped_to_request_channel(monkeypatch, tmp_path, operation):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(env={"SLACK_BOT_TOKEN": "test", "SLACK_CHANNEL_ID": "C_LEGACY"},
                         load_dotenv=False, config_path="__none__.yaml")
    conn = db.init_db(str(tmp_path / "multi.db"))
    ids = [db.upsert_restaurant(conn, Restaurant(name=name, cuisine=cuisine))
           for name, cuisine in [("Sushi", "Japanese"), ("Pizza", "Italian"), ("Curry", "Indian")]]
    router = _FixedRouter(MentionCommand("create_poll", count=2))
    app = build_app(config, conn, llm=router)
    client = _FakeSlackClient()
    replies = []

    def mention(channel):
        app.events["app_mention"](
            event={"channel": channel, "user": "U_MEMBER", "text": "explicit poll request"},
            say=replies.append, client=client,
        )

    for channel in ("C_A", "C_B"):
        mention(channel)
    a, b = (db.get_open_poll(conn, channel) for channel in ("C_A", "C_B"))
    assert a and b and a["id"] != b["id"]
    assert {post["channel"] for post in client.posts} == {"C_A", "C_B"}
    assert db.get_open_poll(conn, "C_LEGACY") is None
    b_options = db.get_poll_option_ids(conn, b["id"])
    a_option = db.get_poll_option_ids(conn, a["id"])[0]
    db.record_vote(conn, b["id"], b_options[0], "U_MEMBER")
    router.command = MentionCommand(operation, queries=[db.get_restaurant(conn, a_option).name], count=2)
    client.posts.clear()
    client.updates.clear()
    mention("C_A")
    assert db.get_poll(conn, b["id"])["status"] == "open"
    assert db.get_poll_option_ids(conn, b["id"]) == b_options
    assert db.tally_votes(conn, b["id"]) == {b_options[0]: 1}
    assert all(message["channel"] == "C_A" for message in client.posts + client.updates)
    assert {r.id for r in db.get_active_restaurants(conn)} == set(ids)
    if operation == "remove_from_poll":
        assert a_option not in db.get_poll_option_ids(conn, a["id"])
    elif operation == "cancel_poll":
        assert db.get_poll(conn, a["id"])["status"] == "cancelled"
    else:
        assert db.get_poll(conn, a["id"])["status"] == "closed"
    if operation == "close_and_create_poll":
        assert db.get_open_poll(conn, "C_A")["id"] != a["id"]


@pytest.mark.parametrize("operation", ["remove_from_pool", "rename_restaurant", "change_cuisine", "merge_restaurants"])
def test_members_cannot_modify_shared_candidates(monkeypatch, tmp_path, operation):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(env={"SLACK_BOT_TOKEN": "test"}, load_dotenv=False, config_path="__none__.yaml")
    conn = db.init_db(str(tmp_path / "multi.db"))
    rid = db.upsert_restaurant(conn, Restaurant(name="Sushi", cuisine="Japanese"))
    app = build_app(config, conn, llm=_FixedRouter(MentionCommand(operation, queries=["Sushi", "Changed"])))
    replies = []
    app.events["app_mention"](event={"channel": "C_ANY", "user": "U_MEMBER", "text": "edit shared list"},
                              say=replies.append, client=_FakeSlackClient())
    assert "Only a configured lunch-bot manager" in replies[-1]
    restaurant = db.get_restaurant(conn, rid)
    assert restaurant.active and restaurant.name == "Sushi" and restaurant.cuisine == "Japanese"


def test_vote_buttons_cannot_target_another_channel_poll(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(env={"SLACK_BOT_TOKEN": "test"}, load_dotenv=False, config_path="__none__.yaml")
    conn = db.init_db(str(tmp_path / "multi.db"))
    rid = db.upsert_restaurant(conn, Restaurant(name="Sushi"))
    poll_id = db.create_poll(conn, "C_A", [rid])
    db.set_poll_ts(conn, poll_id, "123.456")
    app = build_app(config, conn)
    vote = next(handler for pattern, handler in app.actions if hasattr(pattern, "match") and pattern.match("vote::1::1"))
    client = _FakeSlackClient()
    body = {"actions": [{"action_id": polls.vote_action_id(poll_id, rid)}], "user": {"id": "U_MEMBER"},
            "channel": {"id": "C_B"}, "container": {"message_ts": "123.456"}}
    vote(ack=lambda: None, body=body, client=client)
    assert db.tally_votes(conn, poll_id) == {}
    body["channel"]["id"] = "C_A"
    vote(ack=lambda: None, body=body, client=client)
    assert db.tally_votes(conn, poll_id) == {rid: 1}
    assert client.updates[-1]["channel"] == "C_A"


def test_member_can_confirm_bulk_poll_removal_in_original_channel(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(env={"SLACK_BOT_TOKEN": "test"}, load_dotenv=False, config_path="__none__.yaml")
    conn = db.init_db(str(tmp_path / "multi.db"))
    ids = [db.upsert_restaurant(conn, Restaurant(name=name, cuisine="Japanese")) for name in ("Sushi A", "Sushi B")]
    a = db.create_poll(conn, "C_A", ids)
    b = db.create_poll(conn, "C_B", ids)
    db.set_poll_ts(conn, a, "1.1")
    db.set_poll_ts(conn, b, "2.2")
    app = build_app(config, conn, llm=_FixedRouter(MentionCommand("remove_from_poll", cuisines=["Japanese"])))
    client = _FakeSlackClient()
    app.events["app_mention"](event={"channel": "C_A", "user": "U_MEMBER", "text": "remove Japanese from poll"},
                              say=lambda _: None, client=client)
    pending = conn.execute("SELECT * FROM pending_manager_actions").fetchone()
    assert pending and pending["slack_channel"] == "C_A"
    confirm = dict(app.actions)["manager_action_confirm"]
    body = {"actions": [{"value": pending["token"]}], "user": {"id": "U_MEMBER"},
            "channel": {"id": "C_B"}, "container": {"message_ts": "confirm.1"}}
    confirm(ack=lambda: None, body=body, client=client)
    assert db.get_poll_option_ids(conn, a) == ids
    assert db.get_pending_manager_action(conn, pending["token"])["status"] == "pending"
    body["channel"]["id"] = "C_A"
    confirm(ack=lambda: None, body=body, client=client)
    assert db.get_poll_option_ids(conn, a) == []
    assert db.get_poll_option_ids(conn, b) == ids
    assert all(db.get_restaurant(conn, rid).active for rid in ids)
    assert db.get_pending_manager_action(conn, pending["token"])["status"] == "confirmed"


def test_add_and_list_poll_use_current_channel_and_context(monkeypatch, tmp_path):
    monkeypatch.setattr("slack_bolt.App", _FakeBoltApp)
    config = load_config(env={"SLACK_BOT_TOKEN": "test"}, load_dotenv=False, config_path="__none__.yaml")
    conn = db.init_db(str(tmp_path / "multi.db"))
    ids = [db.upsert_restaurant(conn, Restaurant(name=name)) for name in ("Only A", "Only B", "New Choice")]
    a = db.create_poll(conn, "C_A", [ids[0]])
    b = db.create_poll(conn, "C_B", [ids[1]])
    db.set_poll_ts(conn, a, "1.1")
    db.set_poll_ts(conn, b, "2.2")

    class Router(_FixedRouter):
        def route_message(self, text, context):
            self.context = context
            return self.command

    router = Router(MentionCommand("add_to_poll", queries=["New Choice"]))
    app = build_app(config, conn, llm=router)
    client = _FakeSlackClient()
    replies = []
    event = {"channel": "C_B", "user": "U_MEMBER", "text": "add New Choice to poll"}
    app.events["app_mention"](event=event, say=replies.append, client=client)
    assert db.get_poll_option_ids(conn, a) == [ids[0]]
    assert db.get_poll_option_ids(conn, b) == [ids[1], ids[2]]
    assert client.updates[-1]["channel"] == "C_B"
    assert "Only B" in router.context.split("*Current lunch poll:*")[1]
    assert "Only A" not in router.context.split("*Current lunch poll:*")[1].split("The candidate list")[0]
    router.command = MentionCommand("list_poll")
    app.events["app_mention"](event=event, say=replies.append, client=client)
    assert "Only B" in replies[-1] and "New Choice" in replies[-1]
    assert "Only A" not in replies[-1]
