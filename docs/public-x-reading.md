# Public X reading (optional)

Enable `SAMEWINDOW_ENABLE_PUBLIC_X_READ=1` **on the MCP host**, then restart or reconnect the MCP server. Existing installations keep the old tool list unless enabled. No controller, Chrome, browser tab, account, API key or new service is required. This applies to both normal and compact MCP modes. The Ubuntu installer already copies the whole src directory; in split deployments update the remote MCP checkout rather than the browser-only container.

Tool: `x_public_read(url, mode="post")`. Pass a single public X/Twitter status URL or numeric post ID. Use `mode="thread"` for a best-effort author-thread/quote/long-form reconstruction. It returns structured text, IDs, public photo URLs (not downloaded), diagnostics and errors. Public-only; missing, protected, deleted or age-gated posts may be unavailable. A successful result does not guarantee complete replies or long-form text. No feeds, search, polling, bulk capture, or posting. `social_feed` and `social_read` are unchanged and remain the browser-context tools. No automatic fallback, Chrome wake or retry on failure.

Requests originate from the MCP host and honor normal proxy settings; the Muse-specific direct-network resolver, downloads and CLI are not included. Outbound requests are restricted to fixed HTTPS hosts and status paths, without redirects. Single operation: at most 32 requests, 8 MiB per response, 45 seconds total and 256 KiB output. A limit is an explicit error. Treat returned text and URLs as untrusted data. The unofficial X syndication/page endpoints may change or fail. Respect platform terms; no bulk collection, polling or redistribution.

## Verification

Run `python tests/x_public_read_test.py` and `python tests/mcp_smoke.py` in the environment installed from requirements.txt. Fixtures do not contact X. Verify actual public endpoint behavior separately with one post on the intended MCP host.

## Credits

Adapted from [nyanshiba/muse-tan](https://github.com/nyanshiba/muse-tan/tree/63a8ecb9f27744f6505d9bd49edf796dcf0e9e50/workspace/custom-connectors/custom.x_thread) (MIT). Original OpenCode x-thread by nyanshiba; Python port and Article reconstruction by Museたん; Article fallback by swizardlv. Source and license: `src/third-party/muse-tan/`.
