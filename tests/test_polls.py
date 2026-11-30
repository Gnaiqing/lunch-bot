"""Poll rendering tests for percentages, voter mentions, and Maps links."""

from urllib.parse import parse_qs, urlsplit

import pytest

from lunch_bot import polls
from lunch_bot.models import Restaurant


def test_poll_blocks_show_vote_share_voters_and_map_link():
    restaurants = [
        Restaurant(
            id=1,
            name="Miznon",
            cuisine="Mediterranean",
            maps_url="https://maps.example/miznon",
        ),
        Restaurant(id=2, name="Raku", cuisine="Japanese"),
    ]

    blocks = polls.build_poll_blocks(
        7,
        restaurants,
        tally={1: 2, 2: 1},
        voters={1: ["U_ALEX", "U_JESSE"], 2: ["U_JESSE"]},
    )

    miznon = blocks[1]["text"]["text"]
    raku = blocks[2]["text"]["text"]
    assert "<https://maps.example/miznon|Miznon> [Mediterranean]" in miznon
    assert "67% (2)" in miznon
    assert "<@U_ALEX>, <@U_JESSE>" in miznon
    assert "33% (1)" in raku
    assert "<@U_JESSE>" in raku


def test_empty_poll_renders_zero_percent_without_voters():
    blocks = polls.build_poll_blocks(
        1, [Restaurant(id=1, name="No Votes", cuisine="Other")]
    )
    assert "0% (0)" in blocks[1]["text"]["text"]


def test_percentage_rounds_half_up_like_poll_apps():
    restaurants = [Restaurant(id=index, name=str(index)) for index in range(1, 5)]
    blocks = polls.build_poll_blocks(
        1, restaurants, tally={1: 2, 2: 3, 3: 2, 4: 1}
    )
    assert "25% (2)" in blocks[1]["text"]["text"]
    assert "38% (3)" in blocks[2]["text"]["text"]
    assert "25% (2)" in blocks[3]["text"]["text"]
    assert "13% (1)" in blocks[4]["text"]["text"]


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize(
    "location",
    [
        {},
        {"address": "123 King St W, Toronto"},
        {"place_id": "exact-place", "address": "123 King St W, Toronto"},
    ],
)
def test_legacy_restaurants_without_saved_maps_urls_remain_linked(closed, location):
    restaurant = Restaurant(id=3, name="Café & Sandwiches", **location)
    blocks = polls.build_poll_blocks(7, [restaurant], closed=closed)
    text = blocks[1]["text"]["text"]
    url = text.split("<", 1)[1].split("|", 1)[0]
    assert url.startswith("https://www.google.com/maps/search/?")
    params = parse_qs(urlsplit(url).query)
    assert params["api"] == ["1"]
    expected_query = restaurant.name
    if restaurant.address:
        expected_query += " " + restaurant.address
    assert params["query"] == [expected_query]
    assert params.get("query_place_id") == (
        [restaurant.place_id] if restaurant.place_id else None
    )
    assert "|Café & Sandwiches>" in text
