# 15: Studio MCP bridge for coding agents

**What to build:** `smolquint studio mcp` runs a stdio MCP server that bridges to the project's running Studio, so coding agents like Claude Code and Codex can attach to it.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Never read, print or commit credentials or the Studio token.

**Blocked by:** 12 (Studio tracer: `smolquint studio up`, `down` and `status`)

**Status:** ready-for-agent

- [ ] `smolquint studio mcp` speaks MCP over stdio and forwards to the project's Studio
- [ ] It fails with a clear message when Studio is not running
- [ ] Tests run offline against a fake Studio
- [ ] The docs show how to attach Claude Code and Codex
