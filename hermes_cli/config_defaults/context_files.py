"""Auto-loaded context files and the remote SOUL.md identity source (pure data)."""

CONTEXT_DEFAULTS = {
    # Hard cap (chars) for one auto-loaded context file (SOUL.md, AGENTS.md, CLAUDE.md, .hermes.md,
    # .cursorrules) before head/tail truncation. null = scale with the model's context window (floor
    # 20K, ceiling 500K); a positive int pins a fixed cap. Separate from read_file limits.
    "context_file_max_chars": None,
    # Seconds to wait for a single context file read before skipping it with a warning. Guards startup
    # against network-backed filesystems (iCloud Drive, OneDrive, NFS) that can block a cold read.
    # Also bounds a remote SOUL.md fetch (agent/soul_source.py).
    "context_file_read_timeout": 5.0,
    # Remote identity file: load SOUL.md from an HTTP(S) URL instead of (or before) the local copy.
    # null = local <home>/SOUL.md only. A successful fetch is cached per profile; when the URL is
    # unreachable the last successful cache answers, then the local file, then the built-in identity.
    # The fetch is bounded by context_file_read_timeout and remote content is injection-scanned.
    "soul": {
        "url": None,
        # Per-session identity, tried before ``url``: an HTTP(S) URL template whose {platform},
        # {chat_id}, {session_id} and {user_id} placeholders are percent-encoded from the live
        # session. A template whose referenced value is empty (e.g. {chat_id} on the CLI) is skipped
        # and ``url`` answers. null = no per-session source.
        "url_template": None,
        # Seconds a fetched copy is served before revalidating over the network; 0 = every session
        # build. The cache is the offline fallback either way.
        "cache_ttl_seconds": 300,
    },
}
