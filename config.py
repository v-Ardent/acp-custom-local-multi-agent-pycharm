import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

PYCHARM_MCP_URL = os.getenv("PYCHARM_MCP_URL",)

LLM = "gemma4:e4b"
MAX_ACTIVE_DISCOVERED = 100
MAX_ITERATIONS = 100
MAX_CONTEXT_SIZE = 131072

CHROMA_DB_PATH = Path(os.getenv("CHROMA_DB_PATH", "./memoire"))

TOOLS_INDEX_PATH = Path(__file__).resolve().parent / "tools_index.json"