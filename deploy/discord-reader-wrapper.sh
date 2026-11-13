#!/bin/sh
# ~/.local/bin/discord-reader: load the env file, run the CLI from its checkout, from any directory (staying in it, so relative paths work).
set -a; [ -f "$HOME/.config/discord-reader/env" ] && . "$HOME/.config/discord-reader/env"; set +a
: "${DISCORD_READER_CONFIG:=$HOME/dev/discord-reader/config.toml}"; export DISCORD_READER_CONFIG
exec "$HOME/.local/bin/uv" run -q --project "$HOME/dev/discord-reader" discord-reader "$@"
