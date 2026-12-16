# On-demand browser call test

This is a manual integration test, **not part of CI**. Use a disposable Linux
Docker environment. The build downloads dependencies. Runs use Chromium, the
real WebUI, server, voice sidecar, conversation log and inbox. No physical
microphone, real harness sessions, mounted home, network or published ports
are needed in the container. Do not mount personal state.

From this directory, with a matching gptme checkout including the WebUI
review panel, gptme-session-adapters and gptme-sessions available in contrib:

```sh
CORE=/absolute/path/to/gptme ./build.sh
./run.sh
./run.sh --direct
./run.sh --stale
```

By default the build archives committed HEADs. Override CORE_REF, VOICE_REF
or ADAPTERS_REF to test particular fetched commits (the adapters can be on
a different contrib branch). No patch is applied to either checkout.

All three tests inject eSpeak WAVs through a Web Audio microphone, switch chats
during the call, verify a random word from one peer in the persisted voice
reply, return to the call and check the queue, transcript and microphone
teardown. They use scripted provider responses, not typed input. The first
path delegates to the bound conversation with only the chats tool and checks
one non-steering note to a locked, inert gptme peer. The second uses a
synthetic Codex registry, the real adapter and a device confirmation. It
asserts the intended title and exact draft, an empty inbox **before** the
click and one queued copy afterwards. The third test (`--stale`) repeats
the direct path at a narrow review viewport, changing the registered start
time but not the PID before clicking Queue. Expect an expired draft and no
messages in any inbox. This does not test recipient pickup,
real speech quality or multi-host authorization.

## Optional paid model check

On a trusted client with Python 3.11+, httpx, websockets 15 and OPENAI_API_KEY
in the environment, run one command per trial. Add `--ssh HOST` to use an
already-built image on a trusted remote Docker host. Do not use untrusted
images: the client pays for their provider requests.

```sh
python live.py --direct
python live.py
```

The client opens one Realtime connection. Only the bound path may also use
up to seven Responses requests. The driver allows 155 seconds for the trial and up to six more for cleanup
(including killing a stuck Docker or SSH client). This is not a dollar budget. It passes synthetic provider traffic over stdio; no
API key goes to the test process. Latencies are for diagnosis, not a
benchmark: first audio may be an acknowledgement, speech end includes
silence, and the text relay buffers each response. A misheard alias, wrong
draft or unexpected retry should fail the run. Inspect before repeating.
