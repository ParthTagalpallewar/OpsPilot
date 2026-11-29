# Project documentation

- [HLD: chat-driven telemetry investigation](HLD.md) — target architecture, component responsibilities, OpenTelemetry boundary, queue design, planner, MCP tools, evaluation, and staged build order.
- [Project README](../README.md) — current read-only transition API and repository status.

The HLD describes the target architecture. It deliberately uses the same API, separate worker, standalone MCP server, PostgreSQL database, and PostgreSQL-backed jobs table in development, staging, and production. The project README describes the limited read-only API that currently runs; the generic investigation workflow remains future implementation work.

- [Implementation phases](implementation-phases.md) — delivery milestones, repository ownership, and acceptance criteria for each phase.
