# HeyDoctor Python agent

The browser calls FastAPI. The agent forwards authenticated requests to Spring Boot, which owns identity, permissions, bookings, payments, and database access. This package contains only the Python service and tests.

## Run locally

Use Python 3.12 from this directory.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Set BACKEND_URL to the Spring server root and FRONTEND_URL to the exact browser origin. Use the same CLINIC_ZONE as Spring. The example enables a local Ollama server. Set OLLAMA_MODEL to an installed model, or set OLLAMA_ENABLED=false for deterministic rules and limited generic replies. The agent uses ChatOllama from langchain-ollama. HTTPX remains the client for the Spring API.

GET /health reports process liveness only. Interactive API docs are at /docs.

```sh
curl -i -X POST http://127.0.0.1:8000/ai/chat -H 'Content-Type: application/json' -d '{"message":"book appointment"}'
```

## Language model configuration

Use Python 3.12. Install the updated requirements in a clean virtual environment. Keep your existing .env when upgrading and copy any new keys from .env.example. Run commands from the directory containing main.py. Replace the full package since services/ollama.py has been retired. The HTTP chat contract stays the same. Python callers must now await classify, analyze_symptoms and keyword extraction.

| Setting | Default | Purpose |
|---|---|---|
| LLM_PROVIDER | ollama | Select ollama or disabled |
| OLLAMA_ENABLED | true | Existing false values still disable the model |
| OLLAMA_MODEL | gemma4:e2b | Installed model tag |
| OLLAMA_BASE_URL | http://localhost:11434 | Trusted Ollama server root |
| LLM_TIMEOUT_SECONDS | 30 | Deadline for each invocation, maximum 45 seconds |
| LLM_TEMPERATURE | 0 | Generation temperature |
| LLM_MAX_TOKENS | 512 | Output token limit |

Run `ollama list` on the model host and check that the selected model supports JSON schema output. Test it with your actual Ollama version before rollout. No LangSmith key is needed. The adapter disables LangSmith tracing during inference. Only use a model server approved to process the supplied conversation history and health information.

- config/settings.py reads validated settings at startup. Environment variables override .env.
- llm/base.py defines the async provider interface and isolates failures by conversation turn. To add a provider, implement generate, register it in llm/factory.py and extend the provider options in Settings.
- llm/ollama_provider.py uses with_structured_output and ainvoke. prompts/templates.py keeps instructions separate from user messages. models/llm.py defines intent, keyword, symptom and answer schemas.
- On a provider failure or timeout, the remaining model calls for that turn fall back immediately. The next message can try again. The timeout applies to individual calls, so a turn with multiple successful calls can take longer. The agent does not retry appointment changes via the model.
- The existing state machines remain in services. Only explicit confirmation can trigger a slot reservation or appointment change. Authentication and authorization stay in Spring Boot.

## Browser contract

- Start with a message. Return the response conversation_id with following messages. Include browser credentials for the HTTP-only guest cookie. Start a fresh conversation when signing in, switching accounts, or signing out.
- Guests can search for doctors, ask questions and use symptom triage. Open login when error_code is LOGIN_REQUIRED. Send Authorization with the Bearer access token for authenticated requests. Spring GET /api/v1/auth/me must return a JSON email field. The agent does not decode the JWT. HTTP 401 means sign in again, 403 means denied, 409 means a turn is in progress and 503 indicates a dependency outage.
- The agent uses GET /appointment/user/appointments with ALL, ACTIVE, PAST, COMPLETED, CANCELLED or EXPIRED. Chat page numbers start at 1 and Spring pages start at 0. Try “active appointments page 2” and “cancel appointment page 2”.
- A CHECKOUT action means Spring reserved data.slotId for five minutes. Open the existing checkout UI. Complete payment verification when needed and submit the final booking to Spring. Only the Spring booking response confirms the appointment. CANCEL_PENDING means refund processing is pending. Check Spring for current status after any ambiguous network failure.
- In production, configure HTTPS, COOKIE_SECURE=true, same-site frontend and agent, private Redis with REDIS_ALLOW_FALLBACK=false, and a trusted model endpoint. The development memory store is per process. Conversation history may contain health information. Redis history defaults to 24 hours and sessions to 2 hours. Recent history can be sent to the configured model. Protect the store, configure retention and review privacy requirements before handling real patient data.
- A Redis lease blocks overlapping turns for a conversation for up to 180 seconds. It cannot guarantee exactly-once execution across separate conversations or network failures. Spring must enforce ownership and transaction safety.
- Automated symptom screening is limited and can miss emergencies. It requires clinical review before deployment. Seek local emergency assistance for suspected emergencies.

## Verification

```sh
python -m pip install -r requirements-test.txt
python -m unittest discover -v
ruff check --select E4,E7,E9,F,I .
ruff format --check .
```

The provider tests run the installed ChatOllama adapter against a simulated HTTP transport, including timeouts, invalid responses and cancellation. The tests use synthetic doctor, patient and appointment records, HTTP mocks, fake Redis, and mocked model responses. No live booking, refund, login or payment is required. Validate the deployed Spring API, real Redis, Ollama, browser cookies, and payment handoff in staging.

## Domain validation

The Pydantic models in models/domain.py validate Spring response envelopes, doctors, specialties, slots, appointment pages, cancellation eligibility and results. Internal code uses snake_case attributes. The chat response retains the existing camelCase keys, both specialty and specialization on appointment rows, and booking_confirmed on checkout. Spring slot responses provide slotId, slotTime and status. The date comes from the requested day.

The agent ignores unknown response fields. It rejects an invalid list as a whole so numbered choices never silently shift. A cached session that cannot be validated starts a new conversation. The triage service replaces malformed model answers with the rules fallback. These checks validate structure, not clinical accuracy. Spring remains responsible for authorization and final transaction decisions.

Replace the Python agent as a unit. The state machines now use validated objects internally, so copying domain.py alone will not activate these checks.
