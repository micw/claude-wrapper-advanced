"""Unit tests for app/translate.py — pure logic, no CLI, no backend, no tokens.

Complements tests/assumptions.py: that one verifies what the *CLI* does (and costs tokens),
this one verifies what *we* build before handing it over. Run: python -m unittest discover tests
"""
import json
import base64
import unittest
import zlib
import struct

from app.cli_driver import _build_args
from app.config import clamp_effort, settings
from app.translate import (
    ApiError,
    ThinkingProgress,
    body_effort,
    build_system_prompt,
    extract_client_system,
    check_effort,
    finish_from_stop,
    messages_to_prompt,
    openai_tools_to_mcp,
    resolve_model,
    resolve_request,
    split_model_effort,
    tooluse_to_toolcalls,
)


def png_b64(w=8, h=8):
    """Smallest real PNG we can build without a dependency."""
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return base64.b64encode(png).decode()


IMG_B64 = png_b64()
DATA_URI = "data:image/png;base64," + IMG_B64


def img_part(url=DATA_URI):
    return {"type": "image_url", "image_url": {"url": url}}


def texts(blocks):
    return [b["text"] for b in blocks if b["type"] == "text"]


def images(blocks):
    return [b for b in blocks if b["type"] == "image"]


class Base(unittest.TestCase):
    """Settings are a module-level singleton — snapshot and restore what we poke at."""

    KEYS = ("cache_history", "cache_history_ttl", "max_image_bytes", "max_image_mb", "max_images")

    def setUp(self):
        self._saved = {k: getattr(settings, k) for k in self.KEYS}
        settings.cache_history = True

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(settings, k, v)


class TestClientSystem(unittest.TestCase):
    def test_leading_system_is_extracted(self):
        app_sys, rest = extract_client_system([
            {"role": "system", "content": "You translate to French."},
            {"role": "user", "content": "hi"},
        ])
        self.assertEqual(app_sys, "You translate to French.")
        self.assertEqual([m["role"] for m in rest], ["user"])

    def test_multiple_leading_systems_join(self):
        app_sys, rest = extract_client_system([
            {"role": "system", "content": "A"},
            {"role": "system", "content": "B"},
            {"role": "user", "content": "hi"},
        ])
        self.assertEqual(app_sys, "A\n\nB")
        self.assertEqual(len(rest), 1)

    def test_no_system_returns_none_and_all(self):
        app_sys, rest = extract_client_system([{"role": "user", "content": "hi"}])
        self.assertIsNone(app_sys)
        self.assertEqual(len(rest), 1)

    def test_midconversation_system_stays_in_messages(self):
        # Nur führende system-Messages werden abgetrennt; eine mitten im Verlauf bleibt Text.
        app_sys, rest = extract_client_system([
            {"role": "system", "content": "base"},
            {"role": "user", "content": "a"},
            {"role": "system", "content": "note in the middle"},
            {"role": "user", "content": "b"},
        ])
        self.assertEqual(app_sys, "base")
        self.assertEqual([m["role"] for m in rest], ["user", "system", "user"])
        rendered = messages_to_prompt(rest)
        blob = rendered if isinstance(rendered, str) else "".join(texts(rendered))
        self.assertIn("note in the middle", blob)


class TestTextOnly(Base):
    def test_flat_string_without_cache_history(self):
        settings.cache_history = False
        out = messages_to_prompt([{"role": "user", "content": "hi"}])
        self.assertIsInstance(out, str)
        self.assertIn("User: hi", out)
        self.assertTrue(out.endswith("Respond to the latest message now."))

    def test_blocks_with_cache_history(self):
        out = messages_to_prompt([{"role": "user", "content": "hi"}])
        self.assertIsInstance(out, list)
        self.assertEqual(texts(out)[1], "User: hi\n")

    def test_cache_control_only_on_last_history_block(self):
        out = messages_to_prompt([{"role": "user", "content": "a"},
                                  {"role": "assistant", "content": "b"},
                                  {"role": "user", "content": "c"}])
        marked = [i for i, b in enumerate(out) if "cache_control" in b]
        self.assertEqual(len(marked), 1, "exactly one breakpoint")
        self.assertEqual(out[marked[0]]["text"], "User: c\n", "breakpoint on the newest message")
        self.assertEqual(marked[0], len(out) - 2, "closing block comes after it")
        self.assertEqual(out[marked[0]]["cache_control"],
                         {"type": "ephemeral", "ttl": settings.cache_history_ttl})

    def test_multimodal_list_without_images_is_plain_text(self):
        out = messages_to_prompt([{"role": "user", "content": [{"type": "text", "text": "hi"}]}])
        self.assertEqual(images(out), [])
        self.assertEqual(texts(out)[1], "User: hi\n")

    def test_roles_and_tool_history_rendering(self):
        out = messages_to_prompt([
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "weather?"},
            {"role": "assistant", "tool_calls": [
                {"id": "c1", "function": {"name": "get_weather", "arguments": '{"city":"Berlin"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "18C"},
        ])
        t = texts(out)
        self.assertIn("[System instructions]\nbe brief", t[1])
        self.assertIn("Assistant: [called tool get_weather with arguments", t[3])
        self.assertIn("Tool get_weather returned: 18C", t[4], "tool_call_id resolves to the name")
        self.assertIn("completed output of get_weather", t[-1])
        self.assertIn("If work remains, call the tools needed for the next step", t[-1])
        self.assertIn("tool when it serves a new purpose", t[-1])
        self.assertIn("Do not repeat a completed call just to recover the same result", t[-1])
        self.assertIn("Give a final answer when the task is complete", t[-1])
        self.assertNotIn("Answer from that result now", t[-1])

    def test_history_blocks_are_append_stable(self):
        """THE caching invariant: an extra turn must not touch earlier blocks byte-for-byte."""
        first = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
        out1 = messages_to_prompt(first)
        out2 = messages_to_prompt(first + [{"role": "user", "content": "c"}])
        strip = lambda bs: [{k: v for k, v in b.items() if k != "cache_control"} for b in bs]
        self.assertEqual(strip(out1)[:-1], strip(out2)[:len(out1) - 1],
                         "prefix blocks must stay identical, else the cache prefix breaks")


class TestImages(Base):
    def test_data_uri_becomes_image_block_before_its_text(self):
        out = messages_to_prompt([{"role": "user", "content": [
            {"type": "text", "text": "what is this?"}, img_part()]}])
        kinds = [b["type"] for b in out]
        self.assertEqual(kinds, ["text", "image", "text", "text"])
        self.assertEqual(out[1]["source"],
                         {"type": "base64", "media_type": "image/png", "data": IMG_B64})
        self.assertEqual(out[2]["text"], "User: what is this?\n", "image sits before its text")

    def test_image_forces_blocks_even_without_cache_history(self):
        settings.cache_history = False
        out = messages_to_prompt([{"role": "user", "content": [img_part()]}])
        self.assertIsInstance(out, list, "a flat string could not carry the image")
        self.assertEqual(len(images(out)), 1)
        self.assertFalse(any("cache_control" in b for b in out), "no breakpoint when caching is off")

    def test_input_image_and_anthropic_forms(self):
        for part in ({"type": "input_image", "image_url": DATA_URI},
                     {"type": "image", "source": {"type": "base64",
                                                  "media_type": "image/png", "data": IMG_B64}}):
            with self.subTest(part=part["type"]):
                out = messages_to_prompt([{"role": "user", "content": [part]}])
                self.assertEqual(len(images(out)), 1)

    def test_media_type_is_normalized(self):
        for given in ("image/jpg", "image/JPEG"):
            with self.subTest(given=given):
                out = messages_to_prompt([{"role": "user", "content": [
                    img_part(f"data:{given};base64,{IMG_B64}")]}])
                self.assertEqual(images(out)[0]["source"]["media_type"], "image/jpeg")

    def test_multiple_images_keep_order(self):
        a, b = png_b64(8, 8), png_b64(16, 16)
        out = messages_to_prompt([{"role": "user", "content": [
            img_part("data:image/png;base64," + a), img_part("data:image/png;base64," + b)]}])
        self.assertEqual([i["source"]["data"] for i in images(out)], [a, b])

    def test_image_in_older_message_stays_in_place(self):
        out = messages_to_prompt([
            {"role": "user", "content": [{"type": "text", "text": "look"}, img_part()]},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "and now?"},
        ])
        self.assertEqual([b["type"] for b in out],
                         ["text", "image", "text", "text", "text", "text"])
        self.assertIn("cache_control", out[-2], "breakpoint still on the newest block")


class TestImagesRejected(Base):
    """Rejects must degrade to a note — never raise, never silently vanish."""

    def assert_dropped(self, part, needle):
        out = messages_to_prompt([{"role": "user", "content": [
            {"type": "text", "text": "hi"}, part]}])
        self.assertEqual(images(out), [], "image must not be passed through")
        note = [t for t in texts(out) if "could not be passed through" in t]
        self.assertTrue(note, "a note must reach the model")
        self.assertIn(needle, note[0])

    def test_remote_url_is_not_supported(self):
        self.assert_dropped(img_part("https://example.com/a.png"), "remote image URLs")

    def test_anthropic_url_source_is_not_supported(self):
        self.assert_dropped({"type": "image", "source": {"type": "url", "url": "https://x/a.png"}},
                            "remote image URLs")

    def test_unsupported_media_type(self):
        self.assert_dropped(img_part("data:image/tiff;base64," + IMG_B64), "unsupported media type")

    def test_non_base64_data_uri(self):
        self.assert_dropped(img_part("data:image/png,notbase64"), "base64 data URIs")

    def test_empty_and_malformed_parts(self):
        self.assert_dropped(img_part(""), "no image data")
        self.assert_dropped({"type": "image_url", "image_url": {}}, "no image data")

    def test_oversized_image(self):
        settings.max_image_mb, settings.max_image_bytes = 1, 1024 * 1024
        self.assert_dropped(img_part("data:image/png;base64," + "A" * (2 * 1024 * 1024)), "too large")

    def test_size_limit_is_measured_on_decoded_bytes(self):
        """base64 inflates by ~4/3 — a 1 MB limit must still accept ~1.3 MB of base64."""
        settings.max_image_mb, settings.max_image_bytes = 1, 1024 * 1024
        b64 = "A" * (1000 * 1024 * 4 // 3)                    # ~1000 KB decoded
        out = messages_to_prompt([{"role": "user", "content": [
            img_part("data:image/png;base64," + b64)]}])
        self.assertEqual(len(images(out)), 1)

    def test_max_images_cap(self):
        settings.max_images = 2
        out = messages_to_prompt([{"role": "user", "content": [img_part()] * 4}])
        self.assertEqual(len(images(out)), 2)
        self.assertIn("more than 2 images", "".join(texts(out)))


class TestThinkingProgress(unittest.TestCase):
    """estimated_tokens are INCREMENTS per event (measured: 50, 200, 150, 150, 250, …)."""

    def test_first_update_emits_immediately(self):
        p = ThinkingProgress(interval=2)
        self.assertEqual(p.update(50, 0.0), "Thinking… · 50 tokens")

    def test_tokens_accumulate_across_events(self):
        p = ThinkingProgress(interval=0)
        p.update(50, 0.0)
        self.assertEqual(p.update(200, 1.0), "\nThinking… · 250 tokens")
        self.assertEqual(p.update(150, 2.0), "\nThinking… · 400 tokens")

    def test_updates_are_throttled_but_still_counted(self):
        p = ThinkingProgress(interval=2)
        p.update(100, 0.0)
        self.assertIsNone(p.update(100, 0.5), "within the interval -> no line")
        self.assertIsNone(p.update(100, 1.9))
        self.assertEqual(p.update(100, 2.1), "\nThinking… · 400 tokens",
                         "throttled events must not be lost from the total")

    def test_thousands_are_abbreviated(self):
        p = ThinkingProgress(interval=0)
        p.update(2850, 0.0)
        self.assertEqual(p.update(0, 1.0), "\nThinking… · 2.9k tokens")

    def test_only_the_first_line_has_no_newline(self):
        p = ThinkingProgress(interval=0)
        self.assertFalse(p.update(10, 0.0).startswith("\n"))
        self.assertTrue(p.update(10, 1.0).startswith("\n"))

    def test_missing_estimate_does_not_crash(self):
        p = ThinkingProgress(interval=0)
        self.assertEqual(p.update(None, 0.0), "Thinking… · 0 tokens")


class TestPureHelpers(unittest.TestCase):
    def test_finish_from_stop(self):
        self.assertEqual(finish_from_stop("tool_use"), "tool_calls")
        self.assertEqual(finish_from_stop("max_tokens"), "length")
        self.assertEqual(finish_from_stop(None), "stop")
        self.assertEqual(finish_from_stop("something_new"), "stop")

    def test_split_model_effort(self):
        # Ein ':' ist immer ein Effort-Suffix — auch ein ungültiger, damit er geprüft
        # werden kann statt als Modellname durchzurutschen.
        self.assertEqual(split_model_effort("opus:max"), ("opus", "max"))
        self.assertEqual(split_model_effort("opus:nonsense"), ("opus", "nonsense"))
        self.assertEqual(split_model_effort("claude-opus-4-8"), ("claude-opus-4-8", None))

    def test_resolve_model_maps_alias_and_number(self):
        self.assertEqual(resolve_model("opus-5")[:2], ("claude-opus-5", "opus-5"))
        self.assertEqual(resolve_model("opus-5-5")[:2], ("claude-opus-5-5", "opus-5-5"))
        self.assertEqual(resolve_model("opus")[:2], ("claude-opus-5-5", "opus-5-5"))
        self.assertEqual(resolve_model("haiku-4-5")[:2], ("claude-haiku-4-5", "haiku-4-5"))
        # Leer -> DEFAULT_MODEL, aber der muss selbst in der Liste stehen.
        self.assertEqual(resolve_model("")[1], settings.aliases.get(settings.default_model,
                                                                    settings.default_model))

    def test_latest_model_metadata_and_aliases(self):
        for alias, model, default in (("fable", "fable-5-2", "medium"),
                                      ("sonnet", "sonnet-5-5", "medium"),
                                      ("haiku", "haiku-5-5", "medium")):
            with self.subTest(model=model):
                self.assertEqual(resolve_model(alias)[:2], ("claude-" + model, model))
                entry = settings.models[model]
                self.assertEqual(entry[2], 1_000_000)
                self.assertEqual(entry[3], ("low", "medium", "high", "xhigh", "max"))
                self.assertEqual(entry[4:], ("June 2026", ("text", "image"), default))
                self.assertEqual(resolve_request(model + ":max", {})[2], "max")
        self.assertEqual(settings.model_limit_groups["fable-5-2"], ("fable",))
        # Explicit historical names stay stable when family aliases advance.
        for model in ("fable-5-1", "sonnet-5", "haiku-4-5"):
            self.assertEqual(resolve_model(model)[:2], ("claude-" + model, model))

    def test_unknown_model_is_404(self):
        for bad in ("gpt-4o", "claude-opus-4-8", "opus[1m]", "opus[2m]", "claude-erfunden-9"):
            with self.assertRaises(ApiError) as cm:
                resolve_model(bad)
            self.assertEqual(cm.exception.status, 404)
            self.assertEqual(cm.exception.code, "model_not_found")

    def test_effort_prefers_openrouter_shape(self):
        self.assertEqual(body_effort({"reasoning": {"effort": "high"},
                                      "reasoning_effort": "low"}), ("high", "reasoning.effort"))
        self.assertEqual(body_effort({"reasoning_effort": "XHIGH"}), ("xhigh", "reasoning_effort"))
        self.assertEqual(body_effort({}), (None, None))

    def test_effort_normalises_openai_only_values(self):
        _cli, canon, levels, _name, _cutoff = resolve_model("opus-5")
        self.assertEqual(check_effort("minimal", canon, levels, "x"), "low")
        self.assertEqual(check_effort("none", canon, levels, "x"), "low")

    def test_invalid_effort_is_400_with_param(self):
        _cli, canon, levels, _name, _cutoff = resolve_model("opus-5")
        with self.assertRaises(ApiError) as cm:
            check_effort("bogus", canon, levels, "reasoning_effort")
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "invalid_value"))
        self.assertEqual(cm.exception.param, "reasoning_effort")
        self.assertIn("'xhigh'", cm.exception.message)      # nennt die gültigen Werte

    def test_effort_is_validated_per_model(self):
        # xhigh gibt es erst ab Opus 4.7 — auf 4.6 läuft es in der CLI still als high.
        _cli, canon, levels, _name, _cutoff = resolve_model("sonnet-4-6")
        with self.assertRaises(ApiError) as cm:
            check_effort("xhigh", canon, levels, "model")
        self.assertEqual(cm.exception.status, 400)
        # nennt den ungültigen Wert, listet ihn aber nicht als unterstützt
        self.assertIn("Invalid value: 'xhigh'", cm.exception.message)
        self.assertNotIn("and 'xhigh'", cm.exception.message)
        # Haiku unterstützt Effort überhaupt nicht.
        _cli, canon, levels, _name, _cutoff = resolve_model("haiku-4-5")
        with self.assertRaises(ApiError) as cm:
            check_effort("low", canon, levels, "model")
        self.assertIn("does not support", cm.exception.message)

    def test_resolve_request_precedence(self):
        # Name-Suffix schlägt Body.
        self.assertEqual(resolve_request("opus:max", {"reasoning_effort": "low"})[:3],
                         ("claude-opus-5-5", "opus-5-5", "max"))
        self.assertEqual(resolve_request("opus", {"reasoning_effort": "low"})[:3],
                         ("claude-opus-5-5", "opus-5-5", "low"))

    def test_resolve_request_returns_identity_and_cutoff(self):
        # identity/cutoff kommen aus der Registry, für den Replace-Basis-Prompt.
        self.assertEqual(resolve_request("sonnet-4-6", {})[3:], ("Claude Sonnet 4.6", "August 2025"))
        self.assertEqual(resolve_request("opus", {})[3:], ("Claude Opus 5.5", "June 2026"))
        self.assertEqual(resolve_request("opus-5", {})[3:], ("Claude Opus 5", None))  # kein Cutoff


class TestBuildArgsPrompts(unittest.TestCase):
    """_build_args verdrahtet die übergebenen Prompt-Strings auf die richtigen CLI-Flags."""

    @staticmethod
    def _flags(args, flag):
        return [args[i + 1] for i, a in enumerate(args) if a == flag]

    def test_replace_uses_system_prompt_flag(self):
        args = _build_args([], "claude-opus-5", system_prompt="BASE", append_system=None)
        self.assertEqual(self._flags(args, "--system-prompt"), ["BASE"])
        self.assertEqual(self._flags(args, "--append-system-prompt"), [])

    def test_client_prompt_always_appends(self):
        # Auch ohne Basis (REPLACE_SYSTEM_PROMPT=0 -> system_prompt None) wird der Client angehängt.
        args = _build_args([], "claude-opus-5", system_prompt=None, append_system="CLIENT")
        self.assertEqual(self._flags(args, "--system-prompt"), [])
        self.assertEqual(self._flags(args, "--append-system-prompt"), ["CLIENT"])

    def test_both_stack(self):
        args = _build_args([], "claude-opus-5", system_prompt="BASE", append_system="CLIENT")
        self.assertEqual(self._flags(args, "--system-prompt"), ["BASE"])
        self.assertEqual(self._flags(args, "--append-system-prompt"), ["CLIENT"])

    def test_neither_when_both_none(self):
        args = _build_args([], "claude-opus-5")
        self.assertNotIn("--system-prompt", args)
        self.assertNotIn("--append-system-prompt", args)


class TestBuildSystemPrompt(unittest.TestCase):
    def setUp(self):
        self._rep, self._sp = settings.replace_system_prompt, settings.system_prompt
        settings.replace_system_prompt = True
        settings.system_prompt = "BASE PROMPT."

    def tearDown(self):
        settings.replace_system_prompt, settings.system_prompt = self._rep, self._sp

    def test_injects_identity_and_cutoff(self):
        out = build_system_prompt("Claude Sonnet 4.6", "August 2025")
        self.assertTrue(out.startswith("BASE PROMPT."))
        self.assertIn("You are Claude Sonnet 4.6.", out)
        self.assertIn("Your knowledge cutoff is August 2025.", out)
        self.assertIn("Today's date is provided", out)

    def test_omits_cutoff_when_none(self):
        out = build_system_prompt("Claude Opus 5", None)
        self.assertIn("You are Claude Opus 5.", out)
        self.assertNotIn("knowledge cutoff", out)

    def test_none_when_replace_disabled(self):
        # REPLACE_SYSTEM_PROMPT=0 -> keine Basis, Default bleibt stehen (Client-Append separat).
        settings.replace_system_prompt = False
        self.assertIsNone(build_system_prompt("Claude Opus 5", "January 2026"))

    def test_none_when_no_base_configured(self):
        settings.system_prompt = None
        self.assertIsNone(build_system_prompt("Claude Opus 5", "January 2026"))

    def test_env_default_effort_is_clamped_not_rejected(self):
        # Der Client hat den Env-Default nicht gewählt -> senken statt 400 (CLI-Verhalten).
        self.assertEqual(clamp_effort("xhigh", ("low", "medium", "high", "max")), "high")
        self.assertEqual(clamp_effort("max", ("low", "medium", "high", "max")), "max")
        self.assertIsNone(clamp_effort("high", ()))         # Haiku: gar kein Effort

    def test_openai_tools_to_mcp(self):
        out = openai_tools_to_mcp([
            {"type": "function", "function": {"name": "f", "description": "d",
                                              "parameters": {"type": "object"}}},
            {"type": "function", "function": {"description": "nameless"}},   # skipped
            {"type": "other", "function": {"name": "x"}},                    # skipped
        ])
        self.assertEqual(out, [{"name": "f", "description": "d",
                                "inputSchema": {"type": "object"}}])

    def test_tooluse_to_toolcalls_strips_mcp_prefix(self):
        out = tooluse_to_toolcalls([{"name": "mcp__t__get_weather", "input": {"city": "Berlin"}}])
        self.assertEqual(out[0]["function"]["name"], "get_weather")
        self.assertEqual(out[0]["function"]["arguments"], '{"city": "Berlin"}')
        self.assertTrue(out[0]["id"].startswith("call_"))

    # --- Der __unparsedToolInput-Marker ---------------------------------------
    #
    # Claude Code legt Toolargumente, die es nicht als JSON lesen konnte, unter
    # diesem Schlüssel ab. Wird der Marker wie ein normales Argumentobjekt
    # serialisiert, entsteht *gültiges* JSON — der Client führt den Call aus und
    # scheitert weit weg an einem fehlenden Pflichtfeld ("Error: 'pattern'")
    # statt am eigentlichen Problem.

    @staticmethod
    def _sentinel(raw, length=None):
        return {"__unparsedToolInput": {"raw": raw, "len": length if length is not None else len(raw)}}

    def test_unparsed_input_is_handed_out_verbatim(self):
        """Ungekürzt: der Originaltext geht unverändert nach außen."""
        raw = '{"pattern": "foo", "include": wyai/src/**/*.py}'
        out = tooluse_to_toolcalls([{"name": "grep", "input": self._sentinel(raw)}])
        arguments = out[0]["function"]["arguments"]

        self.assertEqual(arguments, raw)
        self.assertNotIn("__unparsedToolInput", arguments)
        # Der Client scheitert damit beim Parsen — an der richtigen Stelle.
        with self.assertRaises(json.JSONDecodeError):
            json.loads(arguments)

    def test_truncated_unparsed_input_is_marked(self):
        """Gekürzt: der Hinweis nennt beide Längen."""
        raw = '{"pattern": "foo", "include": wyai/src/**'
        out = tooluse_to_toolcalls([{"name": "grep", "input": self._sentinel(raw, length=9000)}])
        arguments = out[0]["function"]["arguments"]

        self.assertTrue(arguments.startswith(raw))
        self.assertIn("9000 bytes", arguments)
        self.assertIn(f"{len(raw)} shown", arguments)

    def test_a_truncated_fragment_can_never_parse(self):
        """Der eigentliche Grund für die Kennzeichnung.

        Claude Code schneidet bei 2048 Zeichen ab. Fällt der Schnitt hinter eine
        schließende Klammer, ist das Fragment für sich gültiges JSON — und würde
        ohne Hinweis mit halben Argumenten ausgeführt.
        """
        raw = '{"pattern": "foo"}'                      # fuer sich gueltig
        self.assertEqual(json.loads(raw), {"pattern": "foo"})   # Vorbedingung

        out = tooluse_to_toolcalls([{"name": "grep", "input": self._sentinel(raw, length=5000)}])
        with self.assertRaises(json.JSONDecodeError):
            json.loads(out[0]["function"]["arguments"])

    def test_lookalike_objects_are_ordinary_arguments(self):
        """Die Erkennung ist so eng wie die von Claude Code: genau ein Schlüssel,
        `raw` als String, `len` als Zahl. Alles andere ist ein normales Objekt,
        das zufällig so heißt — und wird auch so behandelt."""
        lookalikes = [
            # zweiter Schluessel daneben
            {"__unparsedToolInput": {"raw": "x", "len": 1}, "pattern": "foo"},
            # len fehlt
            {"__unparsedToolInput": {"raw": "x"}},
            # len ist keine Zahl
            {"__unparsedToolInput": {"raw": "x", "len": "1"}},
            # bool ist in Python ein int, hier aber ein Formfehler
            {"__unparsedToolInput": {"raw": "x", "len": True}},
            # raw ist keine Zeichenkette
            {"__unparsedToolInput": {"raw": {"a": 1}, "len": 7}},
            # Wert ist gar kein Objekt
            {"__unparsedToolInput": "x"},
        ]
        for inp in lookalikes:
            with self.subTest(inp=inp):
                out = tooluse_to_toolcalls([{"name": "grep", "input": inp}])
                arguments = out[0]["function"]["arguments"]
                # Als normales Objekt serialisiert: parst, und traegt den Schluessel.
                self.assertEqual(json.loads(arguments), inp)

    def test_ordinary_input_is_untouched(self):
        """Der Normalfall bleibt, wie er war."""
        out = tooluse_to_toolcalls([{"name": "grep", "input": {"pattern": "foo", "include": ["*.py"]}}])
        self.assertEqual(json.loads(out[0]["function"]["arguments"]),
                         {"pattern": "foo", "include": ["*.py"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
