import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from chatagent import BUG_HELP

from . import config as cfg
from .discord import load_client
from .store import last_seq, messages_after, messages_before, messages_since, renames, transcript


def _client(c: cfg.Config):
    return load_client(c.client, cfg.token(c))


def cmd_whoami(c: cfg.Config, args) -> None:
    u = _client(c).me()
    print(f"{u.get('global_name') or u['username']} (@{u['username']}, id {u['id']})")


def cmd_status(c: cfg.Config, args) -> None:
    """Who the token is, what the channel is, how much is archived, where the agent cursor is."""
    client = _client(c)
    u = client.me()
    ch = client.channel(c.channel)
    if ch.get("recipients"):  # a group DM: name the people in it
        where = " with " + ", ".join((r.get("global_name") or r["username"]) for r in ch["recipients"])
    elif ch.get("guild_id"):  # a server channel: name the server
        where = f" in {client.guild(ch['guild_id']).get('name') or ch['guild_id']}"
    else:
        where = ""
    print(f"account: {u.get('global_name') or u['username']} (@{u['username']})")
    print(f"channel: {ch.get('name') or c.label} [{c.channel}]{where}")
    if c.db.exists():
        n = last_seq(c.db)
        recent = messages_before(c.db, c.channel, n + 1, 1)
        last = f"{recent[0].sent_at.astimezone():%Y-%m-%d %H:%M} {recent[0].author}" if recent else "-"
        print(f"archive: {c.db} ({n} rows, last {last})")
    else:
        print(f"archive: {c.db} does not exist yet (run `discord-reader sync`)")
    state = c.state_dir / "agent.json"
    print(f"agent:   cursor file {'present' if state.exists() else 'missing'}; "
          f"{'PAUSED' if (c.state_dir / 'agent.paused').exists() else 'active'} ({c.state_dir / 'agent.paused'})")
    if c.channels and not c.flag:
        print("more:    " + ", ".join(f"{k} [{v}]" for k, v in c.channels.items()) + " (--channel <label>)")


def cmd_sync(c: cfg.Config, args) -> None:
    from .sync import sync

    print(f"{sync(c, _client(c))} new messages")


def cmd_transcript(c: cfg.Config, args) -> None:
    """Print the archived chat (after a sync) for the last N days or the last N messages."""
    flag = None
    if not args.no_sync:
        from .chat import replies_to_bot
        from .sync import sync

        client = _client(c)
        sync(c, client)
        if c.agent:  # mark replies to the agent's own posts, as `follow` does
            me, prefix = client.me()["id"], c.agent.prefix
            flag = lambda m: replies_to_bot(m, me, prefix)  # noqa: E731
    if args.last:
        msgs = messages_before(c.db, c.channel, last_seq(c.db) + 1, args.last)
    else:
        msgs = messages_since(c.db, c.channel, datetime.now(timezone.utc) - timedelta(days=args.days))
    print(transcript(msgs, c.names, c.timezone, flag, ids=True, aliases=renames(c.db, c.names)) or "No messages")


def _chat(c: cfg.Config):
    from .chat import DiscordChat
    return DiscordChat(c, _client(c), c.agent.prefix if c.agent else "")


def _id(s: str | None) -> str | None:
    """A message id as given: the #id that follow / transcript --ids show works as well as the bare id."""
    return None if s is None else s.strip().removeprefix("#")


def cmd_send(c: cfg.Config, args) -> None:
    """Post one message to the configured channel, under the hourly rate limit."""
    text = args.text if args.text is not None else sys.stdin.read()
    try:
        files = getattr(args, "file", None) or []
        if getattr(args, "dry_run", False):
            chat = _chat(c)
            shown = chat.outgoing(text) if text.strip() or not files else ""
            print(f"would send: {shown}" + "".join(f"\n  + {f}" for f in chat.uploads(files)))
            return
        mid = _chat(c).send(text, reply_to=_id(args.reply_to), files=files)
    except (ValueError, RuntimeError) as e:  # DiscordError is a RuntimeError
        sys.exit(str(e))
    print(f"sent {mid}")


def cmd_react(c: cfg.Config, args) -> None:
    """Add (or with --remove, take off) the bot's reaction on a message."""
    try:
        _chat(c).react(_id(args.message_id), args.emoji, remove=args.remove)
    except (ValueError, RuntimeError) as e:
        sys.exit(str(e))
    print(f"{'unreacted' if args.remove else 'reacted'} {args.emoji} on {args.message_id}")


def cmd_edit(c: cfg.Config, args) -> None:
    """Edit one of the bot's own messages."""
    text = args.text if args.text is not None else sys.stdin.read()
    try:
        mid = _chat(c).edit(_id(args.message_id), text)
    except (ValueError, RuntimeError) as e:
        sys.exit(str(e))
    print(f"edited {mid}")


def cmd_delete(c: cfg.Config, args) -> None:
    """Delete one of the bot's own messages."""
    try:
        _chat(c).delete(_id(args.message_id))
    except (ValueError, RuntimeError) as e:
        sys.exit(str(e))
    print(f"deleted {args.message_id}")


def cmd_nick(c: cfg.Config, args) -> None:
    """Show the bot's own server nickname, set it, or (--clear) clear it."""
    name = "" if args.clear else args.name
    try:
        now = _chat(c).nick(name)
    except (ValueError, RuntimeError) as e:
        sys.exit(str(e))
    if name is None:
        print(f"nickname: {now!r}" if now else "nickname: (none, shows the account name)")
    else:
        print(f"nickname -> {now!r}" if now else "cleared nickname")


def cmd_watch(c: cfg.Config, args) -> None:
    """Keep the archive current over the Gateway (push): sync on every event for the channel and on
    every reconnect. Read-only; run `follow` or `agent` on the archive it keeps."""
    from .gateway import watch

    watch(c, _client(c), cfg.token(c), log=lambda s: print(s, flush=True))


def cmd_follow(c: cfg.Config, args) -> None:
    """Stream each burst of new messages (and reactions) to stdout for a coordinator session; see
    chatagent.follow. Reads the archive the service keeps; polls Discord itself only with --sync."""
    from chatagent import follow, pipe_to

    from .chat import DiscordChat

    chat = DiscordChat(c, _client(c), c.agent.prefix if c.agent else "")
    # the services keep the main channel's archive current; a --channel follower fetches its own channel
    follow([chat], c.agent, agent_chat=chat, after=args.after, interval=args.interval, polls=args.polls,
           fetch=args.sync or bool(c.flag), once=getattr(args, "once", False), reader=getattr(args, "reader", "") or "",
           deliver=pipe_to(args.to) if getattr(args, "to", None) else None)


def cmd_agent(c: cfg.Config, args) -> None:
    """Watch the channel and run Claude Code on each burst of new messages (chat-agent)."""
    from chatagent import AgentLoop

    from .chat import DiscordChat

    if c.agent is None:
        sys.exit("no [agent] section in config.toml")
    loop = AgentLoop(c.agent, DiscordChat(c, _client(c), c.agent.prefix))
    if args.once or args.dry_run:
        out = loop.once(dry_run=args.dry_run)
        if out:
            print(out)
        return
    loop.serve(interval=args.interval or c.poll, polls=args.polls)


def main() -> None:
    p = argparse.ArgumentParser(prog="discord-reader",
                                description="one Discord group chat -> Claude Code -> GitHub issues and replies",
                                epilog=BUG_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    # DISCORD_READER_CONFIG lets subprocesses (Claude's `discord-reader send` under `discord-reader agent`) find the same config
    # from any working directory.
    p.add_argument("--config", type=Path, default=Path(os.environ.get("DISCORD_READER_CONFIG", "config.toml")))
    p.add_argument("--channel", metavar="LABEL|ID", default=os.environ.get("DISCORD_READER_CHANNEL"),
                   help="act on another channel the bot can see: a label from [channels] in config.toml, or an id "
                        "(default: [discord] channel). Each channel keeps its own cursors, so each can have its own session.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("whoami", help="confirm the token works").set_defaults(fn=cmd_whoami)
    sub.add_parser("status", help="account, channel, archive size, agent cursor").set_defaults(fn=cmd_status)
    sub.add_parser("sync", help="fetch new messages into data/messages.db").set_defaults(fn=cmd_sync)
    sub.add_parser("watch", help="keep data/messages.db current over the Gateway (push, no agent)").set_defaults(fn=cmd_watch)

    t = sub.add_parser("transcript", help="print the archived chat")
    t.add_argument("--days", type=float, default=1)
    t.add_argument("--last", type=int, help="the last N messages instead of a period")
    t.add_argument("--no-sync", action="store_true", help="don't poll Discord first")
    t.set_defaults(fn=cmd_transcript)

    s = sub.add_parser("send", help="post one message to the configured channel")
    s.add_argument("text", nargs="?", help="message text (default: stdin)")
    s.add_argument("--reply-to", metavar="MESSAGE_ID", help="post as a Discord reply to this message id (#id or id)")
    s.add_argument("--file", action="append", metavar="PATH",
                   help="attach this file (pdf, image, anything; repeat for more, 10 MB in all); the text may then be empty")
    s.add_argument("--dry-run", action="store_true", help="print the text as it would be posted (mentions resolved); send nothing")
    s.set_defaults(fn=cmd_send)

    rc = sub.add_parser("react", help="add/remove the bot's reaction on a message")
    rc.add_argument("message_id", help="the message's id (the #id shown by transcript/follow)")
    rc.add_argument("emoji", help="unicode emoji, or name:id for a custom emoji")
    rc.add_argument("--remove", action="store_true", help="take the reaction off instead")
    rc.set_defaults(fn=cmd_react)

    ed = sub.add_parser("edit", help="edit one of the bot's own messages")
    ed.add_argument("message_id", help="the message's id")
    ed.add_argument("text", nargs="?", help="new text (default: stdin)")
    ed.set_defaults(fn=cmd_edit)

    dl = sub.add_parser("delete", help="delete one of the bot's own messages")
    dl.add_argument("message_id", help="the message's id")
    dl.set_defaults(fn=cmd_delete)

    nk = sub.add_parser("nick", help="show or set the bot's own server nickname")
    nk.add_argument("name", nargs="?", help="new nickname; omit to show the current one")
    nk.add_argument("--clear", action="store_true", help="clear the nickname")
    nk.set_defaults(fn=cmd_nick)

    f = sub.add_parser("follow", help="stream bursts of new messages to stdout for a coordinator session")
    f.add_argument("--after", type=int, help="start after this archive seq (default: resume from this channel's cursor file, else now)")
    f.add_argument("--interval", type=float, default=5, help="seconds between archive checks")
    f.add_argument("--sync", action="store_true", help="poll Discord too (when the service isn't running)")
    f.add_argument("--polls", type=int, help="stop after N checks (tests)")
    f.add_argument("--as", dest="reader", metavar="NAME", help="follow under this name, with its own cursor: use one name per session when several follow the same chat")
    f.add_argument("--once", action="store_true", help="exit 0 after the next burst of new messages is printed; run it again for the one after (the cursor carries over)")
    f.add_argument("--to", metavar="COMMAND", help="pipe each burst to this command's stdin instead of printing it, e.g. 'agent-dm send claude NAME': the follower can then run as a service, outside the session it feeds")
    f.set_defaults(fn=cmd_follow)

    a = sub.add_parser("agent", help="new messages -> Claude Code -> GitHub issues + replies")
    a.add_argument("--once", action="store_true", help="process what is pending now, then exit")
    a.add_argument("--dry-run", action="store_true", help="print the prompt Claude would get, change nothing")
    a.add_argument("--polls", type=int, help="stop after N polls (default: run forever)")
    a.add_argument("--interval", type=float, help="seconds between polls (default: [discord] poll)")
    a.set_defaults(fn=cmd_agent)

    args = p.parse_args()
    path = args.config.resolve()
    if not path.exists():
        sys.exit(f"{path} not found (copy config.example.toml, or set DISCORD_READER_CONFIG)")
    os.environ["DISCORD_READER_CONFIG"] = str(path)
    args.fn(cfg.pick(cfg.load(path), args.channel), args)
