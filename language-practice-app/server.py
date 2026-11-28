#!/usr/bin/env python3
"""Language Practice — local backend. Standard library only.

A voice conversation app: the browser records your voice, the server
transcribes it live with Muse Voice Transcribe (Meta Model API), and Muse
Wonder (Meta Model API) talks back, in English or Spanish. Hit Stop and
get 2-3 feedback items. No API key? Test mode: canned replies, sample
feedback, and stub transcripts, so the whole flow is demonstrable
without a key. No audio is ever stored — only transcripts.

Run:  python3 server.py        (port 8771, binds 0.0.0.0)
Key:   put META_API_KEY in .env (see .env.example)
"""
import json
import os
import sqlite3
import struct
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
DB = ROOT / "practice.db"
CLIENT_LOG = ROOT / "client.log"
INDEX = ROOT / "index.html"
API_URL = "https://api.meta.ai/v1/responses"
MODEL = "muse-wonder-1.0"
PORT = 8771

# Muse Voice Transcribe (Meta Model API): one-shot batch endpoint. The
# browser streams raw 16 kHz mono s16le PCM frames; the server re-builds
# a WAV in memory and re-transcribes the audio so far every ~2s, so the
# transcript appears while the student is still talking (near-live).
# True word-by-word streaming would use wss://api.meta.ai/v1/asr/realtime
# (same model, WebSocket) — a later upgrade once a key exists to test it
# against; stdlib has no WebSocket client, so it is not built here.
ASR_URL = "https://api.meta.ai/v1/asr/transcribe"
ASR_MODEL = "muse-voice-transcribe-1.0"
CHUNK_RATE = 16000  # PCM the browser sends: 16 kHz mono s16le
TRANSCRIBE_EVERY = 32000  # bytes of new audio (~2s) before re-transcribing
STUB_SAMPLES = {
    "es": "Me gusta la playa mucho porque es muy bonito",
    "en": "I love the beach very much because it is very beautiful",
}
# In-progress recordings: session_id -> {pcm, partial, last_len, chunks, at}
RECORDINGS = {}
REC_LOCK = threading.Lock()

CATEGORIES = ("grammar", "vocabulary", "pronunciation", "pragmatics")


def load_env():
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


load_env()
KEY = os.environ.get("META_API_KEY", "").strip()
TEST_MODE = not KEY


def now():
    return datetime.now()


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY, date TEXT, language TEXT, topic TEXT,
            response_id TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY, session_id INTEGER, role TEXT, text TEXT,
            created_at TEXT);
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY, session_id INTEGER, date TEXT, topic TEXT,
            category TEXT, area TEXT, speech_sample TEXT, model_example TEXT);
        """)


def lang_name(language):
    return "Spanish" if language == "es" else "English"


def tutor_system(language, topic):
    lang = lang_name(language)
    topic_line = (f"The conversation topic is: {topic}."
                  if topic else
                  "Let the student steer; if they give no topic, start with a light, everyday one.")
    return (f"You are a friendly language tutor helping a student practise {lang}. "
            f"Reply only in {lang}. This is a spoken conversation — you are talking, "
            f"not writing: no lists, no markdown, nothing that reads oddly aloud. "
            f"Keep replies short (1-3 sentences), conversational, "
            f"and ask a follow-up question to keep the student talking. "
            f"Do not correct errors mid-conversation — just keep chatting naturally. "
            f"{topic_line}")


def extract_text(data):
    parts = []
    for item in data.get("output", []) or []:
        if item.get("type") != "message":
            continue
        for chunk in item.get("content", []) or []:
            if chunk.get("type") == "output_text" and chunk.get("text"):
                parts.append(chunk["text"])
    if parts:
        return "".join(parts).strip()
    if isinstance(data.get("output_text"), str):
        return data["output_text"].strip()
    if data.get("choices"):
        return (data["choices"][0].get("message", {}).get("content") or "").strip()
    return ""


def wonder_call(payload, fallback=None, timeout=90):
    """One Responses API call. Falls back to a plain-string input with no
    chained state if the structured call is rejected."""
    body = {"model": MODEL, "reasoning": {"effort": "low"}}
    body.update(payload)
    try:
        return _wonder_post(body, timeout)
    except urllib.error.HTTPError:
        if fallback is None:
            raise
        return _wonder_post({"model": MODEL, "input": fallback,
                             "reasoning": {"effort": "low"}}, timeout)


def _wonder_post(body, timeout):
    req = urllib.request.Request(
        API_URL, data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        # Surface the API's own error body — a bare "400" is undiagnosable.
        detail = exc.read().decode(errors="replace")[:500]
        raise urllib.error.HTTPError(exc.url, exc.code, f"{exc.msg}: {detail}",
                                     exc.headers, exc.fp)
    return extract_text(data), data.get("id")


def parse_json_reply(text):
    """Pull a JSON object/array out of a model reply, fences or no fences."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
        text = text.rsplit("```", 1)[0]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
    end = max(text.rfind("}"), text.rfind("]"))
    if start >= 0 and end > start:
        return json.loads(text[start:end + 1])
    raise ValueError("no JSON found in model reply")


def session_row(session_id):
    with db() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None


def store_message(session_id, role, text):
    with db() as conn:
        conn.execute("INSERT INTO messages (session_id, role, text, created_at) "
                     "VALUES (?, ?, ?, ?)",
                     (session_id, role, text, now().isoformat(timespec="seconds")))


def transcript(session_id):
    with db() as conn:
        rows = conn.execute("SELECT role, text FROM messages WHERE session_id = ? "
                            "ORDER BY id", (session_id,)).fetchall()
    lines = []
    for row in rows:
        who = "student" if row["role"] == "user" else "tutor"
        lines.append(f"{who}: {row['text']}")
    return "\n".join(lines)


def canned_greeting(language):
    return ("¡Hola! ¿De qué te gustaría hablar hoy?" if language == "es"
            else "Hi! What would you like to talk about today?")


def canned_reply(language, text):
    if language == "es":
        return (f"Te escucho — dijiste: «{text}». Cuéntame un poco más.")
    return f"I hear you — you said: “{text}”. Tell me a little more."


def sample_feedback(session_id, language):
    """Test-mode feedback: clearly labelled samples, using the student's
    own words as the speech samples where there are any."""
    with db() as conn:
        rows = conn.execute("SELECT text FROM messages WHERE session_id = ? "
                            "AND role = 'user' ORDER BY id", (session_id,)).fetchall()
    samples = [r["text"] for r in rows] or ["(no student message yet)"]
    first = samples[0]
    second = samples[1] if len(samples) > 1 else samples[0]
    return [
        {"category": "grammar",
         "area": "Verb forms (sample — test mode)",
         "speech_sample": first,
         "model_example": "[Sample] A corrected version of the sentence above would appear here once an API key is set."},
        {"category": "vocabulary",
         "area": "Word choice (sample — test mode)",
         "speech_sample": second,
         "model_example": "[Sample] A more natural word choice would appear here once an API key is set."},
    ]


def analyse(session_id, language, topic):
    """Real analysis call at Stop time. Returns (topic, [feedback items])."""
    lang = lang_name(language)
    prompt = f"""You are a language tutor reviewing a practice conversation.
The student is learning {lang}. Analyse ONLY the student's messages below.
Return exactly 2-3 items the student most needs to work on, as JSON only —
no other text, no markdown fences. Shape:
{{"topic": "<short topic label for the conversation>",
  "items": [{{"category": "grammar|vocabulary|pronunciation|pragmatics",
              "area": "<specific thing to improve>",
              "speech_sample": "<the student's exact words from the transcript>",
              "model_example": "<a natural rephrasing in {lang}>"}}]}}
Rules:
- Categories are only: grammar, vocabulary, pronunciation, pragmatics.
- Only flag pronunciation if the transcript itself shows pronunciation
  difficulty — e.g. a word the recognizer clearly misheard (a garbled or
  wrong word in the transcript can itself be evidence of unclear
  pronunciation), the student repeating or stumbling over a word, or the
  student saying they cannot pronounce something. Never invent a
  pronunciation issue with no evidence; when in doubt, use one of the
  other categories.
- speech_sample must be quoted verbatim from the transcript.
- Reply in {lang}.
Transcript:
{transcript(session_id)}"""
    # Retry once if the model returns too few usable items (a short chat
    # has little to correct), and never hard-fail the stop: return whatever
    # usable items we found, even one — or none for a very short chat.
    kept_items, kept_topic = [], None
    for _ in range(2):
        try:
            text, _ = wonder_call({"input": prompt}, timeout=120)
            parsed = parse_json_reply(text)
        except Exception:  # noqa: BLE001 — retry once, then degrade
            continue
        if isinstance(parsed, list):
            items, found_topic = parsed, None
        else:
            items, found_topic = parsed.get("items", []), parsed.get("topic")
        items = [i for i in items
                 if isinstance(i, dict) and i.get("category") in CATEGORIES
                 and i.get("area") and i.get("speech_sample") and i.get("model_example")][:3]
        if len(items) >= 2:
            return (found_topic or topic or "General conversation"), items
        kept_items, kept_topic = items, found_topic
    return (kept_topic or topic or "General conversation"), kept_items


def wav_bytes(pcm, rate=CHUNK_RATE):
    """44-byte RIFF header + raw s16le mono PCM. Built in memory — no
    ffmpeg, no temp file, nothing on disk."""
    data_size = len(pcm)
    header = struct.pack("<4sI4s4sIHHIIHH4sI",
                         b"RIFF", 36 + data_size, b"WAVE",
                         b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16,
                         b"data", data_size)
    return header + pcm


def pcm_level(pcm):
    """Peak and RMS amplitude of one s16le mono frame (0-32767). Lets the
    page show whether the microphone is actually delivering sound."""
    n = len(pcm) // 2
    if not n:
        return {"peak": 0, "rms": 0}
    vals = struct.unpack(f"<{n}h", pcm[:n * 2])
    peak = max(abs(v) for v in vals)
    rms = int((sum(v * v for v in vals) / n) ** 0.5)
    return {"peak": peak, "rms": rms}


def transcribe_wav(pcm, language, session_id):
    """One batch transcription of the accumulated PCM via Muse Voice
    Transcribe. Returns the transcript text (may be '')."""
    req = {"model": ASR_MODEL, "audioEncoding": "WAV",
           "mode": "PUSH_TO_TALK",
           "languageBias": [lang_name(language).lower()]}
    boundary = uuid.uuid4().hex
    body = b""
    body += (f"--{boundary}\r\n"
             f"Content-Disposition: form-data; name=\"request\"\r\n"
             f"Content-Type: application/json\r\n\r\n").encode()
    body += json.dumps(req).encode() + b"\r\n"
    body += (f"--{boundary}\r\n"
             f"Content-Disposition: form-data; name=\"audio\"; filename=\"audio.wav\"\r\n"
             f"Content-Type: audio/wav\r\n\r\n").encode()
    body += wav_bytes(pcm) + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    http_req = urllib.request.Request(
        f"{ASR_URL}?sessionId={session_id}",
        data=body,
        headers={"Authorization": f"Bearer {KEY}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}",
                 "Accept": "application/json"})
    with urllib.request.urlopen(http_req, timeout=60) as resp:
        data = json.loads(resp.read())
    parts = []
    for turn in data.get("turns", []) or []:
        if isinstance(turn, dict) and turn.get("transcript"):
            parts.append(turn["transcript"])
    if parts:
        return " ".join(parts).strip()
    if isinstance(data.get("transcript"), str):
        return data["transcript"].strip()
    if isinstance(data.get("text"), str):
        return data["text"].strip()
    return ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}") if length else {}

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = INDEX.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            # iOS Safari caches the page aggressively (incl. back-forward
            # cache), so a redeploy never reaches the phone without this.
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/status":
            self._json({"test_mode": TEST_MODE})
        elif self.path == "/api/sessions":
            with db() as conn:
                sessions = [dict(r) for r in conn.execute(
                    "SELECT * FROM sessions ORDER BY id DESC")]
                feedback = [dict(r) for r in conn.execute(
                    "SELECT * FROM feedback ORDER BY id")]
            by_session = {}
            for item in feedback:
                by_session.setdefault(item["session_id"], []).append(item)
            for session in sessions:
                session["feedback"] = by_session.get(session["id"], [])
            self._json({"sessions": sessions})
        else:
            self._json({"error": "not found"}, status=404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/chunk":
            # Raw PCM body, not JSON — handle before _read_body().
            try:
                self._chunk(parsed)
            except Exception as exc:  # noqa: BLE001 — surfaced to the page
                self._json({"error": str(exc)}, status=502)
            return
        try:
            body = self._read_body()
            if self.path == "/api/session":
                self._start_session(body)
            elif self.path == "/api/chat":
                self._chat(body)
            elif self.path == "/api/stop":
                self._stop(body)
            elif self.path == "/api/client-log":
                self._client_log(body)
            else:
                self._json({"error": "not found"}, status=404)
        except Exception as exc:  # noqa: BLE001 — surfaced to the page
            self._json({"error": str(exc)}, status=502)

    def _chunk(self, parsed):
        """One ~1s PCM frame from the browser while recording.

        Query: session_id, seq, finish=1 on the last frame. Returns the
        transcript-so-far as {"partial": ...}; on finish also {"final": ...}.
        In test mode the partials are stub text revealed word by word, so
        the live loop is demonstrable without a key. Audio lives only in
        memory, in RECORDINGS, and is dropped on finish or session stop.
        """
        qs = parse_qs(parsed.query)
        session_id = int(qs.get("session_id", ["0"])[0] or 0)
        seq = int(qs.get("seq", ["0"])[0] or 0)
        finish = qs.get("finish", ["0"])[0] == "1"
        session = session_row(session_id)
        if not session:
            self._json({"error": "unknown session"}, status=404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        pcm = self.rfile.read(length) if length else b""
        if len(pcm) % 2:
            pcm = pcm[:-1]  # keep whole 16-bit samples
        with REC_LOCK:
            # Drop stale recordings (abandoned turns) so memory stays bounded.
            stale = [sid for sid, rec in RECORDINGS.items()
                     if now().timestamp() - rec["at"] > 3600]
            for sid in stale:
                RECORDINGS.pop(sid, None)
            rec = RECORDINGS.setdefault(
                session_id, {"pcm": bytearray(), "partial": "",
                             "last_len": 0, "chunks": 0, "at": now().timestamp()})
            rec["pcm"] += pcm
            rec["chunks"] += 1
            rec["at"] = now().timestamp()
        lang = session["language"]
        if TEST_MODE:
            words = STUB_SAMPLES[lang].split()
            revealed = min(len(words), rec["chunks"] * 2)
            partial = " ".join(words[:revealed])
            out = {"partial": partial, "seq": seq, "test_mode": True,
                   "level": pcm_level(pcm)}
            with REC_LOCK:
                rec["partial"] = partial
                if finish:
                    RECORDINGS.pop(session_id, None)
                    out["final"] = " ".join(words)
            self._json(out)
            return
        with REC_LOCK:
            new = len(rec["pcm"]) - rec["last_len"]
            pcm_bytes = bytes(rec["pcm"])
        if finish or new >= TRANSCRIBE_EVERY:
            try:
                text = transcribe_wav(pcm_bytes, lang, session_id)
            except Exception as exc:  # noqa: BLE001 — surfaced to the page
                self._json({"error": f"transcription failed: {exc}"}, status=502)
                return
            with REC_LOCK:
                rec = RECORDINGS.get(session_id)
                if rec is not None:
                    rec["partial"] = text
                    rec["last_len"] = len(rec["pcm"])
            partial = text
        else:
            partial = rec["partial"]
        out = {"partial": partial, "seq": seq, "test_mode": False,
               "level": pcm_level(pcm)}
        if finish:
            out["final"] = partial
            with REC_LOCK:
                RECORDINGS.pop(session_id, None)
        self._json(out)

    def _client_log(self, body):
        """Append one timestamped client-side diagnostic line. Never fails."""
        try:
            event = str(body.get("event") or "event")[:80]
            detail = str(body.get("detail") or "")[:500]
            sid = body.get("session_id")
            line = (f"{now().isoformat(timespec='seconds')} "
                    f"[session {sid}] {event}: {detail}\n")
            with open(CLIENT_LOG, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass
        self._json({"ok": True})

    def _start_session(self, body):
        language = body.get("language") if body.get("language") in ("en", "es") else "en"
        topic = (body.get("topic") or "").strip()
        today = now().strftime("%Y-%m-%d")
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO sessions (date, language, topic, created_at) "
                "VALUES (?, ?, ?, ?)",
                (today, language, topic, now().isoformat(timespec="seconds")))
            session_id = cur.lastrowid
        if TEST_MODE:
            greeting = canned_greeting(language)
            response_id = None
        else:
            system = tutor_system(language, topic)
            greeting, response_id = wonder_call(
                {"input": [{"role": "system", "content": system},
                           {"role": "user", "content": "Say hello and start our conversation."}]},
                fallback=system + "\n\nUser: Say hello and start our conversation.")
        store_message(session_id, "assistant", greeting)
        with db() as conn:
            conn.execute("UPDATE sessions SET response_id = ? WHERE id = ?",
                         (response_id, session_id))
        self._json({"session_id": session_id, "greeting": greeting,
                    "test_mode": TEST_MODE})

    def _chat(self, body):
        session_id = body.get("session_id")
        text = (body.get("text") or "").strip()
        session = session_row(session_id)
        if not session:
            self._json({"error": "unknown session"}, status=404)
            return
        if not text:
            self._json({"error": "empty message"}, status=400)
            return
        store_message(session_id, "user", text)
        if TEST_MODE:
            reply = canned_reply(session["language"], text)
        else:
            system = tutor_system(session["language"], session["topic"])
            fallback = system + "\n\n" + transcript(session_id)
            reply, response_id = wonder_call(
                {"input": [{"role": "user", "content": text}],
                 "previous_response_id": session.get("response_id")},
                fallback=fallback)
            with db() as conn:
                conn.execute("UPDATE sessions SET response_id = ? WHERE id = ?",
                             (response_id, session_id))
        store_message(session_id, "assistant", reply)
        self._json({"reply": reply, "test_mode": TEST_MODE})

    def _stop(self, body):
        session_id = body.get("session_id")
        session = session_row(session_id)
        if not session:
            self._json({"error": "unknown session"}, status=404)
            return
        with REC_LOCK:
            RECORDINGS.pop(session_id, None)  # drop any in-progress audio
        if TEST_MODE:
            topic, items = session["topic"] or "General conversation", sample_feedback(
                session_id, session["language"])
        else:
            topic, items = analyse(session_id, session["language"], session["topic"])
        with db() as conn:
            if topic and topic != session["topic"]:
                conn.execute("UPDATE sessions SET topic = ? WHERE id = ?",
                             (topic, session_id))
            for item in items:
                conn.execute(
                    "INSERT INTO feedback (session_id, date, topic, category, area, "
                    "speech_sample, model_example) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (session_id, session["date"], topic, item["category"],
                     item["area"], item["speech_sample"], item["model_example"]))
        self._json({"feedback": items, "topic": topic, "test_mode": TEST_MODE})


if __name__ == "__main__":
    init_db()
    print(f"Language Practice on http://0.0.0.0:{PORT}/ "
          f"({'TEST MODE — no META_API_KEY' if TEST_MODE else 'live — Wonder'}), "
          f"db: {DB}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
