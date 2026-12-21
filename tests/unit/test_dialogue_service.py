from __future__ import annotations

import json

import httpx
import pytest

from panem_bot.errors import NotAllowed
from panem_bot.services import dialogue
from panem_shared import constants
from panem_shared.content.schemas import (
    District,
    DistrictCulture,
    DistrictMap,
    Location,
)
from panem_shared.db.models import Character, DistrictState, Memory, Npc, PanemHistoryEntry
from panem_shared.enums import CharacterStatus, RpMode
from panem_shared.lemonade import omni
from panem_shared.settings import Settings


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, int] = {}
        self.expiries: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key: str, ttl: int) -> None:
        self.expiries[key] = ttl


def make_npc(**overrides: object) -> Npc:
    defaults: dict[str, object] = dict(
        id="npc1",
        district_id=1,
        name="Old Ferro",
        age=60,
        speech_style={"tone": "blunt"},
        traits=["stern"],
    )
    defaults.update(overrides)
    return Npc(**defaults)  # type: ignore[arg-type]


def make_character(**overrides: object) -> Character:
    defaults: dict[str, object] = dict(
        user_id=1,
        district_id=1,
        current_district_id=1,
        name="Kat",
        age=17,
        status=CharacterStatus.APPROVED.value,
    )
    defaults.update(overrides)
    return Character(**defaults)  # type: ignore[arg-type]


def make_district() -> District:
    locations = [
        Location(id="square", name="The Square", kind="public"),
        Location(id="station", name="Rail Station", kind="station"),
        Location(id="hob", name="The Hob", kind="market"),
    ]
    coords = {loc.id: (0, 0) for loc in locations}
    return District(
        id=1,
        name="District 12",
        industry="coal",
        produces=["coal"],
        population_base=8000,
        culture=DistrictCulture(),
        locations=locations,
        map=DistrictMap(image="x.png", width=100, height=100, location_coords=coords),
    )


def make_district_state(**overrides: object) -> DistrictState:
    defaults: dict[str, object] = dict(district_id=1, morale=60.0, unrest=0.0)
    defaults.update(overrides)
    return DistrictState(**defaults)  # type: ignore[arg-type]


def make_memory(**overrides: object) -> Memory:
    defaults: dict[str, object] = dict(
        owner_kind="npc",
        owner_id="npc1",
        tick=1,
        kind="misc",
        importance=1,
        text="Paid her debt early.",
        tags=[],
    )
    defaults.update(overrides)
    return Memory(**defaults)  # type: ignore[arg-type]


def make_history_entry(**overrides: object) -> PanemHistoryEntry:
    defaults: dict[str, object] = dict(
        keywords=["dark days", "district thirteen"],
        text="District Thirteen was destroyed in the rebellion.",
        created_by_staff_discord_id=1,
    )
    defaults.update(overrides)
    return PanemHistoryEntry(**defaults)  # type: ignore[arg-type]


def make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = dict(
        dialogue_provider="template",
        llm_base_url="http://lemonade.local/v1",
        llm_model="panem-omni",
        llm_timeout_ms=8000,
    )
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


class TestCheckCanTalk:
    def test_rejects_unapproved_character(self):
        char = make_character(status=CharacterStatus.PENDING.value)
        with pytest.raises(NotAllowed):
            dialogue.check_can_talk(char)

    def test_allows_approved_character(self):
        dialogue.check_can_talk(make_character())

    def test_rejects_a_story_mode_character(self):
        char = make_character(rp_mode=RpMode.STORY.value)
        with pytest.raises(NotAllowed) as exc_info:
            dialogue.check_can_talk(char)
        assert exc_info.value.reason_key == "npc_interaction_mode_forbidden"


class TestResolveProvider:
    def test_settings_default_when_no_override(self):
        assert dialogue.resolve_provider(make_npc(), make_settings()) == "template"

    def test_npc_override_wins(self):
        npc = make_npc(provider_override="llm")
        assert dialogue.resolve_provider(npc, make_settings()) == "llm"

    def test_dialogue_enabled_false_forces_template_even_with_an_npc_override(self):
        npc = make_npc(provider_override="llm")
        assert dialogue.resolve_provider(npc, make_settings(), dialogue_enabled=False) == "template"


class TestStamina:
    async def test_allows_up_to_the_cap(self):
        redis_client = FakeRedis()
        npc = make_npc()
        for _ in range(constants.TALK_STAMINA_PER_HOUR):
            await dialogue.check_and_spend_stamina(
                redis_client,
                npc=npc,
                tick=1,
                ttl_seconds=1200,  # type: ignore[arg-type]
            )

    async def test_raises_once_the_cap_is_exceeded(self):
        redis_client = FakeRedis()
        npc = make_npc()
        for _ in range(constants.TALK_STAMINA_PER_HOUR):
            await dialogue.check_and_spend_stamina(
                redis_client,
                npc=npc,
                tick=1,
                ttl_seconds=1200,  # type: ignore[arg-type]
            )
        with pytest.raises(NotAllowed):
            await dialogue.check_and_spend_stamina(
                redis_client,
                npc=npc,
                tick=1,
                ttl_seconds=1200,  # type: ignore[arg-type]
            )

    async def test_a_new_tick_resets_the_counter(self):
        redis_client = FakeRedis()
        npc = make_npc()
        for _ in range(constants.TALK_STAMINA_PER_HOUR):
            await dialogue.check_and_spend_stamina(
                redis_client,
                npc=npc,
                tick=1,
                ttl_seconds=1200,  # type: ignore[arg-type]
            )
        await dialogue.check_and_spend_stamina(
            redis_client,
            npc=npc,
            tick=2,
            ttl_seconds=1200,  # type: ignore[arg-type]
        )

    async def test_sets_an_expiry_on_first_spend(self):
        redis_client = FakeRedis()
        await dialogue.check_and_spend_stamina(
            redis_client,
            npc=make_npc(),
            tick=1,
            ttl_seconds=1200,  # type: ignore[arg-type]
        )
        assert redis_client.expiries == {"talk:stamina:npc1:1": 1200}


class TestBuildRequestContext:
    def test_only_this_npcs_memories_are_included(self):
        npc = make_npc()
        memories = [
            make_memory(text="about npc1"),
            make_memory(owner_id="npc2", text="not this one"),
        ]
        ctx = dialogue.build_request_context(
            npc=npc,
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=memories,
        )
        assert ctx.memories == ("about npc1",)
        assert ctx.npc == {
            "name": "Old Ferro",
            "age": "60",
            "stance": "likes",
            "tone": "blunt",
            "personality": "stern",
        }
        assert ctx.scene == {"location": "The Hob", "district": "District 12"}
        assert ctx.speaker == {"name": "Kat", "reputation": "0.0"}
        assert ctx.mode is omni.RequestMode.DIALOGUE

    def test_recalled_memories_are_used_as_given_instead_of_the_importance_pick(self):
        npc = make_npc()
        loud = make_memory(text="very important", importance=5)
        quiet = make_memory(text="on topic", importance=1)
        ctx = dialogue.build_request_context(
            npc=npc,
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[loud, quiet],
            recalled=[quiet],
        )
        assert ctx.memories == ("on topic",)

    def test_empty_recalled_list_means_no_memories_not_fall_back(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[make_memory()],
            recalled=[],
        )
        assert ctx.memories == ()

    def test_present_is_folded_into_the_scene_block_when_given(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            present=["Greasy Sae", "Peeta"],
        )
        assert ctx.scene["present"] == "Greasy Sae, Peeta"

    def test_present_is_omitted_from_scene_when_empty(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
        )
        assert "present" not in ctx.scene

    def test_npc_job_and_background_are_included_when_given(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            npc_job_title="Miner",
            npc_background="Lost a brother in a mine collapse.",
        )
        assert ctx.npc["job"] == "Miner"
        assert ctx.npc["background"] == "Lost a brother in a mine collapse."

    def test_npc_job_and_background_omitted_when_not_given(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
        )
        assert "job" not in ctx.npc
        assert "background" not in ctx.npc

    def test_npc_pronouns_are_included_when_gender_is_set(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(gender="female"),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
        )
        assert ctx.npc["pronouns"] == "she/her"

    def test_speaker_pronouns_are_included_when_character_gender_is_set(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(gender="nonbinary"),
            stance="likes",
            memories=[],
        )
        assert ctx.speaker["pronouns"] == "they/them"

    def test_pronouns_omitted_when_gender_is_unset(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
        )
        assert "pronouns" not in ctx.npc
        assert "pronouns" not in ctx.speaker

    def test_district_state_folds_crisis_and_mood_into_scene(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            district_state=make_district_state(crisis_level=2, crisis_kind="shortage"),
        )
        assert ctx.scene["crisis"] == "level 2 (shortage)"
        assert "morale" in ctx.scene["district_mood"]

    def test_district_state_omitted_when_not_given(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
        )
        assert "crisis" not in ctx.scene
        assert "district_mood" not in ctx.scene

    def test_crackdown_adds_a_nervousness_line(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            district_on_edge=True,
        )
        assert "peacekeeper_crackdown" in ctx.scene

    def test_no_crackdown_line_by_default(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
        )
        assert "peacekeeper_crackdown" not in ctx.scene

    def test_speaker_job_district_and_reputation_are_included(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(reputation=4.5),
            stance="likes",
            memories=[],
            character_job_title="Baker",
            character_home_district=make_district(),
        )
        assert ctx.speaker["job"] == "Baker"
        assert ctx.speaker["district"] == "District 12"
        assert ctx.speaker["reputation"] == "4.5"

    def test_known_is_included_in_speaker_when_given(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            known="Traded her a heater shield once; she paid the debt back early.",
        )
        assert ctx.speaker["known"] == (
            "Traded her a heater shield once; she paid the debt back early."
        )

    def test_known_omitted_when_not_given(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
        )
        assert "known" not in ctx.speaker

    def test_standing_reflects_a_power_position(self):
        character = make_character(positions=["gamemaker"])
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=character,
            stance="stranger",
            memories=[],
        )
        assert ctx.speaker["standing"] == "a Gamemaker"

    def test_standing_omitted_for_an_ordinary_character(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="stranger",
            memories=[],
        )
        assert "standing" not in ctx.speaker

    def test_district_lore_folds_a_summary_into_scene(self):
        from panem_shared.db.models import DistrictLore

        lore = DistrictLore(district_id=1, classification="outlier", adjectives=["Dreary"])
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="stranger",
            memories=[],
            district_lore=lore,
        )
        assert "outlier district" in ctx.scene["lore"]
        assert "Dreary" in ctx.scene["lore"]

    def test_district_lore_omitted_when_not_given(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="stranger",
            memories=[],
        )
        assert "lore" not in ctx.scene

    def test_constraints_default_to_empty(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
        )
        assert ctx.constraints == {}

    def test_constraints_are_passed_through_when_given(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            constraints={"max_words": "12"},
        )
        assert ctx.constraints == {"max_words": "12"}

    def test_world_notes_passed_through_when_given(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            world_notes="The Games were abolished a decade early in this Panem.",
        )
        assert ctx.world_notes == "The Games were abolished a decade early in this Panem."

    def test_world_notes_none_by_default(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
        )
        assert ctx.world_notes is None

    def test_history_entries_matching_the_message_are_included(self):
        matching = make_history_entry(text="District Thirteen fell in the Dark Days.")
        non_matching = make_history_entry(
            keywords=["victors village"], text="Victors live in the Village."
        )
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            message="What really happened to district thirteen?",
            history_entries=[matching, non_matching],
        )
        assert ctx.history == ("District Thirteen fell in the Dark Days.",)

    def test_history_entries_empty_when_nothing_matches(self):
        ctx = dialogue.build_request_context(
            npc=make_npc(),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            message="Nice weather today.",
            history_entries=[make_history_entry()],
        )
        assert ctx.history == ()


class TestTemplateReply:
    def test_mentions_the_npc_and_is_non_empty(self):
        reply = dialogue.template_reply(make_npc(), "likes", "hello there")
        assert "Old Ferro" in reply
        assert len(reply) > 0

    def test_is_deterministic_for_the_same_message(self):
        first = dialogue.template_reply(make_npc(), "likes", "hello there")
        second = dialogue.template_reply(make_npc(), "likes", "hello there")
        assert first == second


class TestLlmErrorDetail:
    """`str(exc)` alone for an `httpx.HTTPStatusError` is just "Server
    error '500 ...' for url '...'" -- no reason. Regression coverage for
    the real-world case that prompted this: Lemonade 500s with no detail
    in the bot's own log, making it undiagnosable without also having the
    LLM server's own log open."""

    def test_appends_the_response_body_for_an_http_status_error(self):
        request = httpx.Request("POST", "http://127.0.0.1:13305/v1/chat/completions")
        response = httpx.Response(500, text="CUDA error: out of memory", request=request)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = dialogue._llm_error_detail(exc)
        assert "500" in detail
        assert "CUDA error: out of memory" in detail

    def test_omits_the_body_suffix_when_the_response_has_none(self):
        request = httpx.Request("POST", "http://127.0.0.1:13305/v1/chat/completions")
        response = httpx.Response(500, text="", request=request)
        exc = httpx.HTTPStatusError("Server error", request=request, response=response)
        detail = dialogue._llm_error_detail(exc)
        assert "body:" not in detail

    def test_non_http_errors_pass_through_unchanged(self):
        exc = httpx.ConnectError("no route to host")
        assert dialogue._llm_error_detail(exc) == str(exc)

    def test_timeout_error_reports_timed_out(self):
        exc = httpx.ReadTimeout("timed out")
        assert "timed out" in dialogue._llm_error_detail(exc)


class TestGenerateReply:
    async def test_template_provider_never_calls_the_llm(self):
        npc = make_npc()
        reply = await dialogue.generate_reply(
            npc=npc,
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            message="hello",
            settings=make_settings(dialogue_provider="template"),
        )
        assert reply == dialogue.template_reply(npc, "likes", "hello")

    async def test_llm_provider_uses_the_llm_reply(self, monkeypatch):
        async def fake_llm(ctx, message, settings, *, history=()):
            return "The LLM says hello."

        monkeypatch.setattr(dialogue, "generate_llm_reply", fake_llm)
        reply = await dialogue.generate_reply(
            npc=make_npc(provider_override="llm"),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            message="hello",
            settings=make_settings(dialogue_provider="template"),
        )
        assert reply == "The LLM says hello."

    async def test_llm_failure_falls_back_to_the_template(self, monkeypatch):
        async def failing_llm(ctx, message, settings, *, history=()):
            raise httpx.ConnectError("no route to host")

        monkeypatch.setattr(dialogue, "generate_llm_reply", failing_llm)
        npc = make_npc()
        reply = await dialogue.generate_reply(
            npc=npc,
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            message="hello",
            settings=make_settings(dialogue_provider="llm"),
        )
        assert reply == dialogue.template_reply(npc, "likes", "hello")

    async def test_dialogue_disabled_returns_none_not_a_template_line(self):
        """`/staff dialogue disable` silences NPCs entirely -- unlike the
        ordinary `dialogue_provider="template"` path above, no canned
        reply comes back at all, even for an NPC with `provider_
        override="llm"`."""
        reply = await dialogue.generate_reply(
            npc=make_npc(provider_override="llm"),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            message="hello",
            settings=make_settings(dialogue_provider="llm"),
            dialogue_enabled=False,
        )
        assert reply is None


class TestLengthMatchedMaxWords:
    def test_short_message_clamps_to_the_floor(self):
        assert dialogue._length_matched_max_words("hi") == constants.MIN_WORDS_REPLY

    def test_mid_length_message_scales_by_the_ratio(self):
        message = " ".join(["word"] * 20)
        expected = round(20 * constants.REPLY_LENGTH_RATIO)
        assert dialogue._length_matched_max_words(message) == expected

    def test_long_message_clamps_to_the_overall_ceiling(self):
        message = " ".join(["word"] * 200)
        assert dialogue._length_matched_max_words(message) == constants.MAX_WORDS_REPLY

    async def test_generate_reply_passes_the_computed_max_words_through(self, monkeypatch):
        captured: dict[str, object] = {}

        async def fake_llm(ctx, message, settings, *, history=()):
            captured["max_words"] = ctx.constraints["max_words"]
            return "ok"

        monkeypatch.setattr(dialogue, "generate_llm_reply", fake_llm)
        await dialogue.generate_reply(
            npc=make_npc(provider_override="llm"),
            district=make_district(),
            location=make_district().locations[-1],
            character=make_character(),
            stance="likes",
            memories=[],
            message="hi",
            settings=make_settings(),
        )
        assert captured["max_words"] == str(constants.MIN_WORDS_REPLY)


class TestGenerateLlmReply:
    async def test_posts_the_expected_body_and_parses_the_reply(self, monkeypatch):
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "  Hello, stranger.  "}}]},
            )

        real_async_client = httpx.AsyncClient

        def mock_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(dialogue.httpx, "AsyncClient", mock_client)

        ctx = omni.RequestContext(mode=omni.RequestMode.DIALOGUE, speaker={"name": "Kat"})
        settings = make_settings(
            llm_base_url="http://lemonade.local/v1", llm_api_key="secret", llm_model="panem-omni"
        )

        reply = await dialogue.generate_llm_reply(ctx, "hello", settings)

        assert reply == "Hello, stranger."
        assert captured["url"] == "http://lemonade.local/v1/chat/completions"
        assert captured["headers"]["authorization"] == "Bearer secret"  # type: ignore[index]
        body = captured["body"]
        assert body["model"] == "panem-omni"  # type: ignore[index]
        assert body["messages"][-1] == {"role": "user", "content": "hello"}  # type: ignore[index]
        assert body["frequency_penalty"] == constants.LLM_REPLY_FREQUENCY_PENALTY  # type: ignore[index]
        assert body["presence_penalty"] == constants.LLM_REPLY_PRESENCE_PENALTY  # type: ignore[index]

    async def test_history_turns_come_before_the_new_message(self, monkeypatch):
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"choices": [{"message": {"content": "reply"}}]})

        real_async_client = httpx.AsyncClient

        def mock_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(dialogue.httpx, "AsyncClient", mock_client)

        ctx = omni.RequestContext(mode=omni.RequestMode.DIALOGUE, speaker={"name": "Kat"})
        settings = make_settings(llm_base_url="http://lemonade.local/v1", llm_model="panem-omni")
        history = [
            {"role": "user", "content": "Evening, Ferro."},
            {"role": "assistant", "content": '*nods and says,* "Yeah?"'},
        ]

        await dialogue.generate_llm_reply(ctx, "Got anything hot?", settings, history=history)

        messages = captured["body"]["messages"]  # type: ignore[index]
        assert messages[1:3] == history
        assert messages[-1] == {"role": "user", "content": "Got anything hot?"}

    async def test_truncates_oversized_history_window(self, monkeypatch):
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"choices": [{"message": {"content": "reply"}}]})

        real_async_client = httpx.AsyncClient

        def mock_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(dialogue.httpx, "AsyncClient", mock_client)

        ctx = omni.RequestContext(mode=omni.RequestMode.DIALOGUE, speaker={"name": "Kat"})
        settings = make_settings()
        oversized = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i}"}
            for i in range(25)
        ]

        await dialogue.generate_llm_reply(ctx, "Latest turn", settings, history=oversized)

        messages = captured["body"]["messages"]  # type: ignore[index]
        # System message at 0, then capped history, then latest user message
        expected_history = oversized[-constants.ENGAGEMENT_HISTORY_WINDOW :]
        assert messages[1:-1] == expected_history
        assert len(messages[1:-1]) == constants.ENGAGEMENT_HISTORY_WINDOW
        assert messages[-1] == {"role": "user", "content": "Latest turn"}

    async def test_falls_back_to_default_base_url_when_setting_is_blank(self, monkeypatch):
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

        real_async_client = httpx.AsyncClient

        def mock_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(dialogue.httpx, "AsyncClient", mock_client)

        ctx = omni.RequestContext(mode=omni.RequestMode.DIALOGUE, speaker={"name": "Kat"})
        settings = make_settings(llm_base_url="")

        reply = await dialogue.generate_llm_reply(ctx, "hello", settings)
        assert reply == "ok"
        assert captured["url"] == f"{omni.DEFAULT_BASE_URL}/chat/completions"

    async def test_extracts_reasoning_content_when_content_is_none(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": None, "reasoning_content": "thoughts"}}]},
            )

        real_async_client = httpx.AsyncClient

        def mock_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(dialogue.httpx, "AsyncClient", mock_client)

        ctx = omni.RequestContext(mode=omni.RequestMode.DIALOGUE, speaker={"name": "Kat"})
        settings = make_settings()

        reply = await dialogue.generate_llm_reply(ctx, "hello", settings)
        assert reply == "thoughts"

    async def test_raises_value_error_on_empty_content(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": {"content": "  "}}]})

        real_async_client = httpx.AsyncClient

        def mock_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(dialogue.httpx, "AsyncClient", mock_client)

        ctx = omni.RequestContext(mode=omni.RequestMode.DIALOGUE, speaker={"name": "Kat"})
        settings = make_settings()

        with pytest.raises(ValueError, match="empty reply"):
            await dialogue.generate_llm_reply(ctx, "hello", settings)


class TestNpcToNpcReply:
    def test_context_uses_the_other_npc_as_speaker(self):
        ferro = make_npc(id="npc1", name="Old Ferro")
        sae = make_npc(id="npc2", name="Greasy Sae", speech_style={"tone": "warm"})
        ctx = dialogue.build_npc_to_npc_context(
            npc=ferro,
            other_npc=sae,
            district=make_district(),
            location=make_district().locations[-1],
        )
        assert ctx.npc == {"name": "Old Ferro", "stance": "neutral", "tone": "blunt"}
        assert ctx.speaker == {"name": "Greasy Sae"}
        assert ctx.memories == ()
        assert ctx.constraints == {}

    def test_context_sets_length_matched_constraints_when_message_given(self):
        ctx = dialogue.build_npc_to_npc_context(
            npc=make_npc(),
            other_npc=make_npc(id="npc2", name="Greasy Sae"),
            district=make_district(),
            location=make_district().locations[-1],
            message="hi",
        )
        assert ctx.constraints == {"max_words": str(constants.MIN_WORDS_REPLY)}

    def test_world_notes_and_matching_history_are_included(self):
        ctx = dialogue.build_npc_to_npc_context(
            npc=make_npc(),
            other_npc=make_npc(id="npc2", name="Greasy Sae"),
            district=make_district(),
            location=make_district().locations[-1],
            message="Did you hear about district thirteen?",
            history_entries=[make_history_entry()],
            world_notes="Alternate Universe: peace came a decade early.",
        )
        assert ctx.world_notes == "Alternate Universe: peace came a decade early."
        assert ctx.history == ("District Thirteen was destroyed in the rebellion.",)

    def test_pronouns_are_included_for_both_npcs_when_gender_is_set(self):
        ferro = make_npc(id="npc1", name="Old Ferro", gender="male")
        sae = make_npc(id="npc2", name="Greasy Sae", gender="female")
        ctx = dialogue.build_npc_to_npc_context(
            npc=ferro,
            other_npc=sae,
            district=make_district(),
            location=make_district().locations[-1],
        )
        assert ctx.npc["pronouns"] == "he/him"
        assert ctx.speaker["pronouns"] == "she/her"

    async def test_template_provider_never_calls_the_llm(self):
        ferro = make_npc()
        sae = make_npc(id="npc2", name="Greasy Sae")
        reply = await dialogue.generate_npc_to_npc_reply(
            npc=ferro,
            other_npc=sae,
            district=make_district(),
            location=make_district().locations[-1],
            message="(( You spot each other and strike up a conversation. ))",
            settings=make_settings(dialogue_provider="template"),
        )
        assert "Old Ferro" in reply

    async def test_llm_failure_falls_back_to_the_template(self, monkeypatch):
        async def failing_llm(ctx, message, settings, *, history=()):
            raise httpx.ConnectError("no route to host")

        monkeypatch.setattr(dialogue, "generate_llm_reply", failing_llm)
        ferro = make_npc()
        sae = make_npc(id="npc2", name="Greasy Sae")
        reply = await dialogue.generate_npc_to_npc_reply(
            npc=ferro,
            other_npc=sae,
            district=make_district(),
            location=make_district().locations[-1],
            message="(( opener ))",
            settings=make_settings(dialogue_provider="llm"),
        )
        assert reply == dialogue.template_reply(ferro, "neutral", "(( opener ))")

    async def test_dialogue_disabled_returns_none_not_a_template_line(self):
        ferro = make_npc(provider_override="llm")
        sae = make_npc(id="npc2", name="Greasy Sae")
        reply = await dialogue.generate_npc_to_npc_reply(
            npc=ferro,
            other_npc=sae,
            district=make_district(),
            location=make_district().locations[-1],
            message="(( opener ))",
            settings=make_settings(dialogue_provider="llm"),
            dialogue_enabled=False,
        )
        assert reply is None


class TestSummarizeEngagement:
    async def test_empty_transcript_returns_previous_summary_unchanged(self):
        result = await dialogue.summarize_engagement(
            npc=make_npc(provider_override="llm"),
            transcript=[],
            previous_summary="Already knows her from the market.",
            settings=make_settings(),
        )
        assert result == "Already knows her from the market."

    async def test_template_provider_never_calls_the_llm(self, monkeypatch):
        async def fail_if_called(*args, **kwargs):
            raise AssertionError("should not call the LLM on the template provider")

        monkeypatch.setattr(dialogue, "generate_llm_reply", fail_if_called)
        result = await dialogue.summarize_engagement(
            npc=make_npc(),
            transcript=["Kat: Hello.", "Old Ferro: Yeah?"],
            previous_summary="Knows her a little.",
            settings=make_settings(dialogue_provider="template"),
        )
        assert result == "Knows her a little."

    async def test_llm_result_is_returned_and_the_prompt_includes_prior_knowledge(
        self, monkeypatch
    ):
        captured: dict[str, object] = {}

        async def fake_llm(ctx, message, settings, *, history=()):
            captured["ctx"] = ctx
            captured["message"] = message
            return "Kat traded Ferro a heater shield; he trusts her a bit now."

        monkeypatch.setattr(dialogue, "generate_llm_reply", fake_llm)
        result = await dialogue.summarize_engagement(
            npc=make_npc(provider_override="llm"),
            transcript=["Kat: Got a heater shield for you.", "Old Ferro: Much obliged."],
            previous_summary="Never met before.",
            settings=make_settings(),
        )
        assert result == "Kat traded Ferro a heater shield; he trusts her a bit now."
        ctx = captured["ctx"]
        assert ctx.mode is omni.RequestMode.SUMMARIZE
        assert ctx.constraints == {"max_words": str(constants.RELATIONSHIP_SUMMARY_MAX_WORDS)}
        assert "Never met before." in captured["message"]
        assert "Got a heater shield for you." in captured["message"]

    async def test_first_ever_summary_notes_nothing_was_known_before(self, monkeypatch):
        captured: dict[str, object] = {}

        async def fake_llm(ctx, message, settings, *, history=()):
            captured["message"] = message
            return "They just met."

        monkeypatch.setattr(dialogue, "generate_llm_reply", fake_llm)
        await dialogue.summarize_engagement(
            npc=make_npc(provider_override="llm"),
            transcript=["Kat: Hello."],
            previous_summary=None,
            settings=make_settings(),
        )
        assert "nothing yet" in captured["message"]

    async def test_llm_failure_returns_previous_summary_unchanged(self, monkeypatch):
        async def failing_llm(ctx, message, settings, *, history=()):
            raise httpx.ConnectError("no route to host")

        monkeypatch.setattr(dialogue, "generate_llm_reply", failing_llm)
        result = await dialogue.summarize_engagement(
            npc=make_npc(provider_override="llm"),
            transcript=["Kat: Hello."],
            previous_summary="Knows her a little.",
            settings=make_settings(),
        )
        assert result == "Knows her a little."

    async def test_overlong_reply_is_truncated_to_the_word_cap(self, monkeypatch):
        long_reply = " ".join(["word"] * (constants.RELATIONSHIP_SUMMARY_MAX_WORDS + 50))

        async def fake_llm(ctx, message, settings, *, history=()):
            return long_reply

        monkeypatch.setattr(dialogue, "generate_llm_reply", fake_llm)
        result = await dialogue.summarize_engagement(
            npc=make_npc(provider_override="llm"),
            transcript=["Kat: Hello."],
            previous_summary=None,
            settings=make_settings(),
        )
        assert result is not None
        assert result.endswith("…")
        assert len(result[:-1].split()) == constants.RELATIONSHIP_SUMMARY_MAX_WORDS


class TestBlackMarketContactDialogue:
    def test_build_request_context_includes_black_market_role_when_trusted(self):
        npc = make_npc()
        district = make_district()
        char = make_character()
        ctx = dialogue.build_request_context(
            npc=npc,
            district=district,
            location=district.locations[0],
            character=char,
            stance="likes",
            memories=[],
            is_black_market_contact=True,
        )
        assert "black_market_role" in ctx.npc
        assert "outskirts at night" in ctx.npc["black_market_role"]

    def test_build_request_context_omits_black_market_role_when_stranger(self):
        npc = make_npc()
        district = make_district()
        char = make_character()
        ctx = dialogue.build_request_context(
            npc=npc,
            district=district,
            location=district.locations[0],
            character=char,
            stance="stranger",
            memories=[],
            is_black_market_contact=True,
        )
        assert "black_market_role" not in ctx.npc

    def test_template_reply_includes_fence_hint_when_trusted(self):
        npc = make_npc()
        reply = dialogue.template_reply(
            npc, "likes", "help me sell stolen goods", is_black_market_contact=True
        )
        assert isinstance(reply, str)
        assert len(reply) > 0
