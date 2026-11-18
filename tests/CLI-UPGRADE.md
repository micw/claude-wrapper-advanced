# Claude CLI 2.1.327 upgrade qualification

## Scope and sources

The source upgrade targets wrapper **1.13.0**, coordinated separately from image tags and deployment.
The previous source version was 1.12.0, although the deployment was reported as 1.12.1. No tag,
image build, push, credential access, global CLI installation, or live change was performed here.

Checked on 2026-11-18 (Europe/Berlin):

- [npm latest metadata](https://registry.npmjs.org/@anthropic-ai/claude-code/latest): stable
  `2.1.327`, native optional packages pinned to the same version, Node >=22 for installation.
- [Official changelog](https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md):
  2.1.327 includes a headless startup stall timeout, headless resume/replay fixes, MCP reconnect
  fixes, and authentication/profile isolation fixes. Code Mode introduced in 2.1.323 is opt-in;
  the wrapper does not enable it or change its native MCP stall/interrupt protocol.
- [Model overview](https://platform.claude.com/docs/en/models/overview) and
  [effort reference](https://platform.claude.com/docs/en/build-with-claude/effort): added Fable 5.2,
  Sonnet 5.5, and Haiku 5.5. Opus 5.5 remains current. All four have 1M context, text/image input,
  June 2026 cutoff, and all five effort levels. The bare API defaults to high for Fable 5.2
  and Sonnet 5.5, but the wrapper follows the [Claude Code model configuration reference](https://code.claude.com/docs/en/model-config#adjust-effort-level):
  **all four current models default to medium in Claude Code**. This distinction matters because
  we run the CLI, not the bare API. Historical model defaults remain unchanged, including Fable
  5.1 at high. Older explicit model IDs remain supported.
- The Claude Code reference also specifies minimum CLI versions: Fable 5.2 requires 2.1.321,
  Sonnet 5.5 requires 2.1.284, Haiku 5.5 requires 2.1.293, and Opus 5.5 requires 2.1.280.
  The pinned 2.1.327 clears all four requirements.
- Mythos 5.2 has restricted organization verification requirements; it is deliberately not added
  as a generally available model. Backend/account entitlements are not established by public docs.

## A real transport regression, not just a number bump

The unchanged preload failed `capture.preload_headers` on 2.1.327, despite `preload_ready`.
A local fake backend received `/v1/messages?beta=true`, but no global-fetch capture events arrived.
Static inspection of the isolated published binary showed its dedicated `Bun.FetchSession` pool.
The runtime has a non-configurable session `fetch` getter and a read-only `Bun.fetch`.

The preload now observes both global fetch and newly constructed native fetch sessions. A constructor
proxy preserves native construction, TLS/pool options, identity, `close()`, response objects, and
exceptions. An own session method wraps its bound fetch. If future runtimes seal sessions or make
the constructor read-only, capture fails open rather than breaking inference. Neither prompt bodies
nor authentication headers are emitted. Quota header capture remains required by the offline gate;
`preload_ready` alone is not sufficient evidence.

The wrapper's MCP server, interruption, thinking/redaction, cache policy, vision translation and
authentication implementation are unchanged. Fable 5.2 joins the existing Fable quota family; live
verification of the shared upstream quota window is still required (no fabricated measurements).

## Keyless evidence

CLI npm packages and Python dependencies were installed only under `/tmp/claude-update-iyDqgt`.
CLI commands ran with `env -i`, an empty temporary HOME and CLAUDE_CONFIG_DIR, no real credentials,
updates disabled, and nonessential traffic disabled. The reviewed offline suite uses a local fake
backend with a dummy API key; no paid external inference was performed.

- Isolated CLI reports `2.1.327 (Claude Code)`.
- Actual outgoing request capture against a local fake backend (dummy key, no `--effort`, no
  credentials) independently confirmed `output_config.effort=medium` for Fable 5.2, Sonnet 5.5,
  Haiku 5.5, and Opus 5.5, and `high` for historical Fable 5.1. Thus the CLI-specific defaults
  above are observed in pinned 2.1.327, not inferred from bare API defaults.
- Offline assumptions after the fix: **7 PASS, 0 FAIL, 0 SKIP**. Includes 15 required flags,
  logged-out auth JSON shape, setup-token help, base/client system prompt stacking, synthetic 5h/7d
  quota headers crossing the compiled Bun preload and dedicated fd, and parent marker scrubbing.
- Keyless preload transport regression test covers global/session fetch, exceptions, unrelated URLs,
  unchanged response identity/options/close, sealed-session fallback, and no body/auth header leakage.
- Python unit discovery: **207 tests PASS** (0.832s), including the Node preload test. Covers
  registry/aliases plus existing MCP, stream, thinking, quota, cache, vision, responses, pool and
  authentication-adapter behavior. `git diff --check` also passes. Node is only needed for the
  preload's keyless JavaScript test, not production.
- Advancing the Fable alias exposed a pre-existing quota identity bug: `Fable 5.1` display names
  fell back to the family alias rather than their exact historical model. Exact display-name
  matching now preserves that identity; coverage includes both 5.1 and 5.2.

## Before release

Paid Tier 2 assumptions were reviewed but **not run**: stream-json, clear/reuse, MCP stall/interrupt,
redacted thinking/usage, real caching, model availability/default prompts, quota probes and continuous
streaming remain unverified against the backend. Run these only with explicit authorization and a
controlled credential environment. The expensive 1M-context and native replay checks remain manual.

The parent owns final diff review, release approval, tag/image build and deployment. The Dockerfile
pins 2.1.327 and retains native binary extraction into a Node-free Python runtime. Check that CI's
optional `CLAUDE_VERSION` repository variable is absent or exactly matches the reviewed pin; that
variable can otherwise override the Dockerfile silently. Build and validate the final container
(non-root native CLI, health/version/models and local offline capture) before rollout. Preserve the
existing credential volume, and do not restart or deploy the active Codex wrapper.
