import os
from pathlib import Path
from uuid import uuid4


IDENTITY_FILE = Path.home() / ".cloudheal" / "node_id"


def get_node_id() -> str:
    IDENTITY_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        IDENTITY_FILE.parent.chmod(0o700)

    if IDENTITY_FILE.exists():
        if os.name == "posix":
            IDENTITY_FILE.chmod(0o600)
        stored_id = IDENTITY_FILE.read_text(encoding="utf-8").strip()
        if stored_id:
            return stored_id

    node_id = str(uuid4())
    try:
        descriptor = os.open(
            IDENTITY_FILE,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
    except FileExistsError:
        stored_id = IDENTITY_FILE.read_text(encoding="utf-8").strip()
        if stored_id:
            return stored_id
        descriptor = os.open(
            IDENTITY_FILE,
            os.O_WRONLY | os.O_TRUNC,
            0o600,
        )

    with os.fdopen(descriptor, "w", encoding="utf-8") as identity_file:
        identity_file.write(node_id)
    if os.name == "posix":
        IDENTITY_FILE.chmod(0o600)

    return node_id
