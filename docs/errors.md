# Errors

Part of [mcp-plinth](../README.md).

A refusal tells the caller what to change or to retry. A crash is a bug or a
wrong setup:

| | Refusal | Crash |
| --- | --- | --- |
| What | wrong parameters, `ToolError`, `APIError` and `httpx2.HTTPStatusError` with a status of 300-599, no answer from the service | any other exception |
| The agent gets | the message | the exception with its whole traceback |
| The log gets | the message, or only the names of wrong parameters | the traceback |
| GlitchTip gets | nothing | an event |

- To refuse a call, raise `mcp_plinth.ToolError`. A `ValueError` is a crash,
  because Python raises it for a broken answer of the service too. Only a
  Pydantic validator of a parameter refuses with `ValueError`.
- An `APIError` with a status of 200 is a crash: the service broke its contract.
- `error_text(exc)` is the text that the agent would get, for an operation that
  returns a part of the answer along with an error.

## Credentials

Errors for the agent, and the texts of an event outside its stack traces, go
through `redact`. The result of an operation does not. `redact` removes URL
queries and masks what looks like a credential, such as `token: ...`. It cannot
recognize a bare one, so never put a credential into the text of an exception.

The library does not redact the local log. A host can do so with `redact`.

## GlitchTip

Crashes go to GlitchTip or Sentry if `SENTRY_DSN` or `GLITCHTIP_DSN` has its
address; otherwise they are only logged. A server started by `main` needs only
the variable. A host calls `report_crashes()` once: importing the library turns
nothing on.

- Failures that no call ends with are reported too: a crash in the `enrich` of a
  wait, expired files that cannot be removed, and a crash while a file is received
  or returned over HTTP. If the service refuses an `enrich`, that is only logged.
- An event has the exceptions and the lines of code around, but no local
  variables: in a host, they hold the credentials of all services.
- Crashes of operations are grouped by server, operation and type of exception.
  Each group is sent at most once a minute.
- After `report_crashes()` a host may send its own events with `tackbox_report`.
  Their texts are redacted too.
