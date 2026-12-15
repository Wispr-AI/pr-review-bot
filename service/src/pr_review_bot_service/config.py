import json
from pathlib import Path


def switches(config: dict) -> dict:
    try:
        data = json.loads(Path(config["switches_path"]).read_text())
        if isinstance(data, dict) and isinstance(data.get("author_cohort", []), list):
            return data
    except (KeyError, OSError, ValueError, TypeError):
        pass
    return {}


def recipient(config, flags, author):
    users = config["authors"]
    user = users.get(author)
    if author in flags.get("author_cohort", []) and user and list(users.values()).count(user) == 1:
        return user
    return None
