"""ms-teams: Microsoft 365 Teams CLI for macOS.

Clean modular package structure:
  config      - Paths, constants, runtime flags, errors, URL routes, time helpers
  http        - Bounded GET retry and JSON / AMS / SharePoint HTTP transport
  auth        - Cookie store discovery, Keychain decryption, AES-GCM cache, headless & browser refresh
  formatting  - Teams HTML <-> Markdown, @mentions, image sizing, CLI text/JSON rendering
  timefmt     - Output time standard: every printed instant is machine-local ISO 8601
  session     - Teams chat/directory/calendar domain session & resolution helpers
  files       - AMS image & SharePoint/OneDrive attachment upload/download
  commands    - Live Teams subcommand handlers
  migrations  - Versioned SQLite schema migrations, online backup, views sync & sink doctor
  sink        - Local SQLite (WAL + FTS5 trigram) + DuckDB analytics & LaunchAgent scheduler
  skill       - Embedded AI Agent usage guide & SKILL.md installer
  cli         - Self-explanatory argparse wiring & entry point
"""

__version__ = "1.11.0"
