# 🌾 AgriTwin-RAG

**AgriTwin-RAG** is an AI-powered Agricultural Intelligence Platform that combines a Retrieval-Augmented Generation (RAG) chatbot with real-time environmental data, crop disease detection, satellite imagery, and digital twin simulation — all in a unified web dashboard for farmers and agronomists.

---

## ✨ Features

| Feature | Description |
|---|---|
| 🤖 **RAG Assistant** | Chat with an AI trained on ICAR agricultural documents; ask crop management, pest control, and soil health questions in natural language |
| 🌤️ **Weather Intelligence** | Real-time weather via OpenWeatherMap API with agricultural advisories |
| 🛰️ **Satellite Imagery** | NDVI, NDMI, and EVI indices from Microsoft Planetary Computer (Sentinel-2) |
| 🌿 **Crop Disease Detection** | ML-powered rice disease identification from uploaded images (custom-trained CNN) |
| 📊 **Dashboard** | Unified agricultural intelligence dashboard with live sensor metrics and activity feed |
| 📋 **Farm Reports** | Automatically generate and download professional PDF reports from RAG chat conversations |
| 🌍 **Soil Analysis** | Soil property lookup by GPS coordinates using global ISRIC SoilGrids API |
| 🔮 **Digital Twin** | IoT sensor simulation and threshold alert monitoring |
| 📈 **Model Evaluation** | RAG and ML model performance metrics and benchmarks |

---

## 📁 Project Structure

```
AgriTwin-RAG/
├── backend/                    # Python Flask API server
│   ├── app.py                  # Main Flask application (all routes)
│   ├── requirements.txt        # Python dependencies
│   ├── .env                    # 🔒 Local secrets — NEVER commit (see .env.example)
│   ├── database/
│   │   └── db.py               # SQLite ORM and schema management
│   ├── rag/
│   │   ├── llm_service.py      # Groq LLM integration
│   │   ├── retriever.py        # ChromaDB vector retrieval
│   │   ├── query_router.py     # Intent classification and routing
│   │   ├── farm_context.py     # Farm-aware context injection
│   │   ├── documents/          # Source PDFs (ICAR crop management guides)
│   │   └── chroma_db/          # 🔒 Generated vector DB — not committed
│   ├── services/
│   │   ├── disease_service.py  # Crop disease ML inference service
│   │   └── report_generator.py # Chat-to-PDF report generation
│   ├── models/                 # 🔒 Trained .pth weights — not committed (large files)
│   └── dataset/                # Training dataset metadata
├── frontend/                   # Static HTML/CSS/JS web application
│   ├── index.html              # Landing page
│   ├── login.html              # Authentication page
│   ├── dashboard.html          # Main dashboard
│   ├── assistant.html          # RAG chat interface
│   ├── weather.html            # Weather page
│   ├── satellite.html          # Satellite imagery page
│   ├── crop-disease.html       # Disease detection page
│   ├── soil.html               # Soil analysis page
│   ├── digital-twin.html       # Digital twin simulator
│   ├── prediction.html         # Crop yield prediction
│   ├── reports.html            # Farm reports management
│   ├── evaluation.html         # Model evaluation metrics
│   ├── settings.html           # Settings & provenance
│   ├── location.html           # Location configuration
│   ├── css/
│   │   └── style.css           # Global styles (green agricultural theme)
│   └── js/
│       ├── api.js              # Backend API client
│       ├── app.js              # App initialization and navigation
│       ├── auth.js             # Authentication management
│       ├── crop-disease.js     # Disease detection UI logic
│       ├── farmState.js        # Farm state management
│       └── location.js         # Geolocation utilities
├── data/                       # Training images (large datasets — gitignored)
├── scripts/                    # Utility and test scripts
├── .env.example                # Environment variable template (commit this)
├── .gitignore                  # Git exclusion rules
└── README.md                   # This file
```

---

## 🚀 Quick Start

### Prerequisites

- Python 3.10+
- pip
- A modern web browser
- API keys (see [Environment Variables](#environment-variables))

### 1. Clone the repository

```bash
git clone https://github.com/punatiganesh/AgriTwin-RAG.git
cd AgriTwin-RAG
```

### 2. Set up the Python environment

```bash
cd backend
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
```

### 3. Configure environment variables

```bash
# Copy the template
cp ../.env.example .env   # (or copy .env.example to backend/.env on Windows)

# Edit backend/.env and fill in your API keys
```

See [Environment Variables](#environment-variables) for details.

### 4. Start the backend server

```bash
# From the backend/ directory, with virtual env active:
python app.py
```

The server starts at `http://127.0.0.1:5000`.

### 5. Open the frontend

Open `frontend/index.html` in a browser, or serve it with a static file server:

```bash
# Using Python's built-in server (from project root):
python -m http.server 5500 --directory frontend
# Then open: http://127.0.0.1:5500
```

> **Note:** The frontend expects the Flask backend at `http://127.0.0.1:5000`. Both must be running simultaneously.

---

## 🔑 Environment Variables

Create `backend/.env` based on `.env.example`:

| Variable | Required | Description |
|---|---|---|
| `SECRET_KEY` | ✅ Yes | Flask session secret key — use a long random string |
| `GROQ_API_KEY` | ✅ Yes | [Groq Cloud](https://console.groq.com) API key for LLM inference |
| `GROQ_MODEL` | ✅ Yes | Groq model name (e.g. `llama-3.1-8b-instant`) |
| `OPENWEATHER_API_KEY` | ✅ Yes | [OpenWeatherMap](https://openweathermap.org/api) API key |
| `GOOGLE_MAPS_API_KEY` | ✅ Yes | [Google Maps](https://developers.google.com/maps) API key (for geocoding) |
| `PLANETARY_COMPUTER_API_KEY` | ⬜ Optional | [Microsoft Planetary Computer](https://planetarycomputer.microsoft.com/) key for Sentinel-2 imagery |
| `ALLOWED_ORIGINS` | ⬜ Optional | Comma-separated CORS origins (defaults to localhost:5000 and localhost:5500) |

---

## 🏗️ Technology Stack

| Layer | Technology |
|---|---|
| **Backend** | Python 3.10, Flask, SQLite |
| **RAG Pipeline** | ChromaDB, sentence-transformers, Groq LLM API |
| **ML/CV** | PyTorch, torchvision (custom CNN for rice disease) |
| **Weather** | OpenWeatherMap API |
| **Satellite** | Microsoft Planetary Computer (Sentinel-2 / STAC) |
| **Soil** | ISRIC SoilGrids REST API |
| **Frontend** | HTML5, CSS3, Vanilla JavaScript, Chart.js |
| **Reports** | ReportLab (PDF generation) |
| **Auth** | Flask sessions with bcrypt password hashing |

---

## 🌐 Backend API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/auth/register` | User registration |
| `POST` | `/api/auth/login` | User login |
| `POST` | `/api/auth/logout` | User logout |
| `GET` | `/api/auth/status` | Session status |
| `POST` | `/api/chat` | RAG chat message |
| `GET` | `/api/chat/history` | Chat history for current session |
| `GET` | `/api/chat/sessions` | All past chat sessions |
| `POST` | `/api/reports/generate` | Generate PDF report from chat session |
| `GET` | `/api/reports/list` | List all generated reports |
| `GET` | `/api/reports/download/<id>` | Download a report PDF |
| `GET` | `/api/weather` | Current weather by coordinates |
| `POST` | `/api/disease/detect` | Crop disease detection from image upload |
| `GET` | `/api/satellite/imagery` | Satellite indices for a location |
| `GET` | `/api/soil/properties` | Soil properties by coordinates |
| `GET` | `/api/dashboard/metrics` | Dashboard summary metrics |
| `GET` | `/api/dashboard/activity` | Recent activity feed |
| `GET` | `/api/evaluation/results` | ML and RAG evaluation results |

---

## 🗄️ Database

AgriTwin-RAG uses **SQLite** (`backend/database/agritwin.db`) managed via `backend/database/db.py`.

The database is **automatically initialized** on first run with the required schema.

> ⚠️ `agritwin.db` is excluded from version control (contains real user data). The schema is recreated from `db.py` on first startup.

---

## 🤖 ML Model — Rice Disease Detection

The crop disease model (`backend/models/rice_disease_model.pth`) is a custom-trained CNN (torchvision ResNet backbone) for multi-class rice disease classification.

> ⚠️ Large model weights (`.pth` files) are **not stored in this repository** due to size constraints. Place trained weights in `backend/models/` before running the disease detection feature.

---

## 🚢 Deployment Notes

For production deployment:

1. **Change the Flask host:** In `backend/app.py`, update the `app.run()` call:
   ```python
   app.run(host="0.0.0.0", port=5000, debug=False)
   ```
2. **Set `SECRET_KEY`** to a cryptographically random value.
3. **Set `ALLOWED_ORIGINS`** in `.env` to your actual frontend domain.
4. **Use a production WSGI server** (Gunicorn, uWSGI) instead of `app.run()`.
5. **Serve the frontend** via Nginx or a CDN.
6. **Store model weights** via Git LFS or an artifact store (S3, GCS).

---

## 📄 License

This project is for educational and research purposes.

---

## 👨‍💻 Author

**Punati Ganesh** — AgriTwin-RAG Agricultural Intelligence Platform
