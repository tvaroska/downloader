# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.8.9] - 2026-12-31

### Added
- `X-Render-Status` (`rendered`, `not_needed`, `unavailable`) and `X-Rendered-With-JS` on multi-format, PDF, and screenshot responses
- `CONTENT_MAX_MULTI_FORMAT_BYTES` (default 20 MiB) cap on raw UTF-8 multi-format JSON responses (`HTTP 413` on overflow)
- `Retry-After: 5` header on browser-capacity `503` responses
- `html_rendering_skipped_total` and `multi_format_partial_conversions_total` Prometheus counters
- Pre-tag release-readiness gate (`scripts/check_release_ready.py`)
- Optional dependency extras (`[stateful]`, `[telemetry]`, `[all]`) excluded from the stateless Docker image (`opentelemetry-api` remains transitive via FastAPI)

### Changed
- Main-story HTML extraction preserves nested story `<header>` elements and prefers primary landmarks over teaser/related `<article>` cards
- `DrainMiddleware` converted to pure ASGI middleware so in-flight tracking holds through the final response body byte
- Multi-format JSON uses `ensure_ascii=False` UTF-8 encoding and selects screenshot PNG/JPEG encoders independently per format
- `RobotsChecker` glob matching runs in linear/polynomial-free time and splits `*` before percent-decoding
- `Dockerfile` locks `/usr/local/share/playwright` to `root:root` read-only; `just dev` defaults to stateless mode without `REDIS_URI`
- Multi-tenant per-key quotas permanently dropped; JS/Go SDKs, `/schedules`, and stateful extras marked unsupported/optional

### Fixed
- Multi-member RFC 1952 gzip decompression under cumulative wire/decoded size caps
- `BrowserPool` replacement capacity reservation and non-blocking return (`DLC-2`), PID lookup before popping health metadata, and Playwright transport teardown (`DLC-6`)
- `BrowserSession` route-guard task drain with bounded `unroute_all(behavior="wait")` before `ctx.close()` (`R119`/`DLC-8`)
- Duplicate `X-Forwarded-For` header joining in `RateLimitMiddleware` (`DLS-1`) and single-HTML auto-render serialization with binary captures (`DLS-3`)
- Schemeless URL and exception-message credential redaction, `BrowserEgressProxy` multi-IP failover/port parsing/`Host` userinfo stripping, HTTP method metrics allowlist, OCR `TypeError -> 422`, screenshot `timeout_ms` propagation, IDN `X-Original-URL` punycode, and unreachable `HTTPClient` startup log
- Declared `charset-normalizer>=3.4.0` as a direct dependency and enforced the full `uv.lock` stateless closure in `tests/smoke/test_stateless_imports.py`

## [0.8.8] - 2026-12-12

### Fixed
- Guarded `robots.txt` deflate wire-byte cap and `asyncio.timeout` (`CORE-001`) and worker cancellation acknowledgment on requeue failure (`RUN-001`)

## [0.8.7] - 2026-11-27

### Changed
- Completed Milestone 8 production-standard hardening across redirect streaming caps, strict browser actions, split-worker self-reclaim guards, remote browser RPC timeouts, access-log redaction, pure-core port isolation, and 88%/75% branch coverage floors

## [0.8.4] - 2026-11-22

### Fixed
- Bounded modal-closer monotonic deadlines, Playwright session teardown cleanup (`R115`), and zero-internet loopback E2E CI (`R116`)

## [0.8.3] - 2026-11-19

### Changed
- Shipped Milestones 2–5 (`v0.8.0`–`v0.8.3`): Ports, Adapters and Contracts split, `ast-grep` contract rules, strict `mypy`, UNIX cron expansion, sealed webhook secrets, and split-worker atomicity

## [0.7.1] - 2026-11-18

### Security
- Added loopback `BrowserEgressProxy` IP pinning, bounded raw-stream decompression, binary `415` guard, and target URL query percent-encoding

## [0.7.0] - 2026-11-12

### Added
- Screenshot/PDF toggles, declarative Playwright actions (`POST /render`), SSRF-safe HMAC webhooks, Tesseract OCR, typed Python/JS/Go SDKs, graceful shutdown drain, split API/worker mode, and opt-in OpenTelemetry tracing

## [0.6.2] - 2026-11-12

### Changed
- Single-pass `domcontentloaded` navigation with bounded `networkidle` settle (`min(timeout_ms, 2500)`)

## [0.6.1] - 2026-11-02

### Security
- DNS-pinned `SSRFSafeHTTPTransport`, single-fetch Playwright pool, `/metrics*` API-key auth, production OpenAPI `404`, and right-to-left `X-Forwarded-For` resolution

## [0.6.0] - 2026-11-01

### Added
- Stateless-first `robots.txt` compliance and `Crawl-delay` throttling, streaming `CONTENT_MAX_DOWNLOAD_SIZE` (`413`), rate limiting, browser recycling, JSON access logs, and non-root `:8000` container

## [0.5.0] - 2026-01-21

### Added
- Cron-based job scheduling with APScheduler integration
- Schedule CRUD endpoints: `POST/GET/DELETE /schedules`, `GET /schedules/{id}`
- Job execution with configurable retry logic (max 3 attempts)
- Job history endpoint: `GET /schedules/{id}/history` with pagination (default 20, max 100)
- Redis-based job store for schedule persistence across restarts
- 114 scheduler tests (78 unit + 36 integration) with 95% module coverage

### Changed
- Scheduler service initializes on app startup with Redis job store
- Job results stored in Redis with 24h TTL

### Technical
- New modules: `scheduler/service.py`, `scheduler/executor.py`, `scheduler/storage.py`
- New routes: `routes/schedules.py`
- New models: `models/schedule.py`

## [0.3.0] - 2026-01-19

### Added
- Browser rendering with Playwright: `?render=true` query parameter for JavaScript-heavy pages
- CSS selector waiting: `?wait_for=<selector>` parameter for dynamic content loading (10s timeout)
- Browser pool management with configurable memory limits (512MB per session)
- HTML to Markdown conversion with markdownify library
- Plain text extraction with BeautifulSoup
- Content negotiation via Accept headers (`text/markdown`, `text/plain`, `text/html`)
- Batch support with `format` and `default_format` options
- GitHub Actions CI pipeline with automated testing
- Production monitoring dashboard with Prometheus/Grafana integration
- 46 integration tests for browser rendering and security
- 69 transformer tests for markdown and plaintext conversion

### Changed
- Extracted BrowserPool to dedicated module (`browser/manager.py`)
- Consolidated version management to single source in `pyproject.toml`
- Fixed unbounded caches with LRU BoundedCache implementation
- Docker image updated to Python 3.13

### Fixed
- Zombie process cleanup with timeout-based forced termination
- Process isolation for browser instances
- Test timeouts to prevent hanging tests

### Security
- Blocked `file://` URL scheme in browser rendering to prevent local file access
- Removed `--disable-web-security` browser flag
- Added `--disable-webgl` hardening flag
- Memory limits enforced via `--js-flags` (512MB max per context)

## [0.2.1] - 2026-01-02

### Fixed
- Added brotli dependency for JavaScript rendering on Substack and modern sites using compressed content

## [0.2.0] - 2026-01-02

### Added
- Multiple format support in single request (comma-separated Accept headers)
- JavaScript rendering for HTML responses
- Content type detection and handling
- Base64 encoding for JSON responses

## [0.1.5] - 2025-11-17

### Changed
- Various stability improvements and bug fixes

## [0.1.0] - 2025-10-04

### Added
- Initial release
- Direct URL endpoint structure (`GET /{url}`)
- Background batch processing with job tracking (`POST /batch`)
- Job status and results endpoints (`GET /jobs/{id}/status`, `GET /jobs/{id}/results`)
- PDF generation with Playwright
- API key authentication (optional via `DOWNLOADER_KEY`)
- Rate limiting with configurable per-endpoint limits
- SSRF protection blocking private IPs and cloud metadata endpoints
- Health check endpoint (`GET /health`)
- Metrics endpoints for Prometheus integration
- Docker containerization with health checks
- Comprehensive test suite
