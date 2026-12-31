from unittest.mock import AsyncMock, call

import pytest

from opa_service.core.center import ProfileDirectory
from opa_service.core.opa import profile_id
from opa_service.core.registry import RegistrySession
from opa_service.directory import DirectoryUnavailable


BOB = "bob/work@example.org"
RELAY = "wss://example.org/opa/v1/relay"
ROUTE = "r-" + "b" * 32


def profile(name="loans", **changes):
    item = dict(username="bob", agent="work", name=name, displayName="Bob Chen",
                description="Loan officer", skills=[], route=ROUTE, expiresAt="2030-01-01T00:00:00Z")
    return {**item, **changes}


@pytest.fixture
def directory():
    session = RegistrySession(None, "https://example.org", RELAY, "alice", None, None, clock=lambda: 10)
    session.agent, session.route, session.token, session.expiry = "home", "r-" + "a" * 32, "test", 30
    session.rpc = AsyncMock()
    return ProfileDirectory(session, "example.org")


def test_profile_id_keeps_plain_names_and_reserves_the_encoded_namespace():
    assert profile_id("loan_1-a") == "loan_1-a"
    encoded = profile_id("贷款")
    assert encoded == profile_id("贷款") and encoded.startswith("reg_") and len(encoded) == 64
    assert encoded != profile_id(encoded)
    assert encoded != profile_id("贷")


@pytest.mark.asyncio
async def test_exact_search_skips_substrings_and_unauthorized_pages(directory):
    directory.session.rpc.side_effect = [
        dict(items=[profile(displayName="Bob Chen Jr.")], nextCursor="two"),
        dict(items=[profile("personal")], nextCursor="three"),
        dict(items=[profile()], nextCursor="four"),
    ]
    args = dict(exact_match="BOB CHEN", limit=1)
    page = await directory.find(args, targets=((BOB, "loans"),))
    assert args == dict(exact_match="BOB CHEN", limit=1)
    assert page["next_cursor"] == "four"
    card, = page["cards"]
    assert card == dict(agent_id=BOB, profile_id="loans", gateway_id=ROUTE, relay_url=RELAY,
                        name="bob", display_name="Bob Chen", description="Loan officer", skills=[])
    query = dict(resource="profile", filter=dict(keyword="BOB CHEN"), limit=1)
    assert directory.session.rpc.await_args_list == [
        call("Query", query), call("Query", dict(query, cursor="two")), call("Query", dict(query, cursor="three"))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["bob", "loans", "loan officer", "offer", "SME", "apply online"])
async def test_agent_grant_matches_card_or_skill_fields(directory, text):
    skill = dict(id="offer", name="Lending", description="Help", tags=["sme"], examples=["Apply online"])
    directory.session.rpc.return_value = dict(items=[profile(skills=[skill]), profile(agent="home")])
    result = await directory.find(dict(exact_match=text), targets=(BOB,))
    assert [card["agent_id"] for card in result["cards"]] == [BOB]


@pytest.mark.asyncio
async def test_intent_and_cursor_only_return_visible_online_profiles(directory):
    directory.session.rpc.return_value = dict(items=[
        profile(route=None), profile(enabled=False), profile(visible=False),
        profile(expiresAt="1970-01-01T00:00:10Z"), profile("贷款"),
    ])
    result = await directory.find(dict(intent="banking", cursor="two"), targets=None)
    directory.session.rpc.assert_awaited_once_with("Query", dict(resource="profile", text="banking",
                                                                 cursor="two", limit=5))
    assert [card["profile_id"] for card in result["cards"]] == [profile_id("贷款")]


@pytest.mark.asyncio
async def test_resolve_refreshes_route_without_substituting_another_profile(directory):
    new_route = "r-" + "c" * 32
    directory.session.rpc.side_effect = [
        dict(items=[profile("personal")], nextCursor="two"),
        dict(items=[profile(route=new_route)]),
        dict(items=[profile("personal")]),
    ]
    selected = await directory.resolve(BOB, "loans", targets=((BOB, "loans"),))
    assert selected["gateway_id"] == new_route
    directory.session.rpc.assert_awaited_with("Query", dict(resource="profile", limit=100, cursor="two",
                                                           filter=dict(username="bob", agent="work")))
    with pytest.raises(PermissionError, match="unavailable"):
        await directory.resolve(BOB, "loans", targets=(BOB,))


@pytest.mark.asyncio
async def test_unauthorized_targets_do_not_trigger_lookup(directory):
    assert await directory.find({"intent": "loan"}, targets=()) == {"cards": []}
    with pytest.raises(PermissionError):
        await directory.resolve(BOB, "loans", targets=((BOB, "personal"),))
    with pytest.raises(PermissionError):
        await directory.resolve("bob/work@foreign.org", "loans", targets=None)
    with pytest.raises(TypeError):
        await directory.resolve(BOB, "loans", targets=BOB)
    directory.session.rpc.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {}, {"intent": " "}, {"exact_match": 1}, {"intent": "a", "cursor": ""},
    {"intent": "a", "targets": None}, {"intent": "a", "agent_id": BOB},
    {"intent": "a", "limit": True}, {"intent": "a", "limit": 101},
])
async def test_reject_invalid_or_untrusted_arguments(directory, args):
    with pytest.raises(ValueError):
        await directory.find(args, targets=None)
    directory.session.rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_reject_wrong_agent_or_cursor_cycle(directory):
    directory.session.rpc.side_effect = [
        dict(items=[profile(username="eve")]),
        dict(items=[], nextCursor="two"), dict(items=[], nextCursor="one"),
    ]
    with pytest.raises(DirectoryUnavailable, match="another Agent"):
        await directory.resolve(BOB, "loans", targets=None)
    with pytest.raises(DirectoryUnavailable, match="cursor"):
        await directory.find(dict(intent="loan", cursor="one"), targets=None)


@pytest.mark.asyncio
async def test_expired_session_during_and_before_lookup(directory):
    directory.session.clock = iter([10, 30, 31]).__next__
    directory.session.rpc.return_value = dict(items=[profile()])
    with pytest.raises(PermissionError, match="expired"):
        await directory.find(dict(intent="loan"), targets=None)
    with pytest.raises(PermissionError, match="active binding"):
        await directory.find(dict(intent="loan"), targets=None)
    assert directory.session.rpc.await_count == 1
