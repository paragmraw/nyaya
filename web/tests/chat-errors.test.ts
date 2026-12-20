// Unit tests for humanizeError (chat/errors.ts): maps the unified error
// contract's machine codes ({message, detail, rid}) to copy a user can act on.
// Run with:  npm test

import { test } from "node:test";
import assert from "node:assert/strict";
import { humanizeError } from "../src/lib/chat";

test("abort/cancel class is humanized", () => {
  assert.equal(humanizeError("cancelled"), "Response cancelled.");
  assert.equal(humanizeError("aborted"), "Response cancelled.");
  assert.match(humanizeError("interrupted"), /interrupted/);
});

test("network failure class is humanized", () => {
  assert.equal(
    humanizeError("Failed to fetch"),
    "Couldn't reach the Nyaya service. Check your connection and try again.",
  );
  assert.match(humanizeError("NetworkError when attempting to fetch resource."), /Check your connection/);
});

test("timeout class is humanized with actionable copy", () => {
  assert.equal(
    humanizeError("stream_timeout"),
    "Nyaya took too long to respond. Try resending your question.",
  );
});

test("server error codes surface the detail field (unified error contract)", () => {
  assert.equal(
    humanizeError("agent_unavailable", "model provider returned 502"),
    "Nyaya's assistant is temporarily unavailable. Please retry in a moment. (model provider returned 502)",
  );
  assert.match(humanizeError("503 Service Unavailable"), /temporarily unavailable/);
});

test("rate limiting is humanized distinctly", () => {
  assert.match(humanizeError("429 Too Many Requests"), /handling a lot of requests/);
  assert.match(humanizeError("rate_limit"), /handling a lot of requests/);
  assert.notEqual(humanizeError("429 Too Many Requests"), humanizeError("agent_error"));
});

test("opaque codes fall back to generic copy plus detail", () => {
  assert.equal(
    humanizeError("upstream_socket_error"),
    "Something went wrong while getting an answer. (upstream_socket_error)",
  );
});

test("human-phrased server messages pass through, with detail appended", () => {
  assert.equal(
    humanizeError("The verification layer timed out", "rid not yet assigned"),
    "The verification layer timed out (rid not yet assigned)",
  );
});

test("detail-less machine codes render without an empty parenthetical", () => {
  assert.equal(humanizeError("agent_error"), "Nyaya's assistant is temporarily unavailable. Please retry in a moment.");
});

test("v2 NyayaError codes are humanized cleanly", () => {
  assert.match(humanizeError("storage_unavailable"), /corpus storage is temporarily unavailable/i);
  assert.match(humanizeError("query_too_broad"), /narrow your query/i);
  assert.match(humanizeError("commercial_license_blocked"), /non-commercial/i);
  assert.match(humanizeError("text_unavailable_metadata_only"), /metadata only/i);
  assert.match(humanizeError("pdf_fetch_error"), /judgment PDF/i);
});

test("preview studio error codes are humanized cleanly", () => {
  assert.equal(
    humanizeError("preview_ai_unconfigured"),
    "AI Preview is not configured on this server. Use Direct MCP Runner or Brief Citation Auditor tabs.",
  );
  assert.match(humanizeError("preview_concurrency_limit"), /already active/i);
  assert.match(humanizeError("preview_capacity"), /at capacity/i);
  assert.match(humanizeError("request_too_large"), /maximum allowed size/i);
  assert.match(humanizeError("permission_denied"), /permission/i);
  assert.equal(
    humanizeError("ai_disabled"),
    "Something went wrong while getting an answer. (ai_disabled)",
  );
  assert.equal(
    humanizeError("bucket_unavailable"),
    "Something went wrong while getting an answer. (bucket_unavailable)",
  );
  assert.equal(humanizeError("empty_response"), "Nyaya returned an empty response.");
  assert.match(humanizeError("upstream_timeout"), /too long to respond/i);
  assert.match(humanizeError("upstream_rate_limit"), /handling a lot of requests/i);
  assert.equal(
    humanizeError("validation_error", "message: too long"),
    "Nyaya couldn't process this request. (message: too long)",
  );
  assert.equal(
    humanizeError("tool_timeout"),
    "A legal database lookup timed out before completing. Please retry your question.",
  );
  assert.equal(
    humanizeError("tool_timeout", "search_judgments"),
    "A legal database lookup timed out before completing. Please retry your question. (search_judgments)",
  );
});