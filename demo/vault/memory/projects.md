# Projects

## beacon-cli
- Rust CLI for real-time local service health checks, port telemetry, and latency histograms.
- Stack: Rust 1.82, `tokio`, `ratatui`, SQLite ring-buffer metrics.
- Status: v0.4.0 tagged; working on Prometheus text-format export and lower CPU polling overhead.

## papertrail
- Zero-JavaScript static site generator for long-form technical writing and RSS feeds.
- Stack: Python 3.12 stdlib, custom Markdown AST parser, deterministic HTML output.
- Status: In daily use; next milestone is incremental builds and dark-mode syntax highlighting.

## sourdough-log
- Lightweight local-first hydration, bulk fermentation, and ambient temperature tracker.
- Stack: SQLite + plain HTML/CSS + single-file Python HTTP server.
- Status: MVP complete; tracking 78% hydration country loaves and cold-proof timings.

## homelab-net
- Private WireGuard mesh connecting laptop, mini-PC home server, and NAS with local DNS.
- Stack: WireGuard, Unbound DNS, Prometheus node_exporter, automated Borg backups.
- Status: Stable; all internal services bound to RFC1918 / WireGuard interfaces only.
