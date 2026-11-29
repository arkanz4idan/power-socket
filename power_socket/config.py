import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILE_FILE = PROJECT_ROOT / "profiles.jsonl"
DATA_DIR = PROJECT_ROOT / "data"
CHAT_DIR = DATA_DIR / "chats"
MEMORY_DIR = DATA_DIR / "memory"

if os.name == "nt":
    _state_root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
else:
    _state_root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
SENDCHATKEY_STATE_PATH = _state_root / "PowerSocket" / ".sendchatkey.state.json"
