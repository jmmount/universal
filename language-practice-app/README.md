# Language Practice

A voice conversation app for language learning. Talk into the phone
mic, Muse Wonder (Meta Model API) talks back, in English or Spanish.
Hit Stop and get 2–3 feedback items. Standard library Python only —
no npm, no framework, no extra accounts for voice.

## Start

```sh
cd language-practice-app
python3 server.py
```

Open http://localhost:8771/ (or the machine's Tailscale IP, port 8771,
from your phone — see the browser note below).

## How it works

- Pick a language (English / Spanish) and an optional topic, hit **Start**.
  The timer runs; the app greets you out loud in the practice language.
- Tap **● Record** and just talk — your words appear in the transcript
  live, as you speak. Tap **■ Stop recording** when you finish the turn;
  the app sends what you said to Wonder, speaks the reply aloud, and you
  tap Record again for the next turn. The chat box is a read-only
  transcript of the conversation.
- Hit **Stop**: the timer stops, the full transcript goes to Wonder with
  an analysis prompt, and 2–3 feedback items come back — each with a
  category (`grammar`, `vocabulary`, `pronunciation`, `pragmatics`), the
  specific area to improve, your exact words, and a model rephrasing.
  The analysis retries once if the model returns too few usable items,
  and never fails the stop outright: a short chat returns whatever it
  found, even a single item.
- Pronunciation is only flagged where the transcript shows evidence
  (e.g. a word that came through garbled). Nothing is invented.

Voice uses the phone/browser microphone captured with the Web Audio API
and transcribed on the server with Muse Voice Transcribe (Meta Model
API) — the transcript streams back as you speak. It deliberately does
NOT use the browser's built-in speech recognition: on iOS that starts
but its audio feed goes silent after the first turn (WebKit Bug 326069 —
worked exactly once, then nothing), in both Safari and Chrome, so it was
replaced with server-side transcription. `speechSynthesis` still speaks
the tutor's replies. The only key is the Model API key for Wonder and
transcription (below).

## API key

1. Create an account at https://dev.meta.ai (Meta account, add a payment
   method, create an API key under **API keys**).
2. Copy `.env.example` to `.env` and paste the key after `META_API_KEY=`.
3. Restart the server. The key never leaves the backend — it is not in
   the frontend, and `.env` is gitignored.

Without a key the app runs in **test mode**: canned replies, sample
feedback, and stub transcripts that appear word by word as you record,
clearly labelled, so the whole flow is demonstrable. In test mode (or in
any browser that can't record audio) a **Simulate a turn** button feeds a
canned learner utterance through the same code path — Start → simulate →
spoken reply → Stop → feedback — no microphone needed. The real Wonder
and transcription paths are used automatically once a key is present.

## Browser support — read this before using it on the phone

- **Best: Chrome on a laptop/desktop.** Full voice support, most reliable.
- **Safari and Chrome on iPhone/iPad (iOS 14.5+) work** via microphone
  capture (`getUserMedia` + Web Audio) and server-side transcription —
  no browser speech recognition involved, so the iOS recogniser bugs
  don't apply. Recording starts from the ● Record tap (a real gesture,
  which iOS requires for the mic).
- **Firefox has no microphone capture path here** — the app still speaks
  replies, and Simulate a turn works.
- **Microphone diagnostics:** a line under the status box narrates the
  recording in plain words ("Recording — speak now", "Microphone:
  blocked…"), and a green level bar shows the live mic level while you
  record — if the bar doesn't move while you talk, the mic isn't
  delivering sound. Every recording event is also appended to `client.log`
  on the server (`POST /api/client-log`), and the server reports the audio
  peak/RMS per chunk, so a stalled session leaves a trace of what
  happened instead of silence. A denied permission is never auto-retried:
  the line tells you to allow it in Safari (aA → Website Settings →
  Microphone → Allow) and reload.
- **MacBook lid must be open.** With the display closed, the built-in
  mic delivers silence (chunks flow, transcript stays empty) even though
  the input volume and default device look right — open the lid and it
  works.
- **Microphone needs a secure context: HTTPS or localhost.** This is the
  big one for phone use: opening the app as plain
  `http://100.104.64.65:8771` over Tailscale is *not* a secure context,
  so the iPhone mic will be blocked there (spoken replies still work).
  Use the Tailscale Serve link instead:
  `https://jasons-macbook-pro.tail990c97.ts.net/` (HTTPS on the tailnet —
  the mic works there), or a laptop via `http://localhost:8771`.
- **Latency (honest):** transcription is near-live, not word-by-word.
  The page sends ~1s audio frames; the server re-transcribes the audio
  so far every ~2s, so the transcript trails live speech by roughly
  2–4 seconds, and the final text lands ~1–2s after you stop recording.
  True word-by-word streaming would use the `wss://api.meta.ai/v1/asr/realtime`
  endpoint (same model) — a later upgrade once a key exists to test it
  against; the standard library has no WebSocket client, so it is not
  built here. No ffmpeg is needed: the browser sends raw 16 kHz PCM and
  the server builds the WAV in memory.

## Data

SQLite `practice.db` (created at runtime). Audio is captured, streamed
to the server in ~1s frames, transcribed, and discarded — never stored.
The speech sample in the database is the transcribed utterance text.

- `sessions` — id, date, language, topic, response_id
- `messages` — id, session_id, role, text
- `feedback` — id, session_id, date, topic, category, area,
  speech_sample, model_example

The `feedback` table is ready to link to a resources database later
(`feedback.id` is the join key) — no resources table is built yet.

## API

- `POST /api/session` `{language, topic}` → `{session_id, greeting}`
- `POST /api/chat` `{session_id, text}` → `{reply}`
- `POST /api/stop` `{session_id}` → `{feedback, topic}`
- `POST /api/chunk?session_id=N&seq=M[&finish=1]` raw 16 kHz mono s16le
  PCM body → `{partial}` per frame, `{final}` on finish (stub text in
  test mode, Muse Voice Transcribe with a key)
- `GET /api/sessions` → past sessions with their feedback
- `GET /api/status` → `{test_mode}`
- `POST /api/client-log` `{session_id, event, detail}` → `{ok: true}` (appends a timestamped line to client.log)
