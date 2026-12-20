// Error humanization: maps the unified error contract's machine codes
// ({message, detail, rid}) to copy a user can act on, keeping server-provided
// detail where it adds value.
// Exported for unit testing.

export function humanizeError(code: string, detail = ""): string {
  const c = code.trim();
  const d = detail.trim();
  const withDetail = (base: string) => (d ? `${base} (${d})` : base);

  // Transport classes: a bare `TypeError: Failed to fetch`, a browser-specific
  // variant, or an explicit abort (user stop / stream timeout).
  if (/^(cancelled|aborted|aborterror)$/i.test(c)) return "Response cancelled.";
  // Set by the session-restoration path for a run that was mid-stream when
  // the page was refreshed (see deserializeMessages).
  if (/^interrupted$/i.test(c)) {
    return withDetail("This response was interrupted. Retry to resend your question.");
  }
  if (/failed to fetch|networkerror|load failed|network request failed/i.test(c)) {
    return withDetail("Couldn't reach the Nyaya service. Check your connection and try again.");
  }
  if (/^no response body$|^empty response$|^empty_response$/i.test(c)) {
    return withDetail("Nyaya returned an empty response.");
  }
  if (/^preview_ai_unconfigured$/i.test(c)) {
    return withDetail(
      "AI Preview is not configured on this server. Use Direct MCP Runner or Brief Citation Auditor tabs.",
    );
  }
  if (/^preview_concurrency_limit$/i.test(c)) {
    return withDetail("A preview turn is already active for this client. Wait for it to finish and try again.");
  }
  if (/^preview_capacity$/i.test(c)) {
    return withDetail("Nyaya's preview service is temporarily at capacity. Please retry shortly.");
  }
  if (/^request_too_large$/i.test(c)) {
    return withDetail("This request exceeds the maximum allowed size. Shorten your input and try again.");
  }
  if (/^permission_denied$/i.test(c)) {
    return withDetail("You do not have permission to perform this action.");
  }
  if (/^validation_error$/i.test(c)) {
    return withDetail("Nyaya couldn't process this request.");
  }

  // HTTP status lines from the non-2xx handler ("503 Service Unavailable").
  if (/^429\b/.test(c)) {
    return withDetail("Nyaya is handling a lot of requests right now. Try again in a moment.");
  }
  if (/^5\d\d\b/.test(c)) {
    return withDetail("Nyaya's assistant is temporarily unavailable. Please retry in a moment.");
  }
  if (/^4\d\d\b/.test(c)) {
    return withDetail("Nyaya couldn't process this request.");
  }
  if (/rate_limit|upstream_rate_limit/i.test(c)) {
    return withDetail("Nyaya is handling a lot of requests right now. Try again in a moment.");
  }

  // Anything else that already reads like a sentence passes through (server
  // error messages may be human-phrased), with detail appended. This check
  // precedes the machine-code matches below so phrased messages ("The
  // verification layer timed out") are not re-mapped.
  const looksHuman = c.includes(" ") && /[a-z]{3}/.test(c) && !/^[a-z0-9_]+$/.test(c);
  if (looksHuman) return withDetail(c);

  // Machine codes the backend sends in `message` (NyayaError taxonomy + preview agent).
  if (/^tool_timeout$/i.test(c)) {
    return withDetail("A legal database lookup timed out before completing. Please retry your question.");
  }
  if (/^upstream_timeout$/i.test(c)) {
    return withDetail("Nyaya's AI provider took too long to respond. Please retry in a moment.");
  }
  if (/timed?\s?out|timeout/i.test(c)) {
    return withDetail("Nyaya took too long to respond. Try resending your question.");
  }
  if (/^(storage_unavailable|database_unavailable)$/i.test(c)) {
    return withDetail("Nyaya's corpus storage is temporarily unavailable. Please retry in a moment.");
  }
  if (/^query_too_broad$/i.test(c)) {
    return withDetail("Please narrow your query with a court, act, or date range and try again.");
  }
  if (/^commercial_license_blocked$/i.test(c)) {
    return withDetail("This source is licensed for non-commercial use only and is excluded under commercial-safe mode.");
  }
  if (/^text_unavailable_metadata_only$/i.test(c)) {
    return withDetail("Full judgment text is unavailable (metadata only or scanned PDF).");
  }
  if (/^pdf_fetch_error$/i.test(c)) {
    return withDetail("Couldn't retrieve the judgment PDF from upstream storage. Please retry.");
  }
  if (/^invalid_filter$/i.test(c)) {
    return withDetail("One or more search filters are invalid. Check court or date parameters.");
  }
  if (/^ambiguous_reference$/i.test(c)) {
    return withDetail("Multiple matching provisions or judgments were found; please specify the court or act.");
  }
  if (/^not_found$/i.test(c)) {
    return withDetail("No matching provision or judgment was found in the indexed corpus.");
  }
  if (/agent_unavailable|agent_error|internal_error|degraded/i.test(c)) {
    return withDetail("Nyaya's assistant is temporarily unavailable. Please retry in a moment.");
  }

  // Unknown opaque code: generic copy, with the raw code (or the detail) so
  // the user can still report it.
  return `Something went wrong while getting an answer. (${d || c})`;
}
