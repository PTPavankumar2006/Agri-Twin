# AgriTwin-RAG

AgriTwin-RAG is an agricultural intelligence web application for farmers and agronomists. It combines farm-aware agricultural question answering with weather, soil, satellite, crop-disease, reporting, and digital-twin features in one dashboard.

## Problem statement

Farm decisions often require information from several disconnected sources: agricultural guidance, local weather, soil conditions, crop-health observations, and farm records. AgriTwin-RAG brings these capabilities together and uses farm context to make its guidance more relevant.

## Features

- Agricultural Q&A using retrieval-augmented generation (RAG), a local document collection, and the Groq API.
- Farm accounts, profiles, farm locations, and records stored in SQLite.
- Current weather and forecasts, soil properties, and satellite vegetation observations.
- Rice disease image classification using the included PyTorch model weights.
- Farm dashboard, digital-twin and risk views, feedback, and PDF/DOCX reports.
- Location search and reverse geocoding, with external map/geocoding integrations.
- Evaluation and diagnostic scripts for backend, RAG, and disease-detection behavior.

## Technologies and architecture

- **Backend:** Python 3.10+, Flask, SQLite, and the dependencies in `backend/requirements.txt`.
- **RAG:** ChromaDB, Sentence Transformers (`all-MiniLM-L6-v2`), agricultural document data, and Groq for language-model responses.
- **Disease detection:** PyTorch, torchvision, and the included rice-disease model weights.
- **Frontend:** Static HTML, CSS, and vanilla JavaScript. There is no React build or Node.js package manifest.
- **External services:** Groq, OpenWeatherMap, Google Maps (with a geocoding fallback), Microsoft Planetary Computer, and ISRIC SoilGrids.

The browser UI calls the Flask API. Flask serves the frontend pages and assets, manages sessions and SQLite persistence, and coordinates the external services and local ML/RAG components. The SQLite database is created and initialized by `backend/database/db.py`.

There are no Java/Spring Boot components, frontend package lockfiles, Docker files, or deployment workflow files in this project.

## Project structure

```text
AgriTwin-RAG/
├── backend/
│   ├── app.py                   # Flask application, pages, and API routes
│   ├── requirements.txt         # Python dependencies
│   ├── database/db.py           # SQLite schema and persistence
│   ├── dataset/                 # Disease image dataset and metadata
│   ├── models/                  # Class names and rice disease model weights
│   ├── rag/                     # RAG pipeline, document, and embedding inputs
│   │   ├── documents/           # Agricultural source document
│   │   └── store_chroma.py      # Builds the local ChromaDB collection
│   ├── services/                # Disease inference and report generation
│   └── test_*.py                # Backend tests and integration checks
├── data/                        # Additional project data
├── frontend/                    # HTML pages, CSS, and JavaScript
├── scripts/                     # Security and satellite utility scripts
├── .env.example                 # Names and placeholders for runtime settings
├── .gitignore
└── README.md
```

## Installation

Prerequisites: Python 3.10 or later, pip, and a modern browser. From the repository root, create and activate a virtual environment, then install the backend dependencies:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend\requirements.txt
```

If PowerShell prevents activation, use the virtual environment's interpreter directly:

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
```

## Environment and API configuration

Copy `.env.example` to `backend/.env` and set values locally. Do not commit `.env` or paste credentials into source code.

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Required Flask session-signing secret. Generate a unique random value for each environment. |
| `GROQ_API_KEY` | Enables Groq-backed RAG answers and related language-model features. |
| `GROQ_MODEL` | Groq model identifier; defaults to the value in `.env.example`. |
| `OPENWEATHER_API_KEY` | Enables live OpenWeatherMap weather data. |
| `GOOGLE_MAPS_API_KEY` | Optional map/geocoding integration; location lookup has a fallback. |
| `PLANETARY_COMPUTER_API_KEY` | Optional Planetary Computer credential for satellite features. |
| `SATELLITE_API_KEY` | Optional alternate satellite credential name supported by the backend. |
| `ALLOWED_ORIGINS` | Comma-separated browser origins allowed to call the API. |
| `FRONTEND_URL` | Optional frontend origin used when Flask redirects between pages. |
| `SUPABASE_URL` | Optional Supabase project URL. Set with `SUPABASE_ANON_KEY` to use Supabase email/password authentication. |
| `SUPABASE_ANON_KEY` | Supabase project anon/publishable key used by the backend Auth API. Never use a service-role key here. |

Generate a session secret with:

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

API keys are only needed for the corresponding live integrations. Do not put secret keys in frontend JavaScript; browser code is public.

### Supabase Authentication

1. Create a Supabase project and copy its Project URL and anon/publishable key from **Project Settings → API**.
2. Set `SUPABASE_URL` and `SUPABASE_ANON_KEY` in `backend/.env` (both are required together). Leave both empty to use the existing SQLite authentication.
3. In **Authentication → Sign In / Providers**, enable **Email**. In **Authentication → URL Configuration**, add the app's local and deployed URLs to the allowed redirect URLs, and configure the email confirmation policy to suit your deployment.
4. Restart Flask. Registration and login then use Supabase Auth with email/password; new Supabase users are mapped to local SQLite farmer profiles so existing farm data remains app-managed.

If Supabase reports `Invalid API key`, make sure the key belongs to the same project as `SUPABASE_URL` and replace it with that project's anon/publishable key.

Supabase email confirmation may be enabled; in that case, users must confirm their email and then sign in before a local farmer profile is created. Existing SQLite accounts can be linked after a successful Supabase login only when the verified email matches. Supabase owns the password; the local database stores only a random unusable password hash for compatibility with the current profile schema.

Supabase's default SMTP service is restricted to project-team email addresses and is rate-limited to 2 emails per hour. Configure a custom SMTP provider under **Authentication → Emails → SMTP Settings** before accepting signups from general users; the sender address must use a domain verified with that provider. Custom SMTP sending limits can be adjusted under **Authentication → Rate Limits**. For local testing without custom SMTP, use an email address that belongs to a project team member and avoid repeated signup attempts.

Use the anon/publishable key only. Do not set or expose `SUPABASE_SERVICE_ROLE_KEY`; this integration does not need it. Keep all other provider credentials in `backend/.env` or your deployment secret manager, and rotate any credential that has been exposed.

## Database setup

The application uses SQLite and initializes its schema automatically when the backend starts. The local database is written to `backend/database/agritwin.db`; it contains user and farm data and is intentionally excluded from Git. Back up or provision persistent storage for this file in deployments.

## Build the local RAG database

The generated ChromaDB directory is intentionally not tracked. The repository includes the precomputed embedding input used by the storage script. From the repository root, build the local collection before using RAG retrieval:

```powershell
python backend\rag\store_chroma.py
```

This writes the generated collection under `backend/rag/chroma_db/`. Re-run the script when replacing or regenerating the embedded chunks.

## Run the application

Start the backend from the `backend` directory so it loads `backend/.env`:

```powershell
cd backend
python app.py
```

The development server binds to `http://127.0.0.1:5000`. Open that URL in a browser; Flask serves the frontend pages and API from the same origin. The frontend can also be served separately for development, but configure `ALLOWED_ORIGINS` and the frontend API base URL for that setup.

To serve only the frontend separately, run this from the repository root:

```powershell
python -m http.server 5500 --directory frontend
```

Open `http://127.0.0.1:5500/login.html`, then set the backend URL in the browser console and reload:

```javascript
localStorage.setItem("agritwin_api_base_url", "http://127.0.0.1:5000");
```

The default `ALLOWED_ORIGINS` in `.env.example` includes the local frontend origins.

The API includes authentication and account routes, farm/location and dashboard routes, weather and soil data, satellite observations, RAG chat, disease detection, predictions, and report generation. Routes are defined in `backend/app.py`.

## Tests

Run focused local tests from `backend` with the virtual environment active:

```powershell
python -m unittest test_auth_system test_database_initialization test_weather_configuration
```

The repository also contains integration and diagnostic scripts. Some require the Flask server, configured third-party API keys, model/data files, or network access; run those only when their prerequisites are available.

## Deployment

No container, CI/CD, or hosting configuration is included. For deployment:

1. Use a production WSGI server rather than Flask's development server.
2. Provide `SECRET_KEY` and integration credentials through the hosting platform's secret manager.
3. Configure `ALLOWED_ORIGINS` for the deployed frontend and serve both frontend and API over HTTPS.
4. Persist and back up the SQLite database, and provision the generated ChromaDB collection.
5. Confirm the runtime has sufficient memory and storage for PyTorch, the embedding model, and disease-model inference.
6. Verify rights to redistribute the included document and image datasets; this repository does not include a license file.

## Security

- `.env`, virtual environments, SQLite databases, generated ChromaDB data, caches, and common build outputs are ignored by Git.
- `.env.example` contains placeholders only. Generate a new `SECRET_KEY` and use private credentials for each deployment.
- Never expose provider credentials in browser code or commit them to the repository.
- If a credential was previously published or used in an exposed environment, revoke or rotate it.
