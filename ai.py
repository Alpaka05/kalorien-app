"""KI-Aufrufe: Kalorienschätzung und Ziel-Einschätzung.

Standard ist Gemini (kostenlos im Free Tier). Admin-Konten können in den
Einstellungen Claude wählen (siehe AI_MODELS); der Server lässt das nur für
Adressen aus ADMIN_EMAILS zu, alle anderen laufen immer über Gemini.

Beide Anbieter nutzen Structured Output, damit die Antwort garantiert
gültiges JSON nach unserem Schema ist – kein Parsen von Freitext, kein
Aufräumen von Markdown-Codeblöcken.

Die Gemini-API wird direkt über REST angesprochen (nur Standardbibliothek),
Claude über das offizielle anthropic-SDK.
"""

import json
import logging
import os
import re
import socket
import time
import urllib.error
import urllib.request

log = logging.getLogger("kalorien.ai")

# Auswählbare Modelle in den Einstellungen. "gemini" steht für die
# Gemini-Kette unten (Hauptmodell plus Ausweichmodelle); alles andere ist eine
# Claude-Modell-ID. Nur Admins dürfen etwas anderes als "gemini" wählen.
DEFAULT_MODEL = "gemini"
AI_MODELS = {
    "gemini": "Gemini (kostenlos)",
    "claude-opus-5-5": "Claude Opus 5.5",
}

# Denktiefe für Claude. Opus 5.5 denkt immer mit (abschalten lässt es sich
# nicht); "medium" ist sein Standard und für eine Schätzung ein guter
# Mittelweg aus Genauigkeit, Dauer und Kosten. "low" ist schneller/günstiger.
# Bewusst nicht CLAUDE_EFFORT: den Namen setzen auch andere Werkzeuge.
CLAUDE_EFFORT = os.environ.get("AI_CLAUDE_EFFORT", "").strip().lower()
if CLAUDE_EFFORT not in ("low", "medium", "high", "xhigh", "max"):
    CLAUDE_EFFORT = "medium"
# Muss vor dem Proxy-Timeout fertig sein, und danach bleibt noch Zeit für den
# Rückfall auf Gemini (TOTAL_DEADLINE gilt für beides zusammen): nach 20 s
# Claude reicht der Rest für das Gemini-Hauptmodell und Flash-Lite. Normale
# Antworten von Claude kommen nach 4–11 s.
CLAUDE_TIMEOUT = 20.0

# Gemini Flash als Standard: im Free Tier von Google AI Studio kostenlos und
# für Kalorienschätzungen mehr als ausreichend. Über GEMINI_MODEL umstellbar,
# z. B. auf gemini-3.5-flash-lite, wenn das Tageslimit des Free Tiers knapp
# wird (Flash-Lite hat dort das großzügigste Kontingent).
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip()

# Im Free Tier ist das neueste Modell zu Stoßzeiten oft überlastet und antwortet
# mit 503 "high demand" oder hängt ohne Antwort – nicht für Sekunden, sondern
# für Minuten. Statt zu warten weicht die App auf die nächsten Modelle der Liste
# aus; die sind älter, aber für eine Kalorienschätzung völlig ausreichend.
# Reihenfolge = Priorität. Flash-Lite steht direkt hinter dem Hauptmodell: Es
# ist kaum ausgelastet und antwortet in 1–3 s, während 3.7 und 3.6 meist
# gleichzeitig mit 3.8 überlastet sind (gemessen 2026-12-19: 3.8 Timeout,
# 3.7 503, 3.6 16 s, 3.5-flash-lite 1–3 s). Stand es ganz hinten, kam es nach
# zwei hängenden Modellen nie dran (Ausfälle am 11. und 24.11.2026).
# Die 2.5er-Modelle stehen neuen Konten nicht mehr offen (404), deshalb nur 3.x.
GEMINI_FALLBACK_MODELS = [
    m.strip()
    for m in os.environ.get(
        "GEMINI_FALLBACK_MODELS", "gemini-3.5-flash-lite,gemini-3.7-flash,gemini-3.6-flash"
    ).split(",")
    if m.strip() and m.strip() != GEMINI_MODEL
]
MODELS = [GEMINI_MODEL, *GEMINI_FALLBACK_MODELS]

GEMINI_ENDPOINT = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)

# Gemini-Modelle denken standardmäßig auf Stufe "medium" vor jeder Antwort.
# Für eine Kalorienschätzung ist das unnötig und kostet Sekunden, deshalb wird
# die Denkstufe pro Aufruf gesetzt (derzeit "low" für beide Aufrufe).
# Nicht jedes Modell kennt den Parameter; lehnt Gemini ihn ausdrücklich ab
# (400 mit "thinking" in der Meldung), wird der Aufruf einmal ohne ihn
# wiederholt und der Parameter danach nicht mehr gesendet.
# Mit AI_THINKING=off lässt er sich von vornherein abschalten.
_thinking_enabled = os.environ.get("AI_THINKING", "").strip().lower() != "off"

# Zeitbudget: Die App muss auf jeden Fall selbst antworten, bevor der Proxy
# davor die Verbindung kappt – Nginx tut das standardmäßig nach 60 Sekunden,
# ein Cloudflare-Tunnel nach 100. Sonst bekommt das Frontend eine HTML-Seite
# statt JSON und kann nur "Da ist etwas schiefgelaufen" anzeigen. TOTAL_DEADLINE
# gilt deshalb für alle Versuche zusammen; ein zweiter Versuch bekommt nur die
# Restzeit und findet gar nicht statt, wenn sie zu knapp ist.
# REQUEST_TIMEOUT gilt pro Modell und ist bewusst kurz: Ein überlastetes Modell
# antwortet oft gar nicht statt mit 503, und mit 30 s pro Versuch fraß ein
# einziges hängendes Modell den Großteil der Frist. Mit 15 s ist Flash-Lite
# (zweites in der Liste) spätestens nach 15 s dran. Gesunde Antworten kommen
# deutlich schneller (Schätzung und Einschätzung je 1–8 s).
REQUEST_TIMEOUT = 15.0
TOTAL_DEADLINE = 50.0
MIN_RETRY_TIME = 8.0
# Wie oft die Modellliste innerhalb der Frist durchlaufen wird. Zwischen den
# Durchläufen wartet die App: bei 429 so lange, wie Gemini es in der Meldung
# verlangt ("Please retry in 13.2s"), sonst kurz. Sofort wieder anzufragen
# verbraucht nur das Minutenlimit des Free Tiers (20 Anfragen), ohne dass es
# etwas bringt.
MAX_PASSES = 2
BACKOFF_DEFAULT = 2.0
_RETRY_IN = re.compile(r"retry in ([0-9.]+)\s*s", re.IGNORECASE)

# Modelle, die Gemini in dieser Laufzeit mit 404 abgelehnt hat – werden nicht
# wieder probiert.
_unknown_models: set[str] = set()


class AIError(Exception):
    """Fehler, dessen Text der Nutzerin gezeigt werden darf."""


class _BadRequest(Exception):
    """HTTP 400 von Gemini; der Aufrufer entscheidet, ob ein Rückfall möglich ist."""


def _api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise AIError("GEMINI_API_KEY ist nicht gesetzt.")
    return key


def _error_message(exc: urllib.error.HTTPError) -> str:
    """Liest die Fehlermeldung aus dem JSON-Fehlerkörper der Gemini-API."""
    try:
        payload = json.loads(exc.read().decode("utf-8"))
        err = payload.get("error") or {}
        parts = [str(err.get("status") or ""), str(err.get("message") or "")]
        return " ".join(p for p in parts if p) or str(exc)
    except Exception:
        return str(exc)


def _post(body: dict, key: str, deadline: float) -> dict:
    """POST an die Gemini-API, der Reihe nach über alle Modelle in MODELS.

    Ist ein Modell überlastet (503), am Limit (429) oder nicht erreichbar, ist
    das nächste an der Reihe; erst wenn alle durch sind, beginnt ein zweiter
    Durchlauf. `deadline` (time.monotonic) gilt für alle Versuche zusammen.
    """
    data = json.dumps(body).encode("utf-8")
    last_exc: Exception | None = None
    statuses: list[int] = []
    attempt = 0
    retry_hint: float | None = None
    for pass_no in range(MAX_PASSES):
        if pass_no > 0:
            # Pause vor dem nächsten Durchlauf, aber nur, wenn danach noch
            # genug Zeit für einen echten Versuch bleibt.
            wait = retry_hint + 0.5 if retry_hint else BACKOFF_DEFAULT
            remaining = deadline - time.monotonic()
            if remaining - wait < MIN_RETRY_TIME:
                log.warning("Keine Zeit mehr für einen weiteren Gemini-Durchlauf")
                return _give_up(last_exc, statuses)
            log.info("Warte %.1f s vor dem nächsten Gemini-Durchlauf", wait)
            time.sleep(wait)
            retry_hint = None
        for model in MODELS:
            if model in _unknown_models:
                continue
            remaining = deadline - time.monotonic()
            if attempt > 0 and remaining < MIN_RETRY_TIME:
                log.warning("Keine Zeit mehr für einen weiteren Gemini-Versuch")
                return _give_up(last_exc, statuses)
            attempt += 1
            req = urllib.request.Request(
                GEMINI_ENDPOINT.format(model=model),
                data=data,
                method="POST",
                headers={"Content-Type": "application/json", "x-goog-api-key": key},
            )
            try:
                timeout = max(1.0, min(REQUEST_TIMEOUT, remaining))
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if model != GEMINI_MODEL:
                        log.info("Antwort vom Ausweichmodell %s", model)
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = _error_message(exc)
                status = exc.code
                if status in (401, 403) or (status == 400 and "API_KEY" in detail.upper()):
                    # Ungültiger Key – ein anderes Modell hilft nicht.
                    log.error("Gemini akzeptiert den API-Key nicht (%s): %s", status, detail)
                    raise AIError("Der Gemini-API-Key wird nicht akzeptiert.") from exc
                if status == 400:
                    raise _BadRequest(detail) from exc
                if status == 404:
                    log.error("Gemini kennt das Modell %s nicht: %s", model, detail)
                    _unknown_models.add(model)
                else:
                    # 429 (Limit) und 5xx (überlastet): nächstes Modell probieren.
                    log.warning(
                        "Gemini-Fehler %s bei %s (Versuch %d): %s",
                        status, model, attempt, detail.splitlines()[0][:160],
                    )
                    if status == 429:
                        hint = _RETRY_IN.search(detail)
                        if hint:
                            retry_hint = max(retry_hint or 0.0, float(hint.group(1)))
                statuses.append(status)
                last_exc = exc
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
                if _is_timeout(exc):
                    log.warning("%s antwortet nicht rechtzeitig (Versuch %d)", model, attempt)
                else:
                    log.warning("Keine Verbindung zu Gemini (Versuch %d): %s", attempt, exc)
                last_exc = exc
    return _give_up(last_exc, statuses)


def _give_up(last_exc: Exception | None, statuses: list[int]):
    """Wählt nach erfolglosen Versuchen die Meldung für die Nutzerin."""
    if last_exc is None:
        # Nur möglich, wenn jedes Modell schon vorher als unbekannt markiert war.
        raise AIError(f"Das Modell {GEMINI_MODEL} ist unbekannt.")
    if statuses and all(st == 404 for st in statuses):
        raise AIError(f"Das Modell {GEMINI_MODEL} ist unbekannt.") from last_exc
    if isinstance(last_exc, urllib.error.HTTPError):
        if last_exc.code == 429:
            raise AIError(
                "Gemini-Limit erreicht. Bitte gleich nochmal versuchen."
            ) from last_exc
        if last_exc.code in (500, 503):
            raise AIError(
                "Gemini ist gerade überlastet. Bitte in ein paar Minuten nochmal versuchen."
            ) from last_exc
        raise AIError("Die KI-Anfrage ist fehlgeschlagen.") from last_exc
    if _is_timeout(last_exc):
        raise AIError(
            "Gemini hat nicht rechtzeitig geantwortet. Bitte nochmal versuchen."
        ) from last_exc
    raise AIError("Keine Verbindung zur Gemini-API.") from last_exc


def _is_timeout(exc: Exception) -> bool:
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(
        exc.reason, (socket.timeout, TimeoutError)
    )


def _build_body(prompt: str, schema: dict, max_tokens: int, thinking: str | None,
                image: dict | None = None) -> dict:
    generation_config: dict = {
        "responseMimeType": "application/json",
        # responseJsonSchema nimmt normales JSON Schema an und behält die
        # Reihenfolge der Felder bei – wichtig, weil unser Mahlzeit-Schema
        # darauf baut, dass die Bestandteile vor der Summe erzeugt werden.
        "responseJsonSchema": schema,
        "maxOutputTokens": max_tokens,
        "temperature": 0.2,
    }
    if thinking:
        generation_config["thinkingConfig"] = {"thinkingLevel": thinking}
    parts: list = [{"text": prompt}]
    if image:
        # Bild vor dem Text, wie es auch Google für Bildfragen empfiehlt.
        parts.insert(0, {"inlineData": {"mimeType": image["media_type"], "data": image["data"]}})
    return {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": generation_config,
    }


def claude_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def model_available(model: str) -> bool:
    if model == DEFAULT_MODEL:
        return True
    return model in AI_MODELS and claude_available()


_claude_client = None


def _claude():
    global _claude_client
    if _claude_client is None:
        import anthropic  # erst hier: ohne Claude-Nutzung wird es nie gebraucht

        # Keine SDK-Wiederholungen: jeder Versuch kostet Zeit, und nach einem
        # Fehlschlag übernimmt ohnehin Gemini.
        _claude_client = anthropic.Anthropic(timeout=CLAUDE_TIMEOUT, max_retries=0)
    return _claude_client


def _claude_json(model: str, prompt: str, schema: dict, image: dict | None = None) -> dict:
    import anthropic

    content: str | list = prompt
    if image:
        content = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": image["media_type"], "data": image["data"]},
            },
            {"type": "text", "text": prompt},
        ]

    try:
        response = _claude().messages.create(
            model=model,
            # Denken und Antwort teilen sich das Budget.
            max_tokens=16000,
            output_config={
                "effort": CLAUDE_EFFORT,
                "format": {"type": "json_schema", "schema": schema},
            },
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.AuthenticationError as exc:
        raise AIError("Der Anthropic-API-Key wird nicht akzeptiert.") from exc
    except anthropic.PermissionDeniedError as exc:
        raise AIError("Der Anthropic-API-Key darf dieses Modell nicht nutzen.") from exc
    except anthropic.RateLimitError as exc:
        raise AIError("Claude-Limit erreicht.") from exc
    except anthropic.BadRequestError as exc:
        # Darunter fällt auch ein leeres Guthaben ("credit balance is too low").
        raise AIError(f"Claude lehnt die Anfrage ab: {exc.message}") from exc
    except anthropic.APITimeoutError as exc:
        raise AIError("Claude hat nicht rechtzeitig geantwortet.") from exc
    except anthropic.APIConnectionError as exc:
        raise AIError("Keine Verbindung zur Anthropic-API.") from exc
    except anthropic.APIStatusError as exc:
        raise AIError(f"Claude-Fehler {exc.status_code}.") from exc

    if response.stop_reason == "refusal":
        raise AIError("Claude hat diese Anfrage abgelehnt.")
    if response.stop_reason == "max_tokens":
        raise AIError("Die Antwort von Claude wurde abgeschnitten.")
    # Die Antwort kann mit (leeren) Denk-Blöcken beginnen – nach Typ suchen.
    text = "".join(b.text for b in response.content if b.type == "text")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise AIError("Die Antwort von Claude war nicht lesbar.") from exc


def _json_call(prompt: str, schema: dict, max_tokens: int, thinking: str,
               model: str = DEFAULT_MODEL, image: dict | None = None) -> dict:
    deadline = time.monotonic() + TOTAL_DEADLINE
    if model != DEFAULT_MODEL and model_available(model):
        started = time.monotonic()
        try:
            result = _claude_json(model, prompt, schema, image)
            log.info("Antwort von %s nach %.1f s", model, time.monotonic() - started)
            return result
        except AIError as exc:
            # Lieber eine Gemini-Schätzung als gar keine. Im Log steht, warum.
            log.warning("%s fehlgeschlagen (%s) – weiche auf Gemini aus", model, exc)
            if deadline - time.monotonic() < MIN_RETRY_TIME:
                raise
    return _gemini_json(prompt, schema, max_tokens, thinking, deadline, image)


def _gemini_json(prompt: str, schema: dict, max_tokens: int, thinking: str,
                 deadline: float, image: dict | None = None) -> dict:
    global _thinking_enabled
    key = _api_key()
    try:
        try:
            response = _post(
                _build_body(prompt, schema, max_tokens,
                            thinking if _thinking_enabled else None, image),
                key,
                deadline,
            )
        except _BadRequest as exc:
            # Nur wenn Gemini sich ausdrücklich an der Denkstufe stört: einmal
            # ohne versuchen und den Parameter für den Rest der Laufzeit
            # weglassen. Andere 400er (etwa ein zu langer Prompt) hätten sie
            # sonst dauerhaft abgeschaltet – und ohne sie denkt Gemini auf
            # "medium", was die Einschätzung in den Proxy-Timeout treibt.
            if not _thinking_enabled or "thinking" not in str(exc).lower():
                raise
            log.warning(
                "Gemini lehnt die Anfrage mit Denkstufe ab (Modell %s): %s – "
                "wiederhole ohne thinkingConfig",
                GEMINI_MODEL, exc,
            )
            _thinking_enabled = False
            response = _post(_build_body(prompt, schema, max_tokens, None, image), key, deadline)
    except _BadRequest as exc:
        log.error("Gemini lehnt die Anfrage ab (Modell %s): %s", GEMINI_MODEL, exc)
        raise AIError(
            f"Die Anfrage wurde abgelehnt. Passt GEMINI_MODEL ({GEMINI_MODEL})?"
        ) from exc
    except AIError:
        raise
    except Exception as exc:  # Unerwartetes darf keine 500-Seite erzeugen
        log.exception("Unerwarteter Fehler beim Gemini-Aufruf")
        raise AIError("Die KI-Anfrage ist fehlgeschlagen.") from exc

    # Wurde schon der Prompt blockiert, gibt es keine Kandidaten.
    feedback = response.get("promptFeedback") or {}
    if feedback.get("blockReason"):
        log.error("Gemini hat den Prompt blockiert: %s", feedback.get("blockReason"))
        raise AIError("Die KI hat diese Anfrage abgelehnt.")

    candidates = response.get("candidates") or []
    if not candidates:
        raise AIError("Von der KI kam keine verwertbare Antwort.")
    candidate = candidates[0]
    finish = candidate.get("finishReason")
    if finish == "MAX_TOKENS":
        # Bei Modellen mit Thinking teilen sich Denk- und Antworttokens das
        # Budget; hier wurde es ausgeschöpft.
        log.error("maxOutputTokens (%d) erschöpft – Budget in ai.py erhöhen", max_tokens)
        raise AIError("Die Antwort wurde abgeschnitten. Bitte nochmal versuchen.")
    if finish in ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
        log.error("Gemini hat die Antwort abgebrochen: %s", finish)
        raise AIError("Die KI hat diese Anfrage abgelehnt.")

    parts = (candidate.get("content") or {}).get("parts") or []
    # Denk-Teile (thought=true) überspringen, nur die eigentliche Antwort nehmen.
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if not text.strip():
        raise AIError("Von der KI kam keine verwertbare Antwort.")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise AIError("Die Antwort der KI war nicht lesbar.") from exc


# --------------------------------------------------------------------------
# Kalorienschätzung
# --------------------------------------------------------------------------

# Die Bestandteile stehen absichtlich als erstes Feld im Schema: Structured
# Outputs erzeugt die Felder in dieser Reihenfolge, das Modell zerlegt die
# Mahlzeit also erst und nennt die Summe danach. Vorher gab es nur das
# Ergebnisfeld – die Schätzung musste ohne jeden Zwischenschritt entstehen, und
# genau dabei geht bei zusammengesetzten Gerichten am meisten schief.
MEAL_SCHEMA = {
    "type": "object",
    "properties": {
        "components": {
            "type": "array",
            "description": (
                "Jeder Bestandteil einzeln, auch wenn es nur einer ist. Keine "
                "Sammelposten und keine Gesamtgerichte neben ihren Einzelteilen."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "bestandteil": {
                        "type": "string",
                        "description": "Name des Bestandteils auf Deutsch.",
                    },
                    "menge": {
                        "type": "string",
                        "description": (
                            "Angenommene Menge mit Einheit, z. B. '2 Scheiben (50 g)' "
                            "oder '250 ml'."
                        ),
                    },
                    "kcal": {
                        "type": "number",
                        "description": "Kilokalorien dieses Bestandteils.",
                    },
                    "protein_g": {
                        "type": "number",
                        "description": "Eiweiß dieses Bestandteils in Gramm.",
                    },
                },
                "required": ["bestandteil", "menge", "kcal", "protein_g"],
                "additionalProperties": False,
            },
        },
        "normalized": {
            "type": "string",
            "description": (
                "Kurze deutsche Beschreibung der Mahlzeit mit den angenommenen "
                "Mengen, damit die Annahme nachvollziehbar bleibt."
            ),
        },
        "kcal": {"type": "number", "description": "Summe der Bestandteile."},
        "protein_g": {"type": "number", "description": "Eiweißsumme der Bestandteile."},
    },
    "required": ["components", "normalized", "kcal", "protein_g"],
    "additionalProperties": False,
}

MEAL_PROMPT = (
    "Schätze für die folgende Angabe die Kilokalorien und das Eiweiß in Gramm.\n\n"
    "Gehe dabei so vor:\n"
    "1. Zerlege die Angabe in ihre Bestandteile. Auch eine einzelne Speise ist "
    "ein Bestandteil.\n"
    "2. Lege für jeden Bestandteil eine konkrete Menge mit Einheit fest. Ist "
    "keine Menge genannt, nimm eine übliche Portion an und nenne sie.\n"
    "3. Schätze kcal und Eiweiß je Bestandteil.\n"
    "4. Nenne in `kcal` und `protein_g` die Summe der Bestandteile.\n\n"
    "Zähle nichts doppelt: entweder das fertige Gericht als einen Bestandteil "
    "oder seine Einzelteile, nicht beides. "
)

# Beim Foto ist der Text höchstens eine Ergänzung ("ohne Soße"). Die
# Beschreibung in `normalized` wird zum Text des Eintrags, und das Foto selbst
# wird nicht gespeichert: sie muss also allein erklären, was gegessen wurde.
MEAL_PHOTO_PROMPT = (
    "Schätze für die Mahlzeit auf dem Foto die Kilokalorien und das Eiweiß in "
    "Gramm.\n\n"
    "Gehe dabei so vor:\n"
    "1. Erkenne alle Speisen und Getränke auf dem Foto. Ist ein "
    "Nährwertetikett oder eine Verpackung zu sehen, nutze deren Angaben.\n"
    "2. Schätze für jeden Bestandteil die Menge mit Einheit. Nimm Teller, "
    "Besteck, Gläser und Hände als Größenvergleich.\n"
    "3. Schätze kcal und Eiweiß je Bestandteil.\n"
    "4. Nenne in `kcal` und `protein_g` die Summe der Bestandteile.\n\n"
    "Schreib in `normalized` kurz, was gegessen wurde, mit den angenommenen "
    "Mengen, z. B. 'Spaghetti Bolognese (~350 g) mit Parmesan'. Höchstens "
    "etwa 100 Zeichen, ohne Einleitung wie 'Auf dem Foto'. "
    "Ist auf dem Foto weder Essen noch ein Getränk zu erkennen, gib keine "
    "Bestandteile und 0 kcal an. "
)

# Eine Schätzung liegt immer irgendwo daneben; die Frage ist nur, in welche
# Richtung. Der Fehler soll dorthin fallen, wo er der Person nichts vormacht:
# beim Zunehmen lässt eine zu hohe Schätzung das Tagesziel als erreicht
# erscheinen, beim Abnehmen lässt eine zu niedrige es als eingehalten
# erscheinen. Die Vorgabe dreht sich deshalb mit der Zielrichtung.
MEAL_UNCERTAINTY = {
    "gain": (
        "Bei Unsicherheit schätze eher knapp als groß – eine zu hohe Schätzung "
        "lässt ein Tagesziel als erreicht erscheinen, obwohl es das nicht ist."
    ),
    "lose": (
        "Bei Unsicherheit schätze eher großzügig als knapp – eine zu niedrige "
        "Schätzung lässt ein Tagesziel als eingehalten erscheinen, obwohl es "
        "das nicht ist."
    ),
}


def estimate_meal(description: str, direction: str = "gain",
                  model: str = DEFAULT_MODEL, image: dict | None = None) -> dict:
    """Schätzt kcal und Eiweiß für eine Freitext-Angabe oder ein Foto.

    `image` ist {"media_type": "image/jpeg", "data": <base64>}; die
    Beschreibung ist dann optional und ergänzt nur, was das Foto nicht zeigt.
    """
    uncertainty = MEAL_UNCERTAINTY.get(direction, MEAL_UNCERTAINTY["gain"])
    if image:
        prompt = MEAL_PHOTO_PROMPT + uncertainty
        if description:
            prompt += "\n\nErgänzung der Person zum Foto: " + description
    else:
        prompt = MEAL_PROMPT + uncertainty + "\n\nAngabe: " + description
    result = _json_call(
        prompt,
        MEAL_SCHEMA,
        # Großzügig, weil Denk- und Antworttokens sich das Budget teilen.
        max_tokens=8192,
        thinking="low",
        model=model,
        image=image,
    )

    # Maßgeblich ist die Summe der Bestandteile, nicht die Zahl, die das Modell
    # daneben nennt: nur die Summe passt garantiert zu der Aufschlüsselung, aus
    # der sie entstanden ist. Weicht die eigene Summe des Modells stark ab, ist
    # das ein Hinweis auf Doppelzählung und landet im Log.
    components = [c for c in (result.get("components") or []) if isinstance(c, dict)]
    if image and not components:
        raise AIError("Auf dem Foto ist kein Essen zu erkennen.")
    kcal = _sum_components(components, "kcal")
    protein = _sum_components(components, "protein_g")
    stated = result.get("kcal")
    if kcal is None:
        # Ohne brauchbare Bestandteile bleibt nur die genannte Summe.
        kcal, protein = stated, result.get("protein_g")
    elif isinstance(stated, (int, float)) and kcal > 0 and abs(stated - kcal) / kcal > 0.15:
        log.warning(
            "Schätzung uneinheitlich für %r: Bestandteile ergeben %.0f kcal, "
            "genannt wurden %.0f kcal",
            description[:80], kcal, stated,
        )

    if not isinstance(kcal, (int, float)) or not 0 <= kcal <= 20000:
        raise AIError("Die Schätzung war nicht plausibel. Bitte präziser beschreiben.")
    # Auch geschätzte Werte werden begrenzt, damit ein Ausrutscher der KI keine
    # unsinnigen Zahlen in die Statistik und in spätere Auswertungen trägt.
    valid_protein = isinstance(protein, (int, float)) and 0 <= protein <= 1000
    fallback = description or ", ".join(
        str(c.get("bestandteil") or "").strip() for c in components
    ).strip(", ") or "Mahlzeit vom Foto"
    return {
        "normalized": (result.get("normalized") or fallback).strip()[:300],
        "kcal": float(kcal),
        "protein": float(protein) if valid_protein else None,
        # Noch nicht gespeichert, aber für das Log und einen späteren
        # Aufschlüsselungs-Nachweis in der Oberfläche schon vorhanden.
        "components": components,
    }


def _sum_components(components: list, key: str) -> float | None:
    """Summiert ein Zahlenfeld über die Bestandteile; None, wenn nichts brauchbar ist.

    Unbrauchbare Posten (fehlendes Feld, keine Zahl, negativ) werden
    übersprungen: eine Teilsumme ist immer noch besser als keine Angabe, und die
    Abweichungsprüfung beim Aufrufer schlägt an, wenn dabei zu viel wegfällt.
    """
    values = [c.get(key) for c in components]
    usable = [float(v) for v in values if isinstance(v, (int, float)) and v >= 0]
    return sum(usable) if usable else None


# --------------------------------------------------------------------------
# Ziel-Einschätzung ("Coach")
# --------------------------------------------------------------------------

COACH_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["on_track", "slightly_behind", "behind", "above_goal", "no_data"],
            "description": (
                "Wo die letzten Tage zum Tagesziel liegen – die Lage, nicht die "
                "Bewertung: on_track im Zielkorridor, above_goal darüber, "
                "slightly_behind knapp darunter, behind deutlich darunter. Ob "
                "das gut oder schlecht ist, hängt an der Zielrichtung und "
                "gehört in headline und message, nicht hierher."
            ),
        },
        "headline": {
            "type": "string",
            "description": "Ein Satz als Überschrift, maximal 70 Zeichen.",
        },
        "message": {
            "type": "string",
            "description": "Zwei bis vier Sätze Einschätzung mit Bezug auf konkrete Zahlen.",
        },
        "tips": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Ein bis drei kurze, konkrete Vorschläge.",
        },
    },
    "required": ["status", "headline", "message", "tips"],
    "additionalProperties": False,
}

# Die Zielrichtung entscheidet, welche Abweichung ein Problem ist. Alles
# andere – Tonfall, Umgang mit Lücken, Grenzen der Auskunft – gilt für beide
# Richtungen und steht deshalb nur einmal in COACH_RULES.
COACH_GOAL = {
    "gain": (
        "Das Ziel der Person ist ZUZUNEHMEN: sie muss ihr Tagesziel erreichen "
        "oder leicht überschreiten, zu wenig ist das Problem, nicht zu viel. "
    ),
    "lose": (
        "Das Ziel der Person ist ABZUNEHMEN: das Tagesziel ist eine Obergrenze, "
        "unter der sie bleiben will, zu viel ist das Problem, nicht zu wenig. "
        "Lobe aber nicht, wer deutlich darunter liegt: zu wenig zu essen hält "
        "niemand lange durch und kostet eher Muskeln als Fett. Sag in dem Fall, "
        "dass mehr drin ist, und achte besonders auf das Eiweiß. "
    ),
}

COACH_RULES = (
    "Schreibe auf Deutsch, duze die Person, bleib freundlich und konkret. "
    "Die Tage enden gestern: der heutige Tag läuft noch und fehlt absichtlich, "
    "bewerte ihn also nicht und erwähne sein Fehlen nicht. "
    "Nenne echte Zahlen aus den Daten statt allgemeiner Ratschläge. Wenn Tage "
    "ohne Einträge dabei sind, weise darauf hin, dass sie die Auswertung "
    "verfälschen, statt sie als Null-Tage zu bewerten. Steht tagesbeginn_uhr "
    "über 0, beginnt ein Tag erst zu dieser Stunde – Essen davor gehört noch "
    "zum Vortag, behandle es also nicht als verspätet oder als eigenen Tag. "
    "Steht bei eiweiss_g "
    "null, wurde für diesen Tag kein Eiweiß erfasst – behandle das als "
    "unbekannt und nicht als null Gramm. Jeder Tag trägt in ziel_kcal, "
    "ziel_eiweiss_g und ziel_richtung das Ziel, das an diesem Tag galt; "
    "ziel_kcal_pro_tag und ziel_richtung auf oberster Ebene sind der aktuelle "
    "Stand. Bewerte jeden Tag an seinem eigenen Ziel und seiner eigenen "
    "Richtung – wurde etwas geändert, sind ältere Tage nicht am neuen Stand zu "
    "messen, und die Tipps richten sich nach dem aktuellen Stand. Gib keine medizinischen "
    "Empfehlungen und keine Diagnosen."
)


def coach_system(direction: str) -> str:
    """Systemprompt für die Einschätzung, passend zur Zielrichtung."""
    return (
        "Du bist ein sachlicher Ernährungs-Coach in einem privaten "
        "Kalorien-Tagebuch. "
        + COACH_GOAL.get(direction, COACH_GOAL["gain"])
        + COACH_RULES
    )


def coach_analysis(data: dict, direction: str = "gain",
                   model: str = DEFAULT_MODEL) -> dict:
    """Bewertet die letzten Tage gegenüber dem Kalorienziel."""
    prompt = (
        coach_system(direction)
        + "\n\nHier sind die Daten als JSON:\n"
        + json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1)
    )
    # Niedrige Denkstufe auch hier: Die Einschätzung fasst 14 Tageswerte
    # zusammen, dafür reicht sie, und mit "medium" lief der Aufruf auf dem Free
    # Tier regelmäßig in den Proxy-Timeout.
    result = _json_call(prompt, COACH_SCHEMA, max_tokens=16000, thinking="low", model=model)
    tips = [str(t).strip() for t in (result.get("tips") or []) if str(t).strip()]
    return {
        "status": result.get("status") or "no_data",
        "headline": (result.get("headline") or "").strip()[:120],
        "message": (result.get("message") or "").strip()[:1200],
        "tips": tips[:3],
    }
