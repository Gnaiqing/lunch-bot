"""Slack Bolt app wiring (Socket Mode).

Registers two kinds of handlers:

1. ``app_mention`` — a member @-mentions the bot to suggest a restaurant. The
   free text is parsed by the LLM, validated via Google Places, and added to the
   pool.
2. Poll button actions — a member clicks a "Vote" button; the vote is recorded
   and the poll message is refreshed with the new tally.

``slack_bolt`` is imported lazily inside :func:`build_app` so the rest of the
package (and the pure-logic tests) can be imported without slack-bolt installed.

TODO(user): create the Slack app, add the scopes documented in the README, enable
Socket Mode, and provide the tokens via environment variables.
"""

from __future__ import annotations

import json
import logging
import random
import re
import uuid
from dataclasses import replace

from . import db, polls
from .commands import (
    MUTATING_COMMAND_KINDS,
    MentionCommand,
    parse_mention_command,
)
from .config import Config
from .models import Restaurant
from .selection import select_candidates

# Matches a leading "<@U123ABC>" mention so we can strip it before parsing.
_MENTION_RE = re.compile(r"<@[^>]+>")


def _strip_mentions(text: str) -> str:
    return _MENTION_RE.sub("", text or "").strip()


def build_app(config: Config, conn, llm=None):
    """Construct and return a configured slack_bolt ``App``.

    Args:
        config: Resolved configuration (Slack tokens required).
        conn: Open sqlite3 connection.
        llm: Optional :class:`lunch_bot.llm.LLMClient` for suggestion parsing.

    Returns:
        A ``slack_bolt.App`` instance ready to be driven by ``SocketModeHandler``.
    """
    from slack_bolt import App  # lazy import — optional dependency

    # Socket Mode authenticates via the app-level + bot tokens; the signing secret
    # is only used by an HTTP request receiver, which we don't run. Require just
    # the bot token here and pass the signing secret through only when it happens
    # to be set (it may be ``None``).
    config.require("slack_bot_token")

    app = App(
        token=config.slack_bot_token,
        signing_secret=config.slack_signing_secret,
    )

    def is_manager(user_id: str | None) -> bool:
        return bool(user_id and user_id in config.manager_user_ids)

    # Import here to avoid a cycle at module load; discovery pulls in googlemaps
    # only when actually called.
    from .discovery import google_maps_url, lookup_restaurant, validate_suggestion

    def find_restaurant_suggestion(query: str, *, enforce_budget: bool = True):
        """Resolve a query through Google Places without persisting anything."""
        name = query
        location_hint = None
        if llm is not None:
            try:
                parsed = llm.parse_suggestion(query)
                name = parsed.get("name") or query
                location_hint = parsed.get("location_hint")
            except Exception:  # pragma: no cover - provider best-effort
                pass

        try:
            if enforce_budget:
                restaurant = validate_suggestion(config, name, location_hint)
            else:
                # A manager may refresh metadata for an already-approved
                # candidate even when Google's coarse price level is above the
                # discovery budget. Restaurant and distance checks still apply.
                restaurant = lookup_restaurant(
                    config,
                    name,
                    location_hint,
                    enforce_budget=False,
                )
        except Exception as exc:  # pragma: no cover - network best-effort
            return None, f"Couldn't validate '{name}' right now: {exc}"
        if restaurant is None:
            qualifier = " within our budget" if enforce_budget else ""
            return None, f"Hmm, I couldn't find a nearby restaurant named '{name}' on Google Places{qualifier}."

        return restaurant, None

    def request_restaurant_confirmation(
        query: str,
        event: dict,
        client,
        *,
        target: str,
        poll_id: int | None = None,
        target_restaurant_id: int | None = None,
    ) -> tuple[bool, str | None]:
        """Post a confirmation card while keeping the match out of the pool."""
        restaurant, error = find_restaurant_suggestion(
            query,
            enforce_budget=target != "refresh",
        )
        if restaurant is None:
            return False, error
        user_id = event.get("user")
        channel = event.get("channel")
        if not user_id or not channel:
            return False, "I couldn't identify the requesting user or channel."

        token = uuid.uuid4().hex
        db.create_pending_restaurant_confirmation(
            conn,
            token=token,
            slack_user_id=user_id,
            slack_channel=channel,
            query=query,
            target=target,
            poll_id=poll_id,
            restaurant=restaurant,
            target_restaurant_id=target_restaurant_id,
        )
        details = [f"*{restaurant.name}*"]
        if restaurant.address:
            details.append(restaurant.address)
        if restaurant.price_level is not None:
            details.append(f"Google price level: {restaurant.price_level}/4")
        maps_url = restaurant.maps_url or google_maps_url(
            restaurant.name, restaurant.place_id
        )
        details.append(f"<{maps_url}|Open in Google Maps>")
        destination = "the candidate list"
        if target == "poll":
            destination += " and the current poll"
        elif target == "refresh":
            destination = "the existing restaurant's stored location"
        blocks = [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "I found this Google Maps result:\n" + "\n".join(details),
                },
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"Is this the restaurant you meant? It will only be added to {destination} after you confirm.",
                },
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "style": "primary",
                        "text": {"type": "plain_text", "text": "Confirm"},
                        "action_id": "restaurant_confirm",
                        "value": token,
                    },
                    {
                        "type": "button",
                        "style": "danger",
                        "text": {"type": "plain_text", "text": "Not this one"},
                        "action_id": "restaurant_cancel",
                        "value": token,
                    },
                ],
            },
        ]
        try:
            client.chat_postMessage(
                channel=channel,
                text=f"Please confirm the Google Maps match for {restaurant.name}.",
                blocks=blocks,
            )
        except Exception:
            claimed = db.claim_pending_restaurant_confirmation(conn, token, user_id)
            if claimed is not None:
                db.resolve_pending_restaurant_confirmation(conn, token, "failed")
            return False, "I found a match but couldn't post the confirmation card."
        return True, None

    def choose_from_pool(
        query: str,
        *,
        excluding: set[int] | None = None,
        cuisine: bool = False,
    ) -> tuple[Restaurant | None, list[str]]:
        """Resolve one entity, returning ambiguity instead of guessing a name."""
        excluding = excluding or set()
        available = [
            restaurant for restaurant in db.get_active_restaurants(conn)
            if restaurant.id not in excluding
        ]
        def normalized(value: str) -> str:
            return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()

        needle = normalized(query)
        if cuisine:
            matches = [
                restaurant for restaurant in available
                if normalized(restaurant.cuisine or "") == needle
            ]
        else:
            matches = [
                restaurant
                for restaurant in available
                if normalized(restaurant.name) == needle
            ]
            if not matches:
                matches = [
                    restaurant
                    for restaurant in available
                    if needle in normalized(restaurant.name)
                ]
        if not matches:
            return None, []
        if not cuisine and len(matches) > 1:
            return None, [restaurant.name for restaurant in matches]
        selected = select_candidates(
            matches,
            n=1,
            rng=random.Random(),
        )[0]
        return selected, []

    def removal_targets(
        restaurants: list[Restaurant], command: MentionCommand
    ) -> tuple[list[Restaurant], list[str]]:
        """Resolve explicit names/categories without randomly choosing a match."""
        selected: dict[int, Restaurant] = {}
        failures: list[str] = []

        def normalized(value: str) -> str:
            return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()

        for query in command.queries:
            needle = normalized(query)
            matches = [r for r in restaurants if normalized(r.name) == needle]
            if not matches:
                matches = [r for r in restaurants if needle in normalized(r.name)]
            if not matches:
                failures.append(f"I couldn't find '{query}' in that collection.")
            elif len(matches) > 1:
                failures.append(
                    f"'{query}' matches multiple restaurants: "
                    + ", ".join(r.name for r in matches)
                    + ". Please use the full name."
                )
            else:
                selected[matches[0].id] = matches[0]

        for cuisine in command.cuisines:
            needle = normalized(cuisine)
            matches = [
                r for r in restaurants if normalized(r.cuisine or "Other") == needle
            ]
            if not matches:
                failures.append(f"I couldn't find any '{cuisine}' items in that collection.")
            for restaurant in matches:
                selected[restaurant.id] = restaurant
        return list(selected.values()), failures

    def restaurant_list_text() -> str:
        restaurants = sorted(
            db.get_active_restaurants(conn),
            key=lambda restaurant: ((restaurant.cuisine or "Other").casefold(), restaurant.name.casefold()),
        )
        if not restaurants:
            return "The candidate list is empty. Suggest one with `@lunch-bot add <restaurant> to the candidate list`."
        grouped: dict[str, list[str]] = {}
        for restaurant in restaurants:
            grouped.setdefault(restaurant.cuisine or "Other", []).append(restaurant.name)
        lines = [f"*Current restaurant candidates ({len(restaurants)}):*"]
        lines.extend(f"• *{cuisine}:* {', '.join(names)}" for cuisine, names in grouped.items())
        return "\n".join(lines)

    def explore_restaurants_text(command: MentionCommand) -> str:
        from .discovery import explore_nearby_restaurants

        requested_count = command.count or 10
        limit = max(5, min(requested_count, 10))
        existing = db.get_active_restaurants(conn) + db.get_inactive_restaurants(conn)
        try:
            results = explore_nearby_restaurants(
                config,
                existing,
                limit=limit,
            )
        except Exception as exc:  # pragma: no cover - provider/network best-effort
            return f"I couldn't explore Google Places right now: {exc}"
        if not results:
            return (
                "I couldn't find any new restaurants matching all criteria: within 5 km, "
                "Google rating above 3.0, and known price level 0–2."
            )
        lines = [
            f"*Nearby restaurants to explore ({len(results)}):*",
            "Not currently in the candidate database; nothing was added. "
            "Google price level 0–2 is an approximate proxy for the ~$30/person target.",
        ]
        for result in results:
            restaurant = result.restaurant
            distance_km = result.distance_m / 1_000
            rating_count = (
                f" from {result.rating_count:,} ratings"
                if result.rating_count
                else ""
            )
            lines.append(
                f"• *<{restaurant.maps_url}|{restaurant.name}>* — "
                f"{result.rating:.1f}/5{rating_count}; "
                f"price level {restaurant.price_level}/4; {distance_km:.1f} km away"
                + (f"\n  {restaurant.address}" if restaurant.address else "")
            )
        if len(results) < limit:
            lines.append(
                f"Only {len(results)} restaurant(s) matched every criterion in the available results."
            )
        return "\n".join(lines)

    def current_poll_text(channel: str) -> str:
        poll = db.get_open_poll(conn, channel)
        if poll is None:
            return "There is no open lunch poll right now."
        option_ids = db.get_poll_option_ids(conn, poll["id"])
        tally = db.tally_votes(conn, poll["id"])
        lines = ["*Current lunch poll:*"]
        for restaurant_id in option_ids:
            restaurant = db.get_restaurant(conn, restaurant_id)
            if restaurant is not None:
                count = tally.get(restaurant_id, 0)
                lines.append(f"• {restaurant.name} — {count} vote{'s' if count != 1 else ''}")
        return "\n".join(lines)

    def conversation_context(channel: str) -> str:
        restaurants = sorted(
            db.get_active_restaurants(conn), key=lambda restaurant: restaurant.name.casefold()
        )
        names = ", ".join(
            f"{restaurant.name} [{restaurant.cuisine or 'Other'}]"
            for restaurant in restaurants
        )
        return (
            f"Current channel: {channel}. Poll commands apply only to this channel.\n"
            f"Automatic scheduler enabled: {config.scheduler_enabled}. "
            f"Configured schedule (used only when enabled): poll {config.schedule['poll_create'].day} "
            f"{config.schedule['poll_create'].time_str}, close "
            f"{config.schedule['poll_close'].day} {config.schedule['poll_close'].time_str}, "
            f"timezone {config.timezone}.\n"
            f"Candidate restaurants ({len(restaurants)}): {names or 'none'}.\n"
            f"{current_poll_text(channel)}\n"
            "The candidate list is the reusable set of all active restaurants; the current "
            "poll is only this week's subset. Everyone may add candidates or poll choices. "
            "Everyone may create, change, close, or cancel polls in any channel. Only "
            "configured managers may edit or remove shared candidate restaurants. Adding "
            "to a poll also keeps the restaurant in the candidate list."
        )

    def update_poll_message(poll_id: int, client) -> bool:
        with polls.POLL_MESSAGE_LOCK:
            poll = db.get_poll(conn, poll_id)
            if poll is None or poll["status"] != "open" or not poll["slack_ts"]:
                return False
            option_ids = db.get_poll_option_ids(conn, poll_id)
            restaurants = [
                db.get_restaurant(conn, restaurant_id) for restaurant_id in option_ids
            ]
            restaurants = [
                restaurant for restaurant in restaurants if restaurant is not None
            ]
            client.chat_update(
                channel=poll["slack_channel"],
                ts=poll["slack_ts"],
                blocks=polls.build_poll_blocks(
                    poll_id,
                    restaurants,
                    tally=db.tally_votes(conn, poll_id),
                    voters=db.get_poll_voters(conn, poll_id),
                ),
                text="Lunch poll updated",
            )
            return True

    def add_poll_options_and_update(
        poll_id: int, restaurant_ids: list[int], client
    ) -> tuple[list[int], list[int], bool]:
        with polls.POLL_MESSAGE_LOCK:
            added_ids = []
            rejected_ids = []
            try:
                for restaurant_id in restaurant_ids:
                    if db.add_poll_option_if_open(
                        conn,
                        poll_id,
                        restaurant_id,
                        max_options=config.max_poll_options,
                    ):
                        added_ids.append(restaurant_id)
                    else:
                        rejected_ids.append(restaurant_id)
                if not added_ids:
                    return added_ids, rejected_ids, False
                updated = update_poll_message(poll_id, client)
            except Exception:
                for restaurant_id in added_ids:
                    db.remove_poll_option(conn, poll_id, restaurant_id)
                raise
            if not updated:
                for restaurant_id in added_ids:
                    db.remove_poll_option(conn, poll_id, restaurant_id)
            return added_ids, rejected_ids, updated

    def handle_create_poll(command: MentionCommand, event, say, client) -> None:
        if command.count is not None:
            count = command.count
        elif len(command.queries) >= 2:
            # "Create a poll with A, B, and C" naturally means those three
            # choices; a single named inclusion still fills to the configured size.
            count = len(command.queries)
        else:
            count = config.poll_size
        if not 2 <= count <= config.max_poll_options:
            say(f"Please request between 2 and {config.max_poll_options} poll choices.")
            return

        required_ids: list[int] = []
        unresolved: list[str] = []
        entities = [(query, False) for query in command.queries]
        entities.extend((query, True) for query in command.cuisines)
        for query, is_cuisine in entities:
            restaurant, ambiguous = choose_from_pool(
                query, excluding=set(required_ids),
                cuisine=is_cuisine
            )
            if ambiguous:
                unresolved.append(
                    f"'{query}' matches multiple restaurants: {', '.join(ambiguous)}. "
                    "Please use the full name."
                )
                continue
            if restaurant is not None and restaurant.id is not None:
                required_ids.append(restaurant.id)
                continue
            if is_cuisine:
                unresolved.append(
                    f"There are no available {query} restaurants in the candidate list."
                )
                continue
            requested, error = request_restaurant_confirmation(
                query, event, client, target="pool"
            )
            if requested:
                unresolved.append(
                    f"Confirm the Google Maps match for '{query}', then request the poll again."
                )
            else:
                unresolved.append(error or query)
        if unresolved:
            say("I couldn't resolve every requested choice:\n• " + "\n• ".join(unresolved))
            return

        from .scheduler import create_weekly_poll

        poll_id = create_weekly_poll(
            replace(config, slack_channel_id=event["channel"]),
            conn,
            client,
            poll_size=count,
            required_restaurant_ids=required_ids,
        )
        if poll_id is None:
            if db.get_open_poll(conn, event["channel"]) is not None:
                say(
                    "There is already an open lunch poll, so I left it and its votes "
                    "unchanged. Add choices with `@lunch-bot add <restaurant or cuisine> "
                    "to the open poll`."
                )
            else:
                say(
                    "I couldn't create the poll. Check the bot logs and make sure "
                    "the candidate list is not empty."
                )

    def handle_add_to_poll(command: MentionCommand, event, say, client) -> None:
        poll = db.get_open_poll(conn, event["channel"])
        if poll is None:
            say("There is no open poll. Create one first with `@lunch-bot create a poll with 4 choices`.")
            return
        if not poll["slack_ts"]:
            say("The open poll has no Slack message to update.")
            return

        existing_ids = set(db.get_poll_option_ids(conn, poll["id"]))
        pending_additions: list[Restaurant] = []
        failures: list[str] = []
        entities = [(query, False) for query in command.queries]
        entities.extend((query, True) for query in command.cuisines)
        for query, is_cuisine in entities:
            if len(existing_ids) + len(pending_additions) >= config.max_poll_options:
                failures.append(
                    f"The poll already has the maximum of {config.max_poll_options} choices."
                )
                break
            pending_ids = {
                restaurant.id
                for restaurant in pending_additions
                if restaurant.id is not None
            }
            excluded_ids = existing_ids | pending_ids
            if not is_cuisine:
                existing_match, ambiguous = choose_from_pool(query)
                if ambiguous:
                    failures.append(
                        f"'{query}' matches multiple restaurants: {', '.join(ambiguous)}. "
                        "Please use the full name."
                    )
                    continue
                if existing_match is not None and existing_match.id in excluded_ids:
                    failures.append(f"'{existing_match.name}' is already in the poll.")
                    continue

            restaurant, ambiguous = choose_from_pool(
                query,
                excluding=excluded_ids,
                cuisine=is_cuisine,
            )
            if ambiguous:
                failures.append(
                    f"'{query}' matches multiple restaurants: {', '.join(ambiguous)}. "
                    "Please use the full name."
                )
                continue
            if restaurant is None:
                if is_cuisine:
                    failures.append(
                        f"There are no available {query} restaurants in the candidate list."
                    )
                    continue
                requested, error = request_restaurant_confirmation(
                    query, event, client, target="poll", poll_id=poll["id"]
                )
                if requested:
                    failures.append(
                        f"Waiting for your confirmation before adding '{query}' to the poll."
                    )
                else:
                    failures.append(error or f"Couldn't resolve '{query}'.")
                continue
            pending_additions.append(restaurant)

        if not pending_additions:
            say("\n".join(failures) if failures else "No new choices were added.")
            return

        try:
            added_ids, rejected_ids, updated = add_poll_options_and_update(
                poll["id"],
                [
                    restaurant.id
                    for restaurant in pending_additions
                    if restaurant.id is not None
                ],
                client,
            )
        except Exception as exc:  # pragma: no cover - Slack network best-effort
            say(f"I couldn't update the Slack poll, so I rolled back the new choices: {exc}")
            return
        if not updated:
            say("The poll changed while I was updating it, so I rolled back the new choices.")
            return

        if rejected_ids:
            failures.append(
                "Some requested choices were already in the poll, the poll closed, "
                "or the poll reached its maximum size."
            )
        db.increment_selection_counts(conn, added_ids)
        names = [db.get_restaurant(conn, restaurant_id).name for restaurant_id in added_ids]
        message = "Added to the current poll: *" + "*, *".join(names) + "*."
        if failures:
            message += "\n" + "\n".join(failures)
        say(message)

    def request_bulk_confirmation(
        command: MentionCommand,
        event: dict,
        client,
        targets: list[Restaurant],
        *,
        from_pool: bool,
        poll_id: int | None,
    ) -> bool:
        token = uuid.uuid4().hex
        payload = json.dumps(
            {
                "kind": command.kind,
                "queries": command.queries,
                "cuisines": command.cuisines,
                "from_pool": from_pool,
                "target_ids": [restaurant.id for restaurant in targets],
                "poll_id": poll_id,
            }
        )
        db.create_pending_manager_action(
            conn,
            token=token,
            slack_user_id=event.get("user"),
            slack_channel=event.get("channel"),
            action="bulk_remove",
            payload=payload,
        )
        names = ", ".join(restaurant.name for restaurant in targets)
        try:
            client.chat_postMessage(
                channel=event.get("channel"),
                text=f"Confirm removal of {len(targets)} restaurants: {names}",
                blocks=[
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f"This will remove *{len(targets)}* restaurants:\n{names}",
                        },
                    },
                    {
                        "type": "actions",
                        "elements": [
                            {
                                "type": "button",
                                "style": "danger",
                                "text": {"type": "plain_text", "text": "Confirm removal"},
                                "action_id": "manager_action_confirm",
                                "value": token,
                            },
                            {
                                "type": "button",
                                "text": {"type": "plain_text", "text": "Cancel"},
                                "action_id": "manager_action_cancel",
                                "value": token,
                            },
                        ],
                    },
                ],
            )
        except Exception:  # pragma: no cover - Slack network best-effort
            db.resolve_pending_manager_action(conn, token, "failed")
            return False
        return True

    def handle_remove(
        command: MentionCommand,
        event: dict,
        say,
        client,
        *,
        from_pool: bool,
        confirmed: bool = False,
        confirmed_target_ids: list[int] | None = None,
        confirmed_poll_id: int | None = None,
    ) -> bool:
        if confirmed:
            # A confirmation applies to the poll visible when its card was
            # created. Never substitute a replacement poll that opened later.
            poll = (
                db.get_poll(conn, confirmed_poll_id)
                if confirmed_poll_id is not None
                else None
            )
            if poll is not None and poll["status"] != "open":
                poll = None
        else:
            poll = db.get_open_poll(conn, event["channel"])
        poll_option_ids = set(db.get_poll_option_ids(conn, poll["id"])) if poll else set()

        if from_pool:
            collection = db.get_active_restaurants(conn)
            collection_name = "candidate list"
        else:
            if poll is None:
                say("There is no open poll to remove choices from.")
                return False
            collection = [
                restaurant
                for restaurant_id in poll_option_ids
                if (restaurant := db.get_restaurant(conn, restaurant_id)) is not None
            ]
            collection_name = "current poll"

        if confirmed_target_ids is None:
            targets, failures = removal_targets(collection, command)
        else:
            targets = [
                restaurant
                for restaurant_id in confirmed_target_ids
                if (restaurant := db.get_restaurant(conn, restaurant_id)) is not None
                and (from_pool or restaurant_id in poll_option_ids)
            ]
            missing_count = len(confirmed_target_ids) - len(targets)
            failures = (
                [f"{missing_count} approved item(s) were no longer available."]
                if missing_count
                else []
            )
        if not targets:
            say("\n".join(failures) if failures else "No matching restaurants were removed.")
            return False
        if len(targets) > 1 and not confirmed:
            requested = request_bulk_confirmation(
                command,
                event,
                client,
                targets,
                from_pool=from_pool,
                poll_id=poll["id"] if poll is not None else None,
            )
            say(
                "Please confirm the bulk removal using the card above. Nothing has changed yet."
                if requested
                else "I couldn't post the confirmation card, so nothing was changed."
            )
            return requested

        target_ids = {restaurant.id for restaurant in targets}
        poll_removals = target_ids & poll_option_ids
        if poll_removals:
            with polls.POLL_MESSAGE_LOCK:
                live_poll = db.get_poll(conn, poll["id"]) if poll else None
                if live_poll is None or live_poll["status"] != "open":
                    if not from_pool:
                        say("The approved poll is no longer open, so I changed nothing.")
                        return False
                    # Candidate removal still applies, but never rewrite a closed
                    # poll or whichever replacement poll is now current.
                    poll_removals = set()
                elif not live_poll["slack_ts"]:
                    say("The open poll has no Slack message to update, so I changed nothing.")
                    return False

                if poll_removals:
                    remaining_ids = [
                        restaurant_id
                        for restaurant_id in db.get_poll_option_ids(conn, live_poll["id"])
                        if restaurant_id not in poll_removals
                    ]
                    remaining = [
                        restaurant
                        for restaurant_id in remaining_ids
                        if (restaurant := db.get_restaurant(conn, restaurant_id)) is not None
                    ]
                    current_tally = db.tally_votes(conn, live_poll["id"])
                    current_voters = db.get_poll_voters(conn, live_poll["id"])
                    try:
                        client.chat_update(
                            channel=live_poll["slack_channel"],
                            ts=live_poll["slack_ts"],
                            blocks=polls.build_poll_blocks(
                                live_poll["id"],
                                remaining,
                                tally={
                                    restaurant_id: current_tally.get(restaurant_id, 0)
                                    for restaurant_id in remaining_ids
                                },
                                voters={
                                    restaurant_id: current_voters.get(restaurant_id, [])
                                    for restaurant_id in remaining_ids
                                },
                            ),
                            text="Lunch poll updated",
                        )
                    except Exception as exc:  # pragma: no cover - Slack network best-effort
                        say(f"I couldn't update the Slack poll, so I changed nothing: {exc}")
                        return False
                    for restaurant_id in poll_removals:
                        db.remove_poll_option(conn, live_poll["id"], restaurant_id)

        if from_pool:
            db.set_restaurants_active(conn, target_ids, active=False)

        names = ", ".join(f"*{restaurant.name}*" for restaurant in targets)
        message = f"Removed {names} from the {collection_name}."
        if from_pool and poll_removals:
            message += " Matching choices and their votes were also removed from the current poll."
        elif not from_pool:
            message += " The restaurants remain available in the candidate list."
        if failures:
            message += "\n" + "\n".join(failures)
        say(message)
        return True

    def handle_close_poll(
        command: MentionCommand,
        event: dict,
        say,
        client,
        *,
        create_new: bool,
    ) -> None:
        from .scheduler import close_poll_and_announce

        open_poll = db.get_open_poll(conn, event["channel"])

        # A combined close-and-create command is destructive. Validate everything
        # we can before closing the valid poll so a bad size or empty pool cannot
        # leave the channel without any poll at all.
        if create_new:
            replacement_count = command.count or config.poll_size
            unchanged = (
                "I left the current poll open."
                if open_poll is not None
                else "No poll was changed."
            )
            if not 2 <= replacement_count <= config.max_poll_options:
                say(
                    f"Please request between 2 and {config.max_poll_options} poll choices. "
                    + unchanged
                )
                return
            if len(db.get_active_restaurants(conn)) < 2:
                say(
                    "I can't create a replacement because the candidate list needs at "
                    f"least two active restaurants. {unchanged}"
                )
                return

        if open_poll is None and not create_new:
            say("There is no open poll to close.")
            return

        closed = False
        if open_poll is not None:
            try:
                closed = close_poll_and_announce(
                    replace(config, slack_channel_id=event["channel"]),
                    conn,
                    client,
                    expected_poll_id=open_poll["id"],
                )
            except Exception as exc:  # pragma: no cover - Slack network best-effort
                # Closing/tallying is atomic and may have succeeded before an
                # announcement call failed. Never reopen it or claim otherwise.
                observed_poll = db.get_poll(conn, open_poll["id"])
                closed = observed_poll is not None and observed_poll["status"] == "closed"
                if closed:
                    say(f"The poll was closed, but I couldn't post its announcement: {exc}")
                else:
                    say(f"I couldn't close the current poll: {exc}")
                    return
            if not closed:
                say("The poll you requested to close is no longer open; this request was already handled.")
                return

        if create_new:
            if open_poll is None:
                say("There was no open poll to close. I'll start the requested new poll.")
            handle_create_poll(
                MentionCommand("create_poll", count=command.count), event, say, client
            )
        elif closed:
            say("Closed the current poll. Voting is now disabled.")

    def handle_restore(command: MentionCommand, say) -> None:
        inactive = db.get_inactive_restaurants(conn)
        targets, failures = removal_targets(inactive, command)
        if not targets:
            say("\n".join(failures) if failures else "No inactive candidates matched.")
            return
        db.set_restaurants_active(conn, [restaurant.id for restaurant in targets], active=True)
        say("Restored to the candidate list: *" + "*, *".join(r.name for r in targets) + "*.")

    def handle_metadata_change(command: MentionCommand, event, say, client) -> None:
        active = db.get_active_restaurants(conn)
        source_command = MentionCommand("lookup", queries=[command.queries[0]])
        sources, failures = removal_targets(active, source_command)
        if len(sources) != 1:
            say("\n".join(failures) if failures else "Please use the exact restaurant name.")
            return
        source = sources[0]
        poll = db.get_open_poll(conn, event["channel"])
        poll_option_ids = set(db.get_poll_option_ids(conn, poll["id"])) if poll else set()
        refresh_poll = source.id in poll_option_ids

        if command.kind == "rename_restaurant":
            db.rename_restaurant(conn, source.id, command.queries[1])
            message = f"Renamed *{source.name}* to *{command.queries[1]}*."
        elif command.kind == "change_cuisine":
            db.set_cuisine(conn, source.id, command.cuisines[0])
            message = f"Changed *{source.name}* to category *{command.cuisines[0]}*."
        elif command.kind == "merge_restaurants":
            destination_command = MentionCommand("lookup", queries=[command.queries[1]])
            destinations, destination_failures = removal_targets(active, destination_command)
            if len(destinations) != 1:
                say(
                    "\n".join(destination_failures)
                    if destination_failures
                    else "Please use the exact destination restaurant name."
                )
                return
            destination = destinations[0]
            if destination.id == source.id:
                say("Those names resolve to the same restaurant; nothing changed.")
                return
            refresh_poll = refresh_poll or destination.id in poll_option_ids
            db.merge_restaurants(conn, source.id, destination.id)
            message = f"Merged duplicate *{source.name}* into *{destination.name}*."
        else:  # refresh_location
            search_query = command.queries[1] if len(command.queries) > 1 else source.name
            requested, error = request_restaurant_confirmation(
                search_query,
                event,
                client,
                target="refresh",
                target_restaurant_id=source.id,
            )
            say(
                "Please confirm the replacement Google Maps result above; nothing changed yet."
                if requested
                else (error or "I couldn't find a replacement location.")
            )
            return

        if poll and refresh_poll:
            try:
                update_poll_message(poll["id"], client)
            except Exception as exc:  # pragma: no cover - Slack network best-effort
                message += (
                    " The database change was saved, but I couldn't refresh the "
                    f"poll message: {exc}"
                )
        say(message)

    def handle_cancel_poll(channel: str, say, client) -> None:
        with polls.POLL_MESSAGE_LOCK:
            poll = db.get_open_poll(conn, channel)
            if poll is None:
                say("There is no open poll to cancel.")
                return
            if not db.cancel_poll_if_open(conn, poll["id"]):
                say("The poll was already closed or cancelled.")
                return
            restaurants = [
                restaurant
                for restaurant_id in db.get_poll_option_ids(conn, poll["id"])
                if (restaurant := db.get_restaurant(conn, restaurant_id)) is not None
            ]
            if poll["slack_ts"]:
                try:
                    client.chat_update(
                        channel=poll["slack_channel"],
                        ts=poll["slack_ts"],
                        blocks=polls.build_poll_blocks(
                            poll["id"],
                            restaurants,
                            tally=db.tally_votes(conn, poll["id"]),
                            voters=db.get_poll_voters(conn, poll["id"]),
                            closed=True,
                            header="🍽️ Group Lunch — Cancelled",
                        ),
                        text="Lunch poll cancelled",
                    )
                except Exception as exc:  # pragma: no cover - Slack network best-effort
                    say(
                        "The poll was cancelled in the database, but I couldn't refresh its "
                        f"Slack message: {exc}"
                    )
                    return
        say("Cancelled the current poll without selecting or recording a winner.")

    @app.event("app_mention")
    def handle_app_mention(event, say, client):
        """Handle conversational poll management and restaurant requests."""
        text = _strip_mentions(event.get("text", ""))
        if text.casefold().strip(" .!?") in {
            "yes",
            "yep",
            "yeah",
            "ok",
            "okay",
            "confirm",
        }:
            say(
                "Please repeat the complete action you want me to take, including whether "
                "it applies to the current poll or the candidate list. I did not change anything."
            )
            return
        if llm is not None:
            try:
                command = llm.route_message(text, conversation_context(event["channel"]))
            except Exception as exc:  # provider/network best-effort
                logging.getLogger(__name__).warning(
                    "Language routing failed (provider=%s, error=%s, status=%s)",
                    config.llm_provider, type(exc).__name__, getattr(exc, "status_code", None),
                )
                fallback = parse_mention_command(text)
                if fallback.kind in MUTATING_COMMAND_KINDS or fallback.kind == "conversation":
                    body = getattr(exc, "body", None)
                    if (
                        config.llm_provider == "anthropic"
                        and isinstance(body, dict)
                        and "credit balance is too low" in str(body).lower()
                    ):
                        say(
                            "The Anthropic account has insufficient API credit, so I did not "
                            "change anything. Please ask the bot administrator to add credit "
                            "or configure another LLM provider, then try again."
                        )
                        return
                    say(
                        "I couldn't safely understand that request, so I did not change anything. "
                        "Please try again or mention me with `help`."
                    )
                    return
                command = fallback
        else:
            # Keep useful read-only behaviour when the model is unavailable, but
            # never authorize a mutation through the legacy regex parser.
            command = parse_mention_command(text)
            if command.kind in MUTATING_COMMAND_KINDS:
                say(
                    "Language routing is unavailable, so I did not change anything. "
                    "Please try again when the LLM service is enabled."
                )
                return

        if command.kind in {
            "remove_from_pool", "restore_to_pool", "rename_restaurant",
            "change_cuisine", "refresh_location", "merge_restaurants",
        } and not is_manager(event.get("user")):
            say("Only a configured lunch-bot manager can modify or remove shared restaurant candidates.")
            return

        if command.kind == "help":
            say(
                "I manage our lunch candidate pool and multi-select polls. Try:\n"
                "• `@lunch-bot show current restaurants`\n"
                "• `@lunch-bot explore 10 nearby restaurants`\n"
                "• `@lunch-bot add Pai Northern Thai to the candidate list`\n"
                "• `@lunch-bot create a poll with 4 choices`\n"
                "• `@lunch-bot create a poll with 4 choices including Pala 148`\n"
                "• `@lunch-bot add a pizza restaurant to this week's poll`\n"
                "• `@lunch-bot show the current poll`\n"
                "• `@lunch-bot where is Miznon?`\n"
                "New Google Maps matches require your confirmation before they are added. "
                "Adding a restaurant to the poll also adds it to the candidate list. "
                "Everyone can create, edit, close, or cancel polls in this channel. "
                "Only managers can edit or remove shared restaurant candidates. "
                "Poll votes are multi-select; click a choice again to remove your vote."
            )
            return
        if command.kind == "list_restaurants":
            say(restaurant_list_text())
            return
        if command.kind == "explore_restaurants":
            say(explore_restaurants_text(command))
            return
        if command.kind == "list_inactive":
            inactive = sorted(db.get_inactive_restaurants(conn), key=lambda r: r.name.casefold())
            say(
                "*Inactive restaurant candidates:*\n"
                + "\n".join(f"• {restaurant.name} [{restaurant.cuisine or 'Other'}]" for restaurant in inactive)
                if inactive
                else "There are no inactive restaurant candidates."
            )
            return
        if command.kind == "list_poll":
            say(current_poll_text(event["channel"]))
            return
        if command.kind == "restaurant_location":
            restaurant, ambiguous = choose_from_pool(command.queries[0])
            if ambiguous:
                say(
                    f"'{command.queries[0]}' matches multiple restaurants: "
                    + ", ".join(ambiguous)
                    + ". Please ask using the full name."
                )
                return
            if restaurant is None:
                say(f"I couldn't find '{command.queries[0]}' in the candidate list.")
                return
            maps_url = restaurant.maps_url or google_maps_url(
                restaurant.name, restaurant.place_id
            )
            address = restaurant.address or "Address not yet available"
            say(f"*{restaurant.name}*\n{address}\n<{maps_url}|Open in Google Maps>")
            return
        if command.kind == "create_poll":
            handle_create_poll(command, event, say, client)
            return
        if command.kind == "add_to_poll":
            handle_add_to_poll(command, event, say, client)
            return
        if command.kind == "remove_from_poll":
            handle_remove(command, event, say, client, from_pool=False)
            return
        if command.kind == "remove_from_pool":
            handle_remove(command, event, say, client, from_pool=True)
            return
        if command.kind == "close_poll":
            handle_close_poll(command, event, say, client, create_new=False)
            return
        if command.kind == "close_and_create_poll":
            handle_close_poll(command, event, say, client, create_new=True)
            return
        if command.kind == "cancel_poll":
            handle_cancel_poll(event["channel"], say, client)
            return
        if command.kind == "send_order_reminder":
            from .scheduler import send_order_reminder

            try:
                send_order_reminder(replace(config, slack_channel_id=event["channel"]), conn, client)
            except Exception as exc:  # pragma: no cover - Slack network best-effort
                say(f"I couldn't send the order reminder: {exc}")
                return
            say("Sent the order reminder.")
            return
        if command.kind == "restore_to_pool":
            handle_restore(command, say)
            return
        if command.kind in {
            "rename_restaurant",
            "change_cuisine",
            "refresh_location",
            "merge_restaurants",
        }:
            handle_metadata_change(command, event, say, client)
            return
        if command.kind == "conversation":
            if llm is None:
                say(
                    "I'm Lunch Bot. I manage restaurant candidates and weekly lunch polls. "
                    "Conversational QA is unavailable right now, but I did not change anything. "
                    "Mention me with `help` to see commands."
                )
                return
            try:
                answer = llm.answer_question(text, conversation_context(event["channel"]))
            except Exception:  # pragma: no cover - provider best-effort
                answer = ""
            say(
                answer
                or "I couldn't answer that right now, but I did not change anything. "
                "Mention me with `help` to see commands."
            )
            return

        if command.kind == "clarify":
            say(command.clarification or "Could you clarify what you want me to do?")
            return

        already_available: list[str] = []
        pending: list[str] = []
        failures: list[str] = []
        for query in command.queries:
            existing, ambiguous = choose_from_pool(query)
            if ambiguous:
                failures.append(
                    f"'{query}' matches multiple restaurants: {', '.join(ambiguous)}. "
                    "Please use the full name."
                )
                continue
            if existing is not None:
                already_available.append(existing.name)
                continue
            requested, error = request_restaurant_confirmation(
                query, event, client, target="pool"
            )
            if not requested:
                failures.append(error or f"Couldn't add '{query}'.")
            else:
                pending.append(query)
        response_parts: list[str] = []
        if already_available:
            response_parts.append(
                "Already in the candidate list: *" + "*, *".join(already_available) + "*."
            )
        if pending:
            response_parts.append(
                "I found Google Maps matches for "
                + ", ".join(f"'{query}'" for query in pending)
                + ". Please use the confirmation card"
                + ("s" if len(pending) != 1 else "")
                + " above; nothing has been added yet."
            )
        if failures:
            response_parts.extend(failures)
        if response_parts:
            say("\n".join(response_parts))

    def action_message_location(body: dict) -> tuple[str | None, str | None]:
        channel = body.get("channel", {}).get("id")
        ts = body.get("container", {}).get("message_ts")
        return channel, ts

    def action_error(client, body: dict, text: str) -> None:
        channel, _ = action_message_location(body)
        user_id = body.get("user", {}).get("id")
        if channel and user_id:
            client.chat_postEphemeral(channel=channel, user=user_id, text=text)

    @app.action("manager_action_confirm")
    def handle_manager_action_confirm(ack, body, client):
        ack()
        token = body.get("actions", [{}])[0].get("value", "")
        user_id = body.get("user", {}).get("id")
        pending = db.get_pending_manager_action(conn, token)
        if pending and json.loads(pending["payload"]).get("from_pool") and not is_manager(user_id):
            action_error(client, body, "Only a configured manager can remove shared candidates.")
            return
        channel, _ = action_message_location(body)
        if pending and pending["slack_channel"] != channel:
            action_error(client, body, "Confirm this action in its original channel.")
            return
        pending = db.claim_pending_manager_action(conn, token, user_id)
        if pending is None:
            action_error(client, body, "This manager action is unavailable or already handled.")
            return
        channel, ts = action_message_location(body)

        notification_failed = False

        def report(message: str) -> None:
            nonlocal notification_failed
            if channel and ts:
                try:
                    client.chat_update(
                        channel=channel,
                        ts=ts,
                        text=message,
                        blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": message}}],
                    )
                except Exception:  # pragma: no cover - Slack network best-effort
                    notification_failed = True

        try:
            payload = json.loads(pending["payload"])
            command = MentionCommand(
                payload["kind"],
                queries=payload.get("queries", []),
                cuisines=payload.get("cuisines", []),
            )
            applied = handle_remove(
                command,
                {"user": user_id, "channel": channel},
                report,
                client,
                from_pool=bool(payload["from_pool"]),
                confirmed=True,
                confirmed_target_ids=payload.get("target_ids"),
                confirmed_poll_id=payload.get("poll_id"),
            )
            db.resolve_pending_manager_action(
                conn, token, "confirmed" if applied else "failed"
            )
            if applied and notification_failed:
                try:
                    action_error(
                        client,
                        body,
                        "The removal was completed, but I couldn't refresh the confirmation card.",
                    )
                except Exception:  # pragma: no cover - Slack is unavailable
                    pass
        except Exception:
            db.resolve_pending_manager_action(conn, token, "failed")
            raise

    @app.action("manager_action_cancel")
    def handle_manager_action_cancel(ack, body, client):
        ack()
        token = body.get("actions", [{}])[0].get("value", "")
        user_id = body.get("user", {}).get("id")
        pending = db.claim_pending_manager_action(conn, token, user_id)
        if pending is None:
            action_error(client, body, "This manager action is unavailable or already handled.")
            return
        db.resolve_pending_manager_action(conn, token, "cancelled")
        channel, ts = action_message_location(body)
        if channel and ts:
            client.chat_update(
                channel=channel,
                ts=ts,
                text="Bulk removal cancelled. Nothing changed.",
                blocks=[{
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "Bulk removal cancelled. Nothing changed."},
                }],
            )

    @app.action("restaurant_confirm")
    def handle_restaurant_confirm(ack, body, client):
        """Persist a Google Places match only after its requester confirms it."""
        ack()
        action = body.get("actions", [{}])[0]
        token = action.get("value", "")
        user_id = body.get("user", {}).get("id")
        pending = db.get_pending_restaurant_confirmation(conn, token)
        if pending is None:
            action_error(client, body, "This restaurant confirmation no longer exists.")
            return
        if pending["slack_user_id"] != user_id:
            action_error(client, body, "Only the person who requested this restaurant can confirm it.")
            return
        channel, _ = action_message_location(body)
        if channel != pending["slack_channel"]:
            action_error(client, body, "Confirm this restaurant in its original channel.")
            return
        if pending["target"] == "refresh" and not is_manager(user_id):
            action_error(client, body, "Only a configured manager can edit shared candidates.")
            return
        claimed = db.claim_pending_restaurant_confirmation(conn, token, user_id)
        if claimed is None:
            action_error(client, body, "This restaurant confirmation has already been handled.")
            return

        restaurant = Restaurant(
            name=claimed["name"],
            cuisine=claimed["cuisine"],
            address=claimed["address"],
            place_id=claimed["place_id"],
            lat=claimed["lat"],
            lng=claimed["lng"],
            maps_url=claimed["maps_url"],
            price_level=claimed["price_level"],
            source=claimed["source"],
        )
        try:
            if claimed["target"] == "refresh":
                target_id = claimed["target_restaurant_id"]
                target = db.get_restaurant(conn, target_id) if target_id else None
                if target is None:
                    raise ValueError("The restaurant to update no longer exists.")
                db.update_restaurant_location(conn, target.id, restaurant)
                db.resolve_pending_restaurant_confirmation(conn, token, "confirmed")
                message = f"Updated the stored Google Maps location for *{target.name}*."
                poll = db.get_open_poll(conn, claimed["slack_channel"])
                if poll and target.id in db.get_poll_option_ids(conn, poll["id"]):
                    try:
                        if not update_poll_message(poll["id"], client):
                            message += " The open poll changed before its message could be refreshed."
                    except Exception as exc:  # pragma: no cover - Slack network best-effort
                        message += (
                            " The database change was saved, but I couldn't refresh the "
                            f"poll message: {exc}"
                        )
                channel, ts = action_message_location(body)
                if channel and ts:
                    try:
                        client.chat_update(
                            channel=channel,
                            ts=ts,
                            text=message,
                            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": message}}],
                        )
                    except Exception:
                        # The location update is already committed and the
                        # confirmation is resolved. A Slack delivery problem must
                        # not rewrite that durable state as failed.
                        try:
                            action_error(
                                client,
                                body,
                                message + " I couldn't refresh the confirmation message.",
                            )
                        except Exception:  # pragma: no cover - Slack is unavailable
                            pass
                return
            if llm is not None and not restaurant.cuisine:
                try:
                    restaurant.cuisine = llm.classify_cuisine(
                        restaurant.name, restaurant.address
                    )
                except Exception:  # pragma: no cover - provider best-effort
                    pass
            restaurant.id = db.upsert_restaurant(conn, restaurant)
            if not db.get_restaurant(conn, restaurant.id).active:
                db.resolve_pending_restaurant_confirmation(conn, token, "failed")
                action_error(
                    client,
                    body,
                    "This restaurant was removed from the candidate list. "
                    "Ask a manager to restore it before adding it.",
                )
                return
            poll_added = False
            if claimed["target"] == "poll" and claimed["poll_id"] is not None:
                added_ids, _rejected_ids, poll_added = add_poll_options_and_update(
                    claimed["poll_id"], [restaurant.id], client
                )
                if poll_added:
                    db.increment_selection_counts(conn, added_ids)
            db.resolve_pending_restaurant_confirmation(conn, token, "confirmed")
        except Exception:
            db.resolve_pending_restaurant_confirmation(conn, token, "failed")
            raise

        message = f"Confirmed and added *{restaurant.name}* to the candidate list."
        if claimed["target"] == "poll":
            if poll_added:
                message += " It was also added to the current poll."
            else:
                message += " The requested poll was no longer available to update."
        channel, ts = action_message_location(body)
        if channel and ts:
            try:
                client.chat_update(
                    channel=channel,
                    ts=ts,
                    text=message,
                    blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": message}}],
                )
            except Exception:
                # The candidate/poll changes and confirmation status are already
                # committed. Report the delivery issue without changing state.
                try:
                    action_error(
                        client,
                        body,
                        message + " I couldn't refresh the confirmation message.",
                    )
                except Exception:  # pragma: no cover - Slack is unavailable
                    pass

    @app.action("restaurant_cancel")
    def handle_restaurant_cancel(ack, body, client):
        """Cancel a pending match without changing the restaurant pool."""
        ack()
        token = body.get("actions", [{}])[0].get("value", "")
        user_id = body.get("user", {}).get("id")
        pending = db.get_pending_restaurant_confirmation(conn, token)
        if pending is None:
            action_error(client, body, "This restaurant confirmation no longer exists.")
            return
        if pending["slack_user_id"] != user_id:
            action_error(client, body, "Only the person who requested this restaurant can cancel it.")
            return
        channel, _ = action_message_location(body)
        if channel != pending["slack_channel"]:
            action_error(client, body, "Confirm this restaurant in its original channel.")
            return
        claimed = db.claim_pending_restaurant_confirmation(conn, token, user_id)
        if claimed is None:
            action_error(client, body, "This restaurant confirmation has already been handled.")
            return
        db.resolve_pending_restaurant_confirmation(conn, token, "cancelled")
        message = f"Cancelled. *{claimed['name']}* was not added."
        channel, ts = action_message_location(body)
        if channel and ts:
            client.chat_update(
                channel=channel,
                ts=ts,
                text=message,
                blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": message}}],
            )

    @app.action(re.compile(r"^vote::"))
    def handle_vote_action(ack, body, client):
        """Handle a poll vote button click: record it and refresh the message."""
        ack()
        action = body["actions"][0]
        user_id = body["user"]["id"]
        with polls.POLL_MESSAGE_LOCK:
            parsed = polls.parse_vote_action_id(action["action_id"])
            poll = db.get_poll(conn, parsed[0]) if parsed else None
            channel, ts = action_message_location(body)
            if poll is None or poll["slack_channel"] != channel or poll["slack_ts"] != ts:
                return
            result = polls.handle_vote(conn, action["action_id"], user_id)
            if not result:
                return
            poll_id, _ = result

            # Read status and render while holding the same lock as poll closure.
            # A close can therefore never publish its read-only view and then be
            # overwritten by this older vote render with active buttons.
            poll = db.get_poll(conn, poll_id)
            closed = poll is None or poll["status"] != "open"
            option_ids = db.get_poll_option_ids(conn, poll_id)
            restaurants = [db.get_restaurant(conn, rid) for rid in option_ids]
            restaurants = [r for r in restaurants if r is not None]
            tally = db.tally_votes(conn, poll_id)
            voters = db.get_poll_voters(conn, poll_id)
            blocks = polls.build_poll_blocks(
                poll_id,
                restaurants,
                tally=tally,
                voters=voters,
                closed=closed,
            )

            if channel and ts:
                client.chat_update(
                    channel=channel,
                    ts=ts,
                    blocks=blocks,
                    text="Lunch poll closed" if closed else "Lunch poll updated",
                )

    return app
