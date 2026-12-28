# Twitter Tools

The X API client and the release announcer. Replies and original posts are written by
agent sessions (`gptme-runloops` run items or autonomous sessions) and posted through
the client; there is no draft/review/approve queue.

## Components

### 1. Twitter Client (`twitter.py`)
Basic Twitter operations:
- Post tweets and threads
- Read timeline and lists
- Monitor mentions and replies
- Check engagement metrics

### 2. Release announcer (`release_announce.py`, `release_copy.py`)
Posts stable releases across accounts under their own authorization.

## Setup

### Initial Configuration

1. Configure Twitter credentials in `.env`:
```env
# OAuth 2.0 (Recommended)
TWITTER_CLIENT_ID=your_client_id
TWITTER_CLIENT_SECRET=your_client_secret
TWITTER_BEARER_TOKEN=your_bearer_token

# OAuth 1.0a (Legacy)
TWITTER_API_KEY=your_api_key
TWITTER_API_SECRET=your_api_secret
TWITTER_ACCESS_TOKEN=your_access_token
TWITTER_ACCESS_SECRET=your_access_secret
```

2. Log in with `./twitter.py login`, or `./twitter.py --account NAME login` for a second
account. It asks for a new login even if the saved one works, which is what a new scope
needs (`media`, for pictures, since December 2026). The saved login is only replaced once
the new one is confirmed as the right account; for the default account, put its name into
`.env` first (`TWITTER_EXPECTED_USERNAME=NAME`). If the browser is on another machine,
forward the port that the login comes back to:
```sh
ssh -t -L 9876:localhost:9876 HOST ".../twitter.py --account NAME login"
```

## Outbound secret gate

Raw `twitter.py post` requires the workspace `redact` scanner. Missing or broken
scanner support refuses publication; `--force` overrides only duplicate detection.
The CLI scans before URL requests/OAuth and again at `_post_now`, checking all
rendered thread segments before the first `create_tweet` call. A forbidden later
segment therefore cannot leave a partially published thread. Clean text and reply/
quote targets are passed unchanged. Scanner errors do not echo content or exception
payloads. Block metadata goes to `AGENT_WORKSPACE` (legacy `BOB_WORKSPACE`, otherwise
the current directory) under `state/outbound-redact-blocks.jsonl`.

This uses `gptmail.communication_utils.outbound_redact.guard_outbound` with
`require_scanner=True`; existing optional callers retain their compatibility
policy. Install/provide the workspace scanner in the same Python environment as
the CLI before using raw posting. This is deterministic wrapper defense in depth,
not protection against a same-user process with direct API credentials. No live
publication is required to run the recording-client tests.

## Usage

```bash
# Post a tweet
./twitter.py post "Hello world!"

# Read timeline
./twitter.py timeline
```

Release announcements use a release-author-reviewed `## User benefit` section
when provided and short enough. Without it they use the factual release/notes
fallback, not the first five feature commit subjects. The existing stable/age
checks, per-account delivery ledger, and authorization remain unchanged. Discord
puts the notes URL inline; X keeps its existing link-reply delivery.

### Pictures

`twitter.py post TEXT --media FILE --alt TEXT` attaches a png, jpg or webp of up to 5 MB.
If that fails, nothing is posted; with `--media-optional` the text goes out alone. In an
editor's release text (`release_copy.py`) the picture is a section of its own, with the
file beside the text:

```markdown
## Picture
![What it shows, for people who can't see it](owner-repo-v1.2.3.png)
```

The announcer attaches it on X, not on Discord. Whatever is wrong with the picture, the
post goes out without it, and the ledger says why (`picture`).
