# Changelog

## 0.2.0

**Breaking.** Partials of `run_agent_task` and its three backend leaf actions are now `AgentOutputDelta` `{"text"}` deltas. To move, read `text` from each partial and append it.

`status`, `output` and `running` are gone from partials: a partial carries only the new answer text. A failed delivery fails the run, as ADR-0195 describes: a router-built `FAILED` result has empty `output` and names the backend in `error`.

Concurrent calls that observe partials may see their previews mix (tracked in #1040); read each partial's text in arrival order.

`AgentRunStatus.RUNNING` is removed, and `SnapshotStream` is replaced by `TextDeltaStream`, which batches deltas without ever losing text.

The backends need `fine_agent~=0.2.0`.
