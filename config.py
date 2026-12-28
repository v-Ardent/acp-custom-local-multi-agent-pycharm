import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

PYCHARM_MCP_URL = os.getenv("PYCHARM_MCP_URL", "http://127.0.0.1:64462/stream")

LLM = "gemma4:e4b"
MAX_ACTIVE_DISCOVERED = 1000
MAX_ITERATIONS = 1000
MAX_CONTEXT_SIZE = 131072

PROJECT_ROOT = Path(__file__).resolve().parent

CHROMA_DB_PATH = str(PROJECT_ROOT / "./memoire")

TOOLS_INDEX_PATH = Path(__file__).resolve().parent / "tools_index.json"