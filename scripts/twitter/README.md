# Twitter Automation System

A flexible system for Twitter interaction, built on gptme. This system enables AI agents to:
- Monitor Twitter timeline and lists
- Generate contextually appropriate responses
- Maintain high-quality engagement through LLM-assisted review
- Schedule and manage tweet posting

## Components

### 1. Twitter Client (`twitter.py`)
Basic Twitter operations:
- Post tweets and threads
- Read timeline and lists
- Monitor mentions and replies
- Check engagement metrics

### 2. Workflow Manager (`workflow.py`)
Manages the tweet lifecycle:
- Timeline monitoring
- Draft creation and storage
- Review process
- Scheduled posting

### 3. LLM Integration (`llm.py`)
Handles AI-powered operations:
- Tweet evaluation
- Response generation
- Draft review and verification
- Quality control

### 4. Configuration (`config/config.yml`)
Defines interaction parameters:
- Topics of interest
- Evaluation criteria
- Response templates
- Rate limits and blacklists

### 5. Command Line Interface (`cli.py`)
Unified interface for all Twitter operations.

## Directory Structure

```txt
tweets/
├── new/       - New tweet drafts
├── review/    - Tweets pending review
├── approved/  - Approved tweets ready to post
├── posted/    - Archive of posted tweets
└── rejected/  - Rejected tweet drafts
```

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

3. Configure interaction parameters in `config/config.yml`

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

### Command Line Usage

```bash
# Post a tweet
./twitter.py post "Hello world!"

# Read timeline
./twitter.py timeline

# Monitor for content to respond to
./workflow.py monitor

# Review drafts
./workflow.py review

# List drafts auto() parked in review/ (prints the ids approve/reject take)
./workflow.py list

# Review the parked drafts interactively (reuses their saved score)
./workflow.py review --status review

# Post approved tweets
./workflow.py post
```

### Common Workflows

1. **Monitor and respond to tweets**:
   ```bash
   ./workflow.py monitor --interval 900
   ```

2. **Review and approve drafts**:
   ```bash
   ./workflow.py review
   ```

3. **Post approved tweets**:
   ```bash
   ./workflow.py post
   ```

4. **Auto workflow (monitor, review, post)**:
   ```bash
   ./workflow.py auto --auto-approve --post-approved
   ```

## Automation Options

Instead of built-in cron setup, you can use various methods to automate the Twitter workflow:

### 1. System Cron Job

Add entries to your crontab:

```bash
# Monitor timeline every 15 minutes
*/15 * * * * cd /path/to/project && ./workflow.py monitor --dry-run

# Review notification at 9am, 1pm, and 5pm
0 9,13,17 * * * notify-send "Twitter Review" "Time to review tweet drafts!"

# Post approved tweets every 30 minutes
*/30 * * * * cd /path/to/project && ./workflow.py post
```

Use `crontab -e` to edit your crontab.

### 2. Systemd Timers (Linux)

Create a service file `/etc/systemd/system/twitter-monitor.service`:
```ini
[Unit]
Description=Twitter Monitoring Service
After=network.target

[Service]
Type=oneshot
ExecStart=/path/to/./workflow.py monitor
WorkingDirectory=/path/to/project
User=yourusername

[Install]
WantedBy=multi-user.target
```

Create a timer file `/etc/systemd/system/twitter-monitor.timer`:
```ini
[Unit]
Description=Run Twitter Monitor every 15 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=15min

[Install]
WantedBy=timers.target
```

Enable and start the timer:
```bash
sudo systemctl enable twitter-monitor.timer
sudo systemctl start twitter-monitor.timer
```

### 3. Task Scheduler (Windows)

Use Windows Task Scheduler to create scheduled tasks for:
- Monitoring (`workflow monitor`)
- Reviewing (`workflow review`)
- Posting (`workflow post`)

### 4. Docker with Scheduling

Run in a Docker container with scheduled execution:
```dockerfile
FROM python:3.10-slim

WORKDIR /app
COPY . .
RUN pip install -e .

# Run workflow monitor every 15 minutes
CMD ["bash", "-c", "while true; do ./workflow.py monitor; sleep 900; done"]
```

## Best Practices

### Tweet Creation
- Keep tweets concise and focused
- Use 1-2 emojis maximum
- Put links in follow-up tweets
- Maintain professional tone
- Stay within configured topics

### Review Process
1. LLM performs initial review
2. Human review for final approval
3. Consider suggested improvements
4. Check context when relevant
5. Verify thread coherence

### Monitoring
- Check review notifications
- Monitor engagement metrics
- Adjust configuration as needed
- Review rejected tweets for patterns

## Troubleshooting

### Common Issues

1. Authentication Errors
   - Verify credentials in `.env`
   - Check token expiration
   - Ensure proper OAuth flow

2. Rate Limiting
   - Check configured limits
   - Monitor Twitter API usage
   - Adjust intervals if needed

3. Draft Processing
   - Verify LLM availability
   - Check file permissions
   - Monitor disk space

### Logging

Logs are stored in:
- `twitter.log` - Basic operations
- `twitter_error.log` - Error details
- `twitter_llm.log` - LLM interactions

### Writing-style review

The existing reviewer must return an explicit `Natural writing style` decision
before automatic approval. Its prompt includes the authored main post and thread
follow-ups, plus advisory signals from `gptme_sessions.smell` when available.
Standalone installs still supply word and em-dash counts. Quoted conversation
text does not contribute to those counts. Short-post density is not a threshold:
an occasional meaningful dash is allowed; mechanical punctuation replacement
and a blanket dash ban are not the policy.

Both normal review and trusted-user automatic replies use this same pass. A
failed or missing decision stays in the existing review queue. Previously scored
approvals must be reviewed under the current policy before publication; saving
or moving a draft preserves its original score binding. The two queued publishers
return stale scored approvals to `new/` for fresh review. Explicit manual approval
of an unscored draft retains its existing behavior. Public-safety, duplicate,
read-budget and spend-cap gates still apply.

### Editorial selection (before approval)

`respond` means worth answering, not worth broadcasting. A reply-restricted
source is evaluated and cached but produces no draft; even an old cached
standalone conversion is suppressed. Propose a fresh original in the draft queue
from an independently useful subject and evidence instead.

The editor returns `editorial_decision: skip|rework|publish` before recommending
approval. Every configured required check must be explicitly present and true
(boolean, not the string `"false"`). Non-reply posts additionally require
`Names subject`, `Evidence or firsthand experience`, and `Stands alone`.
Missing decisions stay unapproved. Style alone cannot make a post publishable.
The authored main post and follow-ups receive a conservative weighted-length
check. `review_history` retains the exact reviewed text, criterion notes,
reasoning and improvements across edits; source context and supplied media
metadata stay with the draft. Media pointers do not prove an image was inspected.
Old scored approvals are invalidated for re-review under this policy.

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
